#!/usr/bin/env bash
# 构建 Linux AppImage 安装包：
#   ./tools/build_appimage.sh
#
# 依赖：
#   - .venv（由 uv venv --python 3.13 .venv && uv pip install -r requirements.txt 创建）
#   - Go（支持 GOTOOLCHAIN=auto 自动获取 go.mod 要求版本）
#   - appimagetool（可在 PATH 中，或通过 APPIMAGETOOL=/path/to/appimagetool 指定）
# 可选：
#   - BUNDLE_FFMPEG=1：将系统 ffmpeg / ffprobe 一并打进 AppImage（默认 0，使用系统 PATH 中的 ffmpeg）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON" ]; then
    echo "错误：未找到 $PYTHON，请先创建虚拟环境并安装 requirements.txt" >&2
    exit 1
fi

VERSION="$("$PYTHON" -c "from app import APP_VERSION; print(APP_VERSION)")"
ARCH="$(uname -m)"
APPDIR="$ROOT/build/LinkDownloader.AppDir"
OUT="$ROOT/dist/LinkDownloader-${VERSION}-${ARCH}.AppImage"

echo "==> [1/4] 编译 Go 网盘引擎 (pan-engine)..."
mkdir -p "$ROOT/pan/bin"
(cd "$ROOT/pan" && GOTOOLCHAIN=auto go build -tags nowebtorrent,purego_utp -o bin/pan-engine ./cmd/pan-engine)

echo "==> [2/4] 使用 PyInstaller 构建 LinkDownloader..."
"$PYTHON" -m PyInstaller "$ROOT/build.spec" --noconfirm

echo "==> [3/4] 组装 AppDir: $APPDIR"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp -a "$ROOT/dist/LinkDownloader/." "$APPDIR/usr/bin/"

if [ "${BUNDLE_FFMPEG:-0}" = "1" ]; then
    mkdir -p "$APPDIR/usr/bin/ffmpeg"
    for tool in ffmpeg ffprobe; do
        src="$(command -v "$tool" || true)"
        if [ -n "$src" ]; then
            cp -L "$src" "$APPDIR/usr/bin/ffmpeg/$tool"
            chmod +x "$APPDIR/usr/bin/ffmpeg/$tool"
        fi
    done
fi

ICON_SRC="$ROOT/图标设计/图标_1024.png"
if [ ! -f "$ICON_SRC" ]; then
    ICON_SRC="$ROOT/android/app/src/main/res/mipmap-xxxhdpi/ic_launcher.png"
fi
cp "$ICON_SRC" "$APPDIR/link-downloader.png"
cp "$ICON_SRC" "$APPDIR/usr/share/icons/hicolor/256x256/apps/link-downloader.png"
ln -sf link-downloader.png "$APPDIR/.DirIcon"

cat > "$APPDIR/link-downloader.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=链接解析下载器
GenericName=Link Downloader
Comment=解析并下载视频、图文与网盘分享链接
Exec=LinkDownloader
Icon=link-downloader
Categories=Network;AudioVideo;Utility;
Terminal=false
StartupWMClass=LinkDownloader
EOF
cp "$APPDIR/link-downloader.desktop" "$APPDIR/usr/share/applications/link-downloader.desktop"

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
export PATH="$HERE/usr/bin/ffmpeg:$PATH"
exec "$HERE/usr/bin/LinkDownloader" "$@"
EOF
chmod +x "$APPDIR/AppRun"

echo "==> [4/4] 打包 AppImage..."
TOOL="${APPIMAGETOOL:-$(command -v appimagetool || command -v appimagetool-x86_64.AppImage || true)}"
if [ -z "$TOOL" ]; then
    echo "提示：未检测到 appimagetool，已生成 AppDir：$APPDIR"
    echo "下载 appimagetool 后运行："
    echo "  ARCH=$ARCH appimagetool \"$APPDIR\" \"$OUT\""
    exit 0
fi

mkdir -p "$ROOT/dist"
ARCH="$ARCH" "$TOOL" "$APPDIR" "$OUT"
chmod +x "$OUT"
echo "构建完成：$OUT"
