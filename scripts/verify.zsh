#!/bin/zsh

set -euo pipefail

script_dir="${0:A:h}"
project_dir="${script_dir:h}"
python="$project_dir/backend/.venv/bin/python"

cd "$project_dir"
# Each test entry point sets up its own isolation and caches; build_app is the release build gate.
scripts/test_backend.zsh
scripts/test_swift_contracts.zsh
scripts/build_app.zsh
scripts/verify_app_bundle.zsh
git diff --check
"$python" scripts/check_worktree.py
