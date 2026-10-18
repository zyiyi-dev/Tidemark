#!/bin/zsh
set -euo pipefail

script_dir="${0:A:h}"
project_dir="${script_dir:h}"
macos_dir="$project_dir/macos"
backend_dir="$project_dir/backend"
destination="${1:-$project_dir/dist/Tidemark.app}"
build_parent="$project_dir/.build"
mkdir -p "$build_parent"
build_root="$(mktemp -d "$build_parent/app-build.XXXXXX")"
built_app="$build_root/Tidemark.app"
iconset="$build_root/AppIcon.iconset"
backup_app=""

cleanup_build() {
  if [[ -n "$backup_app" && -d "$backup_app" && ! -d "$destination" ]]; then mv "$backup_app" "$destination"; fi
  rm -rf "$build_root"
}

# Fail closed: a broken find must not look like a clean tree.
REJECT_SCAN_FAIL="Release 内容扫描失败"
source "$script_dir/reject_if_found.zsh"
source "$script_dir/stage_backend_package.zsh"
trap cleanup_build EXIT INT TERM HUP

[[ "$destination" == *.app ]] || { print -u2 "目标路径必须以 .app 结尾"; exit 1; }
[[ -f "$backend_dir/run.py" ]] || { print -u2 "缺少后端：$backend_dir/run.py"; exit 1; }
[[ -f "$backend_dir/requirements.runtime.lock" ]] || { print -u2 "缺少运行依赖锁"; exit 1; }
mkdir -p "$build_parent/clang-cache" "$build_parent/swiftpm-cache" "$destination:h" "$iconset"
export CLANG_MODULE_CACHE_PATH="$build_parent/clang-cache"
export SWIFTPM_MODULECACHE_OVERRIDE="$build_parent/swiftpm-cache"

source "$script_dir/swift_toolchain.zsh"
if [[ -n "${SDKROOT:-}" ]]; then swift_compat+=(--sdk "$SDKROOT"); fi
swift build --package-path "$macos_dir" -c release "${swift_compat[@]}"
bin_dir="$(swift build --package-path "$macos_dir" -c release --show-bin-path "${swift_compat[@]}")"
resource_bundle="$bin_dir/Tidemark_TidemarkApp.bundle"

