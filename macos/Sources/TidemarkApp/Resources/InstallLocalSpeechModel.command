#!/bin/zsh

# Downloads the optional Qwen3-ASR model for on-device transcription. Nothing
# else needs it: cloud and Apple transcription work without this download.

set -euo pipefail

readonly app_id="io.github.zyiyidev.tidemark"
readonly model_name="sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
readonly model_url="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/${model_name}.tar.bz2"
readonly model_bytes=878702423
readonly model_sha256="393f8a14e2f5fb96746aaab342997a40641001fbd5bf9592a080a8329178ee96"
readonly required_files=(
  conv_frontend.onnx
  encoder.int8.onnx
  decoder.int8.onnx
  tokenizer/vocab.json
  tokenizer/merges.txt
  tokenizer/tokenizer_config.json
)
readonly models_dir="${HOME}/Library/Application Support/${app_id}/Models"
readonly target_dir="${models_dir}/${model_name}"
readonly staging_dir="${models_dir}/.staging-$$"

cleanup_staging() {
  if [[ -d "$staging_dir" && ! -L "$staging_dir" ]]; then /bin/rm -rf "$staging_dir"; fi
}
trap cleanup_staging EXIT INT TERM HUP

complete_model() {
  local file
  for file in "${required_files[@]}"; do
    [[ -f "$1/$file" && ! -L "$1/$file" ]] || return 1
  done
}

print "Tidemark 本机转写模型（Qwen3-ASR）"
print "约 880 MB，只用于“本机 Qwen3-ASR”转写；不想下载可以直接关闭这个窗口，改用云端或 Apple 转写。"

mkdir -p "$models_dir"
if [[ -L "$models_dir" || -L "$target_dir" ]]; then
  print -u2 "模型目录是符号链接，已停止。"
  exit 1
fi
if complete_model "$target_dir"; then
  print "模型已经安装好了。请返回 Tidemark，点模型旁边的 ↻ 重新检查。"
  exit 0
fi

/bin/rm -rf "$staging_dir"
mkdir -p "$staging_dir/extract"
readonly archive="$staging_dir/model.tar.bz2"
/usr/bin/curl --fail --show-error --proto '=https' --tlsv1.2 \
  --location --max-redirs 5 --connect-timeout 15 --retry 3 \
  "$model_url" --output "$archive"
if [[ "$(/usr/bin/stat -f %z "$archive")" != "$model_bytes" \
   || "$(/usr/bin/shasum -a 256 "$archive" | /usr/bin/awk '{print $1}')" != "$model_sha256" ]]; then
  print -u2 "模型文件校验失败，已停止。"
  exit 1
fi

print "校验通过，正在解压…"
/usr/bin/tar -xjf "$archive" -C "$staging_dir/extract" --exclude "${model_name}/test_wavs"
readonly extracted="$staging_dir/extract/$model_name"
if [[ -n "$(/usr/bin/find "$staging_dir/extract" -type l -print -quit)" ]] || ! complete_model "$extracted"; then
  print -u2 "模型压缩包内容不符合预期，已停止。"
  exit 1
fi

# A partial earlier attempt is replaced as a whole; the new copy lands in one rename.
if [[ -e "$target_dir" ]]; then /bin/mv "$target_dir" "$staging_dir/previous"; fi
/bin/mv "$extracted" "$target_dir"
print "模型安装完成。请返回 Tidemark，点模型旁边的 ↻ 重新检查。"
