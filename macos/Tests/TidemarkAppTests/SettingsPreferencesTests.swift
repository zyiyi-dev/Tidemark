import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI

private func windowSolidFillRGB(appearance: NSAppearance) -> (CGFloat, CGFloat, CGFloat, CGFloat)? {
    windowFillRGB(Theme.windowSolidFillNSColor(darkTone: .gray), appearance: appearance)
}

private func windowBlackFillRGB(appearance: NSAppearance) -> (CGFloat, CGFloat, CGFloat, CGFloat)? {
    windowFillRGB(Theme.windowSolidFillNSColor(darkTone: .black), appearance: appearance)
}

private func windowFillRGB(_ color: NSColor, appearance: NSAppearance) -> (CGFloat, CGFloat, CGFloat, CGFloat)? {
    var red: CGFloat = 0
    var green: CGFloat = 0
    var blue: CGFloat = 0
    var alpha: CGFloat = 0
    var resolved = false
    appearance.performAsCurrentDrawingAppearance {
        guard let rgb = color.usingColorSpace(.genericRGB) else { return }
        rgb.getRed(&red, green: &green, blue: &blue, alpha: &alpha)
        resolved = true
    }
    return resolved ? (red, green, blue, alpha) : nil
}

func testMotionPolicyRespectsReducedMotionAndIdleState() throws {
    try expect((0.10...0.12).contains(Theme.pressDuration), "按压时长必须落在 0.10–0.12 秒")
    try expect((0.16...0.18).contains(Theme.hoverDuration), "悬停时长必须落在 0.16–0.18 秒")
    try expect((0.24...0.30).contains(Theme.layoutDuration), "布局时长必须落在 0.24–0.30 秒")
    try expect((0.32...0.42).contains(Theme.successDuration), "成功反馈时长必须落在 0.32–0.42 秒")
    try expect(Theme.successDuration <= 0.45, "单次动画不得超过 450ms")
    try expect(Theme.hoverLift == 1, "普通悬停位移必须是 1pt")
    try expect(Theme.emptyStateLift <= 3 && Theme.emptyStateLift >= 2, "空状态悬停位移必须落在 2–3pt")

    try expect(!Theme.allowsDisplacement(true), "减弱动态效果必须关闭位移、缩放、流光")
    try expect(Theme.allowsDisplacement(false), "未减弱动态效果时应允许位移")
    try expect(!Theme.loopingAllowed(true, isLive: true), "减弱动态效果必须关闭循环动画")
    try expect(!Theme.loopingAllowed(false, isLive: false), "空闲状态不得循环")
    try expect(Theme.loopingAllowed(false, isLive: true), "真实运行状态才允许循环")
    try expect(
        !Theme.loopingAllowed(false, isLive: JobStatus.succeeded.isActive),
        "已结束任务不得保留状态点或知识轨迹循环"
    )
    try expect(
        Theme.loopingAllowed(false, isLive: JobStatus.analyzing.isActive),
        "处理中任务才允许状态点与知识轨迹循环"
    )

    try expect(
        Theme.hoverLiftOffset(
            reduceMotion: true,
            isEnabled: true,
            interactive: true,
            hovering: true,
            pressed: false
        ) == 0,
        "减弱动态效果不得位移"
    )
    try expect(
        Theme.hoverLiftOffset(
            reduceMotion: false,
            isEnabled: false,
            interactive: true,
            hovering: true,
            pressed: false
        ) == 0,
        "禁用控件不得产生悬停位移"
    )
}

func testWindowGlassReduceTransparencyForcesSolidOverlay() throws {
    try expect(
        Theme.windowOverlayOpacity(solidness: 0, isDark: true, reduceTransparency: true) == 1
            && Theme.windowOverlayOpacity(solidness: 0.28, isDark: false, reduceTransparency: true) == 1,
        "降低透明度时窗口覆盖必须完全实色"
    )
    try expect(
        Theme.windowOverlayOpacity(solidness: 0, isDark: true, darkTone: .black, reduceTransparency: true) == 1,
        "降低透明度时黑色底色也必须完全实色"
    )
    try expect(
        Theme.windowOverlayOpacity(solidness: 0, isDark: true, reduceTransparency: false) == 0
            && Theme.windowOverlayOpacity(solidness: 0, isDark: true, darkTone: .black, reduceTransparency: false) == 0,
        "未降低透明度时深色玻璃端仍完全通透"
    )
}

