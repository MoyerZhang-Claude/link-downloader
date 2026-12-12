# link-downloader（链接解析下载器）macOS 可移植性评估

> **状态（2026-12-12 更新）：本报告里的移植工作已经做完**，见 [MACOS.md](MACOS.md)。
> 凭据加密、单实例、子进程回收、内置浏览器、⌘ 键位、`.app` 打包都已落地并通过自检。
> 这份评估保留下来，作为「为什么这么改」的依据。

- 评估对象：`MoyerZhang-Claude/link-downloader`（GPL-3.0，py 26.6k 行 / go 99 文件 / Kotlin 26 文件）
- 评估机器：macOS 27.3 (26C5056a)，Apple Silicon arm64
- 评估方式：**实机跑过**（不只是读代码）：装依赖 → 跑仓库自带测试 → 启动 GUI → 截图 → 跑内置 selftest
- 结论日期：2026-12-12

---

## 一、结论先说

| 维度 | 判断 |
|---|---|
| **能不能在 Mac 上跑起来** | **能**。源码版直接跑起来了，窗口正常、中文正常、UI 完整，44 项离线核心测试全过 |
| **能不能当日常软件用** | **不能，差一个移植层**。凭据会落明文、无单实例、内置浏览器（登录/嗅探/Cookie 刷新）全废、网盘引擎缺失 |
| **改造成本（MVP）** | 约 **8–12 人日**（能下载、能登录、单实例、凭据加密、打出 .app） |
| **改造成本（可发布）** | 约 **13–20 人日**（+通知、热键、更新、签名公证、CI、图标字体细节） |
| **上游是否接收 PR** | **明确拒绝**。README:467–470 写明「macOS、iOS 和 Linux 不在开发计划，相关 PR 不会被合并」→ 只能 **fork 自维护** |
| **最大风险** | 代码把「非 Windows」当作「安卓」用（`os.name != 'nt'` 的分支是给安卓写的），macOS 会悄悄落进安卓语义：**不报错，但功能静默降级**（明文存密码、无单实例） |
| **总体建议** | 值得 fork，但**必须先做平台抽象层**再动手，否则每次同步上游都是硬冲突 |

一句话：**这软件的 GUI 意外地好移植（作者为了出安卓版早就写了非 Windows 兜底），但它把「非 Windows」当成「安卓」，Mac 会走进安卓的降级分支——能用，但用得不安全。**

---

## 二、实机验证结果

### 2.1 环境与依赖（全部装成功）

```bash
uv venv --python 3.13 .venv
uv pip install -r requirements.txt      # 20 个包全部解析成功
```

| 组件 | 结果 |
|---|---|
| PySide6-Essentials 6.12.0 | ✅ 有 macOS wheel，且是 **universal2（x86_64 + arm64）** → Intel Mac 也能用 |
| curl_cffi 0.16.3 / yt-dlp 2026.11.23 / segno / pyinstaller 6.22.3 | ✅ |
| 系统 ffmpeg 9.0.2（homebrew） | ✅ 有，但**程序不认**（见 3.1） |

### 2.2 静态检查与仓库自带测试

| 检查 | 命令 | 结果 |
|---|---|---|
| 语法编译 | `python -m compileall -q app main.py tools` | ✅ 0 错误 |
| 离线核心回归（CI 只在 win/ubuntu 跑） | `python tools/test_core_offline.py` | ✅ **44 tests OK**（1 skip，27s） |
| 更新逻辑测试 | `python tools/test_app_update.py` | ✅ 19 tests OK |
| 52 个 `app/*.py` 逐个 import | 子进程逐个 `import app.<mod>` | ✅ **52/52 全部成功**（`ctypes.wintypes` 在 macOS 上可导入，模块级无硬崩） |

### 2.3 真机启动（关键证据）

```bash
HOME=$PWD/.hometest QT_QPA_PLATFORM=offscreen timeout 40 .venv/bin/python main.py
```

- ✅ 进程存活到 timeout（exit 124），不是崩溃
- ✅ 窗口、侧边栏、页签全部构建完成，`history.db` 正常落在数据目录
- ✅ UI 渲染截图见 `macos-ui-offscreen.png`（1280×860，中文、图标、主题、毛玻璃层次都正常）

实际日志（`~/VideoDownloader/logs/app.log`）里的三条警告，正好代表三个缺口：

