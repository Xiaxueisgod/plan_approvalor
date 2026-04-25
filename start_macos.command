#!/bin/zsh
cd "$(dirname "$0")"

URL="http://127.0.0.1:8767"

if lsof -ti :8767 >/dev/null 2>&1; then
  echo "服务已经在运行：$URL"
  open "$URL"
  exit 0
fi

echo "正在启动船舶网络安全图纸目录检查工具..."
echo "浏览器地址：$URL"
open "$URL"
python3 web_app.py