func testLanguageAndAppearancePreferences() throws {
    try expect(AppLanguage.allCases == [.chinese, .english], "语言设置只能提供中文和英文")
    try expect(AppLanguage.systemDefault(preferredLanguages: ["zh-Hans-SG"]) == .chinese, "简体中文系统应默认使用中文")
    try expect(AppLanguage.systemDefault(preferredLanguages: ["zh-Hant-TW"]) == .chinese, "繁体中文系统也应映射到产品中文")
    try expect(AppLanguage.systemDefault(preferredLanguages: ["en-SG"]) == .english, "英文系统应默认使用英文")
    try expect(AppLanguage.systemDefault(preferredLanguages: ["ja-JP"]) == .english, "未支持的系统语言应回退英文")
    try expect(AppLanguage.resolved("zh-Hans") == .chinese, "中文持久化值应可恢复")
    try expect(AppLanguage.resolved("en") == .english, "英文持久化值应可恢复")
    try expect(AppLanguage.resolved("invalid") == AppLanguage.systemDefault(), "无效语言值应回退系统映射")

    try expect(AppAppearance.resolved("dark") == .dark, "深色持久化值应可恢复")
    try expect(AppAppearance.allCases == [.dark, .light, .system], "外观选项顺序必须是深色、浅色、跟随系统")
    try expect(AppAppearance.resolved("light") == .light, "浅色持久化值应可恢复")
    try expect(AppAppearance.resolved("system") == .system, "跟随系统持久化值应可恢复")
    try expect(AppAppearance.resolved("invalid") == .system, "无效外观值应回退跟随系统")
    try expect(AppAppearance.dark.colorScheme == .dark, "深色必须映射到 dark color scheme")
    try expect(AppAppearance.light.colorScheme == .light, "浅色必须映射到 light color scheme")
    try expect(AppAppearance.system.colorScheme == nil, "跟随系统不得强制 color scheme")
    try expect(AppAppearance.dark.nsAppearance?.name == .darkAqua, "深色必须映射到 darkAqua")
    try expect(AppAppearance.light.nsAppearance?.name == .aqua, "浅色必须映射到 aqua")
    try expect(AppAppearance.system.nsAppearance == nil, "跟随系统不得强制 NSAppearance")

    try expect(
        DownloadMethod.allCases == [.ytDlp, .anonymousBrowser],
        "下载方式必须按 yt-dlp、匿名 Chrome 排列"
    )
    try expect(DownloadMethod.anonymousBrowser.rawValue == "browser", "匿名浏览器必须使用后端约定值 browser")
    try expect(DownloadMethod.ytDlp.rawValue == "yt_dlp", "yt-dlp 必须使用后端约定值 yt_dlp")
    try expect(DownloadMethod.resolved("yt_dlp") == .ytDlp, "yt-dlp 持久化值应可恢复")
    try expect(DownloadMethod.resolved("invalid") == .ytDlp, "无效下载方式应回退 yt-dlp")

    let defaults = InMemoryPreferences()
    defaults.set("invalid", forKey: DownloadMethod.storageKey)
    AppPreferences.bootstrap(defaults: defaults, preferredLanguages: ["en"])
    try expect(
        defaults.string(forKey: DownloadMethod.storageKey) == DownloadMethod.ytDlp.rawValue,
        "首次启动或无效配置必须持久化 yt-dlp 默认值"
    )
    try expect(DownloadFallback.resolved(nil), "缺少后备开关时默认必须开启")
    try expect(DownloadFallback.resolved(false) == false, "后备开关关闭值应可恢复")
    try expect(DownloadFallback.resolved("invalid"), "无效后备开关必须回退为开启")
    AppPreferences.bootstrap(defaults: defaults, preferredLanguages: ["en"])
    try expect(
        defaults.object(forKey: DownloadFallback.storageKey) as? Bool == true,
        "首次启动必须持久化下载后备默认开启"
    )
    try expect(
        !AppAppearance.needsSync(
            current: NSAppearance(named: .darkAqua),
            target: NSAppearance(named: .darkAqua)
        ),
        "重复应用同名外观会触发 AppKit 与 SwiftUI 的刷新反馈"
    )
    try expect(
        AppAppearance.needsSync(
            current: NSAppearance(named: .darkAqua),
            target: NSAppearance(named: .aqua)
        ),
        "不同外观必须触发同步"
    )
    try expect(
        !AppAppearance.needsSync(current: nil, target: nil),
        "跟随系统状态不得重复写入空外观"
    )
    try expect(
        AppAppearance.needsSync(current: NSAppearance(named: .darkAqua), target: nil),
        "从深色切到跟随系统必须清除 NSAppearance 覆盖"
    )
    try expect(
        AppAppearance.needsSync(current: nil, target: NSAppearance(named: .aqua)),
        "从跟随系统切到浅色必须写入外观"
    )

    let lightFill = windowSolidFillRGB(appearance: NSAppearance(named: .aqua)!)
    let darkFill = windowSolidFillRGB(appearance: NSAppearance(named: .darkAqua)!)
    try expect(
        lightFill.map { abs($0.0 - 1) < 0.001 && abs($0.1 - 1) < 0.001 && abs($0.2 - 1) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
        "浅色实色端必须是实心白"
    )
    try expect(
        darkFill.map { abs($0.0 - 0.16) < 0.001 && abs($0.1 - 0.16) < 0.001 && abs($0.2 - 0.16) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
        "深色实色端必须是微灰"
    )
    let lightBlackFill = windowBlackFillRGB(appearance: NSAppearance(named: .aqua)!)
    let darkBlackFill = windowBlackFillRGB(appearance: NSAppearance(named: .darkAqua)!)
    try expect(
        darkBlackFill.map { abs($0.0) < 0.001 && abs($0.1) < 0.001 && abs($0.2) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
        "深色黑色底色的实色端必须是纯黑"
    )
    try expect(
        lightBlackFill.map { abs($0.0 - 1) < 0.001 && abs($0.1 - 1) < 0.001 && abs($0.2 - 1) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
        "选择黑色底色时浅色实色端仍必须是实心白"
    )

    try expect(WindowDarkTone.allCases == [.gray, .black], "深色底色选项必须是灰色、黑色")
    try expect(WindowDarkTone.resolved(nil) == .gray, "缺少深色底色时默认必须是灰色")
    try expect(WindowDarkTone.resolved("invalid") == .gray, "无效深色底色必须回退灰色")
    for tone in WindowDarkTone.allCases {
        try expect(WindowDarkTone.resolved(tone.rawValue) == tone, "深色底色持久化值应可恢复：\(tone.rawValue)")
    }
    try expect(
        AppLocalization.text("40% 模糊", language: .english) == "40% blurred",
        "模糊滑杆读数应可本地化"
    )

    try expect(AppLocalization.text("搜索 2", language: .english) == "Search 2", "带参数的搜索状态应正确翻译")
    try expect(AppLocalization.text("视频体积超过限制（最大 2 GB）", language: .english) == "The video exceeds the size limit (maximum 2 GB)", "动态错误参数应保留")
    try expect(AppLocalization.text("12 tokens", language: .english) == "12 tokens", "token 计数应可本地化")
    try expect(AppLocalization.text("用户目录", language: .english) == "用户目录", "未知用户数据不得被擅自翻译")
}

func testLocalizedDurationsAndNestedMessages() throws {
    try expect(AppLocalization.duration(62, language: .english) == "1 min 2 sec", "英文时长应按数值格式化")
    try expect(AppLocalization.duration(9.6, language: .english) == "10 sec", "英文时长应四舍五入到秒")
    try expect(AppLocalization.duration(62, language: .chinese) == "1 分 2 秒", "中文时长保持原格式")
    let elapsed = "检索耗时 \(AppLocalization.duration(62, language: .english))"
    try expect(AppLocalization.text(elapsed, language: .english) == "Research time 1 min 2 sec", "检索耗时不得混入中文时长")
    try expect(
        AppLocalization.text("调用DeepSeek失败（HTTP 500）", language: .english) == "Request to DeepSeek failed (HTTP 500)",
        "嵌套的固定前缀应翻译，状态码保留"
    )
    try expect(
        AppLocalization.text("视频时长超过限制（最大 30 分钟）", language: .english)
            == "The video exceeds the duration limit (maximum 30 min)",
        "嵌在错误里的时长上限应翻译"
    )
    try expect(
        AppLocalization.text("联网核实 用户查询", language: .english) == "Web verification: 用户查询",
        "动态阶段只翻译前缀，查询词保留原文"
    )
    try expect(
        AppLocalization.text("无法删除「用户目录」：用户目录", language: .english) == "Unable to delete “用户目录”: 用户目录",
        "未知原因照原样显示"
    )
}

func testWindowGlassOverlayOpacityMapping() throws {
    let defaultSolidness = 0.28
    try expect(Theme.windowOverlayOpacity(solidness: 0, isDark: false) == 0, "浅色玻璃端必须完全通透")
    try expect(Theme.windowOverlayOpacity(solidness: 1, isDark: false) == 1, "浅色实色端必须完全不透明")
    try expect(Theme.windowOverlayOpacity(solidness: 0, isDark: true) == 0, "深色玻璃端必须完全通透")
    try expect(Theme.windowOverlayOpacity(solidness: 1, isDark: true) == 1, "深色实色端必须完全不透明")
    try expect(
        Theme.windowOverlayOpacity(solidness: defaultSolidness, isDark: false) == defaultSolidness,
        "浅色必须沿用线性滑杆映射"
    )
    let darkDefault = Theme.windowOverlayOpacity(solidness: defaultSolidness, isDark: true)
    try expect(darkDefault == defaultSolidness * defaultSolidness, "深色默认滑杆值必须走二次曲线")
    try expect(darkDefault < defaultSolidness * 0.5, "深色中低实色覆盖必须显著低于线性值")
    try expect(
        Theme.windowOverlayOpacity(solidness: -0.2, isDark: true) == 0
            && Theme.windowOverlayOpacity(solidness: 1.4, isDark: false) == 1,
        "滑杆越界必须夹到 0...1"
    )

    let samples = stride(from: 0.0, through: 1.0, by: 0.05).map { $0 }
    var previousLight = -1.0
    var previousDark = -1.0
    for value in samples {
        let light = Theme.windowOverlayOpacity(solidness: value, isDark: false)
        let dark = Theme.windowOverlayOpacity(solidness: value, isDark: true)
        try expect(light == value, "浅色映射必须保持线性")
        try expect(dark <= light, "深色中段覆盖不得高于浅色线性值")
        try expect(light >= previousLight, "浅色映射必须单调")
        try expect(dark >= previousDark, "深色映射必须单调")
        previousLight = light
        previousDark = dark
    }


    try expect(
        Theme.windowOverlayOpacity(solidness: 0, isDark: true, darkTone: .black) == 0
            && Theme.windowOverlayOpacity(solidness: 1, isDark: true, darkTone: .black) == 1,
        "深色黑色底色两端必须是完全通透和完全不透明"
    )
    try expect(
        Theme.windowOverlayOpacity(solidness: -0.2, isDark: true, darkTone: .black) == 0
            && Theme.windowOverlayOpacity(solidness: 1.4, isDark: true, darkTone: .black) == 1,
        "黑色底色滑杆越界必须夹到 0...1"
    )
    for value in samples {
        try expect(
            Theme.windowOverlayOpacity(solidness: value, isDark: true, darkTone: .black) == value,
            "深色黑色底色映射必须保持线性"
        )
        try expect(
            Theme.windowOverlayOpacity(solidness: value, isDark: false, darkTone: .black) == value,
            "浅色下黑色底色选项不得改变线性映射"
        )
    }
}

func testWindowBlurBlendOpacityMapping() throws {
    try expect(Theme.windowBlurBlendOpacity(blur: 0) == 0, "模糊滑杆为 0 时混合强度必须正好为 0，才能移除模糊层")
    try expect(Theme.windowBlurBlendOpacity(blur: 1) == 1, "模糊滑杆为 1 时必须达到完整系统模糊")
    try expect(
        Theme.windowBlurBlendOpacity(blur: -0.5) == 0
            && Theme.windowBlurBlendOpacity(blur: 1.5) == 1,
        "模糊滑杆越界必须夹到 0...1"
    )
    let defaultStrength = Theme.windowBlurBlendOpacity(blur: WindowAppearance.defaultBlur)
    try expect(
        defaultStrength > 0 && defaultStrength < 1,
        "默认模糊必须介于清晰和最大模糊之间"
    )
    try expect(
        (0...1).contains(WindowAppearance.defaultSolidness) && (0...1).contains(WindowAppearance.defaultBlur),
        "窗口透明度和模糊默认值必须在滑杆范围内"
    )
    try expect(WindowAppearance.blurKey != WindowAppearance.solidnessKey, "模糊和透明度必须分开持久化")

    var previous: CGFloat = -1
    for value in stride(from: 0.0, through: 1.0, by: 0.05) {
        let strength = Theme.windowBlurBlendOpacity(blur: value)
        try expect(strength > previous, "模糊混合强度必须严格单调递增")
        try expect(strength >= 0 && strength <= 1, "模糊混合强度不得超出 0...1")
        previous = strength
    }
}

@MainActor
func testWindowGlassUsesPublicSystemBackdrop() throws {
    _ = NSApplication.shared
    guard !NSWorkspace.shared.accessibilityDisplayShouldReduceTransparency else { return }
    let window = NSWindow(
        contentRect: NSRect(x: 0, y: 0, width: 400, height: 300),
        styleMask: [.titled],
        backing: .buffered,
        defer: false
    )
    window.isReleasedWhenClosed = false
    defer { window.close() }

    let root = Color.clear
        .frame(width: 400, height: 300)
        .windowGlass(solidness: 0.25, blur: 0.5, darkTone: .gray)
    let host = NSHostingView(rootView: root)
    window.contentView = host
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date().addingTimeInterval(0.1))

    func visualEffects(in view: NSView) -> [NSVisualEffectView] {
        let current = (view as? NSVisualEffectView).map { [$0] } ?? []
        return current + view.subviews.flatMap(visualEffects)
    }

    guard let backdrop = visualEffects(in: host).first(where: {
        $0.blendingMode == .behindWindow && $0.material == .underWindowBackground
    }) else {
        throw ContractFailure.failed("整窗背景必须创建 AppKit 公共的 behind-window 模糊层")
    }
    try expect(!backdrop.isHidden, "非零模糊强度不得隐藏系统背景层")
    try expect(
        abs(backdrop.alphaValue - Theme.windowBlurBlendOpacity(blur: 0.5)) < 0.001,
        "系统背景层必须使用主题映射后的混合强度"
    )
}

@MainActor
func testDownloadMethodPersistsWithoutRestartingBackend() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-download-method-\(UUID().uuidString)")
    let defaults = InMemoryPreferences()
    defer { try? manager.removeItem(at: root) }
    defaults.set(DownloadMethod.anonymousBrowser.rawValue, forKey: DownloadMethod.storageKey)
    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("未启动 worker 时切换下载方式不得发出 API 请求")
    }
    let state = AppState(
        api: makeClient(),
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )

    try expect(state.downloadMethod == .anonymousBrowser, "AppState 必须恢复已持久化的下载方式")
    let updated = await state.updateDownloadMethod(.ytDlp)
    try expect(updated, "未启动 worker 时应允许保存下载方式")
    try expect(state.downloadMethod == .ytDlp, "保存后界面状态必须更新")
    try expect(
        defaults.string(forKey: DownloadMethod.storageKey) == DownloadMethod.ytDlp.rawValue,
        "下载方式必须持久化到 UserDefaults"
    )
}

@MainActor
func testDownloadFallbackPreferenceDefaultsAndPersistsWithoutWorker() async throws {
    let manager = FileManager.default
    let identifier = UUID().uuidString
    let root = manager.temporaryDirectory.appending(path: "tidemark-download-fallback-\(identifier)")
    let defaults = InMemoryPreferences()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }

    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("未启动 worker 时切换下载后备不得发出 API 请求")
    }
    let initial = AppState(
        api: makeClient(),
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    try expect(initial.downloadFallbackEnabled, "缺少后备配置时默认必须允许改用另一种方式")

    let updated = await initial.updateDownloadFallbackEnabled(false)
    try expect(updated, "未启动 worker 时应允许保存下载后备开关")
    try expect(!initial.downloadFallbackEnabled, "关闭后备后界面状态必须更新")
    try expect(defaults.object(forKey: DownloadFallback.storageKey) as? Bool == false,
               "下载后备开关必须持久化到 UserDefaults")

    let reopened = AppState(
        api: makeClient(),
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace-2")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials-2")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    try expect(!reopened.downloadFallbackEnabled, "重建 AppState 后应恢复关闭的下载后备开关")

    defaults.set("invalid", forKey: DownloadFallback.storageKey)
    let invalid = AppState(
        api: makeClient(),
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace-3")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials-3")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    try expect(invalid.downloadFallbackEnabled, "无效后备配置必须回退为开启")
}

