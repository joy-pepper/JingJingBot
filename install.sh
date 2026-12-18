#!/usr/bin/env bash
# 优先使用 uv，未安装 uv 时使用本机 Python。
set -e
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 PYTHONUNBUFFERED=1

use_uv=true
for arg in "$@"; do
    if [[ "$arg" == --pip ]]; then
        use_uv=false
        break
    fi
done
if "$use_uv" && command -v uv >/dev/null 2>&1; then
    # 有可用的 Python 就沿用，无需为安装脚本另建环境。
    if uv_python=$(uv python find --no-project '>=3.9' 2>/dev/null); then
        exec "${uv_python%$'\r'}" -m tools.bootstrap "$@"
    fi
    exec uv run --no-project --python 3.12 -- python -m tools.bootstrap "$@"
fi

if [[ -x .venv/Scripts/python.exe ]]; then
    python=(.venv/Scripts/python.exe)
elif [[ -x .venv/bin/python ]]; then
    python=(.venv/bin/python)
elif [[ "$OSTYPE" == msys* ]] && command -v py.exe >/dev/null 2>&1 \
    && py.exe -3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
    python=(py.exe -3)
elif command -v python3 >/dev/null 2>&1; then
    python=(python3)
elif command -v python >/dev/null 2>&1; then
    python=(python)
else
    printf '%s\n' '找不到 Python 3.9+。请安装 uv 或 Python 后重新运行。' \
        'uv 安装指南 https://docs.astral.sh/uv/getting-started/installation/' >&2
    exit 1
fi
exec "${python[@]}" -m tools.bootstrap "$@"
