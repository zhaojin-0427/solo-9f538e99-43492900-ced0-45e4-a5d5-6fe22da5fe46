"""wavl 转制台 FastAPI 服务。

启动（容器内）：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
接口：

* ``GET /docs``            Swagger UI，可直接选文件名试转；
* ``GET /health``          健康检查；
* ``GET /files``           列出只读卷中的文件；
* ``GET /convert/{name}``  校验并把 ``name`` 转成普通 WAV 下载；
* ``GET /metrics``         读取本次运行的 JSONL 指标。

流程保证“整份录音块边界与填充全部合法后才开始下载”：
请求内先 :func:`app.wavl.build_plan` 全量校验，再渲染到 work 卷上的
临时 WAV，最后才返回 ``FileResponse``；任何一步失败都返回带文件偏移的
JSON 错误，且不影响后续请求。
"""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from .metrics import MetricsLog, RssSampler
from .wavl import WavlError, build_plan, render_to_file

INPUT_DIR = Path(os.environ.get("WAVL_INPUT_DIR", "/data/input"))
WORK_DIR = Path(os.environ.get("WAVL_WORK_DIR", "/data/work"))
METRICS_FILE = os.environ.get("WAVL_METRICS_FILE", "/data/reports/metrics.jsonl")

MAX_ERROR_BODY = 2048

app = FastAPI(
    title="wavl 转制台",
    version="1.0.0",
    description=(
        "把老录音机的 LIST/wavl 录音（仅接受 16-bit 单声道 PCM；"
        "LIST/wavl 内仅 data/slnt，顶层可含 JUNK）转成剪辑台可打开的普通 WAV。\n\n"
        "规则：原始采样率与 data 样点原样保留；slnt 按声明采样数延续前一个采样值，"
        "开头无前值时补零。整份文件的块边界与填充校验通过后才开始下载；"
        "越界/截断/缺填充返回 4xx 与文件偏移 offset，可立即转下一份。"
    ),
)

metrics = MetricsLog(METRICS_FILE)
WORK_DIR.mkdir(parents=True, exist_ok=True)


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
                    extra: dict | None = None, status_code: int = 400) -> JSONResponse:
    rss = sampler.stop()
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    payload = {"ok": False, "filename": filename, **err.to_dict()}
    metrics.record(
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
    return JSONResponse(status_code=status_code, content=payload)


@app.get(
    "/convert/{filename}",
    tags=["convert"],
    summary="按文件名转制 wavl → 普通 WAV 并下载",
    responses={
        200: {"description": "校验通过，返回标准 PCM WAV（audio/wav）"},
        400: {"description": "结构/格式非法，JSON 含 code 与文件偏移 offset"},
        404: {"description": "文件不存在或文件名非法"},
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

    input_size = input_path.stat().st_size

    # 2) 第一遍：整份录音边界/填充/格式全量校验并生成计划。
    try:
        plan = build_plan(str(input_path))
    except WavlError as err:
        return _error_response(
            filename, err, request_id, "validate", started, sampler,
            extra={"input_size": input_size},
        )

    # 3) 第二遍：渲染到 work 卷上的临时 WAV（内存有界）。
    fd, tmp_name = tempfile.mkstemp(prefix="wavl-", suffix=".wav", dir=str(WORK_DIR))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        result = render_to_file(str(input_path), plan, str(tmp_path))
    except WavlError as err:
        tmp_path.unlink(missing_ok=True)
        return _error_response(
            filename, err, request_id, "render", started, sampler,
            extra={"input_size": input_size, "sample_rate": plan.sample_rate},
            status_code=500 if err.code in ("READ_FAILED", "RENDER_SIZE_MISMATCH") else 400,
        )
    except Exception as exc:  # noqa: BLE001 - 任何意外都要给出结构化错误并清理
        tmp_path.unlink(missing_ok=True)
        err = WavlError("RENDER_FAILED", f"转制失败: {exc}", offset=0)
        return _error_response(
            filename, err, request_id, "render", started, sampler,
            extra={"input_size": input_size}, status_code=500,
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
        input_size=input_size,
        sample_rate=plan.sample_rate,
        pcm_bytes=plan.pcm_bytes,
        output_bytes=result.output_bytes,
        temp_peak_bytes=result.temp_peak_bytes,
        duration_ms=duration_ms,
        **rss,
    )

    # 下载完成后删除临时文件；峰值已在 metrics 中记录。
    background_tasks.add_task(_cleanup_temp, tmp_path)

    return FileResponse(
        path=str(tmp_path),
        media_type="audio/wav",
        filename=output_name,
        headers={
            "X-Wavl-Input": filename,
            "X-Wavl-Sample-Rate": str(plan.sample_rate),
            "X-Wavl-Pcm-Bytes": str(plan.pcm_bytes),
            "X-Wavl-Temp-Peak-Bytes": str(result.temp_peak_bytes),
            "Cache-Control": "no-store",
        },
    )


def _cleanup_temp(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # 清理失败不影响下载；work 卷中残留可由运维按前缀清理。
        pass