@MainActor
func testNoteEvidencePreferenceDefaultsAndPersistsWithoutWorker() async throws {
    let manager = FileManager.default
    let identifier = UUID().uuidString
    let root = manager.temporaryDirectory.appending(path: "tidemark-note-evidence-\(identifier)")
    let defaults = InMemoryPreferences()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }

    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("未启动 worker 时切换 evidence 输出不得发出 API 请求")
    }
    let initial = AppState(
        api: makeClient(),
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    try expect(initial.noteEvidenceEnabled, "缺少 evidence 配置时默认必须保留 evidence")

    let updated = await initial.updateNoteEvidenceEnabled(false)
    try expect(updated, "未启动 worker 时应允许保存 evidence 开关")
    try expect(!initial.noteEvidenceEnabled, "关闭 evidence 后界面状态必须更新")
    try expect(defaults.object(forKey: NoteEvidenceOutput.storageKey) as? Bool == false,
               "evidence 开关必须持久化到 UserDefaults")

    let reopened = AppState(
        api: makeClient(),
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace-2")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials-2")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    try expect(!reopened.noteEvidenceEnabled, "重建 AppState 后应恢复关闭的 evidence 开关")

    defaults.set("invalid", forKey: NoteEvidenceOutput.storageKey)
    let invalid = AppState(
        api: makeClient(),
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace-3")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials-3")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    try expect(invalid.noteEvidenceEnabled, "无效 evidence 配置必须回退为开启")
}

