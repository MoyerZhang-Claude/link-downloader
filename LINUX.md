# Linux 运行说明（源码版）

官方只发 Windows 安装包和安卓 apk，这个分支让同一份源码在 Linux 上直接跑起来（macOS 应该也能跑，没测）。
界面、解析、下载走的都是原代码，改动只在“平台相关”的几处，见下面的清单。

## 装依赖

```bash
./安装依赖.sh          # 建 .venv，装 requirements-linux.txt
```

需要 System 里有 `python3`（3.10+）和 `ffmpeg`：

```bash
sudo apt install ffmpeg     # Ubuntu / Debian
```

## 启动

```bash
./启动.sh
```

想把图标放进应用菜单和桌面：

```bash
./安装应用图标.sh
```

## 数据放在哪

| 内容 | 路径 |
|---|---|
| 设置、下载历史、登录信息、头像、日志 | `~/.local/share/VideoDownloader/`（设了 `XDG_DATA_HOME` 就跟着走；显式设了 `APPDATA` 也认，用来做便携版或测试） |
| 下载的文件 | `~/Downloads/链接解析下载器/`（可在设置里改） |
| 登录信息密钥 | `~/.local/share/VideoDownloader/.secure_key`（权限 0600） |

## 相对原版改了哪些地方

| 文件 | 改动 |
|---|---|
| `app/config.py` | 数据目录按 XDG 放 `~/.local/share`；`ffmpeg_dir()` 找不到自带的 ffmpeg 时回退到系统 PATH，新增 `ffmpeg_path()` / `ffprobe_path()` |
| `app/bilibili.py` | 数据目录跟 `config.DATA` 走（不再只看 `%APPDATA%`） |
| `app/core.py` | 弹幕版合成要用 ffmpeg 路径时改成跨平台的 `ffmpeg_path()` |
| `app/danmaku.py` | ffprobe 改成跟 ffmpeg 同目录查找（兼容 `ffprobe.exe` / `ffprobe`） |
| `app/pan.py` | 网盘引擎文件名按平台取 `pan-engine.exe` / `pan-engine` |
| `app/browser.py` | 找浏览器、枚举/结束进程跨平台化：Linux / macOS 在 PATH 和固定路径里找 Edge / Chrome / Chromium / Brave / Vivaldi，用 `ps` 找进程、`kill` 结束（浏览器进程自成一组，退出时整组收掉） |
| `app/single_instance.py` | 加 POSIX 单实例：先在 `XDG_RUNTIME_DIR`（写不了就临时目录）建 Unix socket，后开的连上去说一声就退出，前一个把窗口抬出来；socket 文件残留时能自己接管 |
| `app/secure_store.py` | Linux / macOS 上用 AES-GCM 加密（密钥文件 0600），不再明文落盘 |
| `app/gui.py` | 找不到 ffmpeg 的提示按平台给（Linux 提示 apt 装 ffmpeg）；非 Windows 上用 `setDesktopFileName` 把窗口和 `.desktop` 关联（dock 里显示对的图标）；全局快捷键在非 Windows 上静默跳过，不再弹「注册失败」 |
| `app/app_update.py` | 非 Windows 不检查“软件新版本”（官方只发 exe / apk），避免弹出装不了的安装包 |
| `requirements-linux.txt` / `启动.sh` / `安装依赖.sh` / `安装应用图标.sh` / `链接解析下载器.desktop.in` | 新增的启动和安装脚本 |

## 网盘 / Telegram / 磁力（pan-engine）

这些功能靠 `pan/` 里的 Go 引擎。Linux 上要自己编译一份：

```bash
# 装 Go 1.27+（go.mod 要求），然后
cd pan && go build -trimpath -ldflags "-s -w" -o bin/pan-engine ./cmd/pan-engine
```

编出来的 `pan/bin/pan-engine` 会被源码版直接使用（打包版找的是 `_MEIPASS` 里的同名文件）。

## 已知限制

- **从浏览器导入 Cookie / 网页嗅探**要电脑上装着 Edge / Chrome / Chromium（Linux 下也在 PATH 里找）：给软件一个独立配置目录，登录完由它自己把 Cookie 交出来。没装浏览器时这些功能会提示找不到浏览器，其余照常。
- **全局快捷键**（Ctrl+Alt+D）是 Windows 独占的 `RegisterHotKey`，Linux 上不生效（启动时只记一行日志，不再弹提示）；临时要解析剪贴板可以用托盘菜单或再启动一次软件。
- **托盘图标**依赖桌面环境的 StatusNotifier 支持；GNOME 需要装 AppIndicator 扩展才能看到。
- 终端里设了 `http_proxy` 的话，B站 这类国内站点会被当成境外流量拒绝（HTTP 412：网络连接失败）；要用代理请在软件 设置 里单独填。

## 跑上游自带的离线测试

两套测试不联网、用临时数据目录，Linux 上直接跑：

```bash
.venv/bin/python tools/test_core_offline.py     # 解析 / 下载 / Cookie 等核心逻辑，44 个用例
.venv/bin/python tools/test_app_update.py       # 更新检查与安装包逻辑，19 个用例
```

想手动换数据目录（不动本机的设置和历史）：`APPDATA=$(mktemp -d) ./启动.sh`，或设 `XDG_DATA_HOME`。
