#!/usr/bin/env bash
# Linux / macOS 源码启动（Windows 用 启动.bat）
cd "$(dirname "$0")" || exit 1

if [ ! -x .venv/bin/python ]; then
    echo "还没装依赖：先运行 ./安装依赖.sh" >&2
    exit 1
fi
# 终端里的 http_proxy 会让 B站 之类的国内站点当成境外流量拒绝（HTTP 412）；
# 要用代理就在软件 设置 里单独填，不要让它从 shell 环境里继承。
exec .venv/bin/python main.py "$@"