func testBackendLaunchConfigurationCarriesNoteEvidencePreference() throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-launch-config-\(UUID().uuidString)")
    let profile = sampleProfile(vaultPath: root.appending(path: "vault").path)
    let configuration = BackendLaunchConfiguration(
        profile: profile,
        dataDirectory: root.appending(path: "data"),
        manifestURL: root.appending(path: "workspace.json"),
        runtimeDirectory: root.appending(path: "runtime"),
        credentials: StoredCredentials(
            apiKey: "sk-test-0123456789abcdef0123",
            firecrawlAPIKey: "fc-test-0123456789abcdef"
        ),
        downloadMethod: .ytDlp,
        downloadFallbackEnabled: false,
        noteEvidenceEnabled: false
    )
    try expect(!configuration.downloadFallbackEnabled, "后端启动配置必须携带下载后备开关")
    try expect(!configuration.noteEvidenceEnabled, "后端启动配置必须携带 evidence 输出开关")
    try expect(configuration.credentials.firecrawlAPIKey == "fc-test-0123456789abcdef", "后端启动配置必须携带 Firecrawl Key")
}

func testGlassSegmentSelectionStyleFallsBackWithoutTransparency() throws {
    try expect(
        GlassSegmentSelectionStyle.resolved(reduceTransparency: false) == .glass,
        "默认应使用液态玻璃选中态"
    )
    try expect(
        GlassSegmentSelectionStyle.resolved(reduceTransparency: true) == .solid,
        "降低透明度时玻璃失效，必须回退到语义色实填"
    )
    try expect(
        GlassSegmentMetrics.travels(from: 0, to: 1, reduceMotion: false),
        "切换选项应播放流动动效"
    )
    try expect(
        !GlassSegmentMetrics.travels(from: 0, to: 1, reduceMotion: true),
        "减弱动态时不得做位移拉伸"
    )
    try expect(
        !GlassSegmentMetrics.travels(from: 1, to: 1, reduceMotion: false),
        "重复选中同一项不应触发动效"
    )
}