```
WARNING 全局快捷键 Ctrl+Alt+D 注册失败（可能被其它程序占用），可在设置里换一个   ← 其实是 macOS 不支持 RegisterHotKey
WARNING 找不到网盘解析组件：.../pan/bin/pan-engine.exe                        ← 网盘/BT/磁力 全不可用
ERROR   网盘：找不到网盘解析组件：...                                          ← 同上
INFO    解析内核有新版本 2026.12.6（当前 2026.11.23）                          ← 网络与更新检查正常
```

### 2.4 内置 selftest（`main.py --selftest`）

```
ffmpeg: None                                  ← ❌ 明明有 /opt/homebrew/bin/ffmpeg，程序只找 ffmpeg.exe
js runtimes: {'node': {}}                     ← ✅ 找到 node（本机 nvm v24.18.1）
browser: 没有找到 Edge / Chrome               ← ❌ 本机有 /Applications/Google Chrome.app，探测失败
secure store: FAIL                            ← ❌❌ 凭据是明文落盘（最严重）
yt-dlp: 2026.11.23                            ← ✅
FAIL <youtube url> | YouTube 暂时拦截了当前网络  ← 网络风控，与本移植无关
```

---

## 三、逐子系统评估

图例：✅ 直接可用 ｜ ⚠️ 能跑但降级 ｜ ❌ 必须重写/新增

### 3.1 运行时与打包

| 项 | 状态 | 证据 | 要做的事 |
|---|---|---|---|
| GUI（PySide6） | ✅ | 已实跑 | 无 |
| 字体 | ⚠️ | `theme.py:105` `SANS = 'Microsoft YaHei UI'`；启动报 `missing font family` | 改成 `PingFang SC`，字体栈按平台选 |
| ffmpeg 探测 | ❌ | `config.py:223` 只认 `ffmpeg.exe`；`core.py:1654`、`danmaku.py:267,273` 硬编码 `ffmpeg.exe`/`ffprobe.exe` | 抽 `exe(name)` 帮助函数；允许 homebrew PATH |
| ffmpeg 分发 | ❌ | `build.spec` 里没有 ffmpeg 目录 | 打包 arm64/universal ffmpeg+ffprobe 进 `Resources/`（约 +90MB） |
| Deno 下载 | ❌ | `runtime_update.py:43-44` 硬编码 `deno-{arch}-pc-windows-msvc.zip`，`:49` `supported()` 只在 nt 为真 | 改 `pc-apple-darwin.zip`，或干脆让 yt-dlp 用 PATH 里的 node/deno |
| 内核热更新（yt-dlp wheel） | ✅ | `core_update.py` 只取 `py3-none-any.whl`、按 PyPI sha256 校验 | 无 —— **这是全项目最干净的一段，纯 Python 跨平台** |
| PyInstaller 打包 | ❌ | `build.spec`：`icon.ico`、`pan-engine.exe`、`COLLECT(name='...')` 产出 Windows 目录版 | 改 `.app` bundle：`BUNDLE`、`icon.icns`、`Info.plist`、`LSMinimumSystemVersion`、`NSHighResolutionCapable` |
| 构建脚本 | ❌ | `启动.bat`/`打包.bat`/`编译网盘引擎.bat`/`installer.iss` | 重写为 `Makefile`/`build.sh` + PyInstaller `.spec` |
| 签名/公证 | ❌ 新增 | 无 | Developer ID + notarytool（$99/年）；否则 Gatekeeper 首启拦截，需 `xattr -d com.apple.quarantine` 教育用户 |

### 3.2 平台能力层（`app/*.py` 里的 Windows 单点）

