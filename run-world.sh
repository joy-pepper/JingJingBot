#!/usr/bin/env bash
set -e
source "$(dirname -- "${BASH_SOURCE[0]}")/scripts/world-python.sh"
exec "$world_python" -m tools.instance start --trace "${TRACE:-all}" "$@"
