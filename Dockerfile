FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    WAVL_INPUT_DIR=/data/input \
    WAVL_WORK_DIR=/data/work \
    WAVL_METRICS_FILE=/data/reports/metrics.jsonl

WORKDIR /app

# 先装依赖以利用层缓存。
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 应用代码（核心解析/转制仅用标准库）。
COPY app /app/app

# 只读输入卷、临时工作卷、报告卷的挂载点。
RUN mkdir -p /data/input /data/work /data/reports

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=20 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status==200 else 1)"

# 与 scripts/run_local.sh 完全一致的启动命令。
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
