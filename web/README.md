# 本机 Web UI

Web UI 复用桌面版的视频和图文解析、格式选择、下载队列，以及网盘分享和 BT 引擎。粘贴分享文字后可选择下载格式、播放列表中的视频或分享目录中的文件。页面支持查看进度、暂停、继续和查看下载历史。

## 从源码启动

先准备 Python 3.13 与 `uv`，并将 FFmpeg、FFprobe 和 Deno 加入 `PATH`。网盘和 BT 功能需要用 Go 1.27 或更新版本编译引擎。

~~~sh
uv venv --python 3.13
uv pip install -r web/requirements.txt
(cd pan && go build -mod=readonly -trimpath -ldflags '-s -w' -o ../build/pan-engine ./cmd/pan-engine)
.venv/bin/python -m web.server
~~~

在浏览器打开 [127.0.0.1:8787](http://127.0.0.1:8787)。服务监听本机回环网卡。默认下载目录是 `~/Downloads/链接解析下载器`，Web UI 的队列和历史在 `~/Library/Application Support/LinkDownloaderWeb`。可通过 `--port`、`--download-dir`、`--data-dir` 和 `--pan-engine` 调整。

此界面支持无需账号的来源和带分享提取码的网盘链接。站点登录、网盘账号管理、Telegram 和 Google Drive 备份可使用上游客户端。