mkdir -p "$built_app/Contents/MacOS" "$built_app/Contents/Resources/Backend/app"
cp "$bin_dir/TidemarkApp" "$built_app/Contents/MacOS/TidemarkApp"
cp "$bin_dir/TidemarkSpeech" "$built_app/Contents/MacOS/TidemarkSpeech"
[[ -d "$resource_bundle" ]] && cp -R "$resource_bundle" "$built_app/Contents/Resources/"
for localization in "$resource_bundle"/*.lproj; do
  [[ -d "$localization" ]] && cp -R "$localization" "$built_app/Contents/Resources/"
done
cp "$backend_dir/run.py" "$backend_dir/requirements.runtime.lock" "$built_app/Contents/Resources/Backend/"
cp "$project_dir/LICENSE" "$project_dir/NOTICE" "$project_dir/THIRD_PARTY_NOTICES.md" "$built_app/Contents/Resources/"
stage_backend_package "$backend_dir/app" "$built_app/Contents/Resources/Backend/app"
chmod +x "$built_app/Contents/Resources/Tidemark_TidemarkApp.bundle/InstallDependencies.command"
chmod +x "$built_app/Contents/Resources/Tidemark_TidemarkApp.bundle/InstallLocalSpeechModel.command"

source_icon="$macos_dir/Sources/TidemarkApp/Resources/Images/AppIconSource.png"
master_icon="$build_root/app-icon-1024.png"
/usr/bin/sips -z 1024 1024 "$source_icon" --out "$master_icon" >/dev/null
for spec in "16 icon_16x16.png" "32 icon_16x16@2x.png" "32 icon_32x32.png" "64 icon_32x32@2x.png" "128 icon_128x128.png" "256 icon_128x128@2x.png" "256 icon_256x256.png" "512 icon_256x256@2x.png" "512 icon_512x512.png" "1024 icon_512x512@2x.png"; do
  /usr/bin/sips -z "${spec%% *}" "${spec%% *}" "$master_icon" --out "$iconset/${spec#* }" >/dev/null
done
bundle_icon="$built_app/Contents/Resources/Tidemark.icns"
if ! /usr/bin/iconutil -c icns "$iconset" -o "$bundle_icon" >/dev/null 2>&1; then python3 "$script_dir/create_icns.py" "$iconset" "$bundle_icon"; fi

info_plist="$built_app/Contents/Info.plist"
/usr/bin/plutil -create xml1 "$info_plist"
/usr/bin/plutil -insert CFBundleDisplayName -string "Tidemark" "$info_plist"
/usr/bin/plutil -insert CFBundleName -string "Tidemark" "$info_plist"
/usr/bin/plutil -insert CFBundleIdentifier -string "io.github.zyiyidev.tidemark" "$info_plist"
/usr/bin/plutil -insert CFBundleExecutable -string "TidemarkApp" "$info_plist"
/usr/bin/plutil -insert CFBundlePackageType -string "APPL" "$info_plist"
/usr/bin/plutil -insert CFBundleShortVersionString -string "${TIDEMARK_APP_VERSION:-1.0.0}" "$info_plist"
/usr/bin/plutil -insert CFBundleVersion -string "${TIDEMARK_BUILD_NUMBER:-1}" "$info_plist"
/usr/bin/plutil -insert CFBundleIconFile -string "Tidemark.icns" "$info_plist"
/usr/bin/plutil -insert NSHighResolutionCapable -bool true "$info_plist"
/usr/bin/plutil -insert LSMinimumSystemVersion -string "26.0" "$info_plist"
/usr/bin/plutil -insert CFBundleLocalizations -json '["zh-Hans","en"]' "$info_plist"
# Asked for only when the user picks Apple transcription; TidemarkSpeech asks on the App's behalf.
/usr/bin/plutil -insert NSSpeechRecognitionUsageDescription -string "选择“本机 Apple”转写时，Tidemark 用 macOS 的语音识别在这台 Mac 上把视频音频转成文字。" "$info_plist"
/usr/bin/plutil -lint "$info_plist" >/dev/null

reject_release_content "$built_app" \
  "Release 内容扫描失败：发现日志、媒体、Agent 文件或本地开发状态" \
  "Release 内容扫描失败：发现 Python 字节码缓存" \
  "Release 内容扫描失败：发现凭证、数据库或环境文件" \
  "Release 内容扫描失败：发现私人路径或开发文件"

signing_identity="${TIDEMARK_CODE_SIGN_IDENTITY:--}"
entitlements="$macos_dir/Tidemark.entitlements"
# Nested code is signed before the App that seals it.
speech_helper="$built_app/Contents/MacOS/TidemarkSpeech"
if [[ "$signing_identity" == "-" ]]; then
  print -u2 "提示：当前使用临时签名，未经 Apple 公证，首次打开需在「隐私与安全性」中点「仍要打开」。"
  /usr/bin/codesign --force --identifier "io.github.zyiyidev.tidemark.speech" --sign - "$speech_helper"
  /usr/bin/codesign --force --entitlements "$entitlements" --sign - "$built_app"
else
  /usr/bin/codesign --force --options runtime --timestamp --identifier "io.github.zyiyidev.tidemark.speech" --sign "$signing_identity" "$speech_helper"
  /usr/bin/codesign --force --options runtime --timestamp --entitlements "$entitlements" --sign "$signing_identity" "$built_app"
fi
/usr/bin/codesign --verify --strict "$built_app"

if [[ -e "$destination" ]]; then backup_app="$destination.backup.$$"; mv "$destination" "$backup_app"; fi
if ! mv "$built_app" "$destination"; then
  if [[ -n "$backup_app" && -d "$backup_app" ]]; then mv "$backup_app" "$destination"; backup_app=""; fi
  exit 1
fi
if [[ -n "$backup_app" && -d "$backup_app" ]]; then rm -rf "$backup_app"; backup_app=""; fi
/usr/bin/touch "$destination"
print "已构建：$destination"
