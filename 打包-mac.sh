#!/bin/bash
# macOS 打包：网盘引擎（Go）→ 图标（icns）→ PyInstaller → dist/链接解析下载器.app
#
# 用法：./打包-mac.sh
# 需要：Go（brew install go，或项目里的 .toolchain/go）、.venv 里的依赖（uv pip install -r requirements.txt）
set -euo pipefail
cd "$(dirname "$0")"

PY=".venv/bin/python"
[ -x "$PY" ] || { echo "没有 .venv：先 uv venv --python 3.13 .venv && uv pip install -r requirements.txt"; exit 1; }

# ---------------------------------------------------------------- 1. 网盘引擎
GO_BIN=""
if command -v go >/dev/null 2>&1; then
    GO_BIN="$(command -v go)"
elif [ -x ".toolchain/go/bin/go" ]; then
    GO_BIN="$PWD/.toolchain/go/bin/go"
fi
if [ -n "$GO_BIN" ]; then
    ARCH="$(uname -m)"
    if [ "$ARCH" = "x86_64" ]; then GOARCH=amd64; else GOARCH=arm64; fi
    echo "编译网盘引擎（darwin/${GOARCH}）..."
    (cd pan && GOOS=darwin GOARCH="$GOARCH" "$GO_BIN" build -tags nowebtorrent,purego_utp -trimpath \
        -ldflags "-s -w" -o bin/pan-engine ./cmd/pan-engine)
    echo "网盘引擎：pan/bin/pan-engine"
else
    echo "没有找到 Go：跳过网盘引擎（网盘 / BT 功能会不可用）。装一个：brew install go"
fi

# ---------------------------------------------------------------- 2. 图标 icns
SRC="图标设计/星芒落点/图标_1024.png"
if [ -f "$SRC" ]; then
    ICONSET="build/icon.iconset"
    rm -rf "$ICONSET"; mkdir -p "$ICONSET"
    for s in 16 32 128 256 512; do
        sips -z "$s" "$s" "$SRC" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
        d=$((s * 2))
        sips -z "$d" "$d" "$SRC" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
    done
    iconutil -c icns "$ICONSET" -o build/icon.icns
    cp build/icon.icns app/icon.icns
    echo "图标：app/icon.icns"
fi

# ---------------------------------------------------------------- 3. 打包
echo "正在打包，约需 1-3 分钟 ..."
"$PY" -m PyInstaller build_macos.spec --noconfirm --clean

APP="dist/链接解析下载器.app"
if [ -d "$APP" ]; then
    # 本地 ad-hoc 签名：不签的话 Apple Silicon 会直接拒绝运行（自己用够了；发给别人要 Developer ID + 公证）
    codesign --force --deep --sign - "$APP" 2>/dev/null && echo "已做本地签名（ad-hoc）" || true
    echo
    echo "打包完成：$APP"
    echo "双击运行，或：open '$APP'"
else
    echo "打包失败：没有生成 $APP"
    exit 1
fi
