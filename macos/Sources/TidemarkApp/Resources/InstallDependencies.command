#!/bin/zsh

set -euo pipefail

readonly app_id="io.github.zyiyidev.tidemark"
readonly brew_path="/opt/homebrew/bin/brew"
readonly homebrew_commit="b9990527570f7e07d5393f37447b8293ec0a78de"
readonly homebrew_sha256="12479a24be3f5307eecac7cde670fad7118640f031229e964f544b1367b52a41"
readonly install_url="https://raw.githubusercontent.com/Homebrew/install/${homebrew_commit}/install.sh"
readonly script_path="${0:A}"
readonly resource_bundle="${script_path:h}"
readonly resources_dir="${resource_bundle:h}"
readonly backend_dir="${resources_dir}/Backend"
readonly support_dir="${HOME}/Library/Application Support/${app_id}"
readonly runtime_parent="${support_dir}/Runtime"
readonly versions_dir="${runtime_parent}/versions"
readonly staging_dir="${versions_dir}/.staging-$$"
readonly runtime_manifest="${runtime_parent}/manifest.json"
readonly installer_log="${support_dir}/installer.log"
readonly installer_tmp="${TMPDIR:-/tmp}/tidemark-homebrew-install-$$.sh"

cleanup() {
  if [[ -d "$staging_dir" && ! -L "$staging_dir" ]]; then /bin/rm -rf "$staging_dir"; fi
  /bin/rm -f "$installer_tmp"
}
trap cleanup EXIT INT TERM HUP

mkdir -p "$support_dir" "$runtime_parent" "$versions_dir"
# The terminal shows full paths; the kept log holds only this run and replaces
# the home directory with ~. Old runtime versions are removed by the App at its
# next launch, because its worker may still be using one now.
exec > >(tee >(/usr/bin/awk '{ home = ENVIRON["HOME"]; while (home != "" && (i = index($0, home)) > 0) $0 = substr($0, 1, i - 1) "~" substr($0, i + length(home)); print; fflush() }' > "$installer_log")) 2>&1

print "Tidemark 依赖安装"
print "只安装缺失项；不会主动执行 brew upgrade、uninstall 或 cleanup；Homebrew 仍可能更新新公式依赖的基础包。"

if [[ ! -x "$brew_path" ]]; then
  /usr/bin/curl --fail --silent --show-error --proto '=https' --tlsv1.2 \
    --location --max-redirs 3 --connect-timeout 15 --max-time 120 \
    "$install_url" --output "$installer_tmp"
  readonly actual_sha256="$(/usr/bin/shasum -a 256 "$installer_tmp" | /usr/bin/awk '{print $1}')"
  if [[ "$actual_sha256" != "$homebrew_sha256" ]]; then
    print -u2 "Homebrew 安装脚本校验失败，已停止。"
    exit 1
  fi
  /bin/bash "$installer_tmp"
fi

if [[ ! -x "$brew_path" ]]; then
  print -u2 "Homebrew 安装未完成。请查看上方提示。"
  exit 1
fi

export HOMEBREW_NO_AUTO_UPDATE=1
export HOMEBREW_NO_INSTALL_CLEANUP=1
export HOMEBREW_NO_INSTALL_UPGRADE=1

missing_formulae=()
"$brew_path" list --versions python@3.13 >/dev/null 2>&1 || missing_formulae+=(python@3.13)
"$brew_path" list --versions ffmpeg >/dev/null 2>&1 || missing_formulae+=(ffmpeg)
if (( ${#missing_formulae[@]} )); then
  "$brew_path" install "${missing_formulae[@]}"
fi

if [[ ! -x "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
   && ! -x "/Applications/Chromium.app/Contents/MacOS/Chromium" ]]; then
  "$brew_path" install --cask google-chrome
fi

readonly python_prefix="$("$brew_path" --prefix python@3.13)"
readonly python_bin="${python_prefix}/bin/python3.13"
if [[ ! -x "$python_bin" ]]; then
  print -u2 "未找到可执行的 Python 3.13：$python_bin"
  exit 1
fi
if [[ ! -f "$backend_dir/requirements.runtime.lock" ]]; then
  print -u2 "Release 中缺少锁定依赖文件：Tidemark.app/Contents/Resources/Backend/requirements.runtime.lock"
  exit 1
fi

if [[ "${staging_dir:h}" != "$versions_dir" || "${staging_dir:t}" != ".staging-$$" ]]; then
  print -u2 "临时运行时路径越界，已停止。"
  exit 1
fi
if [[ -L "$staging_dir" ]]; then
  print -u2 "临时运行时路径是符号链接，已停止。"
  exit 1
fi
/bin/rm -rf "$staging_dir"
"$python_bin" -m venv "$staging_dir"
"$staging_dir/bin/python" -m pip install \
  --disable-pip-version-check \
  --no-cache-dir \
  --require-hashes \
  --only-binary=:all: \
  -r "$backend_dir/requirements.runtime.lock"
"$staging_dir/bin/python" -c 'import fastapi, uvicorn, websockets, yt_dlp'

readonly lock_digest="$(/usr/bin/shasum -a 256 "$backend_dir/requirements.runtime.lock" | /usr/bin/awk '{print $1}')"
readonly version_dir="${versions_dir}/${lock_digest}-$$"
/bin/mv "$staging_dir" "$version_dir"
readonly manifest_tmp="${runtime_parent}/.manifest-$$.json"
"$python_bin" -c 'import json,sys; print(json.dumps({"schema_version":1,"runtime_path":sys.argv[1]}))' "$version_dir" > "$manifest_tmp"
/bin/mv "$manifest_tmp" "$runtime_manifest"
print "依赖安装完成。请返回 Tidemark 点击“重新检测”。"
