#!/usr/bin/env python3
"""生成 wavl 转制任务的 Python 样例（纯标准库，输入文件本身都很小）。

产出到 ``samples/input/``（Docker Compose 以只读卷挂载到 /data/input）：

* ``valid_long_silence.wav``
    合法 RIFF/WAVE：16-bit 单声道 8000 Hz PCM；顶层有一个奇数长度、
    带填充的 JUNK；唯一 LIST/wavl 内依次为 ``data``（8 个样点，末样点
    0x1234，非零）和 ``slnt``（声明 134,217,720 个延续采样）。
    展开后 PCM = 8 + 134,217,720 = 134,217,728 采样 = 256 MiB，
    其中长静音全部延续非零值 ``\\x34\\x12``。文件本体仅 ~100 字节。
* ``tail_truncated.wav``
    同一合法文件直接砍掉末尾 2 字节（slnt 计数 DWORD 的尾部），
    是同源尾部截断版；校验应返回 TRUNCATED 与偏移 96。
* ``error_oob.wav`` / ``error_trunc.wav`` / ``error_padding.wav``
    分别演示声明越界、块头截断、奇数块缺填充，均带确定偏移。
* ``manifest.json``
    记录每个样例的参数、关键偏移、合法版期望输出大小与 SHA-256，
    供试跑脚本核对。

用法：``python3 scripts/make_samples.py``
"""

from __future__ import annotations

import hashlib
import json
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.wavl import build_wav_header  # noqa: E402  (与服务端共用同一份头构造)

INPUT_DIR = REPO_ROOT / "samples" / "input"

# 256 MiB PCM（16-bit 单声道 → 134,217,728 个采样）。
PCM_TOTAL_BYTES = 256 * 1024 * 1024
SAMPLE_RATE = 8000
DATA_VALUES = [0, 120, -240, 360, -480, 600, -720, 0x1234]  # 末值非零
DATA_PAYLOAD = struct.pack("<8h", *DATA_VALUES)
LAST_SAMPLE_BYTES = DATA_PAYLOAD[-2:]  # 0x1234 小端 -> b"\x34\x12"
TOTAL_SAMPLES = PCM_TOTAL_BYTES // 2
DATA_SAMPLES = len(DATA_VALUES)
SLNT_SAMPLES = TOTAL_SAMPLES - DATA_SAMPLES  # 134,217,720

FMT_PAYLOAD = struct.pack("<HHIIHH", 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16)


def chunk(chunk_id: bytes, payload: bytes) -> bytes:
    """按 RIFF 规则组块：ID + 小端长度 + 载荷 + 奇数字节填充(0x00)。"""
    out = chunk_id + struct.pack("<I", len(payload)) + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def build_valid() -> bytes:
    junk_odd = chunk(b"JUNK", bytes(range(1, 6)))  # 5 字节载荷 + 1 填充
    data_chunk = chunk(b"data", DATA_PAYLOAD)
    slnt_chunk = chunk(b"slnt", struct.pack("<I", SLNT_SAMPLES))
    list_body = b"wavl" + data_chunk + slnt_chunk
    list_chunk = chunk(b"LIST", list_body)
    wave_body = (
        b"WAVE"
        + chunk(b"fmt ", FMT_PAYLOAD)
        + junk_odd
        + list_chunk
    )
    return b"RIFF" + struct.pack("<I", len(wave_body)) + wave_body


def build_tail_truncated(valid: bytes) -> bytes:
    # 砍掉文件最后 2 字节（slnt 4 字节计数只留下前 2 字节）。
    return valid[:-2]


def build_error_padding() -> bytes:
    """顶层奇数 JUNK 位于 RIFF 末尾且故意不写填充；外层长度按实际字节算。"""
    junk_no_pad = b"JUNK" + struct.pack("<I", 5) + bytes([9, 8, 7, 6, 5])
    wave_body = b"WAVE" + chunk(b"fmt ", FMT_PAYLOAD) + junk_no_pad
    return b"RIFF" + struct.pack("<I", len(wave_body)) + wave_body


def build_error_oob() -> bytes:
    """LIST/wavl 内 data 声明 100 字节，实际只写 16 字节；外层大小诚实。"""
    bad_data = b"data" + struct.pack("<I", 100) + DATA_PAYLOAD
    list_body = b"wavl" + bad_data
    list_chunk = b"LIST" + struct.pack("<I", len(list_body)) + list_body
    wave_body = b"WAVE" + chunk(b"fmt ", FMT_PAYLOAD) + list_chunk
    return b"RIFF" + struct.pack("<I", len(wave_body)) + wave_body


def build_error_truncated_header() -> bytes:
    """RIFF 大小与文件一致，但最后一个顶层块只写了 5 字节块头。"""
    partial_header = b"JUNK" + b"\x01"  # 4 字节 ID + 1 字节 size，共 5
    wave_body = b"WAVE" + chunk(b"fmt ", FMT_PAYLOAD) + partial_header
    return b"RIFF" + struct.pack("<I", len(wave_body)) + wave_body


