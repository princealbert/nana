#!/usr/bin/env bash
# 优雅重启：先 SIGTERM 等在跑的请求收尾，再拉起。别用 kill -9，会把正在上传的分片掐断。
set -uo pipefail
cd "$(dirname "$0")/.."

PIDS="$(pgrep -f 'uvicorn app.api:app' || true)"
if [ -n "$PIDS" ]; then
  echo "停止旧进程：$PIDS"
  kill $PIDS 2>/dev/null || true
  for _ in $(seq 1 20); do
    pgrep -f 'uvicorn app.api:app' >/dev/null || break
    sleep 0.5
  done
  if pgrep -f 'uvicorn app.api:app' >/dev/null; then
    echo "还有请求没退完，等 10 秒后再强停"
    sleep 10
    pkill -9 -f 'uvicorn app.api:app' 2>/dev/null || true
  fi
fi

nohup bash scripts/run.sh >/tmp/nana-server.log 2>&1 &
for _ in $(seq 1 20); do
  if curl -fsS http://127.0.0.1:${PORT:-8787}/health >/tmp/nana-health.json 2>/dev/null; then
    echo "已启动：$(cat /tmp/nana-health.json)"
    exit 0
  fi
  sleep 0.5
done
echo "启动失败，看 /tmp/nana-server.log" >&2
tail -20 /tmp/nana-server.log >&2
exit 1
