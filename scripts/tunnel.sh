#!/usr/bin/env bash
# 用 Cloudflare 快速隧道把本机 8787 映射成公网 HTTPS，并把地址写进 data/tunnel_url.txt。
# 手机浏览器要求 HTTPS 才给摄像头，所以必须走隧道，不能直接用局域网 IP。
# 临时地址每次重启会变；要固定域名，改用 cloudflared 命名隧道 + 自己的域名。
set -uo pipefail
cd "$(dirname "$0")/.."
PORT="${PORT:-8787}"
OUT="data/tunnel_url.txt"
LOG="data/cloudflared.log"
mkdir -p data

CF="${NANA_CLOUDFLARED:-}"
for c in "$HOME/.local/bin/cloudflared" "/opt/homebrew/bin/cloudflared"; do
  [ -z "$CF" ] && [ -x "$c" ] && CF="$c"
done
if [ -z "$CF" ]; then
  echo "没找到 cloudflared。安装：brew install cloudflared（或把二进制放到 ~/.local/bin/）" >&2
  exit 1
fi

while true; do
  : > "$LOG"
  CFCMD=("$CF")
  if command -v caffeinate >/dev/null 2>&1; then CFCMD=(caffeinate -i "$CF"); fi  # 防 Mac 空闲睡眠掐断隧道
  "${CFCMD[@]}" tunnel --url "http://127.0.0.1:$PORT" --protocol http2 \
       --logfile "$LOG" --loglevel info >/dev/null 2>&1 &
  PID=$!
  URL=""
  for _ in $(seq 1 60); do
    URL="$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG" | head -1)"
    [ -n "$URL" ] && break
    sleep 1
  done
  if [ -n "$URL" ]; then
    printf '%s' "$URL" > "$OUT"
    echo "公网地址：$URL"
    echo "采集页入口：$URL/collect/<token>（用 nana_cli build 生成）"
  else
    echo "隧道启动失败，10 秒后重试" >&2
  fi
  wait "$PID"
  echo "隧道断开，5 秒后重连"
  sleep 5
done
