"""wavl 转制台 FastAPI 服务。

启动（容器内）：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
接口：

* ``GET /docs``            Swagger UI，可直接选文件名试转；
* ``GET /health``          健康检查；
* ``GET /files``           列出只读卷中的文件；
* ``GET /convert/{name}``  校验并把 ``name`` 转成普通 WAV 下载；
* ``GET /metrics``         读取本次运行的 JSONL 指标。

换稿安全（GET /convert/{filename} 修复）：

请求只在开始时按路径打开原稿**一次**，随后的全量校验
(:func:`app.wavl.build_plan_from_file`) 与渲染
(:func:`app.wavl.render_to_file_from_file`) 始终使用同一个文件描述符与
同一份 :class:`~app.wavl.FileIdentity` 快照。馆员在宿主机对同名文件做
原子替换（rename）不会影响已打开的旧 fd：

* 旧稿校验完、下载尚未开始时换稿——旧请求可正常交付**完整旧版**
  （fd 仍指向旧 inode）；若渲染开始前路径上的稿件已更新，则直接返回
  ``FILE_REPLACED`` 让馆员重试，两种结果都不会出现串版 WAV；
* 旧请求暂停期间换稿——换稿后发起的新请求重新按路径打开，拿到的是
  新 inode，必然得到**完整新版**；
* 成品的采样率、``data`` 样点与 ``slnt`` 延续值全部来自同一份已校验
  原稿；渲染期间还会逐段复核 fd 身份，任何原地改写都会中止并报错。

同一路径的稿件版本由 :class:`RevisionRegistry` 按 inode 跟踪，新请求会
记下它打开到的修订号；响应头 ``X-Wavl-Revision`` 回传该编号，便于
客户端核对。
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from .metrics import MetricsLog, RssSampler
from .wavl import (
    WavlError,
    build_plan_from_file,
    render_to_file_from_file,
)

INPUT_DIR = Path(os.environ.get("WAVL_INPUT_DIR", "/data/input"))
WORK_DIR = Path(os.environ.get("WAVL_WORK_DIR", "/data/work"))
METRICS_FILE = os.environ.get("WAVL_METRICS_FILE", "/data/reports/metrics.jsonl")

# 演练/测试专用闸门：设置为一个**名称前缀**后，请求在对应阶段会创建
# ``<前缀>.ready`` 标记自己已到达，然后阻塞到宿主侧删除该 ready 文件才继续
# （ready 文件本身即“放行令牌”），用于确定性复现换稿竞态。未设置时零行为
# 变化。
#   WAVL_DRILL_GATE         校验完成、渲染前检查之前（此处换稿 → 409 重试）
#   WAVL_DRILL_RENDER_GATE  渲染前检查之后、渲染开始之前（此处换稿 → 旧 fd
#                           仍指旧 inode，旧请求交付完整旧版）
#   WAVL_DRILL_POSTRENDER_GATE  渲染完成、FileResponse 开始发送之前（此处换稿
#                           → 旧连接下载的仍是已渲染好的完整旧版临时 WAV）
DRILL_GATE = os.environ.get("WAVL_DRILL_GATE")
DRILL_RENDER_GATE = os.environ.get("WAVL_DRILL_RENDER_GATE")
DRILL_POSTRENDER_GATE = os.environ.get("WAVL_DRILL_POSTRENDER_GATE")
DRILL_GATE_TIMEOUT_S = float(os.environ.get("WAVL_DRILL_GATE_TIMEOUT", "120"))

MAX_ERROR_BODY = 2048


def _wait_drill_gate(gate_prefix: str | None, request_id: str) -> None:
    """演练闸门：**仅当** ``<prefix>.armed`` 标记存在时才阻塞当前请求。

    未 arm 时直接返回，因此普通请求（基线、并发、截断场景）完全不受影响。
    arm 后请求创建唯一令牌 ``<prefix>.<request_id>.ready`` 表示已到达，
    并阻塞到宿主侧删除该令牌；令牌带 request_id，并发/相邻请求互不干扰。
    """
    if not gate_prefix:
        return
    armed = Path(gate_prefix + ".armed")
    if not armed.exists():
        return
    ready = Path(f"{gate_prefix}.{request_id}.ready")
    try:
        ready.touch(mode=0o644, exist_ok=True)
    except OSError:
        # 闸门目录不可写时不应影响正常转制，直接放行。
        return
    deadline = time.monotonic() + DRILL_GATE_TIMEOUT_S
    while time.monotonic() < deadline:
        if not ready.exists():
            return
        time.sleep(0.05)

app = FastAPI(
    title="wavl 转制台",
    version="1.1.0",
    description=(
        "把老录音机的 LIST/wavl 录音（仅接受 16-bit 单声道 PCM；"
        "LIST/wavl 内仅 data/slnt，顶层可含 JUNK）转成剪辑台可打开的普通 WAV。\n\n"
        "规则：原始采样率与 data 样点原样保留；slnt 按声明采样数延续前一个采样值，"
        "开头无前值时补零。整份文件的块边界与填充校验通过后才开始下载；"
        "越界/截断/缺填充返回 4xx 与文件偏移 offset，可立即转下一份。\n\n"
        "换稿安全：每个请求只打开一次原稿，校验与渲染共用同一 fd，"
        "同名原子替换不会产生串版；处理期间稿件被更换时返回 "
        "FILE_REPLACED（409），请以新稿重试。"
    ),
)

metrics = MetricsLog(METRICS_FILE)
WORK_DIR.mkdir(parents=True, exist_ok=True)


# --- 同名稿件修订登记 -----------------------------------------------------------


class RevisionRegistry:
    """按文件名跟踪当前在卷稿件的修订号（以 inode 变化为准）。

    线程安全。修订号只在观察到 inode 变化时递增；同 inode 的原地改写
    （截断等）不换号，由 :func:`app.wavl.ensure_fd_identity` 在渲染期拦截。
    新请求打开文件后调用 :meth:`observe` 登记并取得自己拿到的修订号。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # filename -> (revision, dev, ino)
        self._entries: dict[str, tuple[int, int, int]] = {}
        self._next_revision = 1

    def observe(self, filename: str, dev: int, ino: int) -> int:
        with self._lock:
            current = self._entries.get(filename)
            if current is None:
                revision = self._next_revision
                self._next_revision += 1
            elif current[1] == dev and current[2] == ino:
                revision = current[0]
            else:
                revision = self._next_revision
                self._next_revision += 1
            self._entries[filename] = (revision, dev, ino)
            return revision

    def current_revision(self, filename: str) -> int | None:
        with self._lock:
            entry = self._entries.get(filename)
            return entry[0] if entry else None


