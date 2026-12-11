# macOS 实验版构建

本构建目前仅在 macOS 15 Apple Silicon 上做过基础检查，并非项目官方支持的平台。安装 Python 3.12、Go（版本以 `pan/go.mod` 为准）、FFmpeg 和 ffprobe，随后在项目根目录执行：

```sh
python3 -m venv .venv-macos
.venv-macos/bin/pip install -r requirements.txt
(cd pan && go build -o bin/pan-engine ./cmd/pan-engine)
.venv-macos/bin/pyinstaller --noconfirm macos.spec
```

生成 `dist/LinkDownloader.app`。构建架构取决于所用 Python 与 Go 的架构。程序数据存放于 `~/Library/Application Support/VideoDownloader`；本地凭据加密密钥保存在 macOS 钥匙串，首次访问可能需要授权。请勿删除钥匙串中的密钥，否则已加密的凭据将无法恢复。

目前是实验版本：尚未逐项验证真实网站下载、登录、Telegram 和多台 Mac；软件自动更新不支持 macOS。YouTube 可能需要单独安装 Deno 或 Node.js。应用没有 Apple Developer 签名及公证，面向其他机器的分发还需额外验证和处理。FFmpeg 来自构建机，发布前需核查相关组件的许可证与动态库依赖。
