#!/usr/bin/env bash
# macOS 一键打包：输出 Shizhen.app + ShizhenMCP 到 ~/Downloads/Shizhen
# 用法：bash build_mac.sh
set -euo pipefail
cd "$(dirname "$0")"

PY=python3
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "未找到 python3，请先安装 Python 3.10+（brew install python 或 python.org 安装包）" >&2
  exit 1
fi

# requirements 里的 imageio-ffmpeg 自带 macOS 静态 ffmpeg，会被自动打进 Shizhen.app
"$PY" -m pip install -q -r requirements.txt

"$PY" build.py
echo
echo "完成：~/Downloads/Shizhen/Shizhen.app"
echo "首次打开如提示未验证开发者：右键 App → 打开（或系统设置 → 隐私与安全性 → 仍要打开）"
