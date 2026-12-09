"""换稿安全（fd 钉住原稿 + 身份快照）单元测试，仅标准库。

覆盖修复的核心不变式：

* 校验与渲染共用同一个已打开 fd，原子 rename 换稿后旧 fd 仍渲染完整旧版；
* 渲染期间同 inode 被原地改写（截断）→ FILE_REPLACED，绝不产出串版 WAV；
* 身份快照相等性与 :func:`ensure_fd_identity` 的两种异常分支；
* 走路径的兼容包装 :func:`build_plan` / :func:`render_to_file` 行为不变。

运行：``python3 -m unittest discover -s tests -v``
"""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.wavl import (  # noqa: E402
    FileIdentity,
    WavlError,
    build_plan,
    build_plan_from_file,
    build_wav_header,
    ensure_fd_identity,
    render_to_file,
    render_to_file_from_file,
    snapshot_fd,
)


def chunk(cid: bytes, payload: bytes) -> bytes:
    out = cid + struct.pack("<I", len(payload)) + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def fmt_payload(rate: int = 8000) -> bytes:
    return struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)


def write_wavl(path: Path, inner: bytes, rate: int = 8000,
               top_chunks: bytes = b"") -> Path:
    body = (
        b"WAVE" + chunk(b"fmt ", fmt_payload(rate)) + top_chunks
        + chunk(b"LIST", b"wavl" + inner)
    )
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return path


def make_version(path: Path, rate: int, sample_value: int,
                 slnt_samples: int) -> Path:
    inner = (
        chunk(b"data", struct.pack("<1h", sample_value))
        + chunk(b"slnt", struct.pack("<I", slnt_samples))
    )
    return write_wavl(path, inner, rate=rate)


class FileIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wavl-swap-"))

    def test_snapshot_equality_stable_while_unchanged(self) -> None:
        p = make_version(self.tmp / "a.wav", 8000, 0x1234, 10)
        with open(p, "rb") as f:
            first = snapshot_fd(f)
            second = snapshot_fd(f)
        self.assertEqual(first, second)
        self.assertIsInstance(first, FileIdentity)

    def test_ensure_identity_passes_for_same_inode(self) -> None:
        p = make_version(self.tmp / "a.wav", 8000, 1, 5)
        with open(p, "rb") as f:
            ident = snapshot_fd(f)
            ensure_fd_identity(f, ident)  # 不应抛异常

    def test_ensure_identity_detects_in_place_truncation(self) -> None:
        p = make_version(self.tmp / "a.wav", 8000, 1, 5)
        with open(p, "rb") as f:
            ident = snapshot_fd(f)
            # 同 inode 原地截断：size/mtime 变化 → FILE_REPLACED。
            os.truncate(p, max(1, ident.size // 2))
            with self.assertRaises(WavlError) as ctx:
                ensure_fd_identity(f, ident)
            self.assertEqual(ctx.exception.code, "FILE_REPLACED")


class SingleFdSwapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wavl-swap-"))
        self.shared = self.tmp / "recording.wav"
        # 两版不同采样率、不同样点与 slnt 长度，但都很小。
        self.old = make_version(self.tmp / "old.wav", 8000, 0x1234, 20)
        self.new = make_version(self.tmp / "new.wav", 16000, -2, 8)
        os.replace(self.old, self.shared)

    def test_atomic_swap_after_validation_still_renders_old_version(self) -> None:
        """校验通过后原子换稿：同一 fd 渲染的必须是完整旧版。"""
        with open(self.shared, "rb") as f:
            plan = build_plan_from_file(f, path=str(self.shared))
            ident_before = snapshot_fd(f)
            # 馆员在宿主机原子替换同名稿。
            os.replace(self.new, self.shared)
            # 路径已指向新 inode，但 fd 仍是旧 inode。
            self.assertNotEqual(os.stat(self.shared).st_ino, ident_before.ino)
            ensure_fd_identity(f, ident_before)  # 旧 inode 未被改动 → 通过
            out = self.tmp / "out_old.wav"
            render_to_file_from_file(f, plan, str(out))

        with wave.open(str(out), "rb") as w:
            self.assertEqual(w.getframerate(), 8000)          # 旧版采样率
            self.assertEqual(w.getnframes(), 21)              # 1 + 20
            frames = w.readframes(w.getnframes())
        self.assertEqual(frames, b"\x34\x12" * 21)            # 旧版样点/延续值

    def test_new_request_after_swap_renders_new_version(self) -> None:
        """换稿后重新按路径打开的新请求拿到完整新版。"""
        with open(self.shared, "rb") as f:
            build_plan_from_file(f)
        os.replace(self.new, self.shared)
        with open(self.shared, "rb") as f:
            plan = build_plan_from_file(f, path=str(self.shared))
            self.assertEqual(plan.sample_rate, 16000)
            out = self.tmp / "out_new.wav"
            render_to_file_from_file(f, plan, str(out))
        with wave.open(str(out), "rb") as w:
            self.assertEqual(w.getframerate(), 16000)
            self.assertEqual(w.getnframes(), 9)               # 1 + 8
            self.assertEqual(w.readframes(9), b"\xfe\xff" * 9)

    def test_render_aborts_on_in_place_rewrite(self) -> None:
        """渲染期间同 inode 被截断 → FILE_REPLACED，且不留半成品口径。"""
        # 用多段 data，使渲染在第一段之后还有第二段可触发复核。
        inner = (
            chunk(b"data", struct.pack("<2h", 1, 2))
            + chunk(b"data", struct.pack("<2h", 3, 4))
        )
        p = write_wavl(self.tmp / "multi.wav", inner)
        out = self.tmp / "multi_out.wav"
        with open(p, "rb") as f:
            plan = build_plan_from_file(f, path=str(p))
            ident = plan.identity
            self.assertIsNotNone(ident)
            # 模拟“读到第一段后、第二段前”原稿被原地改写。
            os.truncate(p, ident.size - 4)
            with self.assertRaises(WavlError) as ctx:
                render_to_file_from_file(f, plan, str(out))
            self.assertEqual(ctx.exception.code, "FILE_REPLACED")

    def test_plan_identity_captured_during_validation(self) -> None:
        with open(self.shared, "rb") as f:
            plan = build_plan_from_file(f)
            self.assertEqual(plan.identity, snapshot_fd(f))

    def test_path_wrappers_remain_backward_compatible(self) -> None:
        plan = build_plan(str(self.shared))
        # 路径包装内部同样走 fd 版（会带身份快照），对外语义保持不变。
        self.assertIsNotNone(plan.identity)
        out = self.tmp / "compat.wav"
        result = render_to_file(str(self.shared), plan, str(out))
        self.assertEqual(result.output_bytes, 44 + 21 * 2)
        with wave.open(str(out), "rb") as w:
            self.assertEqual(w.getnframes(), 21)

    def test_rendered_headers_carry_validated_sample_rate(self) -> None:
        p = make_version(self.tmp / "r.wav", 44100, 7, 3)
        with open(p, "rb") as f:
            plan = build_plan_from_file(f)
            out = self.tmp / "h.wav"
            render_to_file_from_file(f, plan, str(out))
        with open(out, "rb") as fh:
            raw = fh.read(44)
        self.assertEqual(raw, build_wav_header(44100, 4 * 2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
