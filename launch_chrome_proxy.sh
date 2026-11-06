#!/bin/bash
# 关闭现有 Chrome 并用代理重启在 9222 端口
set -e

CHROME="/root/.cache/puppeteer/chrome/linux-155.0.8059.39/chrome-linux64/chrome"
PROXY="http://10.79.32.40:8888"
USER_DATA="/tmp/chrome-proxy-profile"

echo "[*] 关闭现有 Chrome..."
curl -s -X PUT http://127.0.0.1:9222/json/close/$(curl -s http://127.0.0.1:9222/json | grep -o '"id":"[^"]*"' | head -1 | cut -d'"' -f4) 2>/dev/null || true

# 通过 CDP Browser.close 关闭整个浏览器
python3 - <<'PY' &
import json, urllib.request, websocket
try:
    # 先关所有 target
    targets = json.loads(urllib.request.urlopen("http://127.0.0.1:9222/json").read())
    for t in targets:
        try:
            urllib.request.urlopen("http://127.0.0.1:9222/json/close/" + t["id"])
        except: pass
except: pass
PY
sleep 2

# 杀掉残留的 chrome 进程（本命名空间内）
pkill -9 -f "chrome.*remote-debugging" 2>/dev/null || true
sleep 1

echo "[*] 启动 Chrome with proxy=$PROXY ..."
mkdir -p "$USER_DATA"

"$CHROME" \
  --remote-debugging-port=9222 \
  --remote-debugging-address=0.0.0.0 \
  --proxy-server="$PROXY" \
  --no-sandbox \
  --headless=new \
  --disable-gpu \
  --disable-dev-shm-usage \
  --no-first-run \
  --no-default-browser-check \
  --disable-background-networking \
  --disable-client-side-phishing-detection \
  --disable-default-apps \
  --disable-hang-monitor \
  --disable-popup-blocking \
  --disable-prompt-on-repost \
  --disable-sync \
  --disable-translate \
  --metrics-recording-only \
  --safebrowsing-disable-auto-update \
  --user-data-dir="$USER_DATA" \
  about:blank &

CHROME_PID=$!
echo "[*] Chrome PID=$CHROME_PID"
sleep 4

# 验证
curl -s --max-time 5 http://127.0.0.1:9222/json/version | head -c 300
echo ""
echo "[*] Done."
