#!/bin/zsh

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
export TIDEMARK_SKILL_PATH="$project_dir/backend/app/resources/default_note_policy.md"
# Isolation is TEST_MODE + TEST_ROOT plus this network guard. Other DISABLE_*
# names are unused; do not reintroduce them without a reader in backend/app.
export TIDEMARK_DISABLE_NETWORK=1
export PYTHONPYCACHEPREFIX="$test_root/pycache"
TIDEMARK_DATA_DIR="$test_data_dir" \
  "$python" -m pytest -q --basetemp="$test_root/pytest" -o "cache_dir=$test_root/pytest-cache"
"$python" -m compileall -q app tests run.py

cd "$project_dir"
"$python" scripts/test_backend_lifecycle.py
"$python" scripts/benchmark_local_pipeline.py
# Each Swift entry point sets up its own caches; build_app is the release build gate.
scripts/test_swift_contracts.zsh
scripts/build_app.zsh
scripts/verify_app_bundle.zsh
git diff --check
"$python" scripts/check_worktree.py
