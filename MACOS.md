# macOS 版

win 版的功能在 macOS 上都保留：视频 / 图文 / 网盘 / Telegram / 磁力种子、多连接下载、B站 登录与弹幕版、字幕、网站登录、
软件更新检查。界面按 macOS 的习惯做了调整（系统红绿灯按钮、侧边栏铺到窗口顶部、⌘ 快捷键、苹方中文字体）。

## 安装

下载 `LinkDownloader-<版本>-macos-arm64.dmg`（Apple 芯片）或 `-macos-x64.dmg`（Intel），打开后把「链接解析下载器」拖进「应用程序」。

程序没有买 Apple 开发者证书（和 Windows 版一样没有签名），App 只做了本地 ad-hoc 签名。从网上下载的 dmg 第一次打开时 macOS 会提示
「无法验证开发者」：先双击一次 App（出现提示后点「完成」），再到「系统设置 → 隐私与安全性」最下面点「仍要打开」；
用 Xcode 打开本项目的 Mac 开发者可以自己用证书重新签名：`codesign --force --deep -s "Developer ID Application: …" dist/LinkDownloader.app`。

数据（设置、历史、登录信息、未完成任务）在 `~/Library/Application Support/VideoDownloader`，删掉 App 不会丢。登录信息
（B站、网站 Cookie、网盘账号、谷歌云盘令牌）用系统钥匙串里的一条随机密钥加密，只有这台 Mac 的当前用户能解开。

## 与 Windows 版不同的地方

| 项目 | Windows | macOS |
| --- | --- | --- |
| 数据目录 | `%APPDATA%\VideoDownloader` | `~/Library/Application Support/VideoDownloader` |
| 登录信息加密 | Windows DPAPI | 系统钥匙串（Keychain）里的随机密钥 + SHA-256 计数器流 + HMAC 认证 |
| 打开文件 / 文件夹 | 资源管理器 | 访达（`open` / `open -R`） |
| 关闭窗口 | 缩小到托盘 | 缩小到菜单栏图标 |
| 默认全局快捷键 | `Ctrl+Alt+D` | `⌘⇧L`（Control / Option 常被输入法占用） |
| 快捷键 | `Ctrl+,` / `Ctrl+K` / `Ctrl+L` / Alt+←→ | 同样的键都能用，另有 `⌘,` / `⌘K` / `⌘L` / `⌘[` `⌘]` |
| 网站登录（内置浏览器） | 自动找 Edge / Chrome | 需要电脑上装了 Edge / Chrome / Brave / Chromium（Safari 不支持调试协议）；没装的话用 cookies.txt 导入 |
| 软件内更新 | 下载 exe 静默安装 | 「去下载页」下载 dmg（macOS 的更新走 dmg 覆盖安装） |
| 网盘引擎 | `pan-engine.exe` | `pan-engine`（同一个 Go 源码编译） |
| ffmpeg | 程序目录自带 | 程序目录自带（静态链接的 arm64 版本）；也可以用 `brew install ffmpeg` |

## 在 macOS 上开发和打包

需要 Xcode 命令行工具、Python 3.13（python.org 的 `python3.13`，或者用 uv 装一个）和 Go 1.24 以上（`pan/go.mod` 写了 `toolchain`，装了 Go 之后会自动下载对应版本）。

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r mac_requirements.txt fonttools pillow
.venv/bin/python tools/test_mac.py          # 各平台差异点的自检：加密、快捷键、单实例、子进程清理
.venv/bin/python main.py                    # 源码运行
GO=/path/to/go ./scripts/build_macos.sh     # 编译网盘引擎 + 图标 + PyInstaller（输出 dist/LinkDownloader.app）
./scripts/make_dmg.sh                       # 生成 dist/LinkDownloader-<版本>-macos-<架构>.dmg
```

和 Windows 不一样的地方，打包前留意：

- **Python 用 3.13，PySide6 固定 6.11**：本机的 Python 3.14 上 Qt 6.11 / 6.12 的 cocoa 平台插件时好时坏（同一个 venv 有时能加载、有时直接被系统拒绝），换 3.13 后一直正常。
- 另外要装 `pyobjc-framework-Cocoa`（透明标题栏、系统提示音）和 `truststore`（HTTPS 证书用系统钥匙串里的，python.org 的 Python 默认没有 CA 证书，下载 Deno / 内核更新会报 `CERTIFICATE_VERIFY_FAILED`）。
- 项目放在 iCloud 云盘 / File Provider 目录里时，系统会给里面的文件夹加扩展属性，`codesign` 会拒绝签名；`build_macos.sh` 在签名前会清掉并重试，实在不行就把项目拷到「下载」等本地目录再打包。
- `ffmpeg/` 里的 ffmpeg / ffprobe 是静态链接的 arm64 版本（只有系统库依赖）：发布时 Intel 版要用 x64 的静态版本替换并换 `build_macos.spec` 里的 `target_arch`。

发布时上传 `LinkDownloader-<版本>-macos-arm64.dmg` / `LinkDownloader-<版本>-macos-x64.dmg`：文件名规则和 Windows 一致，
软件检查更新时只认自己平台的安装包（`app/app_update.py`）；macOS 上新版提示在「去下载页」里下载 dmg，不自动安装。

## 已在本机验证的内容

- 解析 / 下载：YouTube（多连接下载、封面写进文件、字幕）、B站（清晰度列表）都跑通；
- 网盘引擎：BT 种子（打开 .torrent、列文件、下载、多连接）跑通；网盘（百度 / 夸克 / 123 / Mega）需要账号扫码登录后才能验证；
- Telegram：频道链接能识别、进入登录卡片；登录要手机号 + 验证码，桌面版还需要 my.telegram.org 的 API 凭据（和 Windows 版一样）；
- 打包后的 App：`--selftest` 能找到自带的 ffmpeg / 网盘引擎，解析正常；
- 全局快捷键、单实例、登录信息加密、退出时结束子进程：`tools/test_mac.py` 全部通过。