revisions = RevisionRegistry()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["meta"], summary="健康检查")
def health() -> dict:
    return {
        "status": "ok",
        "input_dir": str(INPUT_DIR),
        "input_dir_exists": INPUT_DIR.is_dir(),
        "work_dir": str(WORK_DIR),
        "metrics_file": METRICS_FILE,
    }


@app.get("/files", tags=["meta"], summary="列出只读输入卷中的文件")
def list_files() -> dict:
    if not INPUT_DIR.is_dir():
        return {"input_dir": str(INPUT_DIR), "input_dir_exists": False, "files": []}
    files = []
    for path in sorted(INPUT_DIR.iterdir(), key=lambda p: p.name):
        if path.is_file() and not path.name.startswith("."):
            files.append({"name": path.name, "size": path.stat().st_size})
    return {"input_dir": str(INPUT_DIR), "input_dir_exists": True, "files": files}


@app.get("/metrics", tags=["meta"], summary="查看转制指标（RSS、临时文件峰值等）")
def get_metrics() -> dict:
    records = metrics.read_all()
    return {"count": len(records), "records": records[-100:]}


def _resolve_input(filename: str) -> Path:
    """把 URL 中的文件名限定在只读输入卷内，拒绝路径穿越。"""
    if not filename or "\x00" in filename:
        raise WavlError("INVALID_FILENAME", "文件名为空或含 NUL", offset=0)
    if "/" in filename or "\\" in filename:
        raise WavlError(
            "INVALID_FILENAME",
            "只接受输入卷内的裸文件名，不允许包含路径分隔符",
            offset=0,
        )
    if filename in (".", ".."):
        raise WavlError("INVALID_FILENAME", f"非法文件名 {filename!r}", offset=0)

    root = INPUT_DIR.resolve()
    candidate = INPUT_DIR / filename
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise WavlError(
            "FILE_NOT_FOUND",
            f"只读卷 {INPUT_DIR} 中不存在文件 {filename!r}",
            offset=0,
        )
    except OSError as exc:
        raise WavlError("FILE_NOT_FOUND", f"无法访问 {filename!r}: {exc}", offset=0)

    if not resolved.is_relative_to(root):
        raise WavlError(
            "PATH_ESCAPE",
            f"文件名解析结果 {resolved} 超出只读卷根 {root}",
            offset=0,
        )
    if not resolved.is_file():
        raise WavlError("NOT_A_FILE", f"{filename!r} 不是普通文件", offset=0)
    return resolved


