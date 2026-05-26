#!/usr/bin/env bash
set -euo pipefail

# 手动启动 DeepSeek 代理服务
# 使用方式: export DEEPSEEK_API_KEY="your_key" && ./run.sh

if [[ -z "${DEEPSEEK_API_KEY:-}" ]]; then
    echo "Error: DEEPSEEK_API_KEY is not set"
    echo "Usage: export DEEPSEEK_API_KEY='sk-xxx' && ./run.sh"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# 自动创建虚拟环境
if [[ ! -d "$SCRIPT_DIR/.venv" ]]; then
    echo "Creating Python virtual environment..."
    python3 -m venv "$SCRIPT_DIR/.venv"
    "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"
fi

echo "Starting DeepSeek proxy on http://127.0.0.1:8787 ..."
DEEPSEEK_API_KEY="$DEEPSEEK_API_KEY" \
    "$SCRIPT_DIR/.venv/bin/python" -m uvicorn app:app \
    --host 127.0.0.1 --port 8787 --app-dir "$SCRIPT_DIR"
