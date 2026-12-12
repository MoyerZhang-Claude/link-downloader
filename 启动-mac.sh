#!/bin/bash
# 源码版启动（macOS）：第一次会编译网盘引擎（需要 Go）；之后直接起界面。
set -euo pipefail
cd "$(dirname "$0")"

PY=".venv/bin/python"
[ -x "$PY" ] || { echo "没有 .venv：先 uv venv --python 3.13 .venv && uv pip install -r requirements.txt"; exit 1; }

GO_BIN=""
command -v go >/dev/null 2>&1 && GO_BIN="$(command -v go)"
[ -z "$GO_BIN" ] && [ -x ".toolchain/go/bin/go" ] && GO_BIN="$PWD/.toolchain/go/bin/go"
if [ ! -x "pan/bin/pan-engine" ] && [ -n "$GO_BIN" ]; then
    ARCH="$(uname -m)"
    if [ "$ARCH" = "x86_64" ]; then GOARCH=amd64; else GOARCH=arm64; fi
    echo "编译网盘引擎..."
    (cd pan && GOOS=darwin GOARCH="$GOARCH" "$GO_BIN" build -tags nowebtorrent,purego_utp -trimpath \
        -ldflags "-s -w" -o bin/pan-engine ./cmd/pan-engine)
fi

exec "$PY" main.py "$@"
