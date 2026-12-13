#!/usr/bin/env bash
# Linux / macOS：在项目目录里建 .venv 并装好运行依赖（Windows 用 打包.bat 里的步骤）
set -e
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
    echo "需要先装 Python 3.10+" >&2
    exit 1
fi
if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "提示：系统里没有 ffmpeg，高清格式（需要合并音视频）会下不了。"
    echo "      Ubuntu / Debian：sudo apt install ffmpeg"
fi

python3 -m venv .venv
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements-linux.txt
echo
echo "依赖装好了，运行 ./启动.sh 打开软件。"
