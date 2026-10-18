#!/bin/zsh

# Backend tests in a fresh isolated root that is removed on exit. Without
# arguments it runs the whole backend gate; with arguments it runs only pytest
# with them, e.g. scripts/test_backend.zsh tests/test_video_downloader.py -k cache

set -euo pipefail

script_dir="${0:A:h}"
project_dir="${script_dir:h}"
python="$project_dir/backend/.venv/bin/python"

if [[ ! -x "$python" ]]; then
  print -u2 "缺少 backend/.venv；请先按 README 安装锁定依赖。"
  exit 1
fi

cd "$project_dir/backend"
test_root="$(mktemp -d /tmp/tidemark-test-root.XXXXXX)"
test_data_dir="$test_root/data"
test_vault="$test_root/vault"
mkdir -p "$test_data_dir" "$test_vault/.obsidian" "$test_vault/待归类"
trap 'rm -rf "$test_root"' EXIT
export TIDEMARK_TEST_MODE=1
export TIDEMARK_TEST_ROOT="$test_root"
export TIDEMARK_DATA_DIR="$test_data_dir"
export TIDEMARK_VAULT_PATH="$test_vault"
export TIDEMARK_MODELS_DIR="$test_root/models"
# The App always sends a note language; the worker has no fallback.
export TIDEMARK_NOTE_LANGUAGE=zh
# Isolation is TEST_MODE + TEST_ROOT plus this network guard.
export TIDEMARK_DISABLE_NETWORK=1
export PYTHONPYCACHEPREFIX="$test_root/pycache"
pytest=("$python" -m pytest -q --basetemp="$test_root/pytest" -o "cache_dir=$test_root/pytest-cache")

if (( $# )); then
  "${pytest[@]}" "$@"
  exit
fi
"${pytest[@]}"
"$python" -m compileall -q app tests run.py

cd "$project_dir"
"$python" scripts/test_backend_lifecycle.py
"$python" scripts/benchmark_local_pipeline.py