| 模块 | 状态 | 现状 | macOS 方案 | 估算 |
|---|---|---|---|---|
| `secure_store.py` | ❌ **P0** | DPAPI（`ctypes.windll.crypt32`，:36）；非 nt 走 `MAGIC_PLAIN` 明文（:69） | Keychain：`security add-generic-password` 或 ctypes 调 `Security.framework`（`SecItemAdd`）；照抄安卓 `set_backend()` 接口即可 | 1.5d |
| `pan` 引擎账号加密 | ❌ **P0** | `pan/internal/account/protect_other.go` 非 Windows = 明文 `plain{}` | 新增 `protect_darwin.go` 调 Security.framework，与 Python 侧共用同一 Keychain 服务名 | 0.5d |
| `single_instance.py` | ❌ **P0** | `:15,33` 非 win32 直接 `return` → **完全无效** | `QLocalServer/QLocalSocket`（Qt 原生、跨平台，顺带把「唤醒已有窗口」也解决） | 1d |
| `proc_job.py` | ⚠️ | `:51` 非 win32 返回 False → 子进程不随主程序退出 | `start_new_session=True` + `atexit`/`SIGTERM` 时 `os.killpg`；或 `setrlimit` 不管用，只能进程组 | 0.5d |
| `browser.py` | ❌ **P1** | 注册表找浏览器（:35-41）、`Program Files` 路径（:52-55）、`taskkill`、PowerShell `Get-CimInstance`（:258）、`CREATE_NO_WINDOW` | 探测 `/Applications/{Google Chrome,Microsoft Edge,Chromium,Brave}.app/Contents/MacOS/*`；进程查询用 `ps -axo pid,command`；关闭用 `SIGTERM`→`SIGKILL` | 2.5d |
| `hotkey.py` | ⚠️ 可选 | `RegisterHotKey`（:70） | Carbon `RegisterEventHotKey`（无需辅助功能权限）或直接放弃、改用菜单栏/Dock 菜单 | 0.5d |
| `titlebar.py` | ✅ 自动退化 | `enabled = sys.platform == 'win32'`（:134）→ 不接管 | 保留 macOS 原生红绿灯即可（不建议自绘，macOS 用户预期不同） | 0 |
| `ui.py` 深色标题栏 | ✅ 自动退化 | `DwmSetWindowAttribute`（:1779）有 `sys.platform != 'win32'` 守卫（:1784,1797） | 无需处理 | 0 |
| `gdrive.to_recycle_bin` | ⚠️ | `SHFileOperationW`（:159），非 nt 返回 False（=不删，保守安全） | `NSFileManager.trashItemAtURL` 或 `Qt.QFile.moveToTrash()` | 0.2d |
| `os.startfile` ×22 / `explorer` ×7 | ❌ | 打开文件/目录/浏览器 | `subprocess.run(['open', ...])`；「在 Finder 中显示」用 `open -R` | 0.5d |
| 通知 | ⚠️ 需实测 | `QSystemTrayIcon.showMessage`（`gui.py:3491`） | macOS 上不可靠；用 `UserNotifications`（pyobjc）或 `rumps` | 1d |
| 提示音 | ✅ | `winsound` 在 try/except 里，回退 `QApplication.beep()`（`gui.py:3017`） | 无 | 0 |
| 数据目录 | ❌ | `config.py:16` `%APPDATA%\VideoDownloader` | `~/Library/Application Support/VideoDownloader`；注意 `config.py` 顶层就 `makedirs`，路径一改要兼容旧迁移逻辑 | 0.5d |
| 更新（软件本体） | ❌ | `app_update.py` 只匹配 `-windows-setup.exe`；`update_ui.py:67` 找 `unins000.exe`、`:97` 跑 NSIS 静默安装 | 禁用，或改「下载 zip → 校验 → 替换 .app」（自更新在 macOS 上还要处理签名与 quarantine） | 1–1.5d |
| 快捷键 | ⚠️ UX | 6 处 `'Ctrl+...'` 字面量 + 5 个 `QShortcut` | `Ctrl` → `Meta`(⌘)；`QKeySequence.StandardKey` 自动适配更好 | 0.5d |
| 菜单栏 | ⚠️ UX | 无 `QMenuBar` | macOS 全局菜单需要「关于/设置/退出」，否则菜单里只有 Python 默认项 | 0.5d |
| 托盘 | ⚠️ | `QSystemTrayIcon` | 菜单栏图标要用 **template image**（单色 PNG，随深浅色自动反色），否则亮色主题下糊 | 0.3d |

### 3.3 网盘引擎（Go）

| 项 | 状态 | 说明 |
|---|---|---|
| 交叉编译 | ✅ 预期可行 | 三个 Windows-only 文件都有 `!windows` 回退：`lock_other.go`（无锁）、`sparse_other.go`（不处理稀疏，APFS 本身稀疏）、`protect_other.go`（**明文，见 3.2**）；`go.mod` 无 windows-only 依赖（`x/sys` 是跨平台的）。CI 已在 ubuntu 上跑 `go vet`/`go test`，说明非 Windows 分支本身是通的 |
| 依赖体量 | ⚠️ | `gotd/td`（Telegram）+ `anacrolix/torrent`（BT）+ `modernc/sqlite`，纯 Go 无 cgo → **交叉编译到 darwin/arm64 应该一把过**，但仍需实机 `go build -tags nowebtorrent,purego_utp` 验证 |
| 调用点 | ❌ | `pan.py:76-77` 打包版找 `pan-engine.exe`、源码版找 `pan/bin/pan-engine.exe` | 改成无后缀名 `/ pan/bin/pan-engine` |
| 加密 | ❌ **P0** | 同 3.2，非 Windows 明文保存网盘账号 | 新增 darwin 实现 |

