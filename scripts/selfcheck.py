#!/usr/bin/env python3
"""离线自检：不启动服务，直接验证 app.wavl 的校验/计划/渲染语义。

覆盖：
1. make_samples 生成的 5 个样例 + manifest 期望；
2. 合法版渲染出的 256 MiB WAV：wave 参数、逐段内容、SHA-256；
3. 截断/越界/缺填充的错误码与偏移；
4. 手写边界：开头 slnt 零填充、data→slnt 延续非零值、多段交替、
   立体声/8-bit/非 PCM/错误 LIST 类型/未知内部块/奇数 data。

退出码 0 表示全部通过。仅用标准库，可用 ``python3 -I scripts/selfcheck.py``。
"""

from __future__ import annotations

import hashlib
import struct
import sys
import tempfile
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import make_samples as ms  # noqa: E402
from app.wavl import (  # noqa: E402
    WavlError,
    build_plan,
    render_to_file,
)

CHECKS = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))


def expect_error(name: str, path: Path, code: str, offset: int | None = None) -> WavlError:
    try:
        build_plan(str(path))
    except WavlError as exc:
        ok_code = exc.code == code
        ok_off = offset is None or exc.offset == offset
        check(
            name,
            ok_code and ok_off,
            f"code={exc.code} (期望 {code}), offset={exc.offset} (期望 {offset}), "
            f"msg={exc.message}",
        )
        return exc
    check(name, False, f"应当抛出 {code}，但校验通过了")
    raise AssertionError(f"{name} 未报错")


def riff_wrap(wave_body: bytes) -> bytes:
    return b"RIFF" + struct.pack("<I", len(wave_body)) + wave_body


def fmt_payload(tag: int = 1, ch: int = 1, rate: int = 8000, bits: int = 16) -> bytes:
    align = ch * bits // 8
    return struct.pack("<HHIIHH", tag, ch, rate, rate * align, align, bits)


def chunk(cid: bytes, payload: bytes) -> bytes:
    out = cid + struct.pack("<I", len(payload)) + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def wavl_file(path: Path, inner: bytes, fmt: bytes | None = None,
              top_extra: bytes = b"") -> Path:
    if fmt is None:
        fmt = chunk(b"fmt ", fmt_payload())
    wave_body = b"WAVE" + fmt + top_extra + chunk(b"LIST", b"wavl" + inner)
    path.write_bytes(riff_wrap(wave_body))
    return path


