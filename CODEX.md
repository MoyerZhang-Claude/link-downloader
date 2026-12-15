# Link Downloader for Codex

2026-12-15 · 0.1.0 · 基于 MoyerZhang-Claude/link-downloader 的 GPLv3 适配。复用 app.core.extract_urls 和 app.extractors.register，保留桌面与 Android 应用。

## 安装

在工作区使用 Python 3.12 虚拟环境。Windows PowerShell 执行以下命令。

```powershell
codex plugin marketplace add lcxFZAC/link-downloader@codex/plugin
codex plugin add link-downloader@link-tools
python -m venv .venv
.venv/Scripts/python -m pip install yt-dlp==2026.12.12
```

也可以在该分支的本地仓库根目录用 `codex plugin marketplace add "$PWD"` 代替第一条。打开新会话，提示 Codex 使用工作区 .venv 中的 Python。需要合并分离的音视频流时，请将 FFmpeg 加入 PATH。

## 试用

- “用 link-downloader 从这段分享文本提取链接并去重，只列出结果。BV1xx411c7mD”
- “用 link-downloader 查看这个链接的标题和时长，先别下载。”
- “用 link-downloader 把这个视频下载到 downloads，告诉我文件路径。”

一次处理一条已获授权的公开媒体。仅音频模式要求站点提供独立音轨。暂不支持合集、图集、桌面登录和网盘。站点可能要求登录或额外运行时。插件从仓库根目录打包，建议使用干净的克隆。

本地回归测试运行 `python tools/test_codex.py .`，用本机 HTTP 服务验证分享文本、元数据和 WAV 下载。
