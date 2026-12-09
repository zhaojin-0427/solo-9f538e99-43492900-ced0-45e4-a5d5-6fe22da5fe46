"""RIFF/WAVE (LIST/wavl) 流式校验与转制核心。

只接受任务约定的严格子集：

* 顶层是 ``RIFF/WAVE``；
* 一个 ``fmt `` 块描述 16-bit、单声道、PCM（``wFormatTag == 1``）；
* 音频位于且仅位于一个顶层 ``LIST`` 中，LIST 类型必须是 ``wavl``；
* ``LIST/wavl`` 内部只允许 ``data`` 与 ``slnt`` 块；
* 顶层除 ``fmt ``、``LIST`` 外只允许 ``JUNK``；
* 所有块按 2 字节对齐，奇数长度块必须带 1 字节填充；
* RIFF/LIST 声明的范围不得越出文件或外层容器。

``slnt`` 块的数据是一个小端 DWORD，表示“延续的采样数”。展开规则：
延续上一个 ``data``（或上一段 ``slnt``）的最后一个采样值；
若开头还没有任何采样值，则用零（``\\x00\\x00``）。

设计上两遍处理、缓冲有界，且两遍共用同一个已打开的原稿文件描述符：

1. :func:`build_plan_from_file` 只做边界/填充/格式校验并生成很小的段计划，
   不读取大块 ``data`` 的内容（按声明偏移记录），内存与录音大小无关；
2. :func:`render_to_file_from_file` 按计划把原始 ``data`` 样点原样拷贝、
   把 ``slnt`` 按 1 MiB 有界缓冲重复展开到临时 WAV。

换稿安全（修复“同名原子替换导致串版”）：

* 调用方在请求开始时打开原稿**一次**并拍下 :class:`FileIdentity`
  （dev/inode/size/mtime_ns），校验与渲染始终使用这同一个 fd；
  原子 rename 换稿后，旧 fd 仍指向旧 inode，旧请求可以交付完整旧版；
* 渲染期间每读一段都复核 fd 当前身份与计划中的快照是否一致：
  inode 变化（原子换稿）或同 inode 的 size/mtime 变化（原地改写）
  都会抛出 ``FILE_REPLACED``，绝不把两份稿子的内容混进同一个 WAV；
* 因此成品的采样率、``data`` 样点与 ``slnt`` 延续值保证来自同一份
  已校验原稿。

任何结构错误都抛出 :class:`WavlError`，其中 ``offset`` 是给调用方的
文件字节偏移（块起点、缺失填充位置或文件尾等，见各 ``code``）。
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from typing import BinaryIO, List, Optional, Union

# --- RIFF 常量 -----------------------------------------------------------------

RIFF_ID = b"RIFF"
WAVE_ID = b"WAVE"
LIST_ID = b"LIST"
WAVL_TYPE = b"wavl"
FMT_ID = b"fmt "
JUNK_ID = b"JUNK"
DATA_ID = b"data"
SLNT_ID = b"slnt"

PCM_FORMAT_TAG = 1
SAMPLE_BYTES = 2          # 16-bit
MONO_CHANNELS = 1
BITS_PER_SAMPLE = 16
BLOCK_ALIGN = MONO_CHANNELS * SAMPLE_BYTES  # 2

WAV_HEADER_SIZE = 44      # 标准 PCM WAV 头（无额外块）
COPY_BLOCK = 1 << 20     # 1 MiB 拷贝/展开缓冲
PATTERN_BLOCK = 1 << 20   # 1 MiB 重复模式块

U32_MAX = 0xFFFFFFFF


# --- 原稿身份快照（换稿检测） ---------------------------------------------------


@dataclass(frozen=True)
class FileIdentity:
    """请求开始时对原稿拍下的身份快照。

    ``st_dev`` + ``st_ino`` 唯一标识一个 inode：原子 ``rename`` 换稿会让
    同一路径指向新 inode；``st_size`` / ``st_mtime_ns`` 则捕捉同 inode 的
    原地改写（截断、覆盖写）。
    """

    dev: int
    ino: int
    size: int
    mtime_ns: int

    @classmethod
    def from_stat(cls, st: os.stat_result) -> "FileIdentity":
        return cls(
            dev=st.st_dev,
            ino=st.st_ino,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
        )


def snapshot_fd(f: BinaryIO) -> FileIdentity:
    """对已打开的原稿 fd 拍身份快照（``fstat`` 不经过路径，不受换稿影响）。"""
    return FileIdentity.from_stat(os.fstat(f.fileno()))


def ensure_fd_identity(f: BinaryIO, expected: FileIdentity) -> None:
    """复核 fd 当前身份与计划快照一致；不一致即原稿已被更换/改写。

    原子换稿后旧 fd 仍指向旧 inode 时这里**不会**报错——这正是“旧请求
    可交付完整旧版”的情形；只有当 fd 背后的 inode 被替换（个别文件系统
    上的替换语义）或同 inode 内容被原地改写时才抛 ``FILE_REPLACED``。
    """
    current = snapshot_fd(f)
    if current == expected:
        return
    if (current.dev, current.ino) != (expected.dev, expected.ino):
        reason = (
            f"文件描述符指向的 inode 已变化（期望 {expected.dev}:{expected.ino}，"
            f"实际 {current.dev}:{current.ino}），原稿在处理期间被替换"
        )
    else:
        reason = (
            f"原稿在处理期间被原地改写（size {expected.size}→{current.size}，"
            f"mtime_ns {expected.mtime_ns}→{current.mtime_ns}）"
        )
    raise WavlError(
        "FILE_REPLACED",
        f"检测到同名换稿，本次转制基于的原稿已失效：{reason}。"
        "请以新稿重新发起转制请求。",
        offset=0,
        file_size=current.size,
    )


# --- 错误类型 ------------------------------------------------------------------


class WavlError(Exception):
    """结构/格式非法。``offset`` 为面向排查的文件偏移。"""

    def __init__(
        self,
        code: str,
        message: str,
        offset: int,
        *,
        chunk_offset: int | None = None,
        declared_end: int | None = None,
        limit: int | None = None,
        file_size: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.offset = offset
        self.chunk_offset = chunk_offset
        self.declared_end = declared_end
        self.limit = limit
        self.file_size = file_size

    def to_dict(self) -> dict:
        d: dict = {"code": self.code, "message": self.message, "offset": self.offset}
        for key in ("chunk_offset", "declared_end", "limit", "file_size"):
            value = getattr(self, key)
            if value is not None:
                d[key] = value
        return d


# --- 段计划 --------------------------------------------------------------------


@dataclass(frozen=True)
class DataSeg:
    """LIST/wavl 内一个 ``data`` 块的载荷：输入文件中的绝对偏移与字节数。"""

    offset: int
    length: int


@dataclass(frozen=True)
class SlntSeg:
    """LIST/wavl 内一个 ``slnt`` 块：声明延续的采样数（每个采样 2 字节）。"""

    samples: int


Seg = Union[DataSeg, SlntSeg]


@dataclass
class WavlPlan:
    path: str
    file_size: int
    sample_rate: int
    pcm_bytes: int          # 展开后的 PCM 总字节数（= 输出 data 块大小）
    segments: List[Seg]
    identity: Optional[FileIdentity] = None  # 校验通过时的原稿身份快照

    @property
    def output_bytes(self) -> int:
        return WAV_HEADER_SIZE + self.pcm_bytes


# --- 有界读取器 ----------------------------------------------------------------


class _Reader:
    """顺序读取并维护绝对偏移；所有读取都经过精确长度检查。"""

    def __init__(self, f: BinaryIO, file_size: int) -> None:
        self.f = f
        self.file_size = file_size
        self.pos = 0

    def read_exact(self, n: int, what: str) -> bytes:
        chunk = self.f.read(n)
        if len(chunk) != n:
            raise WavlError(
                "TRUNCATED",
                f"{what}：偏移 {self.pos} 处需要 {n} 字节，实际只读到 {len(chunk)} 字节",
                offset=self.pos + len(chunk),
                file_size=self.file_size,
            )
        self.pos += n
        return chunk

    def seek(self, pos: int) -> None:
        self.f.seek(pos)
        self.pos = pos


# --- 校验 + 建计划（第一遍，内存 O(块数)） --------------------------------------


def build_plan(path: str) -> WavlPlan:
    """打开 ``path`` 完整校验并返回转制计划（兼容旧调用，主要供测试/脚本使用）。

    生产路径应使用 :func:`build_plan_from_file`，让校验与渲染共用同一个 fd。
    """
    with open(path, "rb") as f:
        plan = build_plan_from_file(f, path=path)
    return plan


def build_plan_from_file(f: BinaryIO, path: str = "") -> WavlPlan:
    """对**已打开**的原稿 fd 做完整校验并返回转制计划；非法时抛 :class:`WavlError`。

    打开与身份快照由调用方完成；本函数不重新打开路径，因此同名原子换稿
    不会让校验中途读到新稿。
    """
    identity = snapshot_fd(f)
    file_size = identity.size
    r = _Reader(f, file_size)

    if file_size < 12:
        raise WavlError(
            "TRUNCATED",
            f"文件只有 {file_size} 字节，不足 RIFF/WAVE 头部 12 字节",
            offset=file_size,
            file_size=file_size,
        )

    head = r.read_exact(12, "RIFF/WAVE 头")
    if head[0:4] != RIFF_ID:
        raise WavlError(
            "BAD_RIFF_MAGIC",
            f"偏移 0 处应为 'RIFF'，实际为 {head[0:4]!r}",
            offset=0,
            file_size=file_size,
        )
    riff_size = struct.unpack_from("<I", head, 4)[0]
    if head[8:12] != WAVE_ID:
        raise WavlError(
            "BAD_WAVE_MAGIC",
            f"偏移 8 处应为 'WAVE'，实际为 {head[8:12]!r}",
            offset=8,
            file_size=file_size,
        )

    riff_end = 8 + riff_size
    if riff_end > file_size:
        raise WavlError(
            "TRUNCATED",
            f"RIFF 声明容器结束于偏移 {riff_end}，但文件仅 {file_size} 字节"
            "（尾部截断或声明越界）",
            offset=file_size,
            declared_end=riff_end,
            file_size=file_size,
        )
    if riff_end < file_size:
        raise WavlError(
            "TRAILING_BYTES",
            f"RIFF 容器在偏移 {riff_end} 结束，其后还有 {file_size - riff_end} "
            "字节不属于任何 RIFF 块",
            offset=riff_end,
            declared_end=riff_end,
            file_size=file_size,
        )

    segments: List[Seg] = []
    pcm_bytes = 0
    sample_rate: int | None = None
    saw_fmt = False
    saw_wavl = False

    pos = 12
    while pos < riff_end:
        chunk_start = pos
        if riff_end - pos < 8:
            raise WavlError(
                "CHUNK_HEADER_TRUNCATED",
                f"顶层块头在偏移 {chunk_start} 处不完整：容器内只剩 "
                f"{riff_end - pos} 字节（块头需 8 字节）",
                offset=chunk_start,
                chunk_offset=chunk_start,
                limit=riff_end,
                file_size=file_size,
            )

        chunk_id = r.read_exact(4, "顶层块 ID")
        chunk_size = struct.unpack("<I", r.read_exact(4, "顶层块大小"))[0]
        data_start = chunk_start + 8
        data_end = data_start + chunk_size
        pad = chunk_size & 1
        chunk_end = data_end + pad

        if chunk_end > riff_end:
            # 奇数长度且恰好差 1 个填充字节：单独报“缺填充”。
            if pad == 1 and data_end == riff_end:
                raise WavlError(
                    "MISSING_PADDING",
                    f"顶层块 {chunk_id.decode('ascii', 'replace')!r} 长度 {chunk_size} "
                    f"为奇数，偏移 {data_end} 处缺少 1 字节 word 对齐填充",
                    offset=data_end,
                    chunk_offset=chunk_start,
                    declared_end=chunk_end,
                    limit=riff_end,
                    file_size=file_size,
                )
            raise WavlError(
                "OUT_OF_BOUNDS",
                f"顶层块 {chunk_id.decode('ascii', 'replace')!r}（块头偏移 "
                f"{chunk_start}，声明结束 {chunk_end}）超出 RIFF 容器结束 {riff_end}",
                offset=chunk_start,
                chunk_offset=chunk_start,
                declared_end=chunk_end,
                limit=riff_end,
                file_size=file_size,
            )

        if chunk_id == FMT_ID:
            if saw_fmt:
                raise WavlError(
                    "DUPLICATE_FMT", "出现多个 fmt 块，只允许一个",
                    offset=chunk_start, chunk_offset=chunk_start,
                )
            if chunk_size < 16:
                raise WavlError(
                    "BAD_FMT",
                    f"fmt 块载荷仅 {chunk_size} 字节，PCM 格式至少需要 16 字节",
                    offset=data_start, chunk_offset=chunk_start,
                    declared_end=chunk_end, limit=riff_end, file_size=file_size,
                )
            fmt = r.read_exact(16, "fmt 格式字段")
            tag, channels, rate, byte_rate, block_align, bits = struct.unpack(
                "<HHIIHH", fmt
            )
            if tag != PCM_FORMAT_TAG:
                raise WavlError(
                    "UNSUPPORTED_FORMAT",
                    f"只接受 16-bit 单声道 PCM（wFormatTag=1），实际 wFormatTag={tag}",
                    offset=data_start, chunk_offset=chunk_start,
                )
            if channels != MONO_CHANNELS:
                raise WavlError(
                    "UNSUPPORTED_FORMAT",
                    f"只接受单声道，实际 nChannels={channels}",
                    offset=data_start, chunk_offset=chunk_start,
                )
            if bits != BITS_PER_SAMPLE:
                raise WavlError(
                    "UNSUPPORTED_FORMAT",
                    f"只接受 16 位采样，实际 wBitsPerSample={bits}",
                    offset=data_start, chunk_offset=chunk_start,
                )
            if block_align != BLOCK_ALIGN:
                raise WavlError(
                    "BAD_FMT",
                    f"nBlockAlign={block_align} 与 16-bit 单声道期望的 {BLOCK_ALIGN} 不符",
                    offset=data_start + 12, chunk_offset=chunk_start,
                )
            if byte_rate != rate * BLOCK_ALIGN:
                raise WavlError(
                    "BAD_FMT",
                    f"nAvgBytesPerSec={byte_rate} 与采样率 {rate}×块对齐 "
                    f"{BLOCK_ALIGN}={rate * BLOCK_ALIGN} 不符",
                    offset=data_start + 8, chunk_offset=chunk_start,
                )
            if rate == 0:
                raise WavlError(
                    "BAD_FMT", "采样率为 0，非法",
                    offset=data_start + 4, chunk_offset=chunk_start,
                )
            sample_rate = rate
            saw_fmt = True
            r.seek(chunk_end)

        elif chunk_id == JUNK_ID:
            # 顶层 JUNK 允许任意内容，整块边界与填充已校验。
            r.seek(chunk_end)

        elif chunk_id == LIST_ID:
            if saw_wavl:
                raise WavlError(
                    "DUPLICATE_WAVL", "出现多个 LIST/wavl，只允许一个",
                    offset=chunk_start, chunk_offset=chunk_start,
                )
            if chunk_size < 4:
                raise WavlError(
                    "BAD_LIST", "LIST 块缺少 4 字节类型字段",
                    offset=data_start, chunk_offset=chunk_start,
                )
            list_type = r.read_exact(4, "LIST 类型")
            if list_type != WAVL_TYPE:
                raise WavlError(
                    "UNSUPPORTED_LIST_TYPE",
                    f"音频必须存于 LIST/wavl，实际 LIST 类型为 {list_type!r}",
                    offset=data_start, chunk_offset=chunk_start,
                )
            saw_wavl = True

            # LIST 载荷范围 = [data_start, data_end)；LIST 自身的奇数字节
            # 填充在 [data_end, chunk_end)，不属于内部子块边界。
            inner_limit = data_end
            ip = data_start + 4
            while ip < inner_limit:
                inner_start = ip
                if inner_limit - ip < 8:
                    raise WavlError(
                        "CHUNK_HEADER_TRUNCATED",
                        f"LIST/wavl 内块头在偏移 {inner_start} 处不完整："
                        f"LIST 内只剩 {inner_limit - ip} 字节（块头需 8 字节）",
                        offset=inner_start, chunk_offset=inner_start,
                        limit=inner_limit, file_size=file_size,
                    )
                inner_id = r.read_exact(4, "wavl 内块 ID")
                inner_size = struct.unpack(
                    "<I", r.read_exact(4, "wavl 内块大小")
                )[0]
                i_data_start = inner_start + 8
                i_data_end = i_data_start + inner_size
                i_pad = inner_size & 1
                i_chunk_end = i_data_end + i_pad

                if i_chunk_end > inner_limit:
                    if i_pad == 1 and i_data_end == inner_limit:
                        raise WavlError(
                            "MISSING_PADDING",
                            f"LIST/wavl 内块 {inner_id.decode('ascii', 'replace')!r} "
                            f"长度 {inner_size} 为奇数，偏移 {i_data_end} 处缺少填充字节",
                            offset=i_data_end, chunk_offset=inner_start,
                            declared_end=i_chunk_end, limit=inner_limit,
                            file_size=file_size,
                        )
                    raise WavlError(
                        "OUT_OF_BOUNDS",
                        f"LIST/wavl 内块 {inner_id.decode('ascii', 'replace')!r}"
                        f"（块头偏移 {inner_start}，声明结束 {i_chunk_end}）超出 "
                        f"LIST 载荷结束 {inner_limit}",
                        offset=inner_start, chunk_offset=inner_start,
                        declared_end=i_chunk_end, limit=inner_limit,
                        file_size=file_size,
                    )

                if inner_id == DATA_ID:
                    if inner_size % SAMPLE_BYTES != 0:
                        raise WavlError(
                            "BAD_DATA_SIZE",
                            f"data 块字节数 {inner_size} 不是 {SAMPLE_BYTES} 的倍数，"
                            "无法构成完整的 16-bit 单声道采样",
                            offset=i_data_start, chunk_offset=inner_start,
                        )
                    segments.append(DataSeg(offset=i_data_start, length=inner_size))
                    pcm_bytes += inner_size
                    r.seek(i_chunk_end)

                elif inner_id == SLNT_ID:
                    if inner_size != 4:
                        raise WavlError(
                            "BAD_SLNT_SIZE",
                            f"slnt 块载荷必须是 4 字节采样数，实际大小 {inner_size}",
                            offset=i_data_start, chunk_offset=inner_start,
                        )
                    count_bytes = r.read_exact(4, "slnt 采样数")
                    slnt_samples = struct.unpack("<I", count_bytes)[0]
                    segments.append(SlntSeg(samples=slnt_samples))
                    pcm_bytes += slnt_samples * SAMPLE_BYTES
                    r.seek(i_chunk_end)

                else:
                    raise WavlError(
                        "UNEXPECTED_CHUNK",
                        f"LIST/wavl 内只允许 data 和 slnt，遇到块 {inner_id!r} "
                        f"（偏移 {inner_start}）",
                        offset=inner_start, chunk_offset=inner_start,
                        limit=inner_limit, file_size=file_size,
                    )

                ip = i_chunk_end

            r.seek(chunk_end)

        else:
            raise WavlError(
                "UNEXPECTED_TOP_CHUNK",
                f"顶层只允许 fmt、JUNK 和一个 LIST/wavl，遇到块 {chunk_id!r}"
                f"（偏移 {chunk_start}）",
                offset=chunk_start, chunk_offset=chunk_start,
                limit=riff_end, file_size=file_size,
            )

        pos = chunk_end

    if not saw_fmt or sample_rate is None:
        raise WavlError(
            "MISSING_FMT", "RIFF/WAVE 中缺少合法的 fmt 块",
            offset=12, file_size=file_size,
        )
    if not saw_wavl:
        raise WavlError(
            "MISSING_WAVL", "未找到唯一的 LIST/wavl 音频块",
            offset=12, file_size=file_size,
        )
    if not segments or pcm_bytes == 0:
        raise WavlError(
            "EMPTY_WAVL", "LIST/wavl 中没有任何 data/slnt 展开样点",
            offset=12, file_size=file_size,
        )
    if pcm_bytes > U32_MAX - WAV_HEADER_SIZE:
        raise WavlError(
            "OUTPUT_TOO_LARGE",
            f"展开后 PCM 为 {pcm_bytes} 字节，超过 32 位 WAV 大小字段上限",
            offset=0, file_size=file_size,
        )

    return WavlPlan(
        path=path,
        file_size=file_size,
        sample_rate=sample_rate,
        pcm_bytes=pcm_bytes,
        segments=segments,
        identity=identity,
    )


# --- 渲染普通 WAV（第二遍，流式、有界内存） -------------------------------------


def build_wav_header(sample_rate: int, pcm_bytes: int) -> bytes:
    """构造 44 字节标准 16-bit 单声道 PCM WAV 头（大小字段可直接写定）。"""
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        RIFF_ID,
        WAV_HEADER_SIZE - 8 + pcm_bytes,   # RIFF size = 36 + data
        WAVE_ID,
        FMT_ID,
        16,                                # fmt 载荷长度
        PCM_FORMAT_TAG,
        MONO_CHANNELS,
        sample_rate,
        sample_rate * BLOCK_ALIGN,         # nAvgBytesPerSec
        BLOCK_ALIGN,                       # nBlockAlign
        BITS_PER_SAMPLE,
        DATA_ID,
        pcm_bytes,
    )


@dataclass(frozen=True)
class RenderResult:
    output_bytes: int
    temp_peak_bytes: int


def render_to_file(
    input_path: str,
    plan: WavlPlan,
    output_path: str,
) -> RenderResult:
    """兼容包装：按路径打开后走 :func:`render_to_file_from_file`。

    生产路径由调用方持有同一个 fd，使校验与渲染读到的原稿必然是同一份；
    本包装仅用于离线脚本/测试。
    """
    with open(input_path, "rb") as src:
        return render_to_file_from_file(src, plan, output_path)


def render_to_file_from_file(
    src: BinaryIO,
    plan: WavlPlan,
    output_path: str,
) -> RenderResult:
    """按计划把 wavl 展开写成普通 WAV 到 ``output_path``（通常是临时文件）。

    ``src`` 必须就是 :func:`build_plan_from_file` 校验时使用的同一个原稿
    fd。内存占用恒定：拷贝/展开缓冲均为 1 MiB。返回输出大小与临时文件
    峰值字节数。

    每段拷贝前后都用 :func:`ensure_fd_identity` 复核 fd 身份：原子换稿后
    旧 fd 仍指向旧 inode 时继续交付完整旧版；fd 被替换或同 inode 被原地
    改写时抛 ``FILE_REPLACED``，杜绝把两份稿子渲染进同一个 WAV。
    """
    if plan.identity is not None:
        ensure_fd_identity(src, plan.identity)

    last_sample: bytes | None = None  # 最近一个采样值（2 字节，小端）
    bytes_written = 0
    temp_peak = 0

    with open(output_path, "wb") as dst:
        header = build_wav_header(plan.sample_rate, plan.pcm_bytes)
        dst.write(header)
        bytes_written += len(header)

        for seg in plan.segments:
            if isinstance(seg, DataSeg):
                if plan.identity is not None:
                    ensure_fd_identity(src, plan.identity)
                src.seek(seg.offset)
                remaining = seg.length
                while remaining > 0:
                    block = src.read(min(COPY_BLOCK, remaining))
                    if not block:
                        raise WavlError(
                            "READ_FAILED",
                            f"拷贝 data 段时在偏移 {src.tell()} 读到 EOF",
                            offset=src.tell(),
                            file_size=plan.file_size,
                        )
                    dst.write(block)
                    remaining -= len(block)
                    bytes_written += len(block)
                # 段拷贝结束后立刻复核：本段所有字节都必须来自同一份原稿。
                if plan.identity is not None:
                    ensure_fd_identity(src, plan.identity)
                # 记录该 data 段最后一个采样，供后续 slnt 延续。
                if seg.length >= SAMPLE_BYTES:
                    src.seek(seg.offset + seg.length - SAMPLE_BYTES)
                    last_sample = src.read(SAMPLE_BYTES)
                dst.flush()

            else:  # SlntSeg
                sample = last_sample if last_sample is not None else b"\x00\x00"
                total_bytes = seg.samples * SAMPLE_BYTES
                written = 0
                # 1 MiB 的周期重复模式（周期 2 字节，块长为偶数，相位始终对齐）。
                pattern = sample * (PATTERN_BLOCK // SAMPLE_BYTES)
                while written < total_bytes:
                    take = min(PATTERN_BLOCK, total_bytes - written)
                    if take == PATTERN_BLOCK:
                        dst.write(pattern)
                    else:
                        dst.write(sample * (take // SAMPLE_BYTES))
                    written += take
                    bytes_written += take
                # slnt 延续的就是同一个值，更新后 last_sample 仍为该值。
                last_sample = sample
                dst.flush()

            size_now = os.fstat(dst.fileno()).st_size
            if size_now > temp_peak:
                temp_peak = size_now

        dst.flush()
        final_size = os.fstat(dst.fileno()).st_size
        if final_size > temp_peak:
            temp_peak = final_size

    # 渲染结束再复核一次，交付前确认整份输出基于同一原稿。
    if plan.identity is not None:
        ensure_fd_identity(src, plan.identity)

    expected = WAV_HEADER_SIZE + plan.pcm_bytes
    if final_size != expected:
        raise WavlError(
            "RENDER_SIZE_MISMATCH",
            f"渲染输出 {final_size} 字节与计划 {expected} 字节不一致",
            offset=0,
        )
    if bytes_written != expected:
        raise WavlError(
            "RENDER_SIZE_MISMATCH",
            f"实际写入计数 {bytes_written} 与计划 {expected} 不一致",
            offset=0,
        )

    return RenderResult(output_bytes=final_size, temp_peak_bytes=temp_peak)