def verify_expanded_output(out: Path, manifest_valid: dict) -> None:
    expected_bytes = manifest_valid["output_wav_bytes"]
    actual = out.stat().st_size
    check("合法版输出大小 = 44 + 256MiB", actual == expected_bytes, f"actual={actual}")

    with wave.open(str(out), "rb") as w:
        params = w.getparams()
        check(
            "输出 WAV 参数为 16-bit 单声道 8000Hz",
            params.nchannels == 1 and params.sampwidth == 2
            and params.framerate == 8000 and params.nframes == 134_217_728,
            str(params),
        )
        # 读回全部样点并核对：前 8 个等于源 data，其余全部为 0x1234。
        first = w.readframes(8)
        check("输出前 8 个样点与源 data 原样一致", first == ms.DATA_PAYLOAD, first.hex())
        tail_hash = hashlib.sha256()
        remaining_frames = params.nframes - 8
        pattern = ms.LAST_SAMPLE_BYTES * (1 << 20 // 2)
        checked = 0
        bad = False
        while checked < remaining_frames:
            frames = min(1 << 20, remaining_frames - checked)
            block = w.readframes(frames)
            want = (ms.LAST_SAMPLE_BYTES * frames)
            if block != want:
                bad = True
                break
            tail_hash.update(block)
            checked += frames
        check("slnt 展开区全部延续非零值 0x1234（逐块比对 256MiB）", not bad and checked == remaining_frames)

    digest = hashlib.sha256()
    with open(out, "rb") as fh:
        while True:
            block = fh.read(1 << 20)
            if not block:
                break
            digest.update(block)
    digest_hex = digest.hexdigest()
    check(
        "输出 SHA-256 与生成器 manifest 期望一致",
        digest_hex == manifest_valid["expected_output_sha256"],
        f"got={digest_hex[:16]}… want={manifest_valid['expected_output_sha256'][:16]}…",
    )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="wavl-selfcheck-"))
    print(f"== 样例生成到临时目录 {tmp} ==")
    manifest = ms.generate(tmp)

    inp = tmp
    v = manifest["valid"]

    # --- 合法版计划与渲染 -------------------------------------------------------
    plan = build_plan(str(inp / v["file"]))
    check("合法版采样率 8000", plan.sample_rate == 8000)
    check("合法版展开 PCM = 256 MiB", plan.pcm_bytes == ms.PCM_TOTAL_BYTES,
          f"pcm_bytes={plan.pcm_bytes}")
    seg_kinds = [type(s).__name__ for s in plan.segments]
    check("合法版段顺序为 DataSeg, SlntSeg", seg_kinds == ["DataSeg", "SlntSeg"], str(seg_kinds))
    dseg = plan.segments[0]
    check("DataSeg 指向 data 载荷偏移且长度 16",
          dseg.offset == v["offsets"]["data_payload_offset"] and dseg.length == 16,
          f"offset={dseg.offset} len={dseg.length}")
    sseg = plan.segments[1]
    check("SlntSeg 声明采样数正确", sseg.samples == ms.SLNT_SAMPLES, f"samples={sseg.samples}")

    out = tmp / "valid_out.wav"
    result = render_to_file(str(inp / v["file"]), plan, str(out))
    check("渲染结果 output_bytes 正确", result.output_bytes == v["output_wav_bytes"])
    check("临时文件峰值 = 最终输出大小（顺序写）",
          result.temp_peak_bytes == v["output_wav_bytes"],
          f"peak={result.temp_peak_bytes}")
    verify_expanded_output(out, v)

    # --- 三个边界错误 + 同源截断版（码与偏移对照 manifest） ----------------------
    for key in ("tail_truncated", "error_padding", "error_oob", "error_trunc"):
        item = manifest[key]
        exp = item["expected_error"]
        exc = expect_error(
            f"{key}: {exp['code']} @ offset {exp['offset']}",
            inp / item["file"], exp["code"], exp["offset"],
        )
        # 偏移必须是 int 且落在 [0, 文件大小] 内（chunk 起点类错误指向块头）。
        check(f"{key}: offset 为合法文件偏移",
              isinstance(exc.offset, int) and 0 <= exc.offset <= item["input_bytes"],
              f"offset={exc.offset} size={item['input_bytes']}")

    # --- 语义边界：开头 slnt 无前值 → 零 ----------------------------------------
    p_lead = wavl_file(
        tmp / "leading_slnt.wav",
        chunk(b"slnt", struct.pack("<I", 3)) + chunk(b"data", struct.pack("<2h", 0x1111, 0x2222)),
    )
    plan_lead = build_plan(str(p_lead))
    out_lead = tmp / "leading_out.wav"
    render_to_file(str(p_lead), plan_lead, str(out_lead))
    with wave.open(str(out_lead), "rb") as w:
        samples = w.readframes(w.getnframes())
    check("开头 slnt 3 采样补零，随后 data 原样",
          samples == b"\x00\x00" * 3 + struct.pack("<2h", 0x1111, 0x2222),
          samples.hex())

    # --- data → slnt 延续末值；再 data 改值；再 slnt 延续新值 -------------------
    inner = (
        chunk(b"data", struct.pack("<1h", 0x1234))
        + chunk(b"slnt", struct.pack("<I", 5))
        + chunk(b"data", struct.pack("<1h", -1))   # 0xFFFF 小端 ff ff
        + chunk(b"slnt", struct.pack("<I", 2))
    )
    p_chain = wavl_file(tmp / "chain.wav", inner)
    plan_chain = build_plan(str(p_chain))
    check("多段计划段数=4 且总字节正确",
          len(plan_chain.segments) == 4 and plan_chain.pcm_bytes == (1 + 5 + 1 + 2) * 2,
          f"pcm={plan_chain.pcm_bytes}")
    out_chain = tmp / "chain_out.wav"
    render_to_file(str(p_chain), plan_chain, str(out_chain))
    with wave.open(str(out_chain), "rb") as w:
        chain_samples = w.readframes(w.getnframes())
    want_chain = (
        struct.pack("<1h", 0x1234) * 6          # data 1 + slnt 5 都延续 0x1234
        + struct.pack("<1h", -1) * 3             # data 1 + slnt 2 都延续 -1
    )
    check("交替 data/slnt 链式延续正确", chain_samples == want_chain, chain_samples.hex())

    # --- 拒绝类：格式与结构 ------------------------------------------------------
    expect_error("立体声被拒",
                 wavl_file(tmp / "stereo.wav", chunk(b"data", b"\x00" * 8),
                           fmt=chunk(b"fmt ", fmt_payload(ch=2))),
                 "UNSUPPORTED_FORMAT")
    expect_error("8-bit 被拒",
                 wavl_file(tmp / "u8.wav", chunk(b"data", b"\x00" * 8),
                           fmt=chunk(b"fmt ", fmt_payload(bits=8))),
                 "UNSUPPORTED_FORMAT")
    expect_error("非 PCM(tag=3 float) 被拒",
                 wavl_file(tmp / "float.wav", chunk(b"data", b"\x00" * 8),
                           fmt=chunk(b"fmt ", fmt_payload(tag=3))),
                 "UNSUPPORTED_FORMAT")
    expect_error("错误 LIST 类型被拒",
                 _write_list_type(tmp / "listtype.wav", b"mylo"),
                 "UNSUPPORTED_LIST_TYPE")
    expect_error("wavl 内未知块被拒",
                 wavl_file(tmp / "unknown_inner.wav",
                           chunk(b"data", b"\x00" * 4) + chunk(b"xxx ", b"abcd")),
                 "UNEXPECTED_CHUNK")
    expect_error("顶层未知块被拒",
                 _write_top_unknown(tmp / "top_unknown.wav"),
                 "UNEXPECTED_TOP_CHUNK")
    expect_error("奇数 data 字节被拒",
                 wavl_file(tmp / "odd_data.wav", chunk(b"data", b"\x00\x00\x00")),
                 "BAD_DATA_SIZE")
    expect_error("缺 fmt 被拒", _write_no_fmt(tmp / "no_fmt.wav"), "MISSING_FMT")
    expect_error("只有 fmt+JUNK 无 wavl 被拒", _write_no_wavl(tmp / "no_wavl.wav"), "MISSING_WAVL")
    expect_error("标准普通 WAV（顶层裸 data）同样不收", _write_plain_wav(tmp / "plain.wav"),
                 "UNEXPECTED_TOP_CHUNK")
    expect_error("RIFF magic 错误", _write_bad_magic(tmp / "badmagic.wav"), "BAD_RIFF_MAGIC")

    # --- 汇总 -------------------------------------------------------------------
    failed = [c for c in CHECKS if not c[1]]
    print(f"\n== 自检结果：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过 ==")
    if failed:
        print("失败项：")
        for name, _, detail in failed:
            print(f"  - {name}: {detail}")
        return 1
    print("全部通过 ✅")
    return 0


