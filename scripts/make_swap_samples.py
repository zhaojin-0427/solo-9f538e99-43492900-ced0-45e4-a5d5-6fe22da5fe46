#!/usr/bin/env python3
"""换稿演练的两版原稿生成器（纯标准库）。

生成两份**等长、块布局和样点均不同**的合法 LIST/wavl 录音，各自展开后
都是恰好 256 MiB 原始 PCM（16-bit 单声道 → 134,217,728 个采样）：

rev_a（旧稿）
    采样率 8000 Hz；顶层 ``fmt `` + 5 字节奇数载荷 ``JUNK``（带 1 填充）
    + 一个 ``LIST/wavl``；LIST 内仅 1 个 ``data``（8 个样点，末值 0x1234）
    + 1 个大 ``slnt``。

rev_b（新稿）
    采样率 16000 Hz；顶层 ``fmt `` + 6 字节偶数载荷 ``JUNK``（无填充，
    块布局即与 rev_a 不同）+ 一个 ``LIST/wavl``；LIST 内是 **data → slnt
    → data 的三段布局**（rev_a 为 data → slnt 两段），样点值完全不同
    （slnt 延续 -200=0xFF38，末样点 -2=0xFFFE）。

两版的 RIFF 容器字节数相同（均 98 B，见下），展开 PCM 同为 256 MiB，
但：

* 采样率不同（8000 vs 16000）——成品 WAV 头必然不同；
* 块布局不同（JUNK 奇偶/填充、LIST 内段数 2 vs 5）；
* 样点与 slnt 延续值不同（0x1234 vs 0xFFFE 等）——任何串版都会在
  SHA-256 摘要或 WAV 参数核对中暴露。

另生成：

* ``rev_b_truncated.wav``：rev_b 原子换入用的**同名截断稿**，RIFF 声明
  不变但实体只保留约一半字节，服务必须返回带文件偏移 offset 的错误；
* ``swap_manifest.json``：两版参数、关键偏移、独立转制 WAV 的期望
  大小与 SHA-256（由本模块按服务端同一套 :func:`build_wav_header` 与
  展开规则流式算出，不落 256 MiB 文件）。

用法：``python3 -I scripts/make_swap_samples.py [输出目录]``
默认输出到 ``samples/swap``（Docker 演练时由 run_swap_drill.py 处理挂载）。
"""

from __future__ import annotations

import hashlib
import json
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.wavl import build_wav_header  # noqa: E402

# 两版共同的展开目标：256 MiB PCM。
PCM_TOTAL_BYTES = 256 * 1024 * 1024
TOTAL_SAMPLES = PCM_TOTAL_BYTES // 2  # 134,217,728

RATE_A = 8000
RATE_B = 16000

# --- rev_a：与 make_samples.build_valid 同构（独立重写，避免耦合） -----------

A_DATA_VALUES = [0, 120, -240, 360, -480, 600, -720, 0x1234]
A_DATA_PAYLOAD = struct.pack("<8h", *A_DATA_VALUES)
A_LAST_SAMPLE = A_DATA_PAYLOAD[-2:]          # b"\x34\x12"
A_SLNT_SAMPLES = TOTAL_SAMPLES - len(A_DATA_VALUES)

# --- rev_b：三段交替、不同样点（容器与 rev_a 严格等长） ----------------------

B_DATA1 = struct.pack("<2h", 7, -200)                    # 2 样点，末值 -200
B_DATA2 = struct.pack("<2h", 1, -2)                     # 2 样点，末值 -2
# 总采样数与 rev_a 对齐：2 + B_SLNT1 + 2 = TOTAL_SAMPLES。
B_SLNT1 = TOTAL_SAMPLES - 4                             # 延续 -200，凑满 256 MiB
B_LAST_SAMPLE = B_DATA2[-2:]                            # b"\xfe\xff"


def chunk(chunk_id: bytes, payload: bytes) -> bytes:
    """按 RIFF 规则组块：ID + 小端长度 + 载荷 + 奇数字节填充(0x00)。"""
    out = chunk_id + struct.pack("<I", len(payload)) + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def fmt_payload(rate: int) -> bytes:
    return struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)


