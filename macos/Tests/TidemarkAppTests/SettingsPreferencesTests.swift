import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct SettingsPreferencesTests {} }

extension AppTests.SettingsPreferencesTests {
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

    @Test func testMotionPolicyRespectsReducedMotionAndIdleState() throws {
        #expect((0.10...0.12).contains(Theme.pressDuration), "按压时长必须落在 0.10–0.12 秒")
        #expect((0.16...0.18).contains(Theme.hoverDuration), "悬停时长必须落在 0.16–0.18 秒")
        #expect((0.24...0.30).contains(Theme.layoutDuration), "布局时长必须落在 0.24–0.30 秒")
        #expect((0.32...0.42).contains(Theme.successDuration), "成功反馈时长必须落在 0.32–0.42 秒")
        #expect(Theme.hoverLift == 1, "普通悬停位移必须是 1pt")
        #expect(Theme.emptyStateLift <= 3 && Theme.emptyStateLift >= 2, "空状态悬停位移必须落在 2–3pt")

        #expect(!Theme.allowsDisplacement(true), "减弱动态效果必须关闭位移、缩放、流光")
        #expect(Theme.allowsDisplacement(false), "未减弱动态效果时应允许位移")
        #expect(!Theme.loopingAllowed(true, isLive: true), "减弱动态效果必须关闭循环动画")
        #expect(!Theme.loopingAllowed(false, isLive: false), "空闲状态不得循环")
        #expect(Theme.loopingAllowed(false, isLive: true), "真实运行状态才允许循环")
        #expect(
            !Theme.loopingAllowed(false, isLive: JobStatus.succeeded.isActive),
            "已结束任务不得保留状态点或知识轨迹循环"
        )
        #expect(
            Theme.loopingAllowed(false, isLive: JobStatus.analyzing.isActive),
            "处理中任务才允许状态点与知识轨迹循环"
        )

        #expect(
            Theme.hoverLiftOffset(
                reduceMotion: true,
                isEnabled: true,
                interactive: true,
                hovering: true,
                pressed: false
            ) == 0,
            "减弱动态效果不得位移"
        )
        #expect(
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

    @Test func testWindowGlassReduceTransparencyForcesSolidOverlay() throws {
        #expect(
            Theme.windowOverlayOpacity(solidness: 0, isDark: true, reduceTransparency: true) == 1
                && Theme.windowOverlayOpacity(solidness: 0.28, isDark: false, reduceTransparency: true) == 1,
            "降低透明度时窗口覆盖必须完全实色"
        )
        #expect(
            Theme.windowOverlayOpacity(solidness: 0, isDark: true, darkTone: .black, reduceTransparency: true) == 1,
            "降低透明度时黑色底色也必须完全实色"
        )
        #expect(
            Theme.windowOverlayOpacity(solidness: 0, isDark: true, reduceTransparency: false) == 0
                && Theme.windowOverlayOpacity(solidness: 0, isDark: true, darkTone: .black, reduceTransparency: false) == 0,
            "未降低透明度时深色玻璃端仍完全通透"
        )
    }

    @Test func testLanguageAndAppearancePreferences() throws {
        #expect(AppLanguage.allCases == [.chinese, .english], "语言设置只能提供中文和英文")
        #expect(AppLanguage.systemDefault(preferredLanguages: ["zh-Hans-SG"]) == .chinese, "简体中文系统应默认使用中文")
        #expect(AppLanguage.systemDefault(preferredLanguages: ["zh-Hant-TW"]) == .chinese, "繁体中文系统也应映射到产品中文")
        #expect(AppLanguage.systemDefault(preferredLanguages: ["en-SG"]) == .english, "英文系统应默认使用英文")
        #expect(AppLanguage.systemDefault(preferredLanguages: ["ja-JP"]) == .english, "未支持的系统语言应回退英文")
        #expect(AppLanguage.resolved("zh-Hans") == .chinese, "中文持久化值应可恢复")
        #expect(AppLanguage.resolved("en") == .english, "英文持久化值应可恢复")
        #expect(AppLanguage.resolved("invalid") == AppLanguage.systemDefault(), "无效语言值应回退系统映射")

        #expect(AppAppearance.resolved("dark") == .dark, "深色持久化值应可恢复")
        #expect(AppAppearance.allCases == [.dark, .light, .system], "外观选项顺序必须是深色、浅色、跟随系统")
        #expect(AppAppearance.resolved("light") == .light, "浅色持久化值应可恢复")
        #expect(AppAppearance.resolved("system") == .system, "跟随系统持久化值应可恢复")
        #expect(AppAppearance.resolved("invalid") == .system, "无效外观值应回退跟随系统")
        #expect(AppAppearance.dark.colorScheme == .dark, "深色必须映射到 dark color scheme")
        #expect(AppAppearance.light.colorScheme == .light, "浅色必须映射到 light color scheme")
        #expect(AppAppearance.system.colorScheme == nil, "跟随系统不得强制 color scheme")
        #expect(AppAppearance.dark.nsAppearance?.name == .darkAqua, "深色必须映射到 darkAqua")
        #expect(AppAppearance.light.nsAppearance?.name == .aqua, "浅色必须映射到 aqua")
        #expect(AppAppearance.system.nsAppearance == nil, "跟随系统不得强制 NSAppearance")

        #expect(TranscriptionEngine.allCases == [.cloud, .qwen3, .apple], "转写方式必须按云端、Qwen3-ASR、Apple 排列")
        #expect(
            TranscriptionEngine.allCases.map(\.rawValue) == ["cloud", "qwen3", "apple"],
            "转写方式必须使用后端约定值"
        )
        #expect(TranscriptionEngine.resolved("apple") == .apple, "转写方式持久化值应可恢复")
        #expect(TranscriptionEngine.resolved("invalid") == .cloud, "无效转写方式应回退云端")
        #expect(VideoUnderstandingPreference.resolved(nil) == false, "视频理解默认必须关闭")
        #expect(VideoUnderstandingPreference.resolved("invalid") == false, "无效视频理解配置必须回退关闭")

        let defaults = InMemoryPreferences()
        defaults.set("invalid", forKey: TranscriptionEngine.storageKey)
        defaults.set("browser", forKey: "downloadMethod")
        defaults.set(false, forKey: "downloadFallbackEnabled")
        AppPreferences.bootstrap(defaults: defaults, preferredLanguages: ["en"])
        #expect(
            defaults.string(forKey: TranscriptionEngine.storageKey) == TranscriptionEngine.cloud.rawValue,
            "首次启动或无效配置必须持久化云端转写默认值"
        )
        #expect(
            defaults.object(forKey: VideoUnderstandingPreference.storageKey) as? Bool == false,
            "首次启动必须持久化视频理解默认关闭"
        )
        #expect(
            defaults.object(forKey: "downloadMethod") == nil && defaults.object(forKey: "downloadFallbackEnabled") == nil,
            "已退役的下载方式设置必须清除"
        )
        #expect(
            defaults.string(forKey: NoteLanguagePreference.storageKey) == NoteLanguagePreference.interface.rawValue,
            "首次启动必须持久化笔记语言跟随界面"
        )
        #expect(
            !AppAppearance.needsSync(
                current: NSAppearance(named: .darkAqua),
                target: NSAppearance(named: .darkAqua)
            ),
            "重复应用同名外观会触发 AppKit 与 SwiftUI 的刷新反馈"
        )
        #expect(
            AppAppearance.needsSync(
                current: NSAppearance(named: .darkAqua),
                target: NSAppearance(named: .aqua)
            ),
            "不同外观必须触发同步"
        )
        #expect(
            !AppAppearance.needsSync(current: nil, target: nil),
            "跟随系统状态不得重复写入空外观"
        )
        #expect(
            AppAppearance.needsSync(current: NSAppearance(named: .darkAqua), target: nil),
            "从深色切到跟随系统必须清除 NSAppearance 覆盖"
        )
        #expect(
            AppAppearance.needsSync(current: nil, target: NSAppearance(named: .aqua)),
            "从跟随系统切到浅色必须写入外观"
        )

        let lightFill = windowSolidFillRGB(appearance: NSAppearance(named: .aqua)!)
        let darkFill = windowSolidFillRGB(appearance: NSAppearance(named: .darkAqua)!)
        #expect(
            lightFill.map { abs($0.0 - 1) < 0.001 && abs($0.1 - 1) < 0.001 && abs($0.2 - 1) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
            "浅色实色端必须是实心白"
        )
        #expect(
            darkFill.map { abs($0.0 - 0.16) < 0.001 && abs($0.1 - 0.16) < 0.001 && abs($0.2 - 0.16) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
            "深色实色端必须是微灰"
        )
        let lightBlackFill = windowBlackFillRGB(appearance: NSAppearance(named: .aqua)!)
        let darkBlackFill = windowBlackFillRGB(appearance: NSAppearance(named: .darkAqua)!)
        #expect(
            darkBlackFill.map { abs($0.0) < 0.001 && abs($0.1) < 0.001 && abs($0.2) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
            "深色黑色底色的实色端必须是纯黑"
        )
        #expect(
            lightBlackFill.map { abs($0.0 - 1) < 0.001 && abs($0.1 - 1) < 0.001 && abs($0.2 - 1) < 0.001 && abs($0.3 - 1) < 0.001 } == true,
            "选择黑色底色时浅色实色端仍必须是实心白"
        )

        #expect(WindowDarkTone.allCases == [.gray, .black], "深色底色选项必须是灰色、黑色")
        #expect(WindowDarkTone.resolved(nil) == .gray, "缺少深色底色时默认必须是灰色")
        #expect(WindowDarkTone.resolved("invalid") == .gray, "无效深色底色必须回退灰色")
        for tone in WindowDarkTone.allCases {
            #expect(WindowDarkTone.resolved(tone.rawValue) == tone, "深色底色持久化值应可恢复：\(tone.rawValue)")
        }
        #expect(
            "{percent}% 模糊".localizedDisplay(for: .english, ["percent": .number(40)]) == "40% blurred",
            "模糊滑杆读数应可本地化"
        )

        #expect("搜索 {count}".localizedDisplay(for: .english, ["count": .number(2)]) == "Search 2", "带参数的搜索状态应正确翻译")
        #expect(
            AppText.localized("download.too_large", ["megabytes": .number(2048)]).resolved(.english)
                == "The video exceeds the size limit (maximum 2,048 MB)",
            "worker 消息的数字参数应按语言格式化"
        )
        #expect(AppLocalization.text("用户目录", language: .english) == "用户目录", "未知用户数据不得被擅自翻译")
    }

    @Test func testLocalizedDurationsAndNestedMessages() throws {
        #expect(AppLocalization.duration(62, language: .english) == "1 min 2 sec", "英文时长应按数值格式化")
        #expect(AppLocalization.duration(9.6, language: .english) == "10 sec", "英文时长应四舍五入到秒")
        #expect(AppLocalization.duration(62, language: .chinese) == "1 分 2 秒", "中文时长保持原格式")
        let elapsed: [String: AppText] = ["duration": .verbatim(AppLocalization.duration(62, language: .english))]
        #expect("检索耗时 {duration}".localizedDisplay(for: .english, elapsed) == "Research time 1 min 2 sec", "检索耗时不得混入中文时长")
        let failed = AppText.localized("model.request_status", [
            "action": .localized("model.action.call", ["model": .localized("model.label.deepseek")]),
            "status": .number(500),
        ])
        #expect(failed.resolved(.english) == "Request to DeepSeek failed (HTTP 500)", "嵌套的固定前缀应翻译，状态码保留")
        #expect(failed.resolved(.chinese) == "调用DeepSeek失败（HTTP 500）", "中文同样由代码组装")
        #expect(
            AppText.localized("model.search_model_unavailable", ["model": .verbatim("deepseek-v4-flash-0731")]).resolved(.english)
                == "The built-in model deepseek-v4-flash-0731 used by Bailian search is no longer available. Configure Firecrawl in Settings, or update Tidemark.",
            "内置搜索模型下线的提示应翻译，模型名保留"
        )
        let tooLong = { (minutes: Int) in AppText.localized("download.too_long", ["minutes": .number(minutes)]).resolved(.english) }
        #expect(tooLong(30) == "The video exceeds the duration limit (maximum 30 minutes)", "嵌在错误里的时长上限应翻译")
        #expect(tooLong(1) == "The video exceeds the duration limit (maximum 1 minute)", "计数为 1 时用单数")
        #expect(
            AppText.localized("stage.verifying_query", ["query": .verbatim("设置")]).resolved(.english) == "Web verification: 设置",
            "查询词是内容，即使恰好等于界面文案也保留原文"
        )
        let notes = AppText.localized("draft.check_failed", ["issues": .list([.localized("note.wiki_link"), .localized("note.highlights")])])
        #expect(
            notes.resolved(.english) == "The draft failed checks: Wiki links are not allowed; At most two highlights",
            "问题列表逐项翻译，用分号连接"
        )
        #expect(notes.resolved(.chinese).hasPrefix("草稿未通过检查：不得包含 Wiki 链接；"), "中文问题列表用中文分号")
        #expect(
            "无法删除「{title}」：{reason}".localizedDisplay(for: .english, ["title": .verbatim("用户目录"), "reason": .verbatim("用户目录")])
                == "Unable to delete “用户目录”: 用户目录",
            "未知原因照原样显示"
        )
        #expect(
            AppText.localized("stage.unknown_code").resolved(.english) == "stage.unknown_code",
            "未知代码显示代码本身，而不是空白"
        )
    }

    @Test func testEnglishCountsUseSingularForOne() throws {
        #expect("{count} 个视频排队中".localizedDisplay(for: .english, ["count": .number(1)]) == "1 video queued", "1 个视频排队应为单数")
        #expect("{count} 个视频排队中".localizedDisplay(for: .english, ["count": .number(3)]) == "3 videos queued", "多个视频排队应为复数")
        #expect("{count} 个视频排队中".localizedDisplay(for: .chinese, ["count": .number(1)]) == "1 个视频排队中", "中文不分单复数")
        let summary = CreateJobsResponse(jobs: [Job(id: "a", status: .queued)], skipped: [], failed: [])
        #expect(summary.summaryBanner.message.resolved(.english) == "Submitted 1 link; organizing now.", "提交 1 条应为单数")
    }

    @Test func testWindowGlassOverlayOpacityMapping() throws {
        let defaultSolidness = 0.28
        #expect(Theme.windowOverlayOpacity(solidness: 0, isDark: false) == 0, "浅色玻璃端必须完全通透")
        #expect(Theme.windowOverlayOpacity(solidness: 1, isDark: false) == 1, "浅色实色端必须完全不透明")
        #expect(Theme.windowOverlayOpacity(solidness: 0, isDark: true) == 0, "深色玻璃端必须完全通透")
        #expect(Theme.windowOverlayOpacity(solidness: 1, isDark: true) == 1, "深色实色端必须完全不透明")
        #expect(
            Theme.windowOverlayOpacity(solidness: defaultSolidness, isDark: false) == defaultSolidness,
            "浅色必须沿用线性滑杆映射"
        )
        let darkDefault = Theme.windowOverlayOpacity(solidness: defaultSolidness, isDark: true)
        #expect(darkDefault == defaultSolidness * defaultSolidness, "深色默认滑杆值必须走二次曲线")
        #expect(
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
            #expect(light == value, "浅色映射必须保持线性")
            #expect(dark <= light, "深色中段覆盖不得高于浅色线性值")
            #expect(light >= previousLight, "浅色映射必须单调")
            #expect(dark >= previousDark, "深色映射必须单调")
            previousLight = light
            previousDark = dark
        }

        #expect(
            Theme.windowOverlayOpacity(solidness: 0, isDark: true, darkTone: .black) == 0
                && Theme.windowOverlayOpacity(solidness: 1, isDark: true, darkTone: .black) == 1,
            "深色黑色底色两端必须是完全通透和完全不透明"
        )
        #expect(
            Theme.windowOverlayOpacity(solidness: -0.2, isDark: true, darkTone: .black) == 0
                && Theme.windowOverlayOpacity(solidness: 1.4, isDark: true, darkTone: .black) == 1,
            "黑色底色滑杆越界必须夹到 0...1"
        )
        for value in samples {
            #expect(
                Theme.windowOverlayOpacity(solidness: value, isDark: true, darkTone: .black) == value,
                "深色黑色底色映射必须保持线性"
            )
            #expect(
                Theme.windowOverlayOpacity(solidness: value, isDark: false, darkTone: .black) == value,
                "浅色下黑色底色选项不得改变线性映射"
            )
        }
    }

    @Test func testWindowBlurBlendOpacityMapping() throws {
        #expect(Theme.windowBlurBlendOpacity(blur: 0) == 0, "模糊滑杆为 0 时混合强度必须正好为 0，才能移除模糊层")
        #expect(Theme.windowBlurBlendOpacity(blur: 1) == 1, "模糊滑杆为 1 时必须达到完整系统模糊")
        #expect(
            Theme.windowBlurBlendOpacity(blur: -0.5) == 0
                && Theme.windowBlurBlendOpacity(blur: 1.5) == 1,
            "模糊滑杆越界必须夹到 0...1"
        )
        let defaultStrength = Theme.windowBlurBlendOpacity(blur: WindowAppearance.defaultBlur)
        #expect(
            defaultStrength > 0 && defaultStrength < 1,
            "默认模糊必须介于清晰和最大模糊之间"
        )
        #expect(
            (0...1).contains(WindowAppearance.defaultSolidness) && (0...1).contains(WindowAppearance.defaultBlur),
            "窗口透明度和模糊默认值必须在滑杆范围内"
        )
        #expect(WindowAppearance.blurKey != WindowAppearance.solidnessKey, "模糊和透明度必须分开持久化")

        var previous: CGFloat = -1
        for value in stride(from: 0.0, through: 1.0, by: 0.05) {
            let strength = Theme.windowBlurBlendOpacity(blur: value)
            #expect(strength > previous, "模糊混合强度必须严格单调递增")
            #expect(strength >= 0 && strength <= 1, "模糊混合强度不得超出 0...1")
            previous = strength
        }
    }

    @MainActor
    @Test func testWindowGlassUsesPublicSystemBackdrop() throws {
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

        let backdrops = visualEffects(in: host).filter {
            $0.blendingMode == .behindWindow && $0.material == .underWindowBackground
        }
        let backdrop = try #require(backdrops.first, "整窗背景必须创建 AppKit 公共的 behind-window 模糊层")
        #expect(!backdrop.isHidden, "非零模糊强度不得隐藏系统背景层")
        #expect(
            abs(backdrop.alphaValue - Theme.windowBlurBlendOpacity(blur: 0.5)) < 0.001,
            "系统背景层必须使用主题映射后的混合强度"
        )
    }

    @MainActor
    @Test func testProcessingPreferencesPersistWithoutWorker() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-preferences-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        MockURLProtocol.handler = { _ in
            throw unexpectedRequest("未启动 worker 时切换设置不得发出 API 请求")
        }
        let defaults = InMemoryPreferences()
        func reopened() -> AppState {
            isolatedAppState(root: root.appending(path: UUID().uuidString), defaults: defaults)
        }

        defaults.set(TranscriptionEngine.apple.rawValue, forKey: TranscriptionEngine.storageKey)
        let state = reopened()
        #expect(state.transcriptionEngine == .apple, "AppState 必须恢复已持久化的转写方式")
        #expect(!state.videoUnderstandingEnabled && state.noteEvidenceEnabled, "缺少配置时视频理解默认关闭、evidence 默认开启")

        let saved = [
            await state.updateTranscriptionEngine(.qwen3),
            await state.updateVideoUnderstandingEnabled(true),
            await state.updateNoteEvidenceEnabled(false),
        ]
        #expect(saved == [true, true, true], "未启动 worker 时应允许保存转写方式、视频理解与 evidence 开关")
        #expect(
            state.transcriptionEngine == .qwen3 && state.videoUnderstandingEnabled && !state.noteEvidenceEnabled,
            "保存后界面状态必须更新"
        )
        let restored = reopened()
        #expect(
            restored.transcriptionEngine == .qwen3 && restored.videoUnderstandingEnabled && !restored.noteEvidenceEnabled,
            "重建 AppState 后应恢复保存的设置"
        )

        defaults.set("invalid", forKey: TranscriptionEngine.storageKey)
        defaults.set("invalid", forKey: VideoUnderstandingPreference.storageKey)
        defaults.set("invalid", forKey: NoteEvidenceOutput.storageKey)
        let invalid = reopened()
        #expect(
            invalid.transcriptionEngine == .cloud && !invalid.videoUnderstandingEnabled && invalid.noteEvidenceEnabled,
            "无效配置必须回退为云端、视频理解关闭、evidence 开启"
        )
    }

    @MainActor
    @Test func testNoteLanguageFollowsTheInterfaceUntilChosen() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-note-language-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        MockURLProtocol.handler = { _ in
            throw unexpectedRequest("未启动 worker 时切换笔记语言不得发出 API 请求")
        }
        let defaults = InMemoryPreferences()
        func reopened() -> AppState {
            isolatedAppState(root: root.appending(path: UUID().uuidString), defaults: defaults)
        }

        defaults.set(AppLanguage.english.rawValue, forKey: AppLanguage.storageKey)
        let state = reopened()
        #expect(state.noteLanguagePreference == .interface, "缺少配置时笔记语言跟随界面")
        #expect(state.noteLanguage == "en", "英文界面跟随界面时笔记用英文")
        defaults.set(AppLanguage.chinese.rawValue, forKey: AppLanguage.storageKey)
        #expect(state.noteLanguage == "zh", "切到中文界面后跟随界面的笔记语言随之变为中文")

        let saved = await state.updateNoteLanguagePreference(.english)
        #expect(saved, "未启动 worker 时应允许保存笔记语言")
        #expect(state.noteLanguage == "en", "选定 English 后不再跟随中文界面")
        let restored = reopened()
        #expect(restored.noteLanguagePreference == .english, "重建 AppState 后应恢复笔记语言")

        defaults.set("invalid", forKey: NoteLanguagePreference.storageKey)
        #expect(reopened().noteLanguagePreference == .interface, "无效配置必须回退为跟随界面")
        #expect(
            NoteLanguagePreference.allCases.map { $0.noteLanguage(interface: .english) } == ["en", "zh", "en"],
            "worker 只收到 zh 或 en"
        )
    }

    @Test func testGlassSegmentSelectionStyleFallsBackWithoutTransparency() throws {
        #expect(
            GlassSegmentSelectionStyle.resolved(reduceTransparency: false) == .glass,
            "默认应使用液态玻璃选中态"
        )
        #expect(
            GlassSegmentSelectionStyle.resolved(reduceTransparency: true) == .solid,
            "降低透明度时玻璃失效，必须回退到语义色实填"
        )
        #expect(
            GlassSegmentMetrics.travels(from: 0, to: 1, reduceMotion: false),
            "切换选项应播放流动动效"
        )
        #expect(
            !GlassSegmentMetrics.travels(from: 0, to: 1, reduceMotion: true),
            "减弱动态时不得做位移拉伸"
        )
        #expect(
            !GlassSegmentMetrics.travels(from: 1, to: 1, reduceMotion: false),
            "重复选中同一项不应触发动效"
        )
    }

    @Test func testGlassSegmentStretchGrowsWithTravelDistance() throws {
        let filters = ["all", "processing", "needsAction", "succeeded"]
        let neighbour = GlassSegmentMetrics.stretch(from: "all", to: "processing", in: filters, reduceMotion: false)
        let across = GlassSegmentMetrics.stretch(from: "all", to: "succeeded", in: filters, reduceMotion: false)
        #expect(neighbour > 0, "相邻切换也要有拉伸")
        #expect(across > neighbour, "拖得越远，玻璃要拉得越长")
        #expect(
            across == GlassSegmentMetrics.stretch(from: "succeeded", to: "all", in: filters, reduceMotion: false),
            "拉伸只看距离，不分左右"
        )
        #expect(
            GlassSegmentMetrics.stretch(steps: 99) == Theme.segmentStretchCeiling,
            "再远也要被上限夹住，短胶囊才不会出框"
        )
        #expect(
            across <= Theme.segmentStretchCeiling,
            "四段筛选条的最远一跳不得超过上限"
        )
        #expect(
            GlassSegmentMetrics.stretch(from: "all", to: "succeeded", in: filters, reduceMotion: true) == 0,
            "减弱动态时拉伸恒为 0"
        )
        #expect(
            GlassSegmentMetrics.stretch(from: "all", to: "all", in: filters, reduceMotion: false) == 0,
            "重复选中同一项不拉伸"
        )
        #expect(GlassSegmentMetrics.stretch(steps: 0) == 0, "零距离没有拉伸")
        #expect(
            GlassSegmentMetrics.stretch(from: "all", to: "gone", in: filters, reduceMotion: false) == Theme.segmentStretch,
            "选项不在列表里时回退到相邻幅度，而不是不动"
        )
    }

    @Test func testGlassSegmentStretchGeometryStaysBounded() throws {
        let rest = GlassSegmentMetrics.stretchScale(0)
        #expect(rest.width == 1 && rest.height == 1, "静止时玻璃不得变形")
        let peak = GlassSegmentMetrics.stretchScale(Theme.segmentStretchCeiling)
        #expect(peak.width > 1 && peak.height < 1, "移动中玻璃应横向拉伸、纵向压扁")
        #expect(peak.height > 0, "压扁不得把玻璃压没")
        #expect(
            GlassSegmentMetrics.stretchScale(Theme.segmentStretchCeiling * 10) == peak,
            "拉伸幅度必须夹在 Theme 标定的上限内"
        )
        #expect(
            GlassSegmentMetrics.stretchScale(-1) == rest,
            "负拉伸应回到静止形状"
        )
        #expect(
            Theme.segmentTrackCornerRadius >= Theme.segmentCornerRadius + Theme.segmentTrackPadding,
            "底槽圆角必须与选中玻璃同心，否则玻璃会切进槽壁"
        )
        #expect(
            Theme.segmentDisabledOpacity > 0 && Theme.segmentDisabledOpacity < 1,
            "禁用态要明显变淡但仍可见"
        )
        #expect(
            Theme.segmentLabelMinimumScale < 1 && Theme.segmentLabelMinimumScale >= 0.8,
            "窄侧栏里 label 可以缩一点，但缩过头就读不清了"
        )
    }

    @MainActor
    @Test func testCommandCommaTogglesSettingsOnlyWhileOnScreen() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-settings-toggle-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        #expect(!state.settingsPresented, "启动时不显示设置")
        state.toggleSettings(onScreen: true)
        #expect(state.settingsPresented, "⌘, 应打开设置")
        state.toggleSettings(onScreen: true)
        #expect(!state.settingsPresented, "设置已在屏幕上时 ⌘, 应收起")
        state.settingsPresented = true
        state.toggleSettings(onScreen: false)
        #expect(state.settingsPresented, "窗口关闭或最小化时 ⌘, 应重新显示设置而不是收起")
    }

    @Test func testSettingsCardGrowsWithTheWindowButKeepsItVisible() throws {
        let margin = Theme.settingsCardMargin
        let defaultWindow = Theme.settingsCardSize(in: CGSize(width: 1120, height: 760))
        #expect(defaultWindow.width > Theme.settingsCardMinSize.width, "默认窗口里设置卡片应比最小尺寸宽")
        #expect(defaultWindow.height <= 760 - 2 * margin, "设置卡片上下必须留出边距")
        let fullScreen = Theme.settingsCardSize(in: CGSize(width: 1728, height: 1117))
        #expect(fullScreen == Theme.settingsCardMaxSize, "大窗口里设置卡片停在最大尺寸，不铺满窗口")
        let smallest = Theme.settingsCardSize(in: CGSize(width: 760, height: 560))
        #expect(smallest.width <= 760 - 2 * margin && smallest.height <= 560 - 2 * margin, "最小窗口里设置卡片仍留出边距")
        #expect(smallest.width >= Theme.settingsCardMinSize.width, "窗口放得下时不得窄于最小宽度")
    }
}
