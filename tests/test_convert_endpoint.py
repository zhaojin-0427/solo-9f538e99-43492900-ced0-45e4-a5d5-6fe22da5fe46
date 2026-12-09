"""/convert 端点的换稿安全集成测试（Starlette TestClient，小样例）。

不启动独立服务、不展开 256 MiB：用临时目录里的微型 wavl 验证端点契约——
正常转制、同名原子换稿后的修订号与内容、截断稿的 400+offset，以及
校验后换稿的 409 FILE_REPLACED 路径（通过 armable 演练闸门确定性复现）。

运行：``python3 -m unittest tests.test_convert_endpoint -v``
"""

from __future__ import annotations

import os
import struct
import tempfile
import threading
import unittest
import wave
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="wavl-endpoint-"))
_INPUT = _TMP_ROOT / "input"
_WORK = _TMP_ROOT / "work"
_REPORTS = _TMP_ROOT / "reports"
_GATES = _TMP_ROOT / "gates"
for d in (_INPUT, _WORK, _REPORTS, _GATES):
    d.mkdir(parents=True, exist_ok=True)

os.environ["WAVL_INPUT_DIR"] = str(_INPUT)
os.environ["WAVL_WORK_DIR"] = str(_WORK)
os.environ["WAVL_METRICS_FILE"] = str(_REPORTS / "metrics.jsonl")
os.environ["WAVL_DRILL_GATE"] = str(_GATES / "gate1")
os.environ["WAVL_DRILL_GATE_TIMEOUT"] = "30"

import sys  # noqa: E402

sys.path.insert(0, str(_REPO_ROOT))

from starlette.testclient import TestClient  # noqa: E402

from app import main as server  # noqa: E402


def chunk(cid: bytes, payload: bytes) -> bytes:
    out = cid + struct.pack("<I", len(payload)) + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def wavl_bytes(rate: int, value: int, slnt: int) -> bytes:
    inner = (
        chunk(b"data", struct.pack("<1h", value))
        + chunk(b"slnt", struct.pack("<I", slnt))
    )
    body = (
        b"WAVE"
        + chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16))
        + chunk(b"LIST", b"wavl" + inner)
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


NAME = "recording.wav"


class ConvertEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(server.app)
        # 默认不 arm 任何闸门，普通请求不受影响。
        for p in _GATES.glob("*"):
            p.unlink()

    def setUp(self) -> None:
        for p in _GATES.glob("*"):
            p.unlink()
        self.old = wavl_bytes(8000, 0x1234, 10)
        self.new = wavl_bytes(16000, -2, 4)
        (_INPUT / NAME).write_bytes(self.old)

    def _read_wav(self, content: bytes) -> tuple[int, bytes]:
        p = _WORK / ("check-" + os.urandom(4).hex() + ".wav")
        p.write_bytes(content)
        with wave.open(str(p), "rb") as w:
            rate = w.getframerate()
            frames = w.readframes(w.getnframes())
        p.unlink(missing_ok=True)
        return rate, frames

    def test_health_and_docs(self) -> None:
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/docs").status_code, 200)
        self.assertIn(NAME, [f["name"] for f in self.client.get("/files").json()["files"]])

    def test_convert_delivers_validated_version_with_revision_header(self) -> None:
        resp = self.client.get(f"/convert/{NAME}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "audio/wav")
        self.assertIn("x-wavl-revision", resp.headers)
        rate, frames = self._read_wav(resp.content)
        self.assertEqual(rate, 8000)
        self.assertEqual(frames, b"\x34\x12" * 11)

    def test_atomic_swap_bumps_revision_and_new_request_gets_new_version(self) -> None:
        r1 = self.client.get(f"/convert/{NAME}")
        rev1 = r1.headers["x-wavl-revision"]
        (_INPUT / (".new-" + os.urandom(2).hex())).write_bytes(self.new)
        new_tmp = next(_INPUT.glob(".new-*"))
        os.replace(new_tmp, _INPUT / NAME)
        r2 = self.client.get(f"/convert/{NAME}")
        self.assertEqual(r2.status_code, 200)
        self.assertNotEqual(r2.headers["x-wavl-revision"], rev1)
        rate, frames = self._read_wav(r2.content)
        self.assertEqual(rate, 16000)
        self.assertEqual(frames, b"\xfe\xff" * 5)

    def test_truncated_same_name_returns_400_with_offset(self) -> None:
        truncated = self.old[: len(self.old) // 2]
        (_INPUT / (".t-" + os.urandom(2).hex())).write_bytes(truncated)
        t = next(_INPUT.glob(".t-*"))
        os.replace(t, _INPUT / NAME)
        resp = self.client.get(f"/convert/{NAME}")
        self.assertEqual(resp.status_code, 400)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "TRUNCATED")
        self.assertIsInstance(body["offset"], int)
        self.assertEqual(body["offset"], len(truncated))

    def test_validation_done_swap_returns_409_then_retry_succeeds(self) -> None:
        # arm 校验后闸门，让请求停在“校验完成、渲染前检查之前”。
        armed = _GATES / "gate1.armed"
        armed.write_text("armed")
        box: dict = {}

        def call() -> None:
            try:
                box["resp"] = self.client.get(f"/convert/{NAME}")
            except Exception as exc:  # noqa: BLE001
                box["exc"] = repr(exc)

        t = threading.Thread(target=call, daemon=True)
        t.start()
        ready = None
        deadline = threading.Event()
        for _ in range(600):  # 最多等 30s
            tokens = list(_GATES.glob("gate1.*.ready"))
            if tokens:
                ready = tokens[0]
                break
            deadline.wait(0.05)
        self.assertIsNotNone(ready, "请求应停在 arm 的校验后闸门")
        # 换稿后放行。
        (_INPUT / (".n-" + os.urandom(2).hex())).write_bytes(self.new)
        nt = next(_INPUT.glob(".n-*"))
        os.replace(nt, _INPUT / NAME)
        ready.unlink()
        t.join(timeout=60)
        self.assertFalse(t.is_alive())
        armed.unlink()
        resp = box.get("resp")
        self.assertIsNotNone(resp, box.get("exc"))
        self.assertEqual(resp.status_code, 409)
        body = resp.json()
        self.assertEqual(body["code"], "FILE_REPLACED")
        self.assertIsInstance(body["offset"], int)
        # 重试拿到完整新版。
        retry = self.client.get(f"/convert/{NAME}")
        self.assertEqual(retry.status_code, 200)
        rate, _ = self._read_wav(retry.content)
        self.assertEqual(rate, 16000)

    def test_path_traversal_rejected(self) -> None:
        # HTTP 路由会先规范化 ".."，因此直接对解析器做裸文件名白名单测试。
        from app.wavl import WavlError

        for bad in (".", "..", "a/b", "a\\b", "", "x\x00y"):
            with self.assertRaises(WavlError) as ctx:
                server._resolve_input(bad)
            self.assertEqual(ctx.exception.code, "INVALID_FILENAME", bad)
        # 编码分隔符经 HTTP 也不可能读到卷外：要么路由 404，要么端点 400。
        resp2 = self.client.get("/convert/sub%2Fsecret.wav")
        self.assertIn(resp2.status_code, (400, 404))
        if resp2.status_code == 400:
            self.assertEqual(resp2.json()["code"], "INVALID_FILENAME")


if __name__ == "__main__":
    unittest.main(verbosity=2)
