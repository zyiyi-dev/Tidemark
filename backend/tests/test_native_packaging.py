from pathlib import Path
import hashlib
import re
import subprocess


ROOT = Path(__file__).resolve().parents[2]


def _app_state_source(sources: Path) -> str:
    """AppState is one type split into extension files by domain."""
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(sources.glob("AppState*.swift"))
    )


def _swift_function(source: str, signature: str) -> str:
    """Body of one method, so ordering checks never span unrelated code."""
    body = source.partition(signature)[2]
    assert body, f"缺少 {signature}"
    return body.partition("\n    }\n")[0]


def test_native_client_does_not_embed_webview() -> None:
    swift = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "macos" / "Sources" / "TidemarkApp").glob("*.swift")
    )
    assert "WKWebView" not in swift
    assert "NSStatusItem" in swift
    assert "NSStatusBar.system.statusItem" in swift
    assert "class MenuBarController" in swift
    assert "setActivationPolicy" in swift


def test_builder_has_complete_iconset_identity_and_signing() -> None:
    builder = (ROOT / "scripts" / "build_app.zsh").read_text(encoding="utf-8")
    for filename in (
        "icon_16x16.png", "icon_16x16@2x.png", "icon_32x32.png",
        "icon_32x32@2x.png", "icon_128x128.png", "icon_128x128@2x.png",
        "icon_256x256.png", "icon_256x256@2x.png", "icon_512x512.png",
        "icon_512x512@2x.png",
    ):
        assert filename in builder
    assert "io.github.zyiyidev.tidemark" in builder
    assert "--options runtime" in builder
    assert "--deep" not in builder
    assert (
        ROOT
        / "macos/Sources/TidemarkApp/Resources/Assets.xcassets/MenuBarIcon.imageset/MenuBarIcon.png"
    ).is_file()
    assert (
        ROOT
        / "macos/Sources/TidemarkApp/Resources/Assets.xcassets/LaunchIcon.imageset/LaunchIcon.png"
    ).is_file()
    bundle_verifier = (ROOT / "scripts/verify_app_bundle.zsh").read_text(encoding="utf-8")
    assert "LSUIElement" in bundle_verifier
    assert "Python.framework" in bundle_verifier
    assert "Mach-O 64-bit executable arm64" in bundle_verifier
    assert "icon_512x512@2x.png" in bundle_verifier
    assert "Assets.xcassets/MenuBarIcon.imageset/MenuBarIcon.png" in bundle_verifier
    assert "Assets.xcassets/LaunchIcon.imageset/LaunchIcon.png" in bundle_verifier


def test_native_launch_surface_uses_real_startup_and_accessible_motion() -> None:
    sources = ROOT / "macos" / "Sources" / "TidemarkApp"
    app = (sources / "TidemarkApp.swift").read_text(encoding="utf-8")
    state = _app_state_source(sources)
    launch_icon = sources / "Resources/Assets.xcassets/LaunchIcon.imageset"
    launch_view = app.partition("private struct LaunchScreenView")[2].partition(
        "private struct MenuBarContent"
    )[0]

    assert 'forResource: "LaunchIcon"' in launch_view
    assert 'subdirectory: "Assets.xcassets/LaunchIcon.imageset"' in launch_view
    assert '.frame(width: 46, height: 46)' in launch_view
    assert "Theme.launchBreath" in launch_view
    assert "Theme.loopingAllowed" in launch_view
    assert "accessibilityReduceMotion" in launch_view
    assert '.accessibilityLabel("Tidemark 正在启动".localizedDisplay(for: appLanguage))' in launch_view
    assert "ProgressView" not in launch_view
    assert "Text(" not in launch_view

    assert "@Published private(set) var launchPresentationComplete = false" in state
    assert "clock.now.advanced(by: .milliseconds(800))" in state
    assert "clock.sleep(until: earliestLaunchDismissal)" in state
    start = _swift_function(state, "func start() async")
    assert start.index("await performInitialStartup()") < start.index(
        "launchPresentationComplete = true"
    )
    assert "solidness: solidness,\n            blur: blur," in app
    assert not re.search(
        r"(solidness|blur):.*WindowAppearance\.default(Solidness|Blur)", app
    )
    assert '"template-rendering-intent" : "template"' in (
        launch_icon / "Contents.json"
    ).read_text(encoding="utf-8")


