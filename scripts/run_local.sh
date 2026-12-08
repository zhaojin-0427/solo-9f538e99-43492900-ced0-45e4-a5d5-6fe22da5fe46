#!/usr/bin/env bash
# 无 Docker 环境下的本地等价启动：使用与容器内相同的 uvicorn 命令，
# 仅把三个数据目录换成本仓库路径（布局与 docker-compose.yml 的挂载一一对应）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PORT:-8000}"

# 确保样例已生成。
python3 "$ROOT/scripts/make_samples.py"

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export WAVL_INPUT_DIR="$ROOT/samples/input"
export WAVL_WORK_DIR="$ROOT/work"
export WAVL_METRICS_FILE="$ROOT/reports/metrics.jsonl"

mkdir -p "$WAVL_WORK_DIR" "$ROOT/reports/out"

echo "[run_local] wavl 转制台 → http://127.0.0.1:${PORT}/docs"
exec python3 -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}"