> 注：本机没装 Go，这部分我**没能实跑**，只能从 build tag 和 CI 推断「大概率一把过」。装一个 Go（`brew install go`）就能立刻验证，约 5 分钟。

---

## 四、三个必须先解决的问题（按严重度）

### 1. 凭据明文（安全硬伤）⭐⭐⭐
`secure_store.protect()` 在非 Windows 上返回 `MAGIC_PLAIN + 明文`（`secure_store.py:69`），selftest 已证实（`secure store: FAIL`）。受影响：**B站 Cookie、网盘账号（百度/夸克/123/Mega）、Google Drive refresh token、Telegram session**。
macOS 用户看不到任何提示，文件就在 `~/VideoDownloader/cookies/*.bin` 里躺着。
→ 接 Keychain，Go 侧同步。**这是「能不能发布」的分水岭。**

### 2. 「非 Windows」被当成「安卓」⭐⭐⭐
全项目 `os.name != 'nt'` / `sys.platform != 'win32'` 的分支，语义是「安卓（或者开发机）」：
- 内置浏览器直接 `available() = False`（`browser.py:66`）
- 网站登录 `site_login` 直接 False（`core.py:137,149`）
- DPAPI → 原样返回明文
- 单实例 → 空实现

macOS 用户**不会看到任何报错**，只会发现「登录按钮点了没反应」「密码文件是明文」。移植时最危险的不是崩溃，而是这条静默降级链。
→ 先引入 `app/platform/`（`capabilities.py`：`secure_store / single_instance / browser / opendir / notify`），用显式能力探测替掉 `os.name` 判断。

### 3. 无单实例 → 数据竞争 ⭐⭐
`single_instance.py` 在 macOS 上完全无效，用户双击两次 = 两个进程同时写 `history.db`（SQLite）和 `tasks.json`（整文件覆盖）。macOS 上还会叠加「点 Dock 图标再开一个」。
→ `QLocalServer` 一套同时解决「只跑一个」和「第二次启动聚焦已有窗口」。

---

## 五、建议的移植路线

### 阶段 0：抽象层（1–2d，先做，否则后面全是冲突）
新建 `app/platform/`，把 `secure_store / single_instance / proc_job / browser / opendir / notify / exe(name) / data_dir()` 全部收口；Windows 实现保持原样、Android 走 `android_bridge`、macOS 新增。**上游将来任何 GUI 改动都不会碰到这层。**

### 阶段 1：跑起来能下载（3–4d，MVP 核心）
1. `ffmpeg_dir()` + `exe()` 平台化，打包 ffmpeg/ffprobe
2. 数据目录 → `Application Support`，把现有 `%APPDATA%` 迁移逻辑改成「路径来源函数」
3. 单实例（QLocalServer）
4. `os.startfile` / `explorer` → `open` / `open -R`
5. `pan-engine` 交叉编译 + 路径去 `.exe`

### 阶段 2：安全与登录（3–4d）
6. Keychain（Python + Go）
7. `browser.py` macOS 化（Chrome 路径、`ps` 查进程、`kill` 关闭）——**注意**：macOS 上 Chrome 对「同一个 user-data-dir 被第二个进程打开」的处理和 Windows 不同，CDP 端口读取逻辑要复测
8. `proc_job` → 进程组

### 阶段 3：可发布（4–6d）
9. PyInstaller `.app` + icns + Info.plist + `codesign --deep --options runtime` + `notarytool`
10. 通知（UserNotifications）、菜单栏、⌘ 快捷键、template 托盘图标
11. 关掉/重做自更新；CI 加 `macos-latest` job（跑 compileall + 两个离线测试 + 我下面这个无头 GUI 冒烟）

### 阶段 4：跟上游（持续）
12. 每 2 周 `git fetch upstream && git merge`，冲突 95% 会在 `gui.py`（4009 行）——所以阶段 0 的抽象层是**唯一能降低长期成本的投入**。

---