def test_native_workbench_maps_visual_language_copy_and_actions() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    swift = "\n".join(path.read_text(encoding="utf-8") for path in sources.glob("*.swift"))
    for text in (
        "写入位置",
        "重新尝试",
        "取消排队",
        "清理临时文件",
        "删除记录",
        "在 Obsidian 中显示",
        "查看已录入笔记",
        "打开冲突笔记",
        "质量提示",
        "获取",
        "转写",
        "理解",
        "核实",
        "入库",
        "开工",
    ):
        assert text in swift
    assert "NavigationSplitView" in swift
    # The split view is the window shell, not a fixed-height island nested
    # inside a scroll view.
    workbench = (sources / "WorkbenchView.swift").read_text(encoding="utf-8")
    assert "NavigationSplitView" in workbench
    assert ".toolbar" in workbench
    # Hard shadows belong to the glass slider, not to the workbench shell.
    assert ".shadow(" not in workbench


def test_native_interface_follows_system_appearance_and_reduce_motion() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    swift = "\n".join(path.read_text(encoding="utf-8") for path in sources.glob("*.swift"))
    theme = (sources / "Theme.swift").read_text(encoding="utf-8")
    workbench = (sources / "WorkbenchView.swift").read_text(encoding="utf-8")
    jobs = (sources / "JobsView.swift").read_text(encoding="utf-8")
    settings = (sources / "SettingsView.swift").read_text(encoding="utf-8")
    onboarding = (sources / "OnboardingView.swift").read_text(encoding="utf-8")
    motion = (sources / "MotionComponents.swift").read_text(encoding="utf-8")

    assert "Color(nsColor:" in theme
    assert "Color(red:" not in swift
    preferences = (sources / "AppPreferences.swift").read_text(encoding="utf-8")
    assert ".preferredColorScheme(appearance.colorScheme)" in preferences
    assert "case .system: nil" in preferences
    # Motion must be opt-out, so every animated surface reads the accessibility
    # setting rather than animating unconditionally.
    assert "accessibilityReduceMotion" in swift
    assert "static func motion(" in theme
    assert "static func allowsDisplacement(" in theme
    assert "static func loopingAllowed(" in theme
    assert "repeatForever" in theme
    # The toolbar icons are drawn by hand; the refresh arrow's turn is
    # displacement, so it stands still under reduced motion.
    assert "Theme.allowsDisplacement(reduceMotion)" in workbench
    # Settings' primary buttons use PrimaryActionLabel, which owns their
    # symbol bounce.
    primary_label = motion.partition("struct PrimaryActionLabel")[2].partition("\nstruct ")[0]
    assert ".symbolEffectsRemoved(reduceMotion)" in primary_label
    assert "PrimaryActionLabel(" in settings
    # Clawd's 开工 is written by hand, and its press squash stands still under
    # reduced motion.
    assert ".buttonStyle(InkButtonStyle())" in jobs
    scenes = (sources / "SketchScenes.swift").read_text(encoding="utf-8")
    ink_button = scenes.partition("private struct InkButtonBody")[2].partition("\nstruct ")[0]
    assert "Theme.allowsDisplacement(reduceMotion)" in ink_button
    # The spark and shimmer loop only while work is live; Clawd's scene is a
    # character and keeps its slow loop, but still freezes under reduced
    # motion. All of them take their timing from Theme.
    claude = (sources / "ClaudeComponents.swift").read_text(encoding="utf-8")
    assert claude.count("Theme.loopingAllowed(reduceMotion") >= 3
    assert "Theme.clawdAnimates(reduceMotion)" in claude
    assert "Theme.sparkFrameDuration" in claude
    assert "Theme.clawdStepDuration" in claude
    assert "Theme.clawdFrameInterval" in claude
    assert "value: state.banner" in onboarding


