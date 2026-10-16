#!/bin/zsh
set -euo pipefail

script_dir="${0:A:h}"
project_dir="${script_dir:h}"
app_path="${1:-$project_dir/dist/Tidemark.app}"
plist="$app_path/Contents/Info.plist"
executable="$app_path/Contents/MacOS/TidemarkApp"
resources="$app_path/Contents/Resources/Tidemark_TidemarkApp.bundle"
backend="$app_path/Contents/Resources/Backend"
inspect_root="$(mktemp -d /tmp/tidemark-app-inspect.XXXXXX)"
trap 'rm -rf "$inspect_root"' EXIT

REJECT_SCAN_FAIL="App 内容扫描失败"
source "${0:A:h}/reject_if_found.zsh"
source "${0:A:h}/stage_backend_package.zsh"

[[ -d "$app_path" ]] || { print -u2 "App 不存在：$app_path"; exit 1; }
/usr/bin/plutil -lint "$plist" >/dev/null
[[ "$(/usr/bin/plutil -extract CFBundleIdentifier raw "$plist")" == "io.github.zyiyidev.tidemark" ]]
[[ "$(/usr/bin/plutil -extract CFBundleExecutable raw "$plist")" == "TidemarkApp" ]]
if /usr/bin/plutil -extract TidemarkBackendPath raw "$plist" >/dev/null 2>&1; then print -u2 "Info.plist 不得包含本机后端绝对路径"; exit 1; fi
if /usr/bin/plutil -extract LSUIElement raw "$plist" >/dev/null 2>&1; then print -u2 "Info.plist 不得固定 LSUIElement"; exit 1; fi

[[ "$(/usr/bin/file -b "$executable")" == *"Mach-O 64-bit executable arm64"* ]]
speech_helper="$app_path/Contents/MacOS/TidemarkSpeech"
[[ -x "$speech_helper" && "$(/usr/bin/file -b "$speech_helper")" == *"Mach-O 64-bit executable arm64"* ]]
/usr/bin/codesign --verify --strict "$speech_helper"
/usr/bin/plutil -extract NSSpeechRecognitionUsageDescription raw "$plist" >/dev/null
[[ -f "$resources/InstallDependencies.command" && -x "$resources/InstallDependencies.command" ]]
[[ -f "$resources/InstallLocalSpeechModel.command" && -x "$resources/InstallLocalSpeechModel.command" ]]
[[ -f "$resources/en.lproj/Localizable.strings" && -f "$resources/zh-hans.lproj/Localizable.strings" ]]
[[ -f "$app_path/Contents/Resources/en.lproj/Localizable.strings" ]]
[[ -f "$app_path/Contents/Resources/zh-hans.lproj/Localizable.strings" ]]
[[ "$(/usr/bin/plutil -extract '深色' raw "$resources/en.lproj/Localizable.strings")" == "Dark" ]]
[[ "$(/usr/bin/plutil -extract '浅色' raw "$resources/en.lproj/Localizable.strings")" == "Light" ]]
[[ "$(/usr/bin/plutil -extract '跟随系统' raw "$resources/en.lproj/Localizable.strings")" == "System" ]]
[[ "$(/usr/bin/plutil -extract '外观' raw "$resources/zh-hans.lproj/Localizable.strings")" == "外观" ]]
menu_icon="$resources/Assets.xcassets/MenuBarIcon.imageset/MenuBarIcon.png"
[[ -f "$menu_icon" ]]
menu_icon_info="$(/usr/bin/sips -g pixelWidth -g pixelHeight -g hasAlpha "$menu_icon")"
[[ "$menu_icon_info" == *"pixelWidth: 1024"* && "$menu_icon_info" == *"pixelHeight: 1024"* ]]
[[ "$menu_icon_info" == *"hasAlpha: yes"* ]]
grep -q '"template-rendering-intent" : "template"' "$resources/Assets.xcassets/MenuBarIcon.imageset/Contents.json"
launch_icon="$resources/Assets.xcassets/LaunchIcon.imageset/LaunchIcon.png"
[[ -f "$launch_icon" ]]
launch_icon_info="$(/usr/bin/sips -g pixelWidth -g pixelHeight -g hasAlpha "$launch_icon")"
[[ "$launch_icon_info" == *"pixelWidth: 1254"* && "$launch_icon_info" == *"pixelHeight: 1254"* ]]
[[ "$launch_icon_info" == *"hasAlpha: yes"* ]]
grep -q '"template-rendering-intent" : "template"' "$resources/Assets.xcassets/LaunchIcon.imageset/Contents.json"
[[ -f "$backend/run.py" && -f "$backend/requirements.runtime.lock" ]]
[[ -f "$app_path/Contents/Resources/LICENSE" && -f "$app_path/Contents/Resources/NOTICE" ]]
[[ -f "$app_path/Contents/Resources/THIRD_PARTY_NOTICES.md" ]]
[[ -f "$backend/app/main.py" && -f "$backend/app/resources/note_policy.md" ]]
assert_backend_modules_copied "$project_dir/backend/app" "$backend/app"
[[ ! -e "$app_path/Contents/Frameworks/Python.framework" ]]
[[ ! -e "$backend/.venv" && ! -e "$backend/tests" && ! -e "$backend/app/static" ]]

reject_if_found "App 不得包含仅供构建的图标源图" "$app_path" -name 'AppIconSource.png'
/usr/bin/iconutil -c iconset "$app_path/Contents/Resources/Tidemark.icns" -o "$inspect_root/AppIcon.iconset"
icon_info="$(/usr/bin/sips -g pixelWidth -g pixelHeight "$inspect_root/AppIcon.iconset/icon_512x512@2x.png")"
[[ "$icon_info" == *"pixelWidth: 1024"* && "$icon_info" == *"pixelHeight: 1024"* ]]
reject_release_content "$app_path" \
  "App 包含日志、媒体、Agent 文件或本地开发状态" \
  "App 包含 Python 字节码缓存，会破坏代码签名" \
  "App 包含凭证、数据库或环境文件" \
  "App 包含禁止发行的开发或私人内容"

/usr/bin/codesign --verify --strict "$app_path"
print "App 包结构、内置后端、内容门禁和签名检查通过"