## 六、几个可以直接拿走的东西

### 6.1 无头 GUI 冒烟测试（我这次就是这么验的，可放进 CI）

```python
# tools/smoke_gui_macos.py
import os, sys
sys.path.insert(0, os.getcwd())
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer, QEventLoop
import app.gui as gui
from app import proc_job
proc_job.install()
gui.ffmpeg_dir = lambda: '/tmp/ffmpeg-stub'          # 绕过「没有找到 ffmpeg」的模态框
app = gui.setup_app(['smoke'])
win = gui.MainWindow(None); win.resize(1280, 860); win.show()
loop = QEventLoop(); QTimer.singleShot(3000, loop.quit); loop.exec()
assert win.grab().save('smoke.png'), 'render failed'
os._exit(0)
```

```yaml
# .github/workflows/ci.yml 追加
  macos-smoke:
    runs-on: macos-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: '3.13' }
      - run: pip install -r requirements.txt requests
      - run: python -m compileall -q app main.py tools
      - run: python tools/test_core_offline.py
      - run: QT_QPA_PLATFORM=offscreen python tools/smoke_gui_macos.py
```

### 6.2 首次启动体验（现在的样子）
`macos-ui-offscreen.png` —— 注意底部黑色 toast 就是「全局快捷键注册失败」，用户第一眼看到的就是一个错。

---

## 七、评估过程中的坑（给后续移植的同学）

1. **`ctypes.wintypes` 在 macOS 能 import**，所以所有 Windows 模块「看起来正常」，直到真正调用。别用 import 成功当移植成功的信号。
2. **`ffmpeg_dir()` 返回 None 会弹模态框并阻塞事件循环**（`gui.py:841`）。无头测试必须打补丁，否则会卡死在 `Dialog.exec()`（我卡了两次才发现）。
3. **`config.py` 在 import 时就 `makedirs(DATA)`**，改数据目录要小心 import 期副作用，`HOME` 被改时行为会变（我用 `HOME=$PWD/.hometest` 隔离测试）。
4. **PyInstaller 的 `--clean` 会删 `build/`**，而 `build.spec` 里 `build/ytdlp_version.txt` 是运行时生成再打包的，顺序敏感——macOS 分步打包时注意。
5. **`--selftest` 是最省事的验收口**：`python main.py --selftest out.txt <url>`，一行看 ffmpeg / 浏览器 / 凭据加密 / 内核版本。移植完每步都跑它。

---

## 八、替代方案对比（如果你的目标只是「在 Mac 上用」）

| 方案 | 成本 | 代价 |
|---|---|---|
| **fork + 移植**（本文） | 8–20 人日 + 长期跟上游 | 拿到完整功能（B站弹幕、网盘、评论抓取），但背上 26.6k 行维护债 |
| yt-dlp CLI + ffmpeg 脚本 | 0.5d | 没有 GUI、没有网盘/BT、没有弹幕版 |
| 现成 Mac 软件（Downie / Motrix / 各类 GUI） | 0 | 网盘支持弱，B站弹幕、评论抓取没有 |
| Windows 虚拟机 / CrossOver | 0.5d | 性能、体验、资源占用 |

**建议**：既然你已经在 `~/项目/Almighty-Downloader` 里落了这份源码，说明你是要「用起来」而不是「尝个鲜」。那就值得按阶段 0→2 做，先把**能下载 + 凭据安全 + 单实例**三件事做掉（约 8 人日）——这三件做完，它就已经比任何现成 Mac 下载器更全了。阶段 3（签名公证）可以等自己用顺了再说。

---

## 附：可复现步骤

```bash
git clone https://github.com/MoyerZhang-Claude/link-downloader.git && cd link-downloader
export UV_CACHE_DIR=$PWD/.uvcache
uv venv --python 3.13 .venv
uv pip install -r requirements.txt requests

.venv/bin/python -m compileall -q app main.py tools     # ✅
.venv/bin/python tools/test_core_offline.py             # ✅ 44 OK
.venv/bin/python tools/test_app_update.py               # ✅ 19 OK
HOME=$PWD/.hometest QT_QPA_PLATFORM=offscreen timeout 40 .venv/bin/python main.py   # ✅ 起窗口
HOME=$PWD/.hometest .venv/bin/python main.py --selftest /tmp/st.txt "<url>"         # 看三项 FAIL
```

GPL-3.0：fork 发布须同样开源并保留原作者署名（README 末节已说明）。