def test_setup_problems_never_dead_end_the_user() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    onboarding = (sources / "OnboardingView.swift").read_text(encoding="utf-8")

    # A configured install that is missing a prerequisite lands on the workbench
    # with an actionable banner instead of an un-submittable setup form.
    # The decision itself is covered behaviourally by the Swift contract test
    # testConfiguredInstallNeverFallsBackToOnboarding.
    # The escape hatch is bound to having a workspace, not to isAddingWorkspace.
    assert 'if state.activeWorkspace != nil {' in onboarding
    assert 'Button("返回工作台")' in onboarding


def test_native_menu_dock_reopen_and_shutdown_contract() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    app = (sources / "TidemarkApp.swift").read_text(encoding="utf-8")
    menu = (sources / "MenuBarController.swift").read_text(encoding="utf-8")
    delegate = (sources / "ApplicationDelegate.swift").read_text(encoding="utf-8")
    backend = (sources / "BackendService.swift").read_text(encoding="utf-8")
    state = _app_state_source(sources)

    assert "NSStatusItem" in menu
    assert "NSStatusBar.system.statusItem" in menu
    assert "menuBarController = MenuBarController(appDelegate: self)" in delegate
    assert 'item("打开工作台"' in menu
    assert 'item("隐藏工作台"' in menu
    assert 'item("仅在菜单栏显示"' in menu
    assert 'item("退出 Tidemark"' in menu
    assert "AppLocalization.text" in menu
    assert "AppLanguage.resolved" in menu
    # The launch behaviour sits on the workbench Window, the App's only
    # scene.  Settings is a page inside that window, not a Settings scene of
    # its own, so it never opens on another Space in full screen.
    assert 'Window("Tidemark", id: "workbench")' in app
    assert "defaultLaunchBehavior(menuBarOnly ? .suppressed : .presented)" in app
    assert re.search(r"^\s*Settings\s*\{", app, re.MULTILINE) is None, "设置不得恢复为独立 Settings 场景"
    assert "SettingsView()" in app
    # AppKit cannot reliably switch activation policy while NSMenu is tracking.
    # Dismiss the menu after the action and apply the pending policy from the
    # outermost didEndTracking notification instead of a fixed delay.
    toggle = menu.partition("func menuToggleMenuBarOnly")[2].partition("func menuQuit")[0]
    assert toggle.strip(), "菜单必须提供「仅在菜单栏显示」"
    assert 'UserDefaults.standard.set(next, forKey: "menuBarOnly")' in toggle
    assert "requestMenuBarOnly(next)" in toggle
    assert "DispatchQueue.main.async" not in toggle
    assert "asyncAfter" not in toggle
    assert ".onChange(of: menuBarOnly)" not in app
    assert ".onChange(of: menuBarOnly)" not in menu
    assert "func menuDidClose" in menu
    assert "statusItem.menu = nil" in menu
    # 隐藏工作台不得退出 App:拆掉 MenuBarExtra 后 AppKit 的默认行为是关掉最后一个
    # 窗口就终止进程,菜单栏常驻应用必须显式拒绝。
    assert "func applicationShouldTerminateAfterLastWindowClosed" in delegate
    terminate_guard = delegate.partition(
        "func applicationShouldTerminateAfterLastWindowClosed"
    )[2].partition("}")[0]
    assert "false" in terminate_guard
    assert "true" not in terminate_guard
    assert "NSMenu.didBeginTrackingNotification" in delegate
    assert "NSMenu.didEndTrackingNotification" in delegate
    assert "menuBarDisplayRequests.request(enabled)" in delegate
    assert "menuBarDisplayRequests.endTracking()" in delegate
    assert "guard NSApp.setActivationPolicy(enabled ? .accessory : .regular) else { return }" in delegate
    assert "if !enabled { NSApp.activate(ignoringOtherApps: true) }" in delegate
    assert "asyncAfter" not in delegate
    assert "com.apple.finder" not in delegate
    assert "applicationShouldHandleReopen" in delegate
    assert "makeKeyAndOrderFront" in delegate
    assert "applicationShouldTerminate" in delegate
    assert "terminateLater" in delegate and "reply(toApplicationShouldTerminate: true)" in delegate
    assert "state.backend.hasManagedProcess" in delegate
    assert 'statusText = "正在安全停止任务"' in backend
    assert "await backend.stopOwnedService()" in state
    assert "while !Task.isCancelled" in state
    assert "delay = min(delay * 2, 5)" in state
    assert "self.api.events()" in state
    assert "waitForExit(child, processGroup: processGroup, timeout: terminationGrace)" in backend
    assert backend.index("SIGTERM") < backend.index("SIGKILL")
    assert "Darwin.kill(-processGroup" in backend
    assert "var hasManagedProcess" in backend
    assert "lifecycleGeneration" in backend
    assert "verifiedProcessGroup: processGroupID" in backend
    assert "guard ownership == .owned" not in backend


