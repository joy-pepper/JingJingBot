#!/usr/bin/env bash
# Bash 入口共用虚拟环境路径，兼容 Linux 和 Windows Git Bash。
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." || exit 1
world_python=.venv/bin/python
if [[ ! -x "$world_python" ]]; then
    world_python=.venv/Scripts/python.exe
fi
if [[ ! -x "$world_python" ]]; then
    printf '%s\n' '找不到虚拟环境，请先运行 bash install.sh。' >&2
    exit 1
fi
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1
