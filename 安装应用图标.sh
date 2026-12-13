#!/usr/bin/env bash
# 把软件装进「应用菜单」：生成图标（多尺寸）+ 桌面条目，只写用户目录，不需要 root。
#   ./安装应用图标.sh            只进应用菜单（推荐）
#   ./安装应用图标.sh --desktop  顺便在桌面也放一个（桌面图标扩展没开的桌面看不到）
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
APPS="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor"
mkdir -p "$APPS"

# 图标：.ico 里最大的一帧（256×256）转成 48/64/128/256 四份；只转小尺寸会糊。
CONVERT=""
if command -v convert >/dev/null 2>&1; then
    CONVERT="convert"
elif command -v magick >/dev/null 2>&1; then
    CONVERT="magick"
fi
if [ -n "$CONVERT" ] && [ -f "$HERE/app/icon.ico" ]; then
    for size in 48 64 128 256; do
        mkdir -p "$ICONS/${size}x${size}/apps"
        $CONVERT "$HERE/app/icon.ico[-1]" -resize "${size}x${size}" -strip \
            "$ICONS/${size}x${size}/apps/link-downloader.png"
    done
    # 有旧缓存时不刷新，新图标要等下一个人动主题才认得到
    command -v gtk-update-icon-cache >/dev/null 2>&1 && \
        gtk-update-icon-cache -f -t "$ICONS" 2>/dev/null || true
else
    echo "提示：没找到 ImageMagick，菜单里会用系统缺省图标。" >&2
fi

sed -e "s|@ROOT@|$HERE|g" "$HERE/链接解析下载器.desktop.in" > "$APPS/link-downloader.desktop"
chmod +x "$APPS/link-downloader.desktop"
update-desktop-database "$APPS" 2>/dev/null || true
echo "应用菜单：$APPS/link-downloader.desktop"

if [ "${1:-}" = "--desktop" ]; then
    for d in "$HOME/桌面" "$HOME/Desktop"; do
        if [ -d "$d" ]; then
            cp "$APPS/link-downloader.desktop" "$d/"
            chmod +x "$d/link-downloader.desktop"
            gio set "$d/link-downloader.desktop" metadata::trusted true 2>/dev/null || true
            echo "桌面图标：$d/link-downloader.desktop"
        fi
    done
fi