def test_api_key_lives_only_in_the_credential_file() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    settings = (sources / "SettingsView.swift").read_text(encoding="utf-8")
    setup = (sources / "SetupComponents.swift").read_text(encoding="utf-8")
    app = (sources / "TidemarkApp.swift").read_text(encoding="utf-8")
    credential_flow = settings + _app_state_source(sources) + (
        sources / "APIClient.swift"
    ).read_text(encoding="utf-8")
    credential_store = (sources / "CredentialStore.swift").read_text(encoding="utf-8")
    # The key is entered in a show/hide field, not a Keychain prompt;
    # persistence still goes to the 0600 file asserted below.
    assert 'RevealableAPIKeyField(title: "API Key"' in settings
    assert "SecureField(" in setup
    assert "saveSettings" in credential_flow
    assert "UserDefaults." not in settings
    assert "UserDefaults." not in setup
    assert "@AppStorage" not in setup
    # Language / appearance / solidness legitimately use @AppStorage; the API key
    # must not.
    assert '@AppStorage("api' not in settings
    assert "@AppStorage(\"menuBarOnly\")" in app
    assert "@AppStorage(\"api" not in app

    # Credentials live in a 0600 file, not in the Keychain: this App is ad-hoc
    # signed, so its code identity changes on every rebuild.
    assert "FileCredentialStore" in credential_store
    assert "credentials.json" in credential_store
    assert "0o600" in credential_store
    assert "credentialStore: any CredentialStoring" in credential_flow
    assert "credentialStore: FileCredentialStore(root: WorkspaceStore.applicationSupportDirectory)" in app


def test_credentials_never_use_the_keychain() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    credential_store = (sources / "CredentialStore.swift").read_text(encoding="utf-8")
    settings = (sources / "SettingsView.swift").read_text(encoding="utf-8")

    assert "import Security" not in credential_store
    assert "SecItemDelete" not in credential_store
    assert "Keychain" not in settings


