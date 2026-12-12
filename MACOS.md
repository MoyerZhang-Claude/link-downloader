# macOS 移植说明

> 背景：上游 README 写明目前只维护 Windows 和 Android，macOS 的 PR 默认不合并。这份改动在**本机 macOS
> （Apple Silicon，macOS 27.3）**上实测通过，做法是「平台差异全部收进平台层」，Windows / Android 的行为不变，
> 方便维护者评估，也方便以后同步上游。

## 一、现在能做什么

| 能力 | 状态 | 说明 |
|---|---|---|
| 界面 / 主题 / 深浅色跟随系统 | ✅ | 原生标题栏、苹方字体、菜单栏应用菜单、Dock 图标 |
| 视频解析下载（B站 / YouTube / X / 抖音 / 快手…） | ✅ | yt-dlp 跑通；ffmpeg 用系统装的（homebrew） |
| 下载后合并 / 弹幕版 / 封面 | ✅ | 需要 ffmpeg、ffprobe（自动找 PATH 或程序目录里的） |
| 登录信息加密 | ✅ | 系统**钥匙串**（Keychain）保管，不再是明文 |
| 单实例 | ✅ | 第二次启动会把已有窗口叫到前面，然后自己退出 |
| 退出时收拾子进程 | ✅ | ffmpeg / 浏览器 / 网盘引擎跟着一起退出（进程组） |
| 内置浏览器（网站登录 / 资源嗅探 / Cookie 刷新） | ✅ | 用本机 Chrome / Edge，自动探测 `/Applications` |
| 网盘 / BT / 磁力 | ✅ | Go 引擎已交叉编译为 darwin 版本 |
| 全局快捷键 | ✅ | Carbon `RegisterEventHotKey`，默认 ⌃⌥D |
| 系统通知 | ✅ | 走通知中心（`osascript`） |
| 软件自更新（下载安装包） | ❌ 有意关闭 | 上游没发 macOS 包；只在发现新版时提示，不提供「下载并安装」 |
| 签名公证 | ⚠️ ad-hoc | 自己用可以；发给别人需要 Developer ID + 公证 |

实测记录（`python main.py --selftest`）：

```
ffmpeg: /opt/homebrew/bin
js runtimes: {'node': {}}
browser: Chrome ok, 0 cookies
secure store: ok          ← 原来是 FAIL（明文）
yt-dlp: 2026.11.23
```

## 二、怎么跑

### 源码版

```bash
uv venv --python 3.13 .venv
uv pip install -r requirements.txt requests

./启动-mac.sh          # 第一次会编译网盘引擎（需要 Go）
```

只跑自检（不打开界面，最适合排查打包问题）：

```bash
.venv/bin/python main.py --selftest /tmp/st.txt "https://www.bilibili.com/video/BV..."
cat /tmp/st.txt
```

### 打包成 .app

```bash
./打包-mac.sh          # 网盘引擎 → icon.icns → PyInstaller → ad-hoc 签名
open "dist/链接解析下载器.app"
```

产物：`dist/链接解析下载器.app`（内含 `pan-engine`、自带字体；ffmpeg 用系统的）。

> 打包版从 Finder 启动时 `PATH` 只有 `/usr/bin:/bin:/usr/sbin:/sbin`，
> 所以 `app/sysplat.py` 启动时会把 `/opt/homebrew/bin`、`/usr/local/bin` 补进 PATH，
> 否则 homebrew 装的 ffmpeg / node / deno 都找不到。

### 需要的东西

| 依赖 | 用途 | 装法 |
|---|---|---|
| ffmpeg + ffprobe | 合并音视频、弹幕版、封面 | `brew install ffmpeg` |
| Go 1.27+ | 编译网盘引擎（只有打包 / 第一次运行源码版需要） | `brew install go`，或放一份到 `.toolchain/go` |
| Deno 或 Node | YouTube 的 JS 校验 | `brew install deno`（不装也能用，只是 YouTube 清晰度可能不全） |
| Chrome 或 Edge | 网站登录、Cookie 刷新、资源嗅探 | 装一个浏览器即可，程序自己找 |

## 三、改了哪些（按文件）

新增：

| 文件 | 作用 |
|---|---|
| `app/sysplat.py` | **平台层**：程序名（`ffmpeg`/`ffmpeg.exe`）、数据目录、打开文件/访达显示、回收站、通知、快捷键文字、PATH 补全、进程树结束 |
| `app/keychain_mac.py` | 用 `/usr/bin/security` 把登录信息存进钥匙串（按文件分条，大文件分块） |
| `pan/internal/account/protect_darwin.go` | 网盘账号加密：钥匙串里存主密钥 + AES-256-GCM（Go 标准库，无 cgo） |
| `build_macos.spec` | PyInstaller 的 macOS 配置（`.app` + `icon.icns` + `pan-engine`） |
| `打包-mac.sh` / `启动-mac.sh` | 打包 / 启动脚本 |

改动（都尽量收敛成「平台分支」，不碰业务逻辑）：

