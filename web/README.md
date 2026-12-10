# 本机 Web UI

Windows、macOS 和 Linux 都可从源码运行。Web UI 复用视频和图文解析、格式选择、下载队列，以及网盘分享和 BT 引擎；无需打开桌面客户端。

## Windows 启动

准备 Python 3.13 与 [uv](https://docs.astral.sh/uv/getting-started/installation/)。将 `ffmpeg.exe`、`ffprobe.exe` 放在项目的 `ffmpeg\` 目录，或把两者所在的目录加入 `PATH`。解析 YouTube 推荐准备 Deno（加入 `PATH` 或放在项目的 `runtime\deno.exe`）。在项目根目录用 PowerShell 执行：

```powershell
uv venv --python 3.13
uv pip install -r web/requirements.txt
```

如需启用网盘分享和 BT，先安装 Go 1.27 或更新版本，再编译引擎；仅使用视频、图文时可跳过：

```powershell
Push-Location pan
try {
    go build -mod=readonly -tags nowebtorrent,purego_utp -trimpath -ldflags '-s -w' -o ../build/pan-engine.exe ./cmd/pan-engine
    if ($LASTEXITCODE -ne 0) { throw '网盘引擎编译失败' }
} finally {
    Pop-Location
}
```

运行 `.\web\start-windows.bat`，或双击 `web\start-windows.bat`。在同一台 Windows 电脑打开 [127.0.0.1:8787](http://127.0.0.1:8787/)。手动运行时可在终端按 `Ctrl+C` 退出。Web UI 状态默认放在 `%LOCALAPPDATA%\LinkDownloaderWeb`，文件下载到 `%USERPROFILE%\Downloads\链接解析下载器`。Web UI 不会从桌面版自动迁移登录、配置或历史。

## macOS 启动

准备 Python 3.13、uv、FFmpeg、FFprobe 和 Deno。网盘分享和 BT 功能需要用 Go 1.27 或更新版本编译引擎。

```sh
uv venv --python 3.13
uv pip install -r web/requirements.txt
(cd pan && go build -mod=readonly -tags nowebtorrent,purego_utp -trimpath -ldflags '-s -w' -o ../build/pan-engine ./cmd/pan-engine)
.venv/bin/python -m web.server
```

浏览器地址同为 [127.0.0.1:8787](http://127.0.0.1:8787/)。macOS 默认状态目录为 `~/Library/Application Support/LinkDownloaderWeb`，下载目录为 `~/Downloads/链接解析下载器`。

## Linux 启动

准备 Python 3.13、uv、FFmpeg 与 FFprobe。解析 YouTube 时推荐将 Deno 加入 `PATH`。在项目根目录启动，无需桌面环境，也无需 `sudo` 运行服务：

```sh
uv venv --python 3.13
uv pip install -r web/requirements.txt
.venv/bin/python -m web.server
```

如需网盘分享和 BT，安装 Go 1.27 或更新版本，在启动前运行：

```sh
(cd pan && go build -mod=readonly -tags nowebtorrent,purego_utp -trimpath -ldflags '-s -w' -o ../build/pan-engine ./cmd/pan-engine)
```

浏览器地址为 [127.0.0.1:8787](http://127.0.0.1:8787/)。状态默认存放于 `~/.local/state/link-downloader`；设置了绝对路径的 `XDG_STATE_HOME` 时使用 `$XDG_STATE_HOME/link-downloader`。下载目录默认为 `~/Downloads/链接解析下载器`。无桌面服务器可正常解析和下载，但不能从页面打开主机上的文件管理器。

**从另一台电脑访问无桌面 Linux 主机**：保留服务的回环监听，用已授权的 SSH 连接转发（下例中两端都用同一端口，因为服务校验 HTTP Host 和 Origin）：

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8787:127.0.0.1:8787 user@linux-host
```

保持终端连接，在本机浏览器打开 [127.0.0.1:8787](http://127.0.0.1:8787/)。若本机端口占用，可在服务器使用 `--port` 改用空闲端口，再同时改动转发的两端端口。

各平台均可用 `--port`、`--data-dir`、`--download-dir` 和 `--pan-engine` 指定目录或端口，用 `--log-file` 将服务日志写入文件。参数可直接传给启动脚本。更新源码后，如需使用网盘或 BT，请按上面的命令重新编译对应版本的网盘引擎。

Web 版支持无需账号的来源和带提取码的网盘分享。百度网盘、夸克网盘和 123 云盘的分享可在 Web 版浏览目录。遇到图片验证码或要求账号才能下载的分享时，请在桌面版打开原链接并完成验证或登录，然后在桌面版下载。桌面版和 Web 版各自保存账号。站点登录、网盘账号管理、Telegram 和 Google Drive 备份可使用桌面客户端。

## 同机程序调用

服务只监听 `127.0.0.1`，API 和 Web 页面共用端口。`GET /health` 检查 HTTP 服务，`GET /api/overview` 查询解析结果、下载任务和历史。发送 JSON 写请求时，请设置 `Origin` 为当前回环服务地址、`X-Link-Downloader: 1`、`Content-Type: application/json`。例如：

```powershell
$base = 'http://127.0.0.1:8787'
Invoke-RestMethod "$base/health"
$headers = @{ Origin = $base; 'X-Link-Downloader' = '1' }
$body = @{ text = 'https://www.example.com/video.mp4' } | ConvertTo-Json -Compress
# 把示例地址替换为实际获许可的媒体链接。
Invoke-RestMethod "$base/api/parse" -Method Post -Headers $headers -ContentType 'application/json' -Body $body
```

`/api/parse` 返回 `ids`。在 `overview.jobs` 中等待该任务进入 `ready` 状态，再向 `POST /api/download-video` 提交 `{"job":"<id>","video":0,"quality":0}`（两个索引从 0 开始，以返回的选项为准）。接口返回 `task` ID；在 `overview.tasks` 查询任务状态和文件名。网盘或 BT 使用 `/api/download-share`，提交 `job` 和需要下载的 `entries` ID。

这是信任本机调用者的接口，**不是带账号认证的公网服务，也不是面向 QQ 任意链接的代理**。不要直接暴露到局域网／公网；若接入聊天 bot，应在 bot 侧继续做链接来源、访问目标、内容、文件及配额检查，不要把聊天消息无条件转发给它。