func testGlassSegmentStretchGrowsWithTravelDistance() throws {
    let filters = ["all", "processing", "needsAction", "succeeded"]
    let neighbour = GlassSegmentMetrics.stretch(from: "all", to: "processing", in: filters, reduceMotion: false)
    let across = GlassSegmentMetrics.stretch(from: "all", to: "succeeded", in: filters, reduceMotion: false)
    try expect(neighbour > 0, "相邻切换也要有拉伸")
    try expect(across > neighbour, "拖得越远，玻璃要拉得越长")
    try expect(
        across == GlassSegmentMetrics.stretch(from: "succeeded", to: "all", in: filters, reduceMotion: false),
        "拉伸只看距离，不分左右"
    )
    try expect(
        GlassSegmentMetrics.stretch(steps: 99) == Theme.segmentStretchCeiling,
        "再远也要被上限夹住，短胶囊才不会出框"
    )
    try expect(
        across <= Theme.segmentStretchCeiling,
        "四段筛选条的最远一跳不得超过上限"
    )
    try expect(
        GlassSegmentMetrics.stretch(from: "all", to: "succeeded", in: filters, reduceMotion: true) == 0,
        "减弱动态时拉伸恒为 0"
    )
    try expect(
        GlassSegmentMetrics.stretch(from: "all", to: "all", in: filters, reduceMotion: false) == 0,
        "重复选中同一项不拉伸"
    )
    try expect(GlassSegmentMetrics.stretch(steps: 0) == 0, "零距离没有拉伸")
    try expect(
        GlassSegmentMetrics.stretch(from: "all", to: "gone", in: filters, reduceMotion: false) == Theme.segmentStretch,
        "选项不在列表里时回退到相邻幅度，而不是不动"
    )
}