def build_rev_a() -> bytes:
    junk = chunk(b"JUNK", bytes(range(1, 6)))          # 5 字节奇数 + 1 填充
    inner = (
        chunk(b"data", A_DATA_PAYLOAD)
        + chunk(b"slnt", struct.pack("<I", A_SLNT_SAMPLES))
    )
    body = (
        b"WAVE"
        + chunk(b"fmt ", fmt_payload(RATE_A))
        + junk
        + chunk(b"LIST", b"wavl" + inner)
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def build_rev_b() -> bytes:
    junk = b"JUNK" + struct.pack("<I", 6) + b"KLMNOP"  # 6 字节偶数，无填充
    inner = (
        chunk(b"data", B_DATA1)
        + chunk(b"slnt", struct.pack("<I", B_SLNT1))
        + chunk(b"data", B_DATA2)
    )
    body_b = (
        b"WAVE"
        + chunk(b"fmt ", fmt_payload(RATE_B))
        + junk
        + chunk(b"LIST", b"wavl" + inner)
    )
    return b"RIFF" + struct.pack("<I", len(body_b)) + body_b


def build_rev_b_truncated(rev_b: bytes) -> bytes:
    """截断稿：保留前约 45% 字节，RIFF 声明仍指向原长度 → 必报越界/截断。"""
    keep = len(rev_b) * 45 // 100
    return rev_b[:keep]


def expected_wav_sha256(rate: int, stream_parts: list[tuple[bytes, int]]) -> str:
    """按服务端渲染规则流式计算独立转制 WAV 的 SHA-256。

    ``stream_parts`` 为 (样点值 2 字节小端, 采样数) 序列，顺序即渲染顺序；
    与 app.wavl.render_to_file_from_file 的输出逐字节对应。
    """
    digest = hashlib.sha256()
    digest.update(build_wav_header(rate, PCM_TOTAL_BYTES))
    pattern_block = 1 << 20  # 与服务端 PATTERN_BLOCK 一致
    for sample, count in stream_parts:
        pattern = sample * (pattern_block // 2)
        remaining = count * 2
        while remaining > 0:
            take = min(pattern_block, remaining)
            digest.update(pattern[:take])
            remaining -= take
    return digest.hexdigest()


def expected_rev_a_stream() -> list[tuple[bytes, int]]:
    # 8 个原始样点逐个写入，随后 slnt 全部延续末值。
    parts = [(A_DATA_PAYLOAD[i:i + 2], 1) for i in range(0, len(A_DATA_PAYLOAD), 2)]
    parts.append((A_LAST_SAMPLE, A_SLNT_SAMPLES))
    return parts


def expected_rev_b_stream() -> list[tuple[bytes, int]]:
    parts: list[tuple[bytes, int]] = []
    for i in range(0, len(B_DATA1), 2):
        parts.append((B_DATA1[i:i + 2], 1))
    parts.append((B_DATA1[-2:], B_SLNT1))
    for i in range(0, len(B_DATA2), 2):
        parts.append((B_DATA2[i:i + 2], 1))
    return parts


def offsets_of(data: bytes, needles: list[tuple[str, bytes]]) -> dict:
    out = {}
    for name, needle in needles:
        out[name] = data.find(needle)
    out["file_size"] = len(data)
    return out


def generate(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    rev_a = build_rev_a()
    rev_b = build_rev_b()
    rev_b_trunc = build_rev_b_truncated(rev_b)

    assert len(rev_a) == len(rev_b), (
        f"两版容器必须等长：rev_a={len(rev_a)} rev_b={len(rev_b)}"
    )

    name_a = "recording.wavl.wav"   # 演练中两版共用的同名文件名
    files = {
        "rev_a.wav": rev_a,
        "rev_b.wav": rev_b,
        "rev_b_truncated.wav": rev_b_trunc,
    }
    for fname, payload in files.items():
        (out_dir / fname).write_bytes(payload)

    sha_a = expected_wav_sha256(RATE_A, expected_rev_a_stream())
    sha_b = expected_wav_sha256(RATE_B, expected_rev_b_stream())
    output_bytes = 44 + PCM_TOTAL_BYTES

    off_a = offsets_of(rev_a, [
        ("fmt_chunk", b"fmt "), ("junk_chunk", b"JUNK"),
        ("list_chunk", b"LIST"), ("wavl_type", b"wavl"),
        ("data_chunk", b"data"), ("slnt_chunk", b"slnt"),
    ])
    off_b = offsets_of(rev_b, [
        ("fmt_chunk", b"fmt "), ("junk_chunk", b"JUNK"),
        ("list_chunk", b"LIST"), ("wavl_type", b"wavl"),
    ])
    off_b["data_chunks"] = []
    start = 0
    while True:
        idx = rev_b.find(b"data", start)
        if idx < 0:
            break
        off_b["data_chunks"].append(idx)
        start = idx + 4
    off_b["slnt_chunks"] = []
    start = 0
    while True:
        idx = rev_b.find(b"slnt", start)
        if idx < 0:
            break
        off_b["slnt_chunks"].append(idx)
        start = idx + 4

    manifest = {
        "description": "换稿演练两版原稿（等长容器、不同布局/样点，各展开 256 MiB PCM）",
        "shared_name": name_a,
        "pcm_bytes_each": PCM_TOTAL_BYTES,
        "output_wav_bytes": output_bytes,
        "container_bytes_each": len(rev_a),
        "rev_a": {
            "file": "rev_a.wav",
            "sample_rate": RATE_A,
            "layout": "fmt + JUNK(5B,odd,padded) + LIST/wavl{ data(8 samples), slnt(1) }",
            "inner_segments": 2,
            "last_sample_hex_le": A_LAST_SAMPLE.hex(),
            "expected_output_sha256": sha_a,
            "offsets": off_a,
        },
        "rev_b": {
            "file": "rev_b.wav",
            "sample_rate": RATE_B,
            "layout": "fmt + JUNK(6B,even,no pad) + LIST/wavl{ data(2), slnt(1), data(2) }",
            "inner_segments": 3,
            "last_sample_hex_le": B_LAST_SAMPLE.hex(),
            "expected_output_sha256": sha_b,
            "offsets": off_b,
        },
        "rev_b_truncated": {
            "file": "rev_b_truncated.wav",
            "source": "rev_b.wav",
            "input_bytes": len(rev_b_trunc),
            "declared_container_bytes": len(rev_b),
            "expected_error": {
                "code": "TRUNCATED",
                "offset": len(rev_b_trunc),
                "note": "RIFF 声明结束于原 rev_b 容器尾，实体被截断",
            },
        },
    }
    (out_dir / "swap_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(f"[make_swap_samples] 写入目录 {out_dir}")
    for fname, payload in files.items():
        print(f"  {fname:22s} {len(payload):6d} B")
    print(f"  两版容器等长：{len(rev_a)} B；各自展开输出 {output_bytes} B（256.00 MiB PCM）")
    print(f"  rev_a 独立转制 WAV SHA-256: {sha_a}")
    print(f"  rev_b 独立转制 WAV SHA-256: {sha_b}")
    assert sha_a != sha_b
    return manifest


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT / "samples" / "swap"
    generate(target)