| 文件 | 改了什么 |
|---|---|
| `config.py` | 数据目录 → `~/Library/Application Support/VideoDownloader`；`ffmpeg_dir()` 允许用系统 PATH |
| `secure_store.py` | 后端接口加「标识」（按文件分条）；macOS 自动接钥匙串；`VDSK` 标记 |
| `single_instance.py` | macOS/Linux：`flock` + 本地 TCP 唤醒（原来在非 Windows 上完全失效） |
| `proc_job.py` | macOS/Linux：`start_new_session` + 退出时结束整个进程组 |
| `browser.py` | 探测 `/Applications` 里的 Chrome/Edge/Brave/Chromium/Vivaldi；`pgrep -f` 查进程；`SIGTERM → SIGKILL` 关闭 |
| `hotkey.py` | macOS：Carbon `RegisterEventHotKey`；`Ctrl/Alt/Win` 映射到 `⌃/⌥/⌘` |
| `theme.py` | 中文黑体 → 苹方（`PingFang SC`）；等宽 → Menlo；英文兜底 → Helvetica Neue |
| `gui.py` | 应用菜单（关于/设置/退出）、菜单栏图标用单色模板图、通知走通知中心、⌘[ / ⌘] 导航、Dock 点击回到窗口、`Ctrl+…` 提示文字按平台显示 |
| `settings_dialog.py` | 快捷键输入框的举例 / 报错文字按平台显示 |
| `runtime_update.py` | Deno 下载支持 `deno-*-apple-darwin.zip`、可执行文件无后缀 |
| `pan.py` | 引擎文件名 `pan-engine`（macOS 无 `.exe`） |
| `app_update.py` | 新增 `macos` 平台（上游没发 macOS 包 → 不会提示装 Windows 安装包） |
| `core.py` / `danmaku.py` | `ffmpeg.exe` / `ffprobe.exe` → 平台无关 |
| `gdrive.py` | 回收站走 `sysplat.trash_path`（NSFileManager，能找到废纸篓）；令牌解密带上文件标识 |
| 20 处 `os.startfile` / `explorer /select` | → `sysplat.open_path` / `reveal_path`（`open` / `open -R`） |

## 四、键盘对照（设置 → 后台与快捷键）

设置里仍然写 Windows 的写法（`Ctrl+Alt+D`），程序按平台解释：

| 设置里写的 | Windows | macOS |
|---|---|---|
| `Ctrl+K`（搜索） | Ctrl+K | **⌘K** |
| `Ctrl+L`（新解析） | Ctrl+L | **⌘L** |
| `Ctrl+,`（设置） | Ctrl+, | **⌘,** |
| `Ctrl+Q`（退出） | Ctrl+Q | **⌘Q** |
| `Ctrl+M`（最小化） | Ctrl+M | **⌘M** |
| `Alt+←` / `Alt+→`（前进后退） | Alt+方向键 | **⌘[** / **⌘]** |
| `Ctrl+Alt+D`（全局快捷键） | Ctrl+Alt+D | **⌃⌥D**（Control+Option，不动用 Command，避免和系统快捷键打架） |

> Qt 在 macOS 上会把 `QKeySequence("Ctrl+X")` 自动解释成 ⌘X，所以应用内快捷键不用改字符串；
> 只有「显示给用户看的文字」和「全局快捷键」需要按平台换算（`sysplat.key_label` / `hotkey_label`）。

## 五、已知限制 / 下一步

1. **未签名**：`打包-mac.sh` 只做 ad-hoc 签名。第一次打开如果提示「已损坏 / 无法验证」，
   右键 → 打开，或者 `xattr -dr com.apple.quarantine "dist/链接解析下载器.app"`。
   要发布得用 Developer ID 签名 + `notarytool` 公证（需要 Apple 开发者账号）。
2. **钥匙串第一次读写**可能弹一次「允许访问钥匙串」，点「始终允许」。
3. **内置浏览器登录流程**在本机验证了「探测 + 启动 + 读 Cookie」，但 B站 / YouTube 的完整登录链路还没逐个点过（需要真实账号）。
4. **Intel Mac**：PySide6 的 wheel 是 universal2，但 Go 引擎和 `.app` 是按本机架构（arm64）构建的；
   要出 Intel 版得在 Intel 机器上 `GOARCH=amd64` 重新打包。
5. **自更新**没做：macOS 上替换运行中的 `.app` 还涉及签名 / quarantine，成本明显高于收益，先关掉。
6. 上游同步：平台差异都收在 `sysplat.py` / `keychain_mac.py` / `proc_job.py` / `browser.py` / `hotkey.py` 这几个文件里，
   `gui.py` 只加了菜单栏和几处提示文字，冲突面很小。

## 六、排查

```bash
# 日志（界面左下角「设置」→「查看日志」也是这个文件）
tail -f "~/Library/Application Support/VideoDownloader/logs/app.log"

# 数据目录
ls "~/Library/Application Support/VideoDownloader"

# 自检（ffmpeg / 浏览器 / 凭据加密 / 内核版本）
.venv/bin/python main.py --selftest /tmp/st.txt "<任意链接>"

# 钥匙串里存了什么（不显示内容时把 -w 去掉）
security find-generic-password -s VideoDownloader.App -a "$(printf '%s' '<文件路径>' | shasum -a 256 | xxd -r -p | base64 | tr '+/' '-_' | tr -d '=' | cut -c1-43).n" -w
```

清掉本程序在钥匙串里存的所有条目（重装 / 换账号时用）：

```bash
for a in $(security dump-keychain 2>/dev/null | grep -A1 '"svce"<blob>="VideoDownloader.App"' | grep '"acct"' | sed 's/.*<blob>="\([^"]*\)".*/\1/'); do
  security delete-generic-password -s VideoDownloader.App -a "$a" >/dev/null 2>&1
done
```