func testGlassSegmentStretchGeometryStaysBounded() throws {
    let rest = GlassSegmentMetrics.stretchScale(0)
    try expect(rest.width == 1 && rest.height == 1, "静止时玻璃不得变形")
    let peak = GlassSegmentMetrics.stretchScale(Theme.segmentStretchCeiling)
    try expect(peak.width > 1 && peak.height < 1, "移动中玻璃应横向拉伸、纵向压扁")
    try expect(peak.height > 0, "压扁不得把玻璃压没")
    try expect(
        GlassSegmentMetrics.stretchScale(Theme.segmentStretchCeiling * 10) == peak,
        "拉伸幅度必须夹在 Theme 标定的上限内"
    )
    try expect(
        GlassSegmentMetrics.stretchScale(-1) == rest,
        "负拉伸应回到静止形状"
    )
    try expect(
        Theme.segmentTrackCornerRadius >= Theme.segmentCornerRadius + Theme.segmentTrackPadding,
        "底槽圆角必须与选中玻璃同心，否则玻璃会切进槽壁"
    )
    try expect(
        Theme.segmentDisabledOpacity > 0 && Theme.segmentDisabledOpacity < 1,
        "禁用态要明显变淡但仍可见"
    )
    try expect(
        Theme.segmentLabelMinimumScale < 1 && Theme.segmentLabelMinimumScale >= 0.8,
        "窄侧栏里 label 可以缩一点，但缩过头就读不清了"
    )
}

@MainActor
func testCommandCommaTogglesSettingsOnlyWhileOnScreen() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-settings-toggle-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    try expect(!state.settingsPresented, "启动时不显示设置")
    state.toggleSettings(onScreen: true)
    try expect(state.settingsPresented, "⌘, 应打开设置")
    state.toggleSettings(onScreen: true)
    try expect(!state.settingsPresented, "设置已在屏幕上时 ⌘, 应收起")
    state.settingsPresented = true
    state.toggleSettings(onScreen: false)
    try expect(state.settingsPresented, "窗口关闭或最小化时 ⌘, 应重新显示设置而不是收起")
}

/// Stands in for UserDefaults so preference tests never write a plist into
/// ~/Library/Preferences.
final class InMemoryPreferences: PreferenceStore {
    private var values: [String: Any] = [:]

    func object(forKey defaultName: String) -> Any? { values[defaultName] }
    func string(forKey defaultName: String) -> String? { values[defaultName] as? String }
    func set(_ value: Any?, forKey defaultName: String) { values[defaultName] = value }
}
