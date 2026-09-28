#!/bin/zsh

set -euo pipefail

script_dir="${0:A:h}"
project_dir="${script_dir:h}"
output="$project_dir/.build/TidemarkContractTests"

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
grep -qF 'Color(nsColor:' "$sources/Theme.swift" || {
  print -u2 "配色必须走系统语义色，才能在浅色和深色外观下都有对比度"
  exit 1
}
for strings in \
  "$sources/Resources/en.lproj/Localizable.strings" \
  "$sources/Resources/zh-Hans.lproj/Localizable.strings"; do
  /usr/bin/plutil -lint "$strings" >/dev/null || {
    print -u2 "本地化资源格式无效：$strings"
    exit 1
  }
done
for key in \
  'API 配置' '外观' '本地依赖' '工作区' '语言' '深色' '浅色' '跟随系统' '玻璃' '实色' \
  '透明度' '背景模糊' '深色底色' '灰色' '黑色' \
  '失败时尝试另一种方式' '所选方式始终优先。关闭后，失败不再改用另一种方式。'; do
  grep -qF "\"$key\"" "$sources/Resources/en.lproj/Localizable.strings" || {
    print -u2 "英文资源缺少关键文案：$key"
    exit 1
  }
  grep -qF "\"$key\"" "$sources/Resources/zh-Hans.lproj/Localizable.strings" || {
    print -u2 "中文资源缺少关键文案：$key"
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
reject_matches "动画时长和循环必须集中在 Theme.swift" \
  -R --include='*.swift' --exclude='Theme.swift' -E 'duration:[[:space:]]*[0-9]|repeatForever' "$sources"
for view in JobsView.swift JobSidebar.swift JobDetailColumn.swift JobDetailView.swift HistoryActivityChart.swift WorkbenchView.swift DraftReviewView.swift; do
  reject_matches "工作台内容层不得再用 regularMaterial 手绘卡片：$view" -nF '.regularMaterial' "$sources/$view"
done
# 玻璃必须独占 GlassEffectContainer：容器会把内部所有 glass 合成到一层并盖住自己的
# 内容，label 一旦和高亮同在容器里就会被蒙糊（实测截图验证过）。
glass_container_body=$(grep -A1 -F 'GlassEffectContainer(spacing: Theme.segmentGlassSpacing) {' \
  "$sources/GlassSegmentedControl.swift" | tail -n1 | tr -d '[:space:]')
[[ "$glass_container_body" == "selectionHighlight" ]] || {
  print -u2 "分段控件的 GlassEffectContainer 内只能放选中高亮，label 必须留在容器外"
  exit 1
}
grep -qF '.minimumScaleFactor(Theme.segmentLabelMinimumScale)' "$sources/GlassSegmentedControl.swift" || {
  print -u2 "分段控件的 label 必须能在窄侧栏里缩放，不得截断成省略号"
  exit 1
}
# 欢迎页的“举着 N 条”和“开工！”叠在 TrottingClawd 外层：只有 Clawd 自己的 body
# 隐藏，按钮才留在辅助功能树里（AX 树核验过）。SwiftUI 没有辅助客户端时不生成 AX 树，
# 契约测试无法直接查，只能守住源码结构。
struct_body() {
  awk -v name="$1" '
    $0 ~ "^struct " name "[^A-Za-z0-9_]" { inside = 1; print; next }
    inside && /^(private |fileprivate )?(struct|enum|final class|class|extension) / { exit }
    inside { print }
  ' "$sources/SketchScenes.swift"
}
if struct_body WelcomeStoryboard | grep -qF 'accessibilityHidden'; then
  print -u2 "欢迎页的任务控件不得被 accessibilityHidden 一起隐藏"
  exit 1
fi
struct_body TrottingClawd | grep -qF '.accessibilityHidden(true)' || {
  print -u2 "装饰性的 Clawd 必须在 TrottingClawd 自己的 body 里对 VoiceOver 隐藏"
  exit 1
}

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
defined="$(mktemp)"
called="$(mktemp)"
trap 'rm -f "$defined" "$called"' EXIT
grep -hE '^[[:space:]]*(private |fileprivate |internal |public )?func test[A-Za-z0-9_]+\(' "$tests_dir"/*.swift \
  | sed -E 's/^[[:space:]]*(private |fileprivate |internal |public )?func (test[A-Za-z0-9_]+)[[:space:]]*\(.*/\2/' \
  | LC_ALL=C sort > "$defined"
duplicates="$(LC_ALL=C uniq -d "$defined")"
if [[ -n "$duplicates" ]]; then
  print -u2 "测试函数重复定义："
  print -u2 "$duplicates"
  exit 1
fi
awk '
  /^[[:space:]]*static func main\(/ { capture = 1; next }
  capture && /^[[:space:]]*}[[:space:]]*$/ { exit }
  capture { print }
' "$tests_dir/main.swift" \
  | grep -oE 'test[A-Za-z0-9_]+\(' \
  | sed -E 's/\($//' \
  | LC_ALL=C sort -u > "$called"
missing="$(comm -23 "$defined" "$called")"
unknown="$(comm -13 "$defined" "$called")"
if [[ -n "$missing" || -n "$unknown" ]]; then
  if [[ -n "$missing" ]]; then
    print -u2 "定义了但 main() 没有调用的测试："
    print -u2 "$missing"
  fi
  if [[ -n "$unknown" ]]; then
    print -u2 "main() 调用了不存在的测试："
    print -u2 "$unknown"
  fi
  exit 1
fi

source "$script_dir/swift_toolchain.zsh"
swiftc \
  -parse-as-library \
  -D TIDEMARK_DEPENDENCY_TESTS \
  "${swift_frontend_version[@]}" \
  "$project_dir/macos/Sources/TidemarkApp/AppIdentity.swift" \
  "$project_dir/macos/Sources/TidemarkApp/AppPreferences.swift" \
  "$project_dir/macos/Sources/TidemarkApp/AppResources.swift" \
  "$project_dir/macos/Sources/TidemarkApp/AppLocalization.swift" \
  "$project_dir/macos/Sources/TidemarkApp/StartupPlanner.swift" \
  "$project_dir/macos/Sources/TidemarkApp/MenuBarDisplayRequestBuffer.swift" \
  "$project_dir/macos/Sources/TidemarkApp/Models.swift" \
  "$project_dir/macos/Sources/TidemarkApp/JobResponses.swift" \
  "$project_dir/macos/Sources/TidemarkApp/Research.swift" \
  "$project_dir/macos/Sources/TidemarkApp/SettingsStatus.swift" \
  "$project_dir/macos/Sources/TidemarkApp/JobOrdering.swift" \
  "$project_dir/macos/Sources/TidemarkApp/HistoryArchive.swift" \
  "$project_dir/macos/Sources/TidemarkApp/KnowledgeFlow.swift" \
  "$project_dir/macos/Sources/TidemarkApp/DouyinInput.swift" \
  "$project_dir/macos/Sources/TidemarkApp/MessageError.swift" \
  "$project_dir/macos/Sources/TidemarkApp/Workspace.swift" \
  "$project_dir/macos/Sources/TidemarkApp/WorkspaceSync.swift" \
  "$project_dir/macos/Sources/TidemarkApp/Dependencies.swift" \
  "$project_dir/macos/Sources/TidemarkApp/SSEParser.swift" \
  "$project_dir/macos/Sources/TidemarkApp/Theme.swift" \
  "$project_dir/macos/Sources/TidemarkApp/WindowGlass.swift" \
  "$project_dir/macos/Sources/TidemarkApp/GlassSegmentedControl.swift" \
  "$project_dir/macos/Sources/TidemarkApp/DraftReviewView.swift" \
  "$project_dir/macos/Sources/TidemarkApp/JobsView.swift" \
  "$project_dir/macos/Sources/TidemarkApp/JobSidebar.swift" \
  "$project_dir/macos/Sources/TidemarkApp/StatusDot.swift" \
  "$project_dir/macos/Sources/TidemarkApp/HistoryActivityChart.swift" \
  "$project_dir/macos/Sources/TidemarkApp/JobDetailColumn.swift" \
  "$project_dir/macos/Sources/TidemarkApp/JobDetailView.swift" \
  "$project_dir/macos/Sources/TidemarkApp/CategoryMap.swift" \
  "$project_dir/macos/Sources/TidemarkApp/MotionComponents.swift" \
  "$project_dir/macos/Sources/TidemarkApp/ClaudeComponents.swift" \
  "$project_dir/macos/Sources/TidemarkApp/SketchScenes.swift" \
  "$project_dir/macos/Sources/TidemarkApp/WorkbenchView.swift" \
  "$project_dir/macos/Sources/TidemarkApp/APIClient.swift" \
  "$project_dir/macos/Sources/TidemarkApp/CredentialStore.swift" \
  "$project_dir/macos/Sources/TidemarkApp/BackendService.swift" \
  "$project_dir/macos/Sources/TidemarkApp/AppState.swift" \
  "$project_dir/macos/Sources/TidemarkApp/AppState+Startup.swift" \
  "$project_dir/macos/Sources/TidemarkApp/AppState+Jobs.swift" \
  "$project_dir/macos/Sources/TidemarkApp/AppState+Workspace.swift" \
  "$project_dir/macos/Sources/TidemarkApp/SettingsSupport.swift" \
  "$project_dir/macos/Sources/TidemarkApp/SetupComponents.swift" \
  "$project_dir/macos/Sources/TidemarkApp/VaultSetupForm.swift" \
  "$project_dir/macos/Sources/TidemarkApp/SettingsTabBar.swift" \
  "$project_dir/macos/Sources/TidemarkApp/SettingsView.swift" \
  "$project_dir/macos/Sources/TidemarkApp/OnboardingView.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/TestSupport.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/APIClientContractTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/AppStateStartupTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/MenuBarTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/JobListHistoryTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/SettingsPreferencesTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/CredentialWorkspaceTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/DependencyBackendTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/OfflineScreenshotTests.swift" \
  "$project_dir/macos/Tests/TidemarkAppTests/main.swift" \
  -o "$output"
"$output"
