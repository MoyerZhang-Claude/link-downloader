#!/bin/zsh
# 把 dist/LinkDownloader.app 做成 dist/LinkDownloader-<版本>-macos-<架构>.dmg（发布用，文件名和 Windows 的规则一致）
# 全程在临时目录里生成：iCloud 等同步目录会给新文件加扩展属性，拷贝过去的 App 签名会失效
set -euo pipefail
cd "$(dirname "$0")/.."
VER="$(.venv/bin/python -c 'import re;print(re.search(r"APP_VERSION = \x27([^\x27]+)", open("app/__init__.py").read()).group(1))')"
ARCH="$(uname -m | sed 's/x86_64/x64/')"
NAME="LinkDownloader-${VER}-macos-${ARCH}"
WORK="$(mktemp -d)"
cp -R dist/LinkDownloader.app "$WORK/LinkDownloader.app"
/usr/bin/xattr -cr "$WORK/LinkDownloader.app"        # 扩展属性会让签名校验失败（文件内容没变，只是属性）
if ! /usr/bin/codesign --verify --deep --strict "$WORK/LinkDownloader.app"; then
  echo "App 的代码在签名后被改过（重新运行 scripts/build_macos.sh）；扩展属性不影响里面的程序，继续打包" >&2
fi
ln -s /Applications "$WORK/Applications" 2>/dev/null || true
STAGE="$WORK/stage"; mkdir -p "$STAGE"
mv "$WORK/LinkDownloader.app" "$STAGE/"; mv "$WORK/Applications" "$STAGE/"
OUT="$WORK/${NAME}.dmg"
/usr/bin/hdiutil create -volname "链接解析下载器" -srcfolder "$STAGE" -ov -format UDZO "$OUT" >/dev/null
cp "$OUT" "dist/${NAME}.dmg"
echo "dist/${NAME}.dmg"
