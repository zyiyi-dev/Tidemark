#!/bin/zsh

set -euo pipefail

script_dir="${0:A:h}"
project_dir="${script_dir:h}"

mkdir -p "$project_dir/.build/clang-cache" "$project_dir/.build/swiftpm-cache"
export CLANG_MODULE_CACHE_PATH="$project_dir/.build/clang-cache"
export SWIFTPM_MODULECACHE_OVERRIDE="$project_dir/.build/swiftpm-cache"

# grep rather than rg: these gates must not silently depend on a tool that is
# absent from a clean CI runner.
sources="$project_dir/macos/Sources/TidemarkApp"
reject_matches() {
  local message="$1"
  shift
  local matches code=0
  matches="$(grep "$@")" || code=$?
  if (( code == 0 )); then
    print -u2 "$matches"
    print -u2 "$message"
    exit 1
  elif (( code != 1 )); then
    print -u2 "Swift 源码规则扫描失败：$message"
    exit 1
  fi
}
reject_matches "SwiftPM 会平铺已处理的图片资源，不得从 Images 子目录加载" \
  -rF 'subdirectory: "Images"' "$sources"
reject_matches "配色模式只能由 AppPreferences.swift 集中应用" \
  -R --include='*.swift' --exclude='AppPreferences.swift' -nF '.preferredColorScheme(' "$sources"
for strings in \
  "$sources/Resources/en.lproj/Localizable.strings" \
  "$sources/Resources/zh-Hans.lproj/Localizable.strings"; do
  /usr/bin/plutil -lint "$strings" >/dev/null || {
    print -u2 "本地化资源格式无效：$strings"
    exit 1
  }
done
reject_matches "启动页窗口背景必须跟随用户的透明度和背景模糊设置" \
  -nE '(solidness|blur):.*WindowAppearance\.default(Solidness|Blur)' "$sources/TidemarkApp.swift"
reject_matches "整窗模糊不得修改 NSVisualEffectView 的私有图层或覆盖 updateLayer" \
  -nE 'QuartzCore|CABackdropLayer|filters\.(gaussianBlur|colorSaturate)|override func updateLayer' "$sources/WindowGlass.swift"
# testWindowGlassUsesPublicSystemBackdrop inspects the rendered AppKit view.
reject_matches "设置是工作台窗口内的页面，不得恢复独立的 Settings scene" \
  -nE '^[[:space:]]*Settings[[:space:]]*\{' "$sources/TidemarkApp.swift"
reject_matches "不得打开独立设置窗口，改用 AppState.settingsPresented" \
  -R --include='*.swift' -nE '\\\.openSettings|(^|[^A-Za-z_])openSettings\(\)' "$sources"
reject_matches "SwiftPM 的 Bundle.module 会回退到构建目录的绝对路径并在缺失时崩溃，资源包只能经 AppResources.swift 定位" \
  -R --include='*.swift' --exclude='AppResources.swift' -nF 'Bundle.module' "$project_dir/macos/Sources"
reject_matches "界面不得硬编码固定 RGB 配色" -rE 'Color\(red:' "$sources"
reject_matches "配色方案只在 AppPreferences.swift 按用户的浅色/深色/跟随系统选择覆盖" \
  -R --include='*.swift' --exclude='AppPreferences.swift' -nF '.preferredColorScheme(' "$sources"
reject_matches "动画时长和循环必须集中在 Theme.swift" \
  -R --include='*.swift' --exclude='Theme.swift' -E 'duration:[[:space:]]*[0-9]|repeatForever' "$sources"
for view in JobsView.swift JobSidebar.swift JobDetailColumn.swift JobDetailView.swift HistoryActivityChart.swift WorkbenchView.swift DraftReviewView.swift; do
  reject_matches "工作台内容层不得再用 regularMaterial 手绘卡片：$view" -nF '.regularMaterial' "$sources/$view"
done

tests_dir="$project_dir/macos/Tests/TidemarkAppTests"
reject_matches "用户真实目录只能由 WorkspaceStore.applicationSupportDirectory 与 BackendService.userLogsDirectory 给出" \
  -R --include='*.swift' --exclude='Workspace.swift' --exclude='BackendService.swift' -nF 'urls(for:' "$sources"
reject_matches "测试不得读取用户真实的 Application Support 或 Logs 目录，改传临时目录" \
  -R --include='*.swift' -nE 'applicationSupportDirectory|userLogsDirectory|urls\(for:' "$tests_dir"
reject_matches "测试不得创建 UserDefaults 套件，改用 InMemoryPreferences" \
  -R --include='*.swift' -nF 'UserDefaults(suiteName:' "$tests_dir"
# 唯一例外：离线截图要让 @AppStorage 读到固定值，只能改 standard 的参数域；
# 参数域只在进程内存里，不写 ~/Library/Preferences。
standard_uses="$(grep -R --include='*.swift' -nF 'UserDefaults.standard' "$tests_dir")" || (( $? == 1 )) || {
  print -u2 "Swift 源码规则扫描失败：UserDefaults.standard"
  exit 1
}
standard_uses="$(print -r -- "$standard_uses" | grep -vF 'forName: UserDefaults.argumentDomain')" || true
if [[ -n "$standard_uses" ]]; then
  print -u2 "$standard_uses"
  print -u2 "测试不得读写 UserDefaults.standard，改用 InMemoryPreferences"
  exit 1
fi
source "$script_dir/swift_toolchain.zsh"
if [[ -n "${SDKROOT:-}" ]]; then swift_compat+=(--sdk "$SDKROOT"); fi
package=(--package-path "$project_dir/macos" "${swift_compat[@]}")
swift build --build-tests "${package[@]}"
# AppTests keeps the tests one at a time and away from a real worker; a test
# declared outside it would get neither.
tests="$(swift test list --skip-build "${package[@]}")"
outside="$(print -r -- "$tests" | grep -vE '^TidemarkAppTests\.AppTests/')" || true
if [[ -n "$outside" ]]; then
  print -u2 "$outside"
  print -u2 "Swift 测试必须声明在 AppTests 套件内（extension AppTests）"
  exit 1
fi
swift test --skip-build --disable-xctest "${package[@]}" "$@"
