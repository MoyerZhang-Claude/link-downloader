# CLI-Anything 接入方案与使用说明

本仓库新增了一个 **CLI-Anything 风格的 agent harness**：`cli-anything-link-downloader`。
它把现有桌面应用的解析器、下载管理器和 Go 网盘引擎封装成可组合、可读 JSON 的命令行接口，不另写一套下载核心。

> 这是仓库内的独立 harness，不是上游作者发布的官方 CLI，也不是 CLI-Anything Hub 上的已发布插件。

## CLI-Anything 的做法

CLI-Anything 的目标是给已有软件或代码库提供 agent-native CLI：先盘点产品能力和真实后端，再映射为稳定命令，提供 JSON 输出、安装入口和测试。
本项目按这个思路做了最小可运行版本：

1. **复用后端**：视频解析、质量选项和下载都直接调用 `app.core`；网盘 / Telegram / BT 使用随应用一起编译的 `pan-engine` JSON-lines 协议。
2. **CLI 层保持薄**：只处理参数、确认下载意图、等待回调并格式化输出，不在 CLI 中复制 yt-dlp、下载队列或 Go provider 逻辑。
3. **JSON 为 agent 优先**：顶层 `--json` 输出机器可读结果，进度和诊断输出到 stderr。
4. **危险操作明确**：实际下载必须显式加 `--allow-download`；`parse` 和 `pan open` 只解析 / 查看，不会入下载队列。
5. **测试后再扩展**：命令包装层有离线测试；新增命令应对真实后端调用做 mock 测试，并用小型真实样例验证端到端行为。

## 安装

macOS 开发环境使用仓库规定的 Python 3.13 虚拟环境：

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r mac_requirements.txt
.venv/bin/python -m pip install -e agent-harness
```

Windows 源码开发环境也可以安装 harness：

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -e agent-harness
```

Go provider 命令还需要已编译的引擎：

- macOS：`./scripts/build_macos.sh` 会编译 `pan/bin/pan-engine`。
- Windows：运行仓库的 `编译网盘引擎.bat` 生成 `pan/bin/pan-engine.exe`。

检查入口：

```bash
cli-anything-link-downloader --help
cli-anything-link-downloader pan --help
```

也可以不安装 entry point，直接运行：

```bash
PYTHONPATH=agent-harness .venv/bin/python -m cli_anything.link_downloader --help
```

## 命令

### 全局选项

```text
--json                    JSON 输出
--download-dir PATH       覆盖默认下载目录
--proxy URL               覆盖应用设置中的代理（HTTP / HTTPS）
```

默认数据目录、登录信息、设置和解析内核更新目录与桌面版共享。CLI 不会创建另一份账号数据。

### 解析视频

```bash
cli-anything-link-downloader --json parse "https://www.youtube.com/watch?v=..."
```

结果包含标题、平台、时长和 `options` 数组。`options[n]` 包括可读标签、格式选择器、类型、大小和转换格式。
用 `options` 的数组下标传给 `download --format`；这是零起始序号。

播放列表、B站合集等需要用户勾选的交互式选集目前会返回明确错误，避免 CLI 擅自选完整列表。

### 下载视频

```bash
cli-anything-link-downloader --json download "https://www.youtube.com/watch?v=..." \
  --format 0 --allow-download
```

`--allow-download` 是必需的显式确认；不传时不会启动解析或网络请求。可用参数：

```text
--format N                 parse 输出中的清晰度序号，默认 0
--allow-download           确认允许网络下载和写入文件
--save-cover / --no-save-cover
--save-subs / --no-save-subs
--save-danmaku / --no-save-danmaku
--timeout SECONDS          下载等待超时，默认 3600 秒
```

下载由原有 `DownloadManager` 执行，所以沿用断点续传、并发设置、文件命名、ffmpeg 后处理和下载记录。
超时会请求暂停，尽量保留可续传文件。

### 网盘 / Telegram / 种子引擎

```bash
cli-anything-link-downloader --json pan detect "请解析 https://pan.baidu.com/s/..."
cli-anything-link-downloader --json pan open "https://pan.baidu.com/s/..." --password CODE
cli-anything-link-downloader --json pan tasks
cli-anything-link-downloader --json pan detect "magnet:?xt=urn:btih:..."
```

- `pan detect`：用 Go 引擎识别网盘、Telegram、磁力或种子链接。
- `pan open`：打开一个分享 / 种子并返回首层文件条目；不会创建下载任务。
- `pan tasks`：列出当前引擎任务。

**当前版本没有提供 `pan download` 命令**，也没有把二维码 / Telegram API 凭据登录流程暴露为 CLI。这样可以避免绕过现有交互式登录、验证码或错误处理。
这些能力可以后续通过调用既有协议的 `addShareTasks`、`startQR`、`tg*` 命令逐项增加，并配套显式确认、任务等待和测试。

### 其它

```bash
cli-anything-link-downloader --json formats
```

打印格式下标的使用方式。所有命令遇到解析或引擎错误时会返回非零退出码并显示具体错误；`--json` 下成功结果输出一行 JSON。

## 架构

```text
CLI (Click)
├── parse / download
│   └── app.core.Parser + app.core.DownloadManager
└── pan detect / open / tasks
    └── pan/bin/pan-engine（JSON-lines stdin/stdout 协议）
```

入口位于 `agent-harness/cli_anything/link_downloader/cli.py`，后端 adapter 在 `backend.py`，测试在
`agent-harness/cli_anything/link_downloader/tests/`。包 metadata 声明 `cli-anything-link-downloader` entry point。

## 测试

```bash
.venv/bin/python -m pytest agent-harness/cli_anything/link_downloader/tests
```

CLI 测试 mock 下载器 / 引擎，不访问真实网站、不写真实下载文件。端到端验证可选用你有权访问的公开视频，并先用 `parse` 确认输出，再显式执行带 `--allow-download` 的命令。

## 后续扩展建议

1. 用稳定的 `task_id` / `batch_id` 暴露视频和 Go 队列的 `list`、`pause`、`resume`、`cancel`、`wait`。
2. 增加 `pan download`：要求选择条目并带 `--allow-download`，通过 `addShareTasks` 入队后按 task id 等待完成。
3. 将 Telegram 登录、二维码登录和验证码做成明确交互子命令；API 凭据不能进入 shell 历史或 JSON 日志。
4. 支持 playlist/collection 的非交互选择（`--item`、`--range`），默认拒绝全量下载。
5. 为每条命令补 JSON Schema 或 `--describe` 元数据，便于 agent 发现参数和副作用。