def test_settings_exposes_unified_ingestion_model_and_optional_search_providers() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    settings = (sources / "SettingsView.swift").read_text(encoding="utf-8")
    setup = (sources / "SetupComponents.swift").read_text(encoding="utf-8")
    credentials = (sources / "CredentialStore.swift").read_text(encoding="utf-8")
    backend = (sources / "BackendService.swift").read_text(encoding="utf-8")

    assert 'Text("整理模型".localizedDisplay(for: appLanguage))' in settings
    assert '"默认：".localizedDisplay(for: appLanguage) + "deepseek-v4-flash"' in settings
    assert '"自定义 URL"' in settings
    assert 'title: "自定义 API Key"' in settings
    assert "SecureField(" in setup
    assert 'Picker("请求格式"' in settings
    assert '"模型名"' in settings
    assert "默认通过阿里云百炼 API 调用 DeepSeek V4 Flash" in settings
    assert "qwen3-asr-flash-filetrans" in settings
    assert "deepseek-v4-flash" in settings
    assert "baseURLPlaceholder" in settings
    assert "未配置 Firecrawl 时生效百炼原生搜索" in settings
    assert "Firecrawl API Key" in settings
    assert "测试 Firecrawl" in settings
    for raw_value in (
        "dashscope_native",
        "anthropic_messages",
        "openai_chat_completions",
        "openai_responses",
        "gemini_generate_content",
    ):
        assert raw_value in credentials
    assert "revealIngestionAPIKey" in settings
    assert 'case modelConfigurations = "model_configs"' in credentials
    assert 'case modelConfigurations = "model_configs"' in backend


def test_settings_primary_save_cannot_overlap_success_feedback() -> None:
    settings = (
        ROOT / "macos/Sources/TidemarkApp/SettingsView.swift"
    ).read_text(encoding="utf-8")

    assert ".disabled(savePhase != .idle)" in settings
    assert "guard savePhase == .idle else { return }" in settings


def test_settings_uses_section_navigation_and_per_item_dependency_checks() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    settings = (sources / "SettingsView.swift").read_text(encoding="utf-8")
    tab_bar = (sources / "SettingsTabBar.swift").read_text(encoding="utf-8")
    setup = (sources / "SetupComponents.swift").read_text(encoding="utf-8")
    state = _app_state_source(sources)

    # Settings keeps its pages, but the tab bar is drawn by hand: the system
    # tab view paints a solid selection block and exposes no appearance API, so
    # the selection is a Liquid Glass segment instead.  What has to hold is the
    # navigation itself — four pages, same order, same icons.  Settings is a
    # page inside the workbench window, so it must not rename that window, and
    # it leaves by its own Done button or Esc.
    assert "SettingsTabBar(page:" in settings
    assert "GlassSegmentedControl" in tab_bar
    assert ".navigationTitle(" not in settings
    assert ".windowGlass(" not in settings
    assert ".onExitCommand { state.settingsPresented = false }" in settings
    for title in ("API 配置", "通用", "工作区", "本地依赖"):
        assert title in tab_bar
    symbols = ("key", "paintbrush", "folder", "wrench.and.screwdriver")
    positions = [tab_bar.index(f'"{symbol}"') for symbol in symbols]
    assert positions == sorted(positions)
    assert '"folder"' in settings
    # Each page stays mounted so switching pages keeps its scroll position.
    assert ".id(page)" not in settings
    assert "SettingsSection.workspace" not in settings
    for text in ("视频下载方式", "Vault 上下文", "在笔记中保留 evidence", "Obsidian 工作区", "首次启动引导"):
        assert text in settings
    assert "arrow.clockwise" in setup
    assert "showsItemRecheck: true" in settings
    assert '.help("检查\\(item.kind.rawValue)".localizedDisplay(for: appLanguage))' in setup
    assert '.accessibilityLabel("检查\\(item.kind.rawValue)".localizedDisplay(for: appLanguage))' in setup
    assert 'recheckAllTitle: "全部重新检查"' in settings
    assert "所有本地依赖已就绪" in setup
    assert 'Button("安装全部缺失依赖")' in setup
    assert "recheckDependency(item.kind)" in setup
    assert "func recheckDependency(_ kind: DependencyKind) async" in state
    assert "@Published private(set) var dependencyCheckActivity: DependencyCheckActivity = .idle" in state
    assert '@AppStorage("settingsSection"' not in settings
    assert '@AppStorage("selectedSection"' not in settings


