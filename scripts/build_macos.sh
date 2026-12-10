#!/bin/zsh
# 在 macOS 上打包成 LinkDownloader.app（需要 Xcode 命令行工具、Go，以及项目里的 .venv）
#   1. 编译网盘引擎 pan/bin/pan-engine（Go）
#   2. 生成 app/icon.icns
#   3. PyInstaller 打包：dist/LinkDownloader.app
# 跑完可以用 scripts/make_dmg.sh 生成 dmg。
set -euo pipefail
cd "$(dirname "$0")/.."

GO="${GO:-$(command -v go || true)}"
if [[ -z "$GO" ]]; then
  # 下载的 Go 放在 work/go 里时也能用（见 README「在 macOS 上开发和打包」）
  GO="$(cd .. 2>/dev/null && ls -d go/go/bin/go 2>/dev/null || true)"
fi
if [[ -z "$GO" ]]; then
  echo "没有找到 go：先安装 Go（brew install go 或者从 go.dev 下载）" >&2
  exit 1
fi

echo "== 编译网盘引擎"
(cd pan && GOTOOLCHAIN=auto "$GO" build -trimpath -ldflags "-s -w" -o bin/pan-engine ./cmd/pan-engine)

echo "== 生成图标"
# 图标已经有的话就用现成的（个别 macOS 的隐私设置会拦下不停开窗口的 Qt 进程）
for i in 1 2 3; do
  .venv/bin/python assets/macos/make_icns.py && break
  echo "图标生成失败，重试（$i/3）…"
  sleep 2
done
[[ -f app/icon.icns ]] || { echo "没有 app/icon.icns" >&2; exit 1; }

echo "== 检查随程序发布的组件"
for f in ffmpeg/ffmpeg ffmpeg/ffprobe; do
  [[ -x "$f" ]] || { echo "缺少 $f（静态版 ffmpeg，见 README）" >&2; exit 1; }
done

echo "== PyInstaller"
.venv/bin/python -m PyInstaller build_macos.spec --noconfirm

echo "== 签名（本地 ad-hoc；发布时换成 Developer ID 签名 + 公证）"
# 代码里有扩展属性（FinderInfo、iCloud 同步的 fileprovider…）时 codesign 会拒绝签名。
# iCloud 目录里属性会边清边加回来：清一遍、签一次，最多试 5 次
signed=0
for i in 1 2 3 4 5; do
  /usr/bin/xattr -cr dist/LinkDownloader.app 2>/dev/null || true
  if /usr/bin/codesign --force --deep --sign - dist/LinkDownloader.app >/dev/null 2>&1; then signed=1; break; fi
  sleep 1
done
if [[ $signed -ne 1 ]]; then
  echo "签名失败：项目可能在 iCloud 云盘里（扩展属性会被系统加回来）。建议把项目拷到「下载」等本地目录后再打包。" >&2
  exit 1
fi
/usr/bin/codesign --verify --deep --strict dist/LinkDownloader.app && echo "签名校验通过"

echo "完成：dist/LinkDownloader.app"
