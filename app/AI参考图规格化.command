#!/bin/bash
# Open only the local reference-image utility; reuse the desktop GUI when running.
set -e
cd "$(dirname "$0")/.."
if [ ! -x app/.venv/bin/python ]; then
  echo "请先运行启动觅影，完成本地运行环境准备。"
  exit 1
fi
exec app/.venv/bin/python -m app.desktop --tool ai-reference