def test_onboarding_flow_separates_light_add_from_full_setup() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    onboarding = (sources / "OnboardingView.swift").read_text(encoding="utf-8")
    vault_form = (sources / "VaultSetupForm.swift").read_text(encoding="utf-8")

    assert "if state.isAddingWorkspace, needsFullSetupBeforeAdding" in onboarding
    assert 'Button("打开首次启动引导") { state.repairActiveWorkspace() }' in onboarding
    assert ".disabled(completing)" in onboarding
    assert "let adding = state.isAddingWorkspace" in onboarding
    assert "vaultIndexEnabled: adding ? false : (state.activeWorkspace?.metadataContextEnabled ?? false)" in onboarding
    assert "cloudContextEnabled: adding ? false : (state.activeWorkspace?.cloudContextEnabled ?? false)" in onboarding
    assert "state.inspectVault(profile.vaultURL)" in onboarding
    assert "if state.vaultInspection == nil" in onboarding
    assert "compactCategoryControls: state.isAddingWorkspace" in onboarding
    assert "完成设置时将新建：待归类/" in vault_form
    assert "低置信度内容将写入待归类。完成前不会新建目录。" in vault_form


def test_general_settings_owns_evidence_and_vault_context_controls() -> None:
    sources = ROOT / "macos/Sources/TidemarkApp"
    settings = (sources / "SettingsView.swift").read_text(encoding="utf-8")
    settings_status = (sources / "SettingsStatus.swift").read_text(encoding="utf-8")
    support = (sources / "SettingsSupport.swift").read_text(encoding="utf-8")

    assert "state.noteEvidenceEnabled" in settings
    assert "updateNoteEvidenceEnabled" in settings
    assert "updateVaultContext" in settings
    assert 'static let storageKey = "noteEvidenceEnabled"' in settings_status
    assert "@State private var evidence" not in settings
    assert "updateNoteEvidenceEnabled" not in support
    assert "NoteEvidence" not in support


def test_visual_assets_are_exact_and_menu_icons_are_transparent() -> None:
    images = ROOT / "macos/Sources/TidemarkApp/Resources/Images"
    # Drawn by scripts/draw_app_icon.html.
    assert hashlib.sha256((images / "AppIconSource.png").read_bytes()).hexdigest() == (
        "30a95af8735e603f214972cd2edeaa557bef40bfe23df29ddd8e2febcc6ff7e6"
    )
    # The source image only feeds Tidemark.icns at build time and never ships.
    package = (ROOT / "macos/Package.swift").read_text(encoding="utf-8")
    assert 'exclude: ["Resources/Images/AppIconSource.png"]' in package
    assert 'source_icon="$macos_dir/Sources/TidemarkApp/Resources/Images/AppIconSource.png"' in (
        ROOT / "scripts/build_app.zsh"
    ).read_text(encoding="utf-8")
    assert "-name 'AppIconSource.png'" in (ROOT / "scripts/verify_app_bundle.zsh").read_text(encoding="utf-8")
    image_set = ROOT / "macos/Sources/TidemarkApp/Resources/Assets.xcassets/MenuBarIcon.imageset"
    result = subprocess.run(
        [
            "/usr/bin/sips", "-g", "pixelWidth", "-g", "pixelHeight", "-g", "hasAlpha",
            str(image_set / "MenuBarIcon.png"),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "pixelWidth: 1024" in result
    assert "pixelHeight: 1024" in result
    assert "hasAlpha: yes" in result
    assert '"template-rendering-intent" : "template"' in (image_set / "Contents.json").read_text()

    menu = (ROOT / "macos/Sources/TidemarkApp/MenuBarController.swift").read_text()
    assert 'forResource: "MenuBarIcon"' in menu
    assert 'subdirectory: "Assets.xcassets/MenuBarIcon.imageset"' in menu
    assert "image.isTemplate = true" in menu
