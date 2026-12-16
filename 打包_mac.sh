#!/bin/bash
# macOS 打包脚本：编译网盘引擎 → PyInstaller 打成 .app → 用 create-dmg 打成 DMG
# 用法：./打包_mac.sh
set -euo pipefail
cd "$(dirname "$0")"

OUT_DIR="dist/链接解析下载器"
APP_NAME="LinkDownloader"
APP_BUNDLE="${APP_NAME}.app"

# 1. 网盘引擎（Go）：每次打包都重新编译；没装 Go 时用已有的 pan/bin/pan-engine
if command -v go >/dev/null 2>&1; then
    echo "编译网盘引擎（Go）..."
    (cd pan && go build -tags nowebtorrent,purego_utp -trimpath -ldflags "-s -w" -o bin/pan-engine ./cmd/pan-engine)
    echo "网盘引擎已编译"
else
    if [ ! -f "pan/bin/pan-engine" ]; then
        echo "没有找到 Go，也没有编译好的网盘引擎 pan/bin/pan-engine：请先安装 Go（https://go.dev/dl/）" >&2
        exit 1
    fi
    echo "没有找到 Go，使用已有的 pan/bin/pan-engine"
fi

# 2. PyInstaller 打包成 .app（不传 --clean，避免清掉 PyInstaller 的缓存）
echo "正在打包，约需 1-2 分钟 ..."
.venv/bin/python -m PyInstaller build_macos.spec --noconfirm

# 3. 把 ffmpeg / ffprobe 复制进 .app（放在 Contents/Frameworks 里，由 app/config.py 的 _MEIPASS 找到）
if [ -d "ffmpeg" ]; then
    cp -f ffmpeg/ffmpeg ffmpeg/ffprobe "dist/${APP_BUNDLE}/Contents/Frameworks/" 2>/dev/null || true
    echo "已复制自带的 ffmpeg"
else
    echo "注意：没有找到本地 ffmpeg 文件夹（Windows 打包专用），应用会改用系统 PATH 里的 ffmpeg（brew install ffmpeg）"
fi

# 4. 版本号（从 app/__init__.py 读）
VER=$(grep -m1 '^APP_VERSION' app/__init__.py | sed -E "s/.*['\"]([^'\"]*)['\"].*/\1/")
echo "版本号：${VER}"

# 5. 生成 DMG（用系统自带 hdiutil；create-dmg 在较新 macOS 上有 grep 兼容性 bug）
DMG_NAME="LinkDownloader-${VER}-macos.dmg"
echo "生成 DMG ..."
rm -f "dist/${DMG_NAME}"
STAGE="$(mktemp -d)"
cp -R "dist/${APP_BUNDLE}" "${STAGE}/"
ln -sf /Applications "${STAGE}/Applications"
hdiutil create -volname "链接解析下载器" -srcfolder "${STAGE}" -ov -format UDZO -size 300m "dist/${DMG_NAME}" 2>&1 | tail -2
rm -rf "${STAGE}"

echo
echo "完成：dist/${DMG_NAME}"
