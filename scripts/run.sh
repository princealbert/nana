#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${NANA_PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in \
    /opt/homebrew/Caskroom/miniconda/base/envs/nana/bin/python \
    "$HOME/miniconda3/envs/nana/bin/python" \
    "$HOME/anaconda3/envs/nana/bin/python"; do
    if [ -x "$candidate" ]; then PY="$candidate"; break; fi
  done
fi
if [ -z "$PY" ]; then
  PY="$(command -v python3)"
  echo "警告：没有找到 nana conda 环境，回退到 $PY" >&2
fi

PORT="${PORT:-8787}"
# 读取本地 .env（API Key 放这里，不要提交）
if [ -f "./.env" ]; then set -a; . "./.env"; set +a; fi

# 默认留空：链接自动跟随访问域名（本机 127.0.0.1 / 隧道域名都能直接用）
[ -n "${NANA_PUBLIC_BASE_URL:-}" ] && export NANA_PUBLIC_BASE_URL
echo "纳纳服务启动：http://0.0.0.0:$PORT  (python: $PY)"
exec "$PY" -m uvicorn app.api:app --host 0.0.0.0 --port "$PORT"