def _write_list_type(path: Path, list_type: bytes) -> Path:
    fmt = chunk(b"fmt ", fmt_payload())
    wave_body = b"WAVE" + fmt + chunk(b"LIST", list_type + chunk(b"data", b"\x00\x00\x00\x00"))
    path.write_bytes(riff_wrap(wave_body))
    return path


def _write_top_unknown(path: Path) -> Path:
    fmt = chunk(b"fmt ", fmt_payload())
    wave_body = b"WAVE" + fmt + chunk(b"zzzz", b"hello")
    path.write_bytes(riff_wrap(wave_body))
    return path


def _write_no_fmt(path: Path) -> Path:
    inner = chunk(b"data", b"\x00\x00\x00\x00")
    wave_body = b"WAVE" + chunk(b"LIST", b"wavl" + inner)
    path.write_bytes(riff_wrap(wave_body))
    return path


def _write_no_wavl(path: Path) -> Path:
    # 只有合法 fmt 与顶层 JUNK，没有 LIST/wavl。
    wave_body = b"WAVE" + chunk(b"fmt ", fmt_payload()) + chunk(b"JUNK", b"x")
    path.write_bytes(riff_wrap(wave_body))
    return path


def _write_plain_wav(path: Path) -> Path:
    # 标准普通 WAV：fmt + 顶层 data（没有 LIST/wavl）——本服务不收。
    wave_body = b"WAVE" + chunk(b"fmt ", fmt_payload()) + chunk(b"data", b"\x00\x00\x00\x00")
    path.write_bytes(riff_wrap(wave_body))
    return path


def _write_bad_magic(path: Path) -> Path:
    path.write_bytes(b"XXXX" + struct.pack("<I", 36) + b"WAVE" + chunk(b"fmt ", fmt_payload()))
    return path


if __name__ == "__main__":
    raise SystemExit(main())