def expected_valid_output_sha256() -> str:
    """流式计算“服务端应产出的普通 WAV”的 SHA-256（不落地 256 MiB）。"""
    digest = hashlib.sha256()
    digest.update(build_wav_header(SAMPLE_RATE, PCM_TOTAL_BYTES))
    digest.update(DATA_PAYLOAD)
    pattern = LAST_SAMPLE_BYTES * (1 << 20 // 2)  # 1 MiB 重复模式
    remaining = SLNT_SAMPLES * 2
    while remaining > 0:
        take = min(len(pattern), remaining)
        digest.update(pattern[:take])
        remaining -= take
    return digest.hexdigest()


def offsets_of(data: bytes) -> dict:
    """从生成字节中定位关键块偏移（生成器自描述，供 manifest/自检）。

    不同错误夹具包含的块不同，找不到的块记为 -1。
    """
    def find_id(cid: bytes, start: int = 0) -> int:
        return data.find(cid, start)

    fmt_off = find_id(b"fmt ")
    junk_off = find_id(b"JUNK")
    list_off = find_id(b"LIST")
    wavl_off = find_id(b"wavl", max(list_off, 0))
    data_off = find_id(b"data", max(wavl_off, 0))
    slnt_off = find_id(b"slnt", max(wavl_off, 0))
    return {
        "riff_header_offset": 0,
        "wave_magic_offset": 8,
        "fmt_chunk_offset": fmt_off,
        "junk_chunk_offset": junk_off,
        "list_chunk_offset": list_off,
        "wavl_type_offset": wavl_off,
        "data_chunk_offset": data_off,
        "data_payload_offset": data_off + 8 if data_off >= 0 else -1,
        "slnt_chunk_offset": slnt_off,
        "slnt_count_offset": slnt_off + 8 if slnt_off >= 0 else -1,
        "file_size": len(data),
    }


def generate(out_dir: Path = INPUT_DIR) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)

    valid = build_valid()
    truncated = build_tail_truncated(valid)
    err_pad = build_error_padding()
    err_oob = build_error_oob()
    err_trunc = build_error_truncated_header()

    files = {
        "valid_long_silence.wav": valid,
        "tail_truncated.wav": truncated,
        "error_padding.wav": err_pad,
        "error_oob.wav": err_oob,
        "error_trunc.wav": err_trunc,
    }
    for name, payload in files.items():
        (out_dir / name).write_bytes(payload)

    valid_off = offsets_of(valid)
    pad_off = offsets_of(err_pad)
    oob_off = offsets_of(err_oob)
    trunc_off = offsets_of(err_trunc)

    manifest = {
        "description": "wavl 转制任务样例清单（由 scripts/make_samples.py 生成）",
        "format": {
            "encoding": "RIFF/WAVE with one LIST/wavl",
            "wFormatTag": 1,
            "channels": 1,
            "bits_per_sample": 16,
            "sample_rate": SAMPLE_RATE,
        },
        "valid": {
            "file": "valid_long_silence.wav",
            "input_bytes": len(valid),
            "data_samples": DATA_SAMPLES,
            "data_values_int16": DATA_VALUES,
            "last_sample_hex_le": LAST_SAMPLE_BYTES.hex(),
            "slnt_declared_samples": SLNT_SAMPLES,
            "expanded_total_samples": TOTAL_SAMPLES,
            "expanded_pcm_bytes": PCM_TOTAL_BYTES,
            "output_wav_bytes": 44 + PCM_TOTAL_BYTES,
            "expected_output_sha256": expected_valid_output_sha256(),
            "offsets": valid_off,
            "expected_error": None,
        },
        "tail_truncated": {
            "file": "tail_truncated.wav",
            "source": "valid_long_silence.wav",
            "input_bytes": len(truncated),
            "cut_from_valid_bytes": 2,
            "offsets": offsets_of(truncated),
            "expected_error": {
                "code": "TRUNCATED",
                "offset": len(truncated),
                "note": "RIFF 声明结束 98 > 文件 96，尾部截断",
            },
        },
        "error_padding": {
            "file": "error_padding.wav",
            "input_bytes": len(err_pad),
            "offsets": pad_off,
            "expected_error": {
                "code": "MISSING_PADDING",
                "offset": pad_off["file_size"],
            },
        },
        "error_oob": {
            "file": "error_oob.wav",
            "input_bytes": len(err_oob),
            "offsets": oob_off,
            "expected_error": {
                "code": "OUT_OF_BOUNDS",
                "offset": oob_off["data_chunk_offset"],
            },
        },
        "error_trunc": {
            "file": "error_trunc.wav",
            "input_bytes": len(err_trunc),
            "offsets": trunc_off,
            "expected_error": {
                "code": "CHUNK_HEADER_TRUNCATED",
                "offset": trunc_off["junk_chunk_offset"],
            },
        },
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(f"[make_samples] 写入目录 {out_dir}")
    for name, payload in files.items():
        print(f"  {name:28s} {len(payload):6d} B")
    print(
        f"  合法版展开输出: {44 + PCM_TOTAL_BYTES} B "
        f"({(44 + PCM_TOTAL_BYTES) / 1024 / 1024:.2f} MiB)"
    )
    print(f"  期望输出 SHA-256: {manifest['valid']['expected_output_sha256']}")
    return manifest


if __name__ == "__main__":
    generate()
