#!/bin/bash
# 源码版启动脚本（macOS / Linux）。第一次运行时会建好虚拟环境、装依赖、编译网盘引擎。
# 用法：
#   ./启动.command           直接启动（双击「启动.command」也行）
#   ./启动.command --setup   只准备环境，不启动
set -e
cd "$(dirname "$0")"

PY=${PYTHON:-python3}
VENV=.venv
PYEXE="$VENV/bin/python"

if [ ! -x "$PYEXE" ]; then
    echo "==> 建虚拟环境（$PY）"
    "$PY" -m venv "$VENV"
    "$PYEXE" -m pip install --upgrade pip
fi

if [ ! -f "$VENV/.deps-installed" ] || [ requirements.txt -nt "$VENV/.deps-installed" ]; then
    echo "==> 安装依赖（大约 2~5 分钟）"
    "$PYEXE" -m pip install -r requirements.txt
    touch "$VENV/.deps-installed"
fi

if [ ! -x pan/bin/pan-engine ]; then
    GO=$(command -v go || true)
    [ -x "$HOME/.local/go/bin/go" ] && GO="$HOME/.local/go/bin/go"
    if [ -n "$GO" ]; then
        echo "==> 编译网盘引擎（Go）"
        (cd pan && "$GO" build -tags nowebtorrent,purego_utp -trimpath -ldflags "-s -w" -o bin/pan-engine ./cmd/pan-engine)
    else
        echo "==> 没有找到 Go，跳过网盘引擎编译（百度网盘 / 夸克 / 123 / Mega / BT / Telegram 暂时用不了）"
        echo "   装好 Go 后重新运行本脚本即可：https://go.dev/dl/"
    fi
fi

if [ "$1" = "--setup" ]; then
    echo "==> 环境准备完成"
    exit 0
fi

exec "$PYEXE" main.py "$@"
