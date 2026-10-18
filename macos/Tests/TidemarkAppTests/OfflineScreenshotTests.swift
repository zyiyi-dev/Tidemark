import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct OfflineScreenshotTests {} }

extension AppTests.OfflineScreenshotTests {
    @MainActor
    @Test func testDraftPreviewRendersInBothAppearances() throws {
        let markdown = """
        # 复利为什么需要时间

        > [!abstract] 核心摘要
        > 复利的效果集中在后期。
        > - 前几年增长很慢
        > - 时间越长差距越大

        ## 复利是怎么滚起来的

        作者认为前 5 年的收益几乎看不出来。

        > [!tip] 补充
        > 复利曲线前段平缓、后段陡峭，“72 法则”可以粗算翻倍时间。

        | 年限 | 本金 | 年化 | 期末 |
        |---|---|---|---|
        | 5 年 | 10 万 | 8% | 14.7 万 |
        | 20 年 | 10 万 | 8% | **46.6 万** |

        ```mermaid
        flowchart LR
          A["本金"] --> B["产生收益"] --> C["收益再投入"] --> A
        ```

        作者说每天定投能让收益翻三倍。

        > [!warning] 未核实
        > “每天定投能让收益翻三倍”与查到的来源不符，引用或照做前请自行核对。

        ## 自己算一算

        ```python
        principal, rate = 10, 0.08  # 本金（万）、年化
        print(round(principal * (1 + rate) ** 20, 1))  # 46.6
        ```

        ## 总结

        越早开始越好。
        """
        let capture = ProcessInfo.processInfo.environment["TIDEMARK_CAPTURE_UI"] == "1"
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-preview-\(UUID().uuidString)")
        if capture { try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true) }
        for scheme in [ColorScheme.light, .dark] {
            let content = DraftMarkdownPreview(markdown: markdown)
                .padding(24)
                .frame(width: 700)
                .background(.background)
                .environment(\.appLanguage, .chinese)
                .environment(\.colorScheme, scheme)
                .preferredColorScheme(scheme)
            let renderer = ImageRenderer(content: content)
            renderer.scale = 2
            let picture = try #require(renderer.nsImage, "草稿预览必须能离线渲染")
            let tiff = try #require(picture.tiffRepresentation, "草稿预览必须能离线渲染")
            let bitmap = try #require(NSBitmapImageRep(data: tiff), "草稿预览必须能离线渲染")
            let png = try #require(bitmap.representation(using: .png, properties: [:]), "草稿预览必须能离线渲染")
            #expect(picture.size.width == 700 && picture.size.height > 300 && png.count > 1000, "草稿预览尺寸和内容异常")
            if capture {
                let path = root.appending(path: scheme == .light ? "light.png" : "dark.png")
                try png.write(to: path)
                print("草稿预览检查图：\(path.path)")
            }
        }
    }

    @MainActor
    @Test func testDraftPreviewTurnsListMarkersIntoBullets() throws {
        let cases: [(String, String)] = [
            ("- 保留数字", "• 保留数字"),
            ("  * 嵌套项", "  • 嵌套项"),
            ("+ 另一项", "• 另一项"),
            ("**加粗**", "**加粗**"),
            ("---", "---"),
            ("-不是列表", "-不是列表"),
            ("1. 有序项", "1. 有序项"),
        ]
        for (line, expected) in cases {
            let actual = DraftMarkdownPreview.bulletLine(line)
            #expect(actual == expected, "列表标记转换错误：\(line) → \(actual)")
        }
    }

    @MainActor
    @Test func testDraftPreviewParsesPipeTables() throws {
        let table = DraftMarkdownPreview.table("""
        | 年限 | 本金 | 年化 |
        |:---|:---:|---:|
        | 5 年 | 10 万 | **8%** |
        | 20 年 | a \\| b |
        """)
        #expect(table?.header == ["年限", "本金", "年化"], "表头解析错误：\(String(describing: table))")
        #expect(table?.alignments == [.leading, .center, .trailing], "表格对齐解析错误")
        #expect(
            table?.rows == [["5 年", "10 万", "**8%**"], ["20 年", "a | b", ""]],
            "表格行必须丢掉分隔行、保留行内 Markdown、按表头补齐：\(String(describing: table?.rows))"
        )
        let bare = DraftMarkdownPreview.table("a | b\n--- | ---\n1 | 2 | 3")
        #expect(bare?.rows == [["1", "2"]], "无外侧竖线的表格也要解析，多余单元格截掉")
        #expect(DraftMarkdownPreview.table("| a | b |\n| 1 | 2 |") == nil, "缺少分隔行时不是表格")
        #expect(DraftMarkdownPreview.table("| a | b |\n|---|") == nil, "分隔行列数必须与表头一致")
    }

    @MainActor
    @Test func testDraftPreviewNamesMermaidKinds() throws {
        let cases: [(String, DraftMarkdownPreview.MermaidKind)] = [
            ("flowchart LR\n  A --> B", .flowchart),
            ("graph TD\n  A --> B", .flowchart),
            ("%%{init: {}}%%\n\nmindmap\n  root", .mindmap),
            ("sequenceDiagram\n  A->>B: hi", .sequence),
            ("timeline\n  2020 : 开始", .timeline),
            ("pie\n  \"a\" : 1", .other),
            ("", .other),
        ]
        for (source, expected) in cases {
            let actual = DraftMarkdownPreview.mermaidKind(source)
            #expect(actual == expected, "Mermaid 类型识别错误：\(source) → \(actual)")
        }
    }

    @MainActor
    @Test func testDraftPreviewSetsUnverifiedCalloutsApart() throws {
        let tip = DraftMarkdownPreview.parsedCallout("> [!tip] 补充\n> 复利曲线前段平缓。")
        #expect(
            tip == .init(kind: "tip", title: "补充", body: "复利曲线前段平缓。"),
            "补充块要用块里写的标题：\(tip)"
        )
        let warning = DraftMarkdownPreview.parsedCallout("> [!warning] 未核实\n> 以下说法暂未找到可靠来源证实：\n> - 甲")
        #expect(warning.kind == "warning" && warning.title == "未核实", "未核实块解析错误：\(warning)")
        let untitled = DraftMarkdownPreview.parsedCallout("> [!note]\n> 正文")
        #expect(untitled.title.isEmpty && untitled.body == "正文", "无标题 Callout 由界面补默认标题")
        for kind in ["warning", "Caution"] {
            #expect(DraftMarkdownPreview.calloutTone(kind) == .warning, "\(kind) 必须用警示色")
        }
        for kind in ["tip", "abstract", "note", ""] {
            #expect(DraftMarkdownPreview.calloutTone(kind) == .ink, "\(kind) 保持墨色")
        }
    }

    @MainActor
    @Test func testDraftPreviewStylesEnglishCalloutsByKindNotTitle() throws {
        // The worker writes these titles for English notes; the style comes from the kind alone.
        let pairs = [
            ("> [!abstract] 核心摘要\n> 结论", "> [!abstract] Key takeaways\n> Conclusion"),
            ("> [!tip] 补充\n> 背景", "> [!tip] Added context\n> Background"),
            ("> [!warning] 未核实\n> 甲", "> [!warning] Unverified\n> A"),
            ("> [!warning] 质量提示\n> 乙", "> [!warning] Quality warning\n> B"),
        ]
        for (chinese, english) in pairs {
            let zh = DraftMarkdownPreview.parsedCallout(chinese)
            let en = DraftMarkdownPreview.parsedCallout(english)
            #expect(zh.kind == en.kind, "英文 Callout 的类型必须与中文一致：\(en)")
            #expect(
                DraftMarkdownPreview.calloutTone(zh.kind) == DraftMarkdownPreview.calloutTone(en.kind),
                "英文 Callout 必须与中文同样着色：\(en)"
            )
        }
        let unverified = DraftMarkdownPreview.parsedCallout("> [!warning] Unverified\n> A")
        #expect(unverified.title == "Unverified" && DraftMarkdownPreview.calloutTone(unverified.kind) == .warning, "英文未核实块用警示色")
    }

    /// Offline renders of the settings pages and first-launch setup. Runs only
    /// with `TIDEMARK_CAPTURE_UI=1` and exports preview images for manual review;
    /// nothing compares them automatically.
    ///
    /// `ImageRenderer` leaves `Form` empty, so these pages use the same hosted
    /// window snapshot as the workbench. Onboarding hides its form scroll
    /// background, so the snapshot root paints an opaque window background;
    /// otherwise light text is drawn on a clear backing and disappears.
    @MainActor
    @Test func testSettingsAndOnboardingRenderInBothAppearances() throws {
        guard ProcessInfo.processInfo.environment["TIDEMARK_CAPTURE_UI"] == "1" else { return }
        _ = NSApplication.shared
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-chrome-\(UUID().uuidString)")
        try manager.createDirectory(at: root, withIntermediateDirectories: true)
        // @AppStorage reads the standard defaults, so the pinned values go into its
        // in-memory argument domain, which outranks the persistent one and is never
        // written to ~/Library/Preferences.
        let previousArguments = UserDefaults.standard.volatileDomain(forName: UserDefaults.argumentDomain)
        var pinned: [String: Any] = [
            AppLanguage.storageKey: AppLanguage.chinese.rawValue,
            WindowAppearance.solidnessKey: WindowAppearance.defaultSolidness,
            WindowAppearance.blurKey: WindowAppearance.defaultBlur,
            WindowDarkTone.storageKey: WindowDarkTone.gray.rawValue,
            TranscriptionEngine.storageKey: TranscriptionEngine.cloud.rawValue,
            VideoUnderstandingPreference.storageKey: false,
            NoteEvidenceOutput.storageKey: true,
        ]
        func pin() {
            UserDefaults.standard.setVolatileDomain(previousArguments.merging(pinned) { $1 }, forName: UserDefaults.argumentDomain)
        }
        let previousAppearance = NSApp.appearance
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 600, height: 900),
            styleMask: [.titled],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        defer {
            NSApp.appearance = previousAppearance
            window.close()
            UserDefaults.standard.setVolatileDomain(previousArguments, forName: UserDefaults.argumentDomain)
        }
        pin()

        let state = isolatedAppState(root: root.appending(path: "state"))
        let profileID = UUID(uuidString: "00000000-0000-0000-0000-000000000001")!
        let profile = sampleProfile(id: profileID, name: "知识库", vaultPath: "/Vaults/Knowledge")
        try state.workspaceStore.save(profile)
        state.activeWorkspace = profile
        state.dependencies = readyDependencies()
        // No key saved yet, so the API and General pages show what needs one.
        state.recordSavedCredentials(StoredCredentials())
        state.health = readyHealthStatus()

        func settle(_ view: NSView) {
            view.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.4))
        }
        func capture<V: View>(
            _ content: V, name: String, scheme: ColorScheme, size: NSSize, language: AppLanguage = .chinese
        ) throws {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            NSApp.appearance = appearance
            window.appearance = appearance
            window.setContentSize(size)
            let host = NSHostingView(rootView: content
                .environment(\.appLanguage, language)
                .environment(\.colorScheme, scheme)
                .preferredColorScheme(scheme)
                .transaction { $0.disablesAnimations = true }
                .background(Color(nsColor: .windowBackgroundColor))
            )
            host.appearance = appearance
            host.frame = NSRect(origin: .zero, size: size)
            window.isOpaque = true
            window.backgroundColor = .windowBackgroundColor
            window.contentView = host
            settle(host)
            let png = try pngSnapshot(of: host, name: name)
            #expect(png.count > 1000, "\(name) 内容异常")
            let path = root.appending(path: "\(name).png")
            try png.write(to: path)
            print("界面检查图：\(path.path)")
        }

        state.runningVersion = AppVersion("1.0.0")
        let pages: [(SettingsPage, String)] = [
            (.api, "api"), (.general, "general"), (.workspace, "workspace"), (.dependencies, "dependencies"), (.about, "about"),
        ]
        for scheme in [ColorScheme.light, .dark] {
            pinned[AppAppearance.storageKey] = scheme == .dark ? AppAppearance.dark.rawValue : AppAppearance.light.rawValue
            pin()
            let schemeName = scheme == .dark ? "dark" : "light"
            for (page, pageName) in pages {
                try capture(
                    SettingsView(initialPage: page).environmentObject(state),
                    name: "settings-\(pageName)-\(schemeName)",
                    scheme: scheme,
                    // The card's width; taller than the card so a whole page exports.
                    size: NSSize(width: Theme.settingsCardMaxSize.width, height: 1360)
                )
            }
            state.updateCheck = .available(sampleRelease("1.1.0"))
            for language in [AppLanguage.chinese, .english] {
                try capture(
                    SettingsView(initialPage: .about).environmentObject(state),
                    name: "settings-about-update\(language == .english ? "-en" : "")-\(schemeName)",
                    scheme: scheme,
                    size: NSSize(width: Theme.settingsCardMaxSize.width, height: 900),
                    language: language
                )
            }
            state.updateCheck = .current
            try capture(
                SettingsView(initialPage: .about).environmentObject(state),
                name: "settings-about-current-\(schemeName)",
                scheme: scheme,
                size: NSSize(width: Theme.settingsCardMaxSize.width, height: 900)
            )
            state.updateCheck = .idle
            try capture(
                SettingsView(initialPage: .general).environmentObject(state),
                name: "settings-general-en-\(schemeName)",
                scheme: scheme,
                size: NSSize(width: Theme.settingsCardMaxSize.width, height: 1360),
                language: .english
            )
            state.activeWorkspace = nil
            state.recordSavedCredentials(StoredCredentials())
            state.vaultInspection = VaultInspection(
                status: .confirmed,
                selectedURL: URL(filePath: "/Vaults/Knowledge"),
                vaultURL: URL(filePath: "/Vaults/Knowledge"),
                suggestedVaultURL: nil,
                fallbackExists: true,
                candidateCategories: [
                    WorkspaceCategory(path: "技术", parentPath: "", description: ""),
                    WorkspaceCategory(path: "待归类", parentPath: "", description: "低置信度"),
                ],
                message: "已识别可复用的现有目录"
            )
            // A first run with no key: the key hint lists what the defaults would
            // need it for, and the usage notice closes the form.
            for language in [AppLanguage.chinese, .english] {
                let suffix = language == .english ? "-en" : ""
                try capture(
                    OnboardingView().environmentObject(state),
                    name: "onboarding\(suffix)-\(schemeName)",
                    scheme: scheme,
                    size: NSSize(width: 720, height: 1400),
                    language: language
                )
                try capture(
                    UsageNoticePopover(),
                    name: "usage-notice\(suffix)-\(schemeName)",
                    scheme: scheme,
                    size: NSSize(width: Theme.usageNoticeWidth, height: 300),
                    language: language
                )
            }
            // A key left on this Mac by an earlier install, plus a custom model
            // and Firecrawl, for the filled-in variants of both pages.
            let credentials = root.appending(path: "state/credentials/credentials.json")
            try state.credentialStore.save(StoredCredentials(
                apiKey: "sk-test-00000000000000000000",
                ingestionModel: CustomModelConfiguration(
                    baseURL: "https://models.example.com/v1",
                    apiKey: "test-model-key",
                    requestFormat: .openAIChat,
                    model: "example-model"
                ),
                firecrawlAPIKey: "fc-test-00000000"
            ))
            state.reloadCredentialState()
            try capture(
                OnboardingView().environmentObject(state),
                name: "onboarding-saved-key-\(schemeName)",
                scheme: scheme,
                size: NSSize(width: 720, height: 1080)
            )
            state.activeWorkspace = profile
            state.vaultInspection = nil
            try capture(
                SettingsView(initialPage: .api).environmentObject(state),
                name: "settings-api-configured-\(schemeName)",
                scheme: scheme,
                size: NSSize(width: Theme.settingsCardMaxSize.width, height: 1360)
            )
            try manager.removeItem(at: credentials)
            state.activeWorkspace = profile
            state.recordSavedCredentials(StoredCredentials())
            state.vaultInspection = nil
        }
    }

    /// Settings is a card laid over the glass workbench, so it brings its own
    /// solid paper: in a clear, non-opaque window (the workbench out of full
    /// screen) every corner and edge of the card must be fully opaque, or the
    /// workbench and desktop show through as a second pane of glass.
    @MainActor
    @Test func testSettingsPagePaintsAnOpaqueBackground() throws {
        _ = NSApplication.shared
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-settings-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        let size = Theme.settingsCardMaxSize
        let window = NSWindow(
            contentRect: NSRect(origin: .zero, size: size),
            styleMask: [.titled, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.titlebarAppearsTransparent = true
        window.isOpaque = false
        window.backgroundColor = .clear
        defer { window.close() }
        for scheme in [ColorScheme.light, .dark] {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            window.appearance = appearance
            let host = NSHostingView(rootView: SettingsView(initialPage: .general)
                .environmentObject(state)
                .environment(\.appLanguage, .chinese)
                .environment(\.colorScheme, scheme)
                .transaction { $0.disablesAnimations = true }
            )
            host.appearance = appearance
            host.frame = NSRect(origin: .zero, size: size)
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.3))
            let bitmap = try #require(host.bitmapImageRepForCachingDisplay(in: host.bounds), "设置页必须能离线渲染")
            host.cacheDisplay(in: host.bounds, to: bitmap)
            let (w, h) = (bitmap.pixelsWide, bitmap.pixelsHigh)
            let points = [
                (1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2),
                (w / 2, 1), (w / 2, h - 2), (1, h / 2), (w - 2, h / 2),
            ]
            for (x, y) in points {
                let alpha = bitmap.colorAt(x: x, y: y)?.alphaComponent ?? 0
                #expect(alpha == 1, "设置页背景必须不透明（\(scheme) 像素 \(x),\(y) alpha=\(alpha)）")
            }
        }
    }

    /// Hidden settings pages stay alive for their scroll position, but their
    /// fields must leave the Tab focus chain.
    @MainActor
    @Test func testHiddenSettingsPagesLeaveTheFocusChain() throws {
        _ = NSApplication.shared
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-settings-focus-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        let size = Theme.settingsCardMaxSize
        let window = NSWindow(
            contentRect: NSRect(origin: .zero, size: size),
            styleMask: [.titled],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        defer { window.close() }
        func enabledTextFields(showing page: SettingsPage) -> Int {
            let host = NSHostingView(rootView: SettingsView(initialPage: page)
                .environmentObject(state)
                .environment(\.appLanguage, .chinese)
                .transaction { $0.disablesAnimations = true }
            )
            host.frame = NSRect(origin: .zero, size: size)
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.3))
            func fields(in view: NSView) -> [NSTextField] {
                ((view as? NSTextField).map { [$0] } ?? []) + view.subviews.flatMap(fields)
            }
            return fields(in: host).filter { $0.isEditable && $0.isEnabled }.count
        }
        #expect(enabledTextFields(showing: .api) > 0, "API 页自身的输入框必须可编辑，检测才有意义")
        #expect(enabledTextFields(showing: .general) == 0, "隐藏的 API 页输入框不得留在键盘焦点链")
    }

    /// Selectable text is hosted in its own AppKit view; the text part of a
    /// failed job's error was once shown upside down while its icon stayed
    /// upright. SwiftUI transitions must never write a transform onto that
    /// view's backing layer. While capturing, also exports the failed-job detail
    /// with its error text in both appearances.
    @MainActor
    @Test func testFailedJobErrorTextStaysUntransformed() throws {
        _ = NSApplication.shared
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-failed-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let error = AppText.localized("model.length_limit")
        let running = Job(id: "failed", title: "一条视频", status: .analyzing, progress: 58, stage: .localized("stage.analyzing_needs"))
        let failed = Job(id: "failed", title: "一条视频", status: .failed, progress: 58, stage: .localized("stage.analyzing_needs"), error: error)
        let state = isolatedAppState(root: root)
        state.jobs = [running]
        state.selectedJobID = "failed"
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 700),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        let previousAppearance = NSApp.appearance
        defer {
            NSApp.appearance = previousAppearance
            window.close()
        }
        func selectableTextViews(_ view: NSView) -> [NSView] {
            (String(describing: type(of: view)).contains("TextInteraction") ? [view] : [])
                + view.subviews.flatMap(selectableTextViews)
        }
        func install(_ scheme: ColorScheme) -> NSView {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            NSApp.appearance = appearance
            window.appearance = appearance
            let host = NSHostingView(rootView: WorkbenchView()
                .environmentObject(state)
                .environment(\.appLanguage, .chinese)
                .environment(\.colorScheme, scheme)
                .background(Theme.surface))
            host.appearance = appearance
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.3))
            return host
        }

        let host = install(.dark)
        withAnimation(.linear(duration: 0.4)) { state.jobs = [failed] }
        var sampled = 0
        for _ in 0..<6 {
            RunLoop.current.run(until: Date().addingTimeInterval(0.04))
            for view in selectableTextViews(host) {
                sampled += 1
                let transform = view.layer?.presentation()?.transform ?? view.layer?.transform ?? CATransform3DIdentity
                #expect(CATransform3DIsIdentity(transform), "可选中的错误文字入场时不得给 AppKit 图层写入变换")
            }
        }
        // The CI runner's macOS 26.6 shows no such view here, so only macOS 27
        // and later must have one to sample.
        if #available(macOS 27, *) {
            #expect(sampled > 0, "失败任务详情必须把错误文字渲染为可选中文本")
        }

        guard ProcessInfo.processInfo.environment["TIDEMARK_CAPTURE_UI"] == "1" else { return }
        let directory = manager.temporaryDirectory.appending(path: "tidemark-failed-shots-\(UUID().uuidString)")
        try manager.createDirectory(at: directory, withIntermediateDirectories: true)
        for scheme in [ColorScheme.dark, .light] {
            let png = try pngSnapshot(of: install(scheme), name: "失败任务详情")
            let path = directory.appending(path: "failed-error-\(scheme == .dark ? "dark" : "light").png")
            try png.write(to: path)
            print("失败任务截图：\(path.path)")
        }
    }

    /// The "Move to…" map hugs a short tree and scrolls a long one instead of
    /// growing past the screen.  While capturing, exports both appearances.
    @MainActor
    @Test func testCategoryMapPickerRendersInBothAppearances() throws {
        _ = NSApplication.shared
        let capture = ProcessInfo.processInfo.environment["TIDEMARK_CAPTURE_UI"] == "1"
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-move-map-\(UUID().uuidString)")
        if capture { try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true) }
        let long = [
            "AI 工具实战", "AI 工具实战/AI 写作", "AI 工具实战/MCP 与部署", "AI 工具实战/PPT 制作", "AI 工具实战/数据与爬虫",
            "AI 知识与原理", "AI 知识与原理/基础概念", "AI 知识与原理/学习路线", "Claude Code", "Git 与版本管理", "Java",
            "生活技能", "生活技能/个人成长与搞钱", "生活技能/大学规划", "生活技能/心智成长", "生活技能/求职与实习",
            "计算机网络", "计算机网络/SSE 与 WebSocket", "计算机网络/内网穿透与远程访问", "软件工程", "软件工程/CI 与 CD 与 DevOps",
        ]
        // Ink draws itself in on appear, which needs a window.
        let window = NSWindow(contentRect: .zero, styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.close() }
        func hosted(_ paths: [String], current: String? = "生活技能/大学规划", scheme: ColorScheme) -> NSHostingView<some View> {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            let host = NSHostingView(rootView: CategoryMapPicker(
                paths: paths,
                suggestion: "软件工程/交付",
                current: current,
                onMove: { _, _ in },
                onCancel: {}
            )
            .environment(\.appLanguage, .chinese)
            .environment(\.colorScheme, scheme)
            .transaction { $0.disablesAnimations = true }
            .background(Color(nsColor: .windowBackgroundColor)))
            host.appearance = appearance
            window.appearance = appearance
            window.setContentSize(host.fittingSize)
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            // Long enough for the last branch to finish drawing in.
            RunLoop.current.run(until: Date().addingTimeInterval(capture ? 1.5 : 0.1))
            return host
        }
        let cases: [(String, [String], ColorScheme)] = [
            ("short", ["Java", "生活技能/大学规划", "软件工程"], .light),
            ("light", long, .light),
            ("dark", long, .dark),
        ]
        for (name, paths, scheme) in cases {
            let host = hosted(paths, scheme: scheme)
            let size = host.fittingSize
            if name == "short" {
                #expect(size.width == 360 && size.height < 360, "目录少时地图应贴合内容：\(size)")
            } else {
                #expect(size.height < 640, "目录多时地图应滚动而不是无限变高：\(size)")
            }
            guard capture else { continue }
            let path = root.appending(path: "\(name).png")
            try pngSnapshot(of: host, name: "移动目录地图").write(to: path)
            print("移动目录地图检查图：\(path.path)")
        }
        // Third-level folders stay folded unless the note sits among them.
        let deep = ["技术", "技术/前端", "技术/人工智能", "技术/人工智能/模型", "技术/人工智能/推理"]
        let folded = hosted(deep, current: "技术/前端", scheme: .light).fittingSize.height
        let opened = hosted(deep, current: "技术/人工智能/模型", scheme: .light)
        #expect(
            opened.fittingSize.height == folded + 2 * CategoryMapPicker.rowHeight,
            "当前目录在三级时应展开它所在的那一支：\(folded) → \(opened.fittingSize.height)"
        )
        if capture {
            let path = root.appending(path: "deep.png")
            try pngSnapshot(of: opened, name: "移动目录地图").write(to: path)
            print("移动目录地图检查图：\(path.path)")
        }
    }

    /// Setup lists the vault's folders as the same tree as "Move to…", one
    /// 28-point row per folder, rather than a switch per full path, and picks
    /// where low-confidence notes go from that tree too.  While capturing,
    /// exports both appearances.
    @MainActor
    @Test func testCategoryChecklistDrawsTheFolderTree() throws {
        _ = NSApplication.shared
        let capture = ProcessInfo.processInfo.environment["TIDEMARK_CAPTURE_UI"] == "1"
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-checklist-\(UUID().uuidString)")
        if capture { try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true) }
        let paths = [
            "AI 工具实战", "AI 工具实战/AI 写作", "AI 工具实战/MCP 与部署", "AI 工具实战/PPT 制作",
            "AI 知识与原理", "AI 知识与原理/基础概念", "AI 知识与原理/学习路线",
            "Java", "技术", "技术/人工智能", "技术/人工智能/模型", "技术/人工智能/推理", "待归类",
        ]
        let window = NSWindow(contentRect: .zero, styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.close() }
        for scheme in [ColorScheme.light, .dark] {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            let host = NSHostingView(rootView: Form {
                Section {
                    CategoryChecklist(
                        paths: paths,
                        // 人工智能 folds 1 of its 2 ticked: "1/2".
                        isOn: { path in .constant(!["AI 工具实战/MCP 与部署", "Java", "技术/人工智能/模型"].contains(path)) },
                        fallbackPath: "待归类"
                    )
                }
            }
            .formStyle(.grouped)
            .frame(width: 640)
            .fixedSize(horizontal: false, vertical: true)
            .environment(\.appLanguage, .chinese)
            .environment(\.colorScheme, scheme)
            .transaction { $0.disablesAnimations = true }
            .background(Color(nsColor: .windowBackgroundColor)))
            host.appearance = appearance
            window.appearance = appearance
            window.setContentSize(host.fittingSize)
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(capture ? 1.5 : 0.1))
            // 模型 and 推理 stay folded under 技术/人工智能.
            let rows = CGFloat(paths.count - 2) * CategoryMapPicker.rowHeight
            #expect(host.fittingSize.height > rows && host.fittingSize.height < rows + 160, "每个显示的目录应占一行树形行：\(host.fittingSize)")
            // Without 待归类 on disk it leads the tree as a new folder.
            func fallbackTree(_ selection: String) -> NSHostingView<some View> {
                NSHostingView(rootView: FallbackFolderTree(
                    paths: paths.filter { $0 != "待归类" },
                    selection: selection,
                    onPick: { _ in }
                )
                .environment(\.appLanguage, .chinese)
                .environment(\.colorScheme, scheme)
                .transaction { $0.disablesAnimations = true }
                .background(Color(nsColor: .windowBackgroundColor)))
            }
            let fallback = fallbackTree("技术/人工智能/模型")
            fallback.appearance = appearance
            #expect(fallback.fittingSize.width == 360, "低置信度目录树应与移动目录地图同宽：\(fallback.fittingSize)")
            #expect(
                fallback.fittingSize.height == fallbackTree("技术/人工智能").fittingSize.height + 2 * CategoryMapPicker.rowHeight,
                "已选目录在三级时应展开它所在的那一支：\(fallback.fittingSize)"
            )
            guard capture else { continue }
            let schemeName = scheme == .dark ? "dark" : "light"
            let path = root.appending(path: "\(schemeName).png")
            try pngSnapshot(of: host, name: "输出分类目录树").write(to: path)
            print("输出分类目录树检查图：\(path.path)")
            window.setContentSize(fallback.fittingSize)
            window.contentView = fallback
            fallback.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(1.5))
            let fallbackPath = root.appending(path: "fallback-\(schemeName).png")
            try pngSnapshot(of: fallback, name: "低置信度目录树").write(to: fallbackPath)
            print("低置信度目录树检查图：\(fallbackPath.path)")
        }
    }

    /// The journey log follows the road in the status card: done stages carry
    /// their own time and a line about them, the current one says what the
    /// worker is doing, and stages ahead stay blank.
    @MainActor
    @Test func testJourneyLogFollowsTheRoad() throws {
        var job = Job(id: "journey", title: "一条视频", status: .verifying, progress: 80, stage: .localized("stage.verifying_query", ["query": .verbatim("某个问题")]))
        job.asrSeconds = 192
        job.inputTokens = 80_000
        job.outputTokens = 6_839
        job.details = JobDetails(stageTimings: ["download": 12, "transcribe": 40])
        let entries = JourneyLog.entries(for: job, snapshot: job.knowledgeFlow, language: .chinese)
        #expect(entries.map(\.kind) == [.complete, .complete, .complete, .current, .pending], "手记各站状态应与进度路一致")
        #expect(entries[0].seconds == 12 && entries[1].seconds == 40 && entries[2].seconds == nil, "各站只显示自己阶段的耗时")
        #expect(entries[1].note == "转写了 3 分 12 秒 的音频", "转写站应写出音频时长：\(entries[1].note)")
        #expect(entries[2].note == "读写了 86.8k tokens", "理解站应写出 token 数：\(entries[2].note)")
        #expect(entries[3].note == "联网核实 某个问题", "当前站应说明 worker 正在做什么")
        #expect(entries[4].note.isEmpty, "还没走到的站不写说明")
        let english = JourneyLog.entries(for: job, snapshot: job.knowledgeFlow, language: .english)
        #expect(english[1].note == "Transcribed 3 min 12 sec of audio", "英文转写说明错误：\(english[1].note)")
        #expect(english[3].note == "Web verification: 某个问题", "英文当前站应翻译 worker 阶段：\(english[3].note)")

        job.status = .failed
        job.error = .localized("research.failed")
        let failed = JourneyLog.entries(for: job, snapshot: job.knowledgeFlow, language: .chinese)
        #expect(failed[3].kind == .warning && failed[3].note == "在这一步停下了", "失败任务应停在出错的那一站")
        let queued = Job(id: "queued", status: .queued)
        let waiting = JourneyLog.entries(for: queued, snapshot: queued.knowledgeFlow, language: .chinese)
        #expect(waiting[0].kind == .current && waiting[0].note == "排队等待", "排队任务应在第一站等待")

        var stored = Job(id: "stored", status: .succeeded)
        stored.details = JobDetails(category: "AI 工具实战")
        let filed = JourneyLog.entries(for: stored, snapshot: stored.knowledgeFlow, language: .chinese)
        #expect(filed.allSatisfy { $0.kind == .complete } && filed[4].note == "放进了「AI 工具实战」", "入库站应写出归档目录")
    }

    /// Capture only: the welcome storyboard, a job mid-way with Clawd talking
    /// and the journey log, and a stored job, in both appearances.
    @MainActor
    @Test func testLivelyScenesRenderInBothAppearances() throws {
        guard ProcessInfo.processInfo.environment["TIDEMARK_CAPTURE_UI"] == "1" else { return }
        _ = NSApplication.shared
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-scenes-\(UUID().uuidString)")
        try manager.createDirectory(at: root, withIntermediateDirectories: true)
        let state = isolatedAppState(root: root.appending(path: "state"))

        var research = ResearchState.empty
        research.provider = "bailian"
        research.status = "searching"
        research.searchCount = 4
        research.readCount = 2
        research.currentQuery = "Claude Code 子代理"
        var verifying = Job(id: "verifying", title: "三分钟看懂 Claude Code 子代理", status: .verifying, progress: 78, stage: .localized("stage.verifying_query", ["query": .verbatim("Claude Code 子代理")]))
        verifying.asrSeconds = 192
        verifying.inputTokens = 42_000
        verifying.outputTokens = 3_100
        verifying.details = JobDetails(category: "Claude Code", stageTimings: ["download": 12, "transcribe": 41], researchState: research)
        let transcribing = Job(id: "transcribing", title: "Git 分支到底怎么用", status: .transcribing, progress: 40, stage: .localized("stage.uploading_audio"))
        let queued = Job(id: "queued", title: "大学四年怎么规划", status: .queued)
        var stored = Job(id: "stored", title: "SSE 和 WebSocket 的区别", status: .succeeded, progress: 100)
        stored.completedAt = ISO8601DateFormatter().string(from: Date())
        stored.finalPath = "计算机网络/SSE 与 WebSocket/SSE 和 WebSocket 的区别.md"
        stored.asrSeconds = 263
        stored.searchCount = 6
        stored.inputTokens = 80_000
        stored.outputTokens = 6_839
        stored.details = JobDetails(
            reviewUsed: true, reviewStatus: "pass", category: "计算机网络/SSE 与 WebSocket",
            stageTimings: ["download": 9, "transcribe": 52, "analysis": 64, "search": 38, "write": 2, "total": 171]
        )

        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1200, height: 860),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        let previousAppearance = NSApp.appearance
        defer {
            NSApp.appearance = previousAppearance
            window.close()
        }
        func capture(_ name: String, scheme: ColorScheme) throws {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            NSApp.appearance = appearance
            window.appearance = appearance
            let host = NSHostingView(rootView: WorkbenchView()
                .environmentObject(state)
                .environment(\.appLanguage, .chinese)
                // As the App root sets it; otherwise "6 秒钟前" follows the test runner's English.
                .environment(\.locale, AppLanguage.chinese.locale)
                .environment(\.colorScheme, scheme)
                .background(Theme.surface))
            host.appearance = appearance
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            // Long enough for every panel and stop to finish drawing itself in.
            RunLoop.current.run(until: Date().addingTimeInterval(1.8))
            let png = try pngSnapshot(of: host, name: name)
            let path = root.appending(path: "\(name)-\(scheme == .dark ? "dark" : "light").png")
            try png.write(to: path)
            print("场景检查图：\(path.path)")
        }
        window.setContentSize(NSSize(width: 1000, height: 580))
        state.jobs = []
        try capture("welcome-short", scheme: .dark)
        window.setContentSize(NSSize(width: 1200, height: 860))
        for scheme in [ColorScheme.light, .dark] {
            state.jobs = []
            state.selectedJobID = nil
            try capture("welcome", scheme: scheme)
            state.feed("https://v.douyin.com/iAbC123/ https://v.douyin.com/iXyZ789/")
            state.feed("看看这个 https://v.douyin.com/iQwE456/ 复制打开")
            try capture("fed", scheme: scheme)
            state.input = ""
            state.jobs = [verifying, transcribing, queued, stored]
            state.selectedJobID = "verifying"
            try capture("verifying", scheme: scheme)
            state.selectedJobID = "stored"
            try capture("stored", scheme: scheme)
        }
    }

    /// The welcome page must never outgrow a short window, or the Clawd at its foot
    /// under it goes with the bottom.  Its minimum height
    /// once forced the window taller than asked: past the bottom of the screen
    /// when windowed, and clipped at the bottom in full screen, where the window
    /// cannot grow.
    @MainActor
    @Test func testWelcomePageFitsShortWindows() throws {
        _ = NSApplication.shared
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-short-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 900, height: 420),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.close() }
        // 560 is the window minimum; the toolbar takes about 52 of it.
        for height in [500.0, 560.0] {
            window.setContentSize(NSSize(width: 900, height: height))
            let host = NSHostingView(rootView: WorkbenchView()
                .environmentObject(state)
                .environment(\.appLanguage, .english)
                .background(Theme.surface))
            window.contentView = host
            let asked = window.frame.height
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.3))
            #expect(
                window.frame.height <= asked + 1,
                "欢迎页不得把窗口撑高：要求 \(Int(asked))，实际 \(Int(window.frame.height))。全屏时底部会被裁掉，窗口时会超出屏幕"
            )
        }
    }
}
