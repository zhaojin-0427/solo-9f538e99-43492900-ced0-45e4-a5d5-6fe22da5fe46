"""app.wavl 核心逻辑的快速单元测试（仅标准库，不启动服务、不展开 256 MiB）。

完整端到端与 256 MiB 展开核对见 ``scripts/selfcheck.py`` 与 ``scripts/run_trial.py``。
运行：``python3 -m unittest discover -s tests -v``
"""

from __future__ import annotations

import struct
import tempfile
import unittest
import wave
from pathlib import Path

import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.wavl import (  # noqa: E402
    WavlError,
    build_plan,
    build_wav_header,
    render_to_file,
)


def chunk(cid: bytes, payload: bytes) -> bytes:
    out = cid + struct.pack("<I", len(payload)) + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def fmt_payload(tag: int = 1, ch: int = 1, rate: int = 8000, bits: int = 16) -> bytes:
    align = ch * bits // 8
    return struct.pack("<HHIIHH", tag, ch, rate, rate * align, align, bits)


def write_wavl(path: Path, inner: bytes, fmt: bytes | None = None,
                top_chunks: bytes = b"") -> Path:
    if fmt is None:
        fmt = chunk(b"fmt ", fmt_payload())
    body = b"WAVE" + fmt + top_chunks + chunk(b"LIST", b"wavl" + inner)
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return path


class WavlSemanticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wavl-unittest-"))

    def test_header_layout(self) -> None:
        h = build_wav_header(8000, 256 * 1024 * 1024)
        self.assertEqual(len(h), 44)
        self.assertEqual(h[0:4], b"RIFF")
        self.assertEqual(h[8:12], b"WAVE")
        self.assertEqual(h[12:16], b"fmt ")
        self.assertEqual(h[36:40], b"data")
        self.assertEqual(struct.unpack_from("<I", h, 4)[0], 36 + 256 * 1024 * 1024)
        self.assertEqual(struct.unpack_from("<I", h, 40)[0], 256 * 1024 * 1024)
        self.assertEqual(struct.unpack_from("<HHIIHH", h, 20),
                         (1, 1, 8000, 16000, 2, 16))

    def test_leading_slnt_is_zero(self) -> None:
        p = write_wavl(
            self.tmp / "lead.wav",
            chunk(b"slnt", struct.pack("<I", 3))
            + chunk(b"data", struct.pack("<2h", 0x1111, 0x2222)),
        )
        plan = build_plan(str(p))
        out = self.tmp / "lead.out.wav"
        render_to_file(str(p), plan, str(out))
        with wave.open(str(out), "rb") as w:
            self.assertEqual(w.getparams().nframes, 5)
            samples = w.readframes(5)
        self.assertEqual(samples, b"\x00\x00\x00\x00\x00\x00"
                         + struct.pack("<2h", 0x1111, 0x2222))

    def test_slnt_continues_last_nonzero_sample(self) -> None:
        p = write_wavl(
            self.tmp / "chain.wav",
            chunk(b"data", struct.pack("<1h", 0x1234))
            + chunk(b"slnt", struct.pack("<I", 4)),
        )
        plan = build_plan(str(p))
        self.assertEqual(plan.pcm_bytes, 5 * 2)
        out = self.tmp / "chain.out.wav"
        result = render_to_file(str(p), plan, str(out))
        self.assertEqual(result.output_bytes, 44 + 10)
        with wave.open(str(out), "rb") as w:
            self.assertEqual(w.readframes(5), b"\x34\x12" * 5)

    def test_missing_padding_offset(self) -> None:
        junk = b"JUNK" + struct.pack("<I", 5) + b"12345"  # 无填充
        body = b"WAVE" + chunk(b"fmt ", fmt_payload()) + junk
        p = self.tmp / "pad.wav"
        p.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
        with self.assertRaises(WavlError) as ctx:
            build_plan(str(p))
        self.assertEqual(ctx.exception.code, "MISSING_PADDING")
        self.assertEqual(ctx.exception.offset, p.stat().st_size)

    def test_oob_chunk_offset_points_at_chunk(self) -> None:
        bad_data = b"data" + struct.pack("<I", 100) + b"\x00" * 16
        body = b"WAVE" + chunk(b"fmt ", fmt_payload()) + chunk(
            b"LIST", b"wavl" + bad_data)
        p = self.tmp / "oob.wav"
        p.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
        with self.assertRaises(WavlError) as ctx:
            build_plan(str(p))
        err = ctx.exception
        self.assertEqual(err.code, "OUT_OF_BOUNDS")
        self.assertEqual(p.read_bytes()[err.offset:err.offset + 4], b"data")

    def test_reject_stereo_and_unknown_inner(self) -> None:
        p = write_wavl(self.tmp / "st.wav", chunk(b"data", b"\x00" * 8),
                       fmt=chunk(b"fmt ", fmt_payload(ch=2)))
        with self.assertRaises(WavlError) as ctx:
            build_plan(str(p))
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_FORMAT")

        p2 = write_wavl(self.tmp / "unk.wav",
                        chunk(b"data", b"\x00\x00\x00\x00") + chunk(b"xxx ", b"ab"))
        with self.assertRaises(WavlError) as ctx2:
            build_plan(str(p2))
        self.assertEqual(ctx2.exception.code, "UNEXPECTED_CHUNK")

    def test_committed_256mib_sample_plan(self) -> None:
        sample = REPO_ROOT / "samples" / "input" / "valid_long_silence.wav"
        if not sample.exists():
            self.skipTest("样例未生成：先运行 python3 scripts/make_samples.py")
        plan = build_plan(str(sample))
        self.assertEqual(plan.sample_rate, 8000)
        self.assertEqual(plan.pcm_bytes, 256 * 1024 * 1024)
        self.assertEqual(len(plan.segments), 2)
        self.assertEqual(plan.output_bytes, 44 + 256 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