def _error_response(filename: str, err: WavlError, request_id: str,
                    stage: str, started: float, sampler: RssSampler,
                    extra: dict | None = None, status_code: int = 400,
                    revision: int | None = None) -> JSONResponse:
    rss = sampler.stop()
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    payload = {"ok": False, "filename": filename, **err.to_dict()}
    if revision is not None:
        payload["revision"] = revision
    record_fields = dict(
        event="convert",
        request_id=request_id,
        filename=filename,
        ok=False,
        stage=stage,
        duration_ms=duration_ms,
        **err.to_dict(),
        **rss,
        **(extra or {}),
    )
    if revision is not None:
        record_fields["revision"] = revision
    metrics.record(**record_fields)
    headers = {"Cache-Control": "no-store"}
    if revision is not None:
        headers["X-Wavl-Revision"] = str(revision)
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


@app.get(
    "/convert/{filename}",
    tags=["convert"],
    summary="按文件名转制 wavl → 普通 WAV 并下载",
    responses={
        200: {"description": "校验通过，返回标准 PCM WAV（audio/wav）"},
        400: {"description": "结构/格式非法，JSON 含 code 与文件偏移 offset"},
        404: {"description": "文件不存在或文件名非法"},
        409: {"description": "处理期间同名稿件已更换（FILE_REPLACED），请用新稿重试"},
        500: {"description": "转制内部错误"},
    },
)
def convert(filename: str, background_tasks: BackgroundTasks):
    started = time.perf_counter()
    request_id = uuid.uuid4().hex[:12]
    sampler = RssSampler(interval_s=0.02).start()

    # 1) 文件名安全解析（只读卷）。
    try:
        input_path = _resolve_input(filename)
    except WavlError as err:
        status = 404 if err.code in ("FILE_NOT_FOUND", "NOT_A_FILE") else 400
        return _error_response(
            filename, err, request_id, "resolve", started, sampler,
            status_code=status,
        )

    # 2) 整个请求只打开这一次。校验与渲染共用该 fd，原子换稿改的是路径
    #    指向，不会动到已打开的旧 inode，因此旧请求能交付完整旧版。
    try:
        src = open(input_path, "rb")
    except OSError as exc:
        err = WavlError("READ_FAILED", f"无法打开 {filename!r}: {exc}", offset=0)
        return _error_response(
            filename, err, request_id, "open", started, sampler, status_code=500,
        )

    tmp_path: Path | None = None
    try:
        with src:
            st = os.fstat(src.fileno())
            input_size = st.st_size
            revision = revisions.observe(filename, st.st_dev, st.st_ino)

            # 3) 第一遍：整份录音边界/填充/格式全量校验并生成计划（同一 fd）。
            try:
                plan = build_plan_from_file(src, path=str(input_path))
            except WavlError as err:
                return _error_response(
                    filename, err, request_id, "validate", started, sampler,
                    extra={"input_size": input_size}, revision=revision,
                )

            # 演练闸门（默认不设置，无任何效果）：暂停在“校验完成之后”。
            _wait_drill_gate(DRILL_GATE, request_id)

            # 4) 渲染前再看一眼路径：若校验期间同名稿已被原子替换，则不渲染
            #    旧稿，直接请馆员重试（任务允许的两种行为之一，且更直观）。
            #    注意：若这里仍是旧 inode，而渲染期间才换稿，旧 fd 不受影响，
            #    旧请求照样交付完整旧版——同样满足要求。
            try:
                latest_st = input_path.stat()
            except OSError:
                latest_st = None
            if latest_st is not None and (
                latest_st.st_dev != st.st_dev or latest_st.st_ino != st.st_ino
            ):
                err = WavlError(
                    "FILE_REPLACED",
                    f"原稿 {filename!r} 校验通过后、转制开始前已被同名新稿替换"
                    f"（旧 inode {st.st_ino} → 新 inode {latest_st.st_ino}），"
                    "本次请求不交付旧版，请以新稿重新发起转制。",
                    offset=0,
                    file_size=latest_st.st_size,
                )
                return _error_response(
                    filename, err, request_id, "pre_render", started, sampler,
                    extra={"input_size": input_size},
                    status_code=409, revision=revision,
                )

            # 演练闸门：暂停在“渲染前检查之后、渲染开始之前”。此处换稿，
            # 旧 fd 仍指向旧 inode，旧请求将交付完整旧版。
            _wait_drill_gate(DRILL_RENDER_GATE, request_id)

            # 5) 第二遍：渲染到 work 卷上的临时 WAV（同一 fd，内存有界）。
            fd, tmp_name = tempfile.mkstemp(
                prefix="wavl-", suffix=".wav", dir=str(WORK_DIR)
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                result = render_to_file_from_file(src, plan, str(tmp_path))
            except WavlError as err:
                tmp_path.unlink(missing_ok=True)
                if err.code == "FILE_REPLACED":
                    status_code = 409
                else:
                    status_code = (
                        500 if err.code in ("READ_FAILED", "RENDER_SIZE_MISMATCH")
                        else 400
                    )
                return _error_response(
                    filename, err, request_id, "render", started, sampler,
                    extra={"input_size": input_size,
                           "sample_rate": plan.sample_rate},
                    status_code=status_code, revision=revision,
                )
            except Exception as exc:  # noqa: BLE001 - 任何意外都要给出结构化错误并清理
                tmp_path.unlink(missing_ok=True)
                err = WavlError("RENDER_FAILED", f"转制失败: {exc}", offset=0)
                return _error_response(
                    filename, err, request_id, "render", started, sampler,
                    extra={"input_size": input_size}, status_code=500,
                    revision=revision,
                )

            rss = sampler.stop()
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            output_name = Path(filename).stem + ".wav"

            metrics.record(
                event="convert",
                request_id=request_id,
                filename=filename,
                ok=True,
                stage="done",
                revision=revision,
                input_size=input_size,
                sample_rate=plan.sample_rate,
                pcm_bytes=plan.pcm_bytes,
                output_bytes=result.output_bytes,
                temp_peak_bytes=result.temp_peak_bytes,
                duration_ms=duration_ms,
                **rss,
            )

            # 演练闸门：暂停在“渲染完成、FileResponse 发送之前”。此处换稿，
            # 已落盘的临时 WAV 不会变，旧连接下载到的仍是完整旧版。
            _wait_drill_gate(DRILL_POSTRENDER_GATE, request_id)
    finally:
        # src 由 with 关闭；若在 mkstemp 之前就返回，tmp_path 仍为 None。
        if not src.closed:
            src.close()

    # 下载完成后删除临时文件；峰值已在 metrics 中记录。
    background_tasks.add_task(_cleanup_temp, tmp_path)

    return FileResponse(
        path=str(tmp_path),
        media_type="audio/wav",
        filename=output_name,
        headers={
            "X-Wavl-Input": filename,
            "X-Wavl-Revision": str(revision),
            "X-Wavl-Sample-Rate": str(plan.sample_rate),
            "X-Wavl-Pcm-Bytes": str(plan.pcm_bytes),
            "X-Wavl-Temp-Peak-Bytes": str(result.temp_peak_bytes),
            "Cache-Control": "no-store",
        },
    )


def _cleanup_temp(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # 清理失败不影响下载；work 卷中残留可由运维按前缀清理。
        pass
