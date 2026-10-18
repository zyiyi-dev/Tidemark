import SwiftUI

struct SettingsView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @AppStorage(AppLanguage.storageKey) private var languageRawValue = AppLanguage.systemDefault().rawValue
    @AppStorage(AppAppearance.storageKey) private var appearanceRawValue = AppAppearance.system.rawValue
    @AppStorage(WindowAppearance.solidnessKey) private var solidness = WindowAppearance.defaultSolidness
    @AppStorage(WindowAppearance.blurKey) private var blur = WindowAppearance.defaultBlur
    @AppStorage(WindowDarkTone.storageKey) private var darkToneRawValue = WindowDarkTone.gray.rawValue
    @State private var page: SettingsPage = .api
    @State private var savePhase: PrimaryActionPhase = .idle
    @State private var testingProvider: SearchProvider?
    @State private var message: AppText = ""
    @State private var messageIsError = true

    init(initialPage: SettingsPage = .api) {
        _page = State(initialValue: initialPage)
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            VStack(spacing: 0) {
                pageContent
                // Clawd waves at each page he is shown, then keeps it company.
                LivelyClawd(mode: clawdMode, cell: 2.2, road: [.plain], greets: true, greetsAgainOn: page)
                    .padding(.horizontal, 24)
                    .padding(.bottom, 12)
            }
        }
        .animation(Theme.motion(reduceMotion, Theme.hover), value: page)
        .animation(Theme.motion(reduceMotion), value: message)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: savePhase)
        .animation(Theme.motion(reduceMotion), value: state.dependencies)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: state.dependencyCheckActivity)
        .onChange(of: languageRawValue) { previous, _ in
            Task { await state.interfaceLanguageChanged(from: AppLanguage.resolved(previous)) }
        }
        // A card laid over the workbench, not a pane of glass: the solid,
        // dotted paper of the full-screen workbench, in or out of full
        // screen, so nothing underneath shows through.
        .background {
            ZStack {
                Theme.fullScreenPageFill
                NotebookDots()
            }
            .ignoresSafeArea()
            .allowsHitTesting(false)
        }
        .onExitCommand { state.settingsPresented = false }
    }

    /// Tabs centred under the card's top edge, and the way back to the
    /// workbench at the trailing end.
    private var header: some View {
        ZStack(alignment: .trailing) {
            SettingsTabBar(page: $page)
                .frame(maxWidth: .infinity)
            Button("完成".localizedDisplay(for: appLanguage)) { state.settingsPresented = false }
                .buttonStyle(InkButtonStyle())
                .help("关闭设置（⌘, 或 Esc）".localizedDisplay(for: appLanguage))
        }
        .padding(.top, Theme.settingsHeaderTopPadding)
        .padding(.horizontal, Theme.settingsHeaderSideInset)
    }

    /// He checks along while a test or a dependency check runs, carries the
    /// save, cheers when it lands and frets over an error.
    private var clawdMode: ClawdStage.Mode {
        switch savePhase {
        case .success: return .cheering
        case .submitting: return .storing
        case .idle: break
        }
        if testingProvider != nil || state.dependencyCheckActivity != .idle || state.updateCheck.isBusy { return .verifying }
        if messageIsError && !message.isEmpty { return .trouble }
        if page == .dependencies && !state.dependencies.ready { return .trouble }
        return .idle
    }

    /// All pages stay alive and are cross-faded, so each keeps its own
    /// scroll position the way the system tab view did.
    private var pageContent: some View {
        ZStack {
            pageForm(.api) {
                SettingsAPIPage(
                    savePhase: $savePhase,
                    testingProvider: $testingProvider,
                    message: $message,
                    messageIsError: $messageIsError
                )
            }
            pageForm(.general) {
                SettingsGeneralPage(
                    languageRawValue: $languageRawValue,
                    appearanceRawValue: $appearanceRawValue,
                    solidness: $solidness,
                    blur: $blur,
                    darkToneRawValue: $darkToneRawValue
                )
            }
            pageForm(.workspace) { SettingsWorkspacePage() }
            pageForm(.dependencies) { SettingsDependenciesPage() }
            pageForm(.about) { SettingsAboutPage() }
        }
    }

    private func pageForm<Content: View>(
        _ value: SettingsPage,
        @ViewBuilder content: () -> Content
    ) -> some View {
        let visible = page == value
        return Form {
            content()
        }
        .formStyle(.grouped)
        .scrollContentBackground(.hidden)
        .opacity(visible ? 1 : 0)
        .allowsHitTesting(visible)
        // Hit testing does not cover the Tab key: a hidden page's fields
        // must leave the focus chain, or typing lands in fields no one sees.
        .disabled(!visible)
        .accessibilityHidden(!visible)
    }
}

private struct SettingsAPIPage: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    /// What is on disk; the fields below are edits until saved.
    @State private var stored: StoredCredentials?
    @State private var apiKey = ""
    @State private var revealAPIKey = false
    @State private var usesCustomModel = false
    @State private var ingestionBaseURL = ""
    @State private var ingestionAPIKey = ""
    @State private var revealIngestionAPIKey = false
    @State private var ingestionRequestFormat: ModelRequestFormat = .dashscope
    @State private var ingestionModel = ""
    @State private var searchProvider: SearchProvider = .bailian
    @State private var firecrawlAPIKey = ""
    @State private var revealFirecrawlAPIKey = false
    @State private var searchTestResult: SearchTestResult?
    @Binding var savePhase: PrimaryActionPhase
    @Binding var testingProvider: SearchProvider?
    @Binding var message: AppText
    @Binding var messageIsError: Bool

    var body: some View {
        apiSections
            .onAppear { loadStoredFields() }
    }

    @ViewBuilder
    private var apiSections: some View {
        Section {
            let missing = bailianKeyMissingFor
            RevealableAPIKeyField(title: "API Key", prompt: missing.isEmpty ? "选填" : "必填", text: $apiKey, revealed: $revealAPIKey)
            Text("云端转写、内置整理模型、百炼搜索和视频理解用这个 Key；这几项都不用时可以留空。")
                .font(.caption).foregroundStyle(.secondary)
            if !missing.isEmpty {
                VStack(alignment: .leading, spacing: 3) {
                    pendingNote("还没有填写，当前设置里这几项要用它：")
                    ForEach(missing, id: \.self) { feature in
                        Text(feature.remedy.localizedDisplay(for: appLanguage))
                    }
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.leading, 22)
                }
            }
        } header: {
            SettingsSectionTitle(title: "阿里云百炼")
        }
        .disabled(isSaving)

        modelSection
            .disabled(isSaving)

        searchSection
    }

    /// A successful save reloads the stored fields, which would drop anything
    /// typed while it ran, so the fields wait for it.
    private var isSaving: Bool { savePhase == .submitting }

    private var modelSection: some View {
        Section {
            GlassSegmentedControl(values: [false, true], selection: $usesCustomModel) { custom in
                Text((custom ? "自定义" : "内置").localizedDisplay(for: appLanguage))
            }
            .accessibilityLabel("整理模型".localizedDisplay(for: appLanguage))
            if usesCustomModel {
                Picker("请求格式", selection: $ingestionRequestFormat) {
                    ForEach(ModelRequestFormat.allCases, id: \.self) { format in
                        Text(format.label.localizedDisplay(for: appLanguage)).tag(format)
                    }
                }
                .pickerStyle(.menu)
                TextField(
                    "接口地址",
                    text: $ingestionBaseURL,
                    prompt: Text(ingestionRequestFormat.baseURLPlaceholder.localizedDisplay(for: appLanguage))
                )
                .textContentType(.URL)
                RevealableAPIKeyField(title: "API Key", prompt: "必填", text: $ingestionAPIKey, revealed: $revealIngestionAPIKey)
                TextField("模型名", text: $ingestionModel, prompt: Text("必填".localizedDisplay(for: appLanguage)))
                Text("四项都要填写，远程地址须使用 HTTPS。撰写笔记、选择分类和判断核实证据都改由这个模型完成；联网搜索仍由下方的服务执行。")
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                Text("用上方的百炼 Key 调用 deepseek-v4-flash-0731，负责撰写笔记、选择分类和判断核实证据。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if !usesCustomModel, stored?.ingestionModel != nil {
                pendingNote("保存后改回内置模型，并删除已保存的自定义连接。")
            }
        } header: {
            SettingsSectionTitle(title: "整理模型")
        }
    }

    private var searchSection: some View {
        Section {
            GlassSegmentedControl(values: SearchProvider.allCases, selection: $searchProvider) { provider in
                Text(provider.label.localizedDisplay(for: appLanguage))
            }
            .accessibilityLabel("联网搜索".localizedDisplay(for: appLanguage))
            .disabled(isSaving)
            if searchProvider == .firecrawl {
                RevealableAPIKeyField(title: "Firecrawl API Key", prompt: "必填", text: $firecrawlAPIKey, revealed: $revealFirecrawlAPIKey)
                    .disabled(isSaving)
                Text("由 Firecrawl 搜索并读取网页。Firecrawl 出错时不会改用百炼搜索。")
                    .font(.caption).foregroundStyle(.secondary)
            } else {
                Text("用上方的百炼 Key，由 deepseek-v4-flash-0731 联网搜索，不经过自定义整理模型。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let note = searchChangeNote {
                pendingNote(note)
            }
            Button {
                Task { await testSearch() }
            } label: {
                BusyLabel(title: "测试连接", busy: testingProvider != nil)
            }
            .disabled(testingProvider != nil || savePhase != .idle || searchChangeNote != nil)
            .help((searchChangeNote == nil ? "用已保存的配置试搜一次" : "测试只使用已保存的配置，请先保存").localizedDisplay(for: appLanguage))
            if let result = searchTestResult {
                InkLabel(searchTestSummary(result).resolved(appLanguage), kind: result.ok ? .success : .problem)
                    .feedbackStyle(isError: !result.ok)
            }
        } header: {
            SettingsSectionTitle(title: "联网搜索")
        } footer: {
            saveFooter
        }
    }

    /// One save for the whole page, under its last section.
    private var saveFooter: some View {
        VStack(alignment: .trailing, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                Text("所有 Key 只保存在这台 Mac 上，仅当前用户可读。")
                    .font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button { Task { await save() } } label: {
                    PrimaryActionLabel(
                        phase: savePhase,
                        title: savePhase == .submitting ? "正在保存" : savePhase == .success ? "已保存" : "保存"
                    )
                }
                .primaryActionStyle(phase: savePhase)
                .disabled(savePhase != .idle)
            }
            if !message.isEmpty {
                InkLabel(message.resolved(appLanguage), kind: messageIsError ? .problem : .success)
                    .feedbackStyle(isError: messageIsError)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .transition(Theme.insertFromAbove(reduceMotion, offset: Theme.messageOffset))
            }
        }
        .padding(.top, 4)
    }

    private func pendingNote(_ text: String) -> some View {
        InkLabel(text.localizedDisplay(for: appLanguage), kind: .problem, size: 13)
            .font(.caption)
            .foregroundStyle(Theme.warning)
    }

    /// What the choices on this page, saved or not, would run on Bailian without a key.
    private var bailianKeyMissingFor: [BailianFeature] {
        state.bailianKeyMissingFor(
            hasBailianKey: !trimmed(apiKey).isEmpty || !(stored?.apiKey ?? "").isEmpty,
            customModelConfigured: usesCustomModel,
            firecrawlConfigured: searchProvider == .firecrawl
        )
    }

    private var savedSearchProvider: SearchProvider {
        (stored?.firecrawlAPIKey ?? "").isEmpty ? .bailian : .firecrawl
    }

    /// The worker only holds what is saved, so a pending change also holds
    /// back the connection test.
    private var searchChangeNote: String? {
        switch (searchProvider, savedSearchProvider) {
        case (.bailian, .firecrawl): return "保存后改用百炼搜索，并删除已保存的 Firecrawl Key。"
        case (.firecrawl, .bailian): return "保存后改用 Firecrawl。"
        case (.firecrawl, .firecrawl) where trimmed(firecrawlAPIKey) != stored?.firecrawlAPIKey:
            return "保存后使用新的 Firecrawl Key。"
        default: return nil
        }
    }

    private func trimmed(_ text: String) -> String {
        text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func searchTestSummary(_ result: SearchTestResult) -> AppText {
        let name = SearchProvider(rawValue: result.provider).map { AppText.localized($0.label) } ?? .verbatim(result.provider)
        return .localized(result.ok ? "{provider} 可用：{message}" : "{provider} 失败：{message}", ["provider": name, "message": result.message])
    }

    private func testSearch() async {
        guard testingProvider == nil else { return }
        testingProvider = searchProvider
        searchTestResult = await state.testSearch(provider: searchProvider)
        testingProvider = nil
    }

    private func save() async {
        guard savePhase == .idle else { return }
        savePhase = .submitting
        let success: Bool
        do {
            let ingestion = try customModelToSave()
            if searchProvider == .firecrawl, trimmed(firecrawlAPIKey).isEmpty {
                throw MessageError.message("请先填写 Firecrawl API Key")
            }
            success = await state.saveSettings(
                apiKey: apiKey,
                ingestionModel: ingestion,
                firecrawlAPIKey: searchProvider == .firecrawl ? firecrawlAPIKey : "",
                clearFirecrawlAPIKey: searchProvider == .bailian
            )
        } catch {
            state.show(AppText(error))
            success = false
        }
        if success {
            loadStoredFields()
            savePhase = .success
            try? await Task.sleep(for: .milliseconds(Int(Theme.successDuration * 1000)))
        }
        savePhase = .idle
        report()
    }

    private func customModelToSave() throws -> CustomModelConfiguration? {
        guard usesCustomModel else { return nil }
        do {
            guard let model = try ModelConfigurationInput.resolve(
                baseURL: ingestionBaseURL,
                apiKey: ingestionAPIKey,
                requestFormat: ingestionRequestFormat,
                model: ingestionModel
            ) else { throw CredentialError.incompleteModelConfiguration }
            return model
        } catch {
            throw ModelSettingsError(role: "整理模型", underlying: error)
        }
    }

    private func loadStoredFields() {
        do {
            stored = try state.storedCredentials()
        } catch {
            message = AppText(error)
            messageIsError = true
            state.show(AppText(error))
            return
        }
        guard let stored else {
            revealAPIKey = true
            return
        }
        apiKey = stored.apiKey
        usesCustomModel = stored.ingestionModel != nil
        ingestionBaseURL = stored.ingestionModel?.baseURL ?? ""
        ingestionAPIKey = stored.ingestionModel?.apiKey ?? ""
        ingestionRequestFormat = stored.ingestionModel?.requestFormat ?? .dashscope
        ingestionModel = stored.ingestionModel?.model ?? ""
        searchProvider = savedSearchProvider
        firecrawlAPIKey = stored.firecrawlAPIKey
        revealAPIKey = apiKey.isEmpty
        revealFirecrawlAPIKey = firecrawlAPIKey.isEmpty
    }

    private func report() {
        message = state.banner?.message ?? ""
        messageIsError = state.banner?.kind == .error
    }
}


private struct SettingsGeneralPage: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @Binding var languageRawValue: String
    @Binding var appearanceRawValue: String
    @Binding var solidness: Double
    @Binding var blur: Double
    @Binding var darkToneRawValue: String
    @State private var checkingSpeechModel = false
    @State private var speechModelChecks = 0
    @State private var showingUsageNotice = false

    var body: some View {
        Section {
            GlassSegmentedControl(
                values: [AppLanguage.chinese.rawValue, AppLanguage.english.rawValue],
                selection: $languageRawValue
            ) { raw in
                Text(AppLanguage.resolved(raw) == .chinese ? "Chinese 中文" : "English 英文")
            }
            .accessibilityLabel("语言".localizedDisplay(for: appLanguage))
        } header: {
            SettingsSectionTitle(title: "语言")
        }

        Section {
            GlassSegmentedControl(
                values: [
                    AppAppearance.dark.rawValue,
                    AppAppearance.light.rawValue,
                    AppAppearance.system.rawValue
                ],
                selection: $appearanceRawValue
            ) { raw in
                Text(appearanceLabel(raw).localizedDisplay(for: appLanguage))
            }
            .accessibilityLabel("外观".localizedDisplay(for: appLanguage))

            // Hidden rather than disabled under Light: it has nothing to act on.
            if AppAppearance.resolved(appearanceRawValue) != .light {
                LabeledContent {
                    GlassSegmentedControl(
                        values: [WindowDarkTone.gray, WindowDarkTone.black],
                        selection: darkToneBinding,
                        equalWidths: false
                    ) { tone in
                        Text((tone == .gray ? "灰色" : "黑色").localizedDisplay(for: appLanguage))
                    }
                    .accessibilityLabel("深色底色".localizedDisplay(for: appLanguage))
                    .accessibilityHint("只在深色外观下生效。".localizedDisplay(for: appLanguage))
                } label: {
                    Text("深色底色".localizedDisplay(for: appLanguage))
                    Text("只在深色外观下生效。".localizedDisplay(for: appLanguage))
                }
            }

            WindowBackdropSliderRow(
                title: "透明度",
                value: $solidness,
                valueLabel: solidnessValueLabel,
                minimumLabel: "玻璃",
                maximumLabel: "实色"
            )

            WindowBackdropSliderRow(
                title: "背景模糊",
                value: $blur,
                valueLabel: blurValueLabel,
                minimumLabel: "清晰",
                maximumLabel: "模糊"
            )
            // Reduce Transparency removes the backdrop, so there is nothing to blur.
            .disabled(reduceTransparency)
        } header: {
            SettingsSectionTitle(title: "外观")
        }

        Section {
            GlassSegmentedControl(
                values: TranscriptionEngine.allCases,
                selection: transcriptionEngineBinding,
                equalWidths: false
            ) { engine in
                Text(engine.settingsTitle.localizedDisplay(for: appLanguage))
            }
            .accessibilityLabel("转写方式".localizedDisplay(for: appLanguage))
            Text(state.transcriptionEngine.settingsDetail.localizedDisplay(for: appLanguage))
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if state.transcriptionEngine == .cloud, !state.savedCredentials.bailianKey {
                missingKeyNote("云端转写要用阿里云百炼 API Key，请在「API 配置」填写。")
            }
            switch state.transcriptionEngine {
            case .qwen3: localSpeechModelRow
            case .apple where state.health?.localSpeech.apple == false:
                InkLabel("App 缺少 Apple 语音识别组件，请重新安装 Tidemark。".localizedDisplay(for: appLanguage), kind: .problem, size: 13)
                    .font(.caption)
                    .foregroundStyle(Theme.warning)
            default: EmptyView()
            }
        } header: {
            SettingsSectionTitle(title: "语音转写")
        } footer: {
            Text("视频带有作者上传、与视频语言相同的字幕时（常见于 YouTube），直接用字幕，不再转写。".localizedDisplay(for: appLanguage))
        }

        Section {
            Toggle(isOn: videoUnderstandingBinding) {
                Text("理解视频画面".localizedDisplay(for: appLanguage))
                Text("转写之后，先在本机把视频切成镜头，再让百炼视觉模型浏览缩略图、细看有内容的镜头（幻灯片、代码、表格、图表、操作步骤），把读到的内容按时间并入字幕再写笔记。画面只是有人在说话时，浏览一遍就停。".localizedDisplay(for: appLanguage))
            }
            Text("开启后会额外下载视频画面（最高 720p），每条多花几分钟和一些 tokens，缩略图和截图会发给阿里云百炼。只对开启后提交的链接生效；关闭时只根据视频里说的话整理，和以前一样。".localizedDisplay(for: appLanguage))
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if state.videoUnderstandingEnabled, !state.savedCredentials.bailianKey {
                missingKeyNote("视频理解要用阿里云百炼 API Key，请在「API 配置」填写。")
            }
            if let model = state.health?.visionModel {
                Text("视觉模型：{model}".localizedDisplay(for: appLanguage, ["model": .verbatim(model)]))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        } header: {
            SettingsSectionTitle(title: "视频理解")
        }

        Section {
            HStack {
                Text("仅供个人学习与研究。只处理有权观看的公开视频，内容会发给你选择的服务。".localizedDisplay(for: appLanguage))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 12)
                Button("查看须知".localizedDisplay(for: appLanguage)) { showingUsageNotice = true }
                    .buttonStyle(.glass)
                    .popover(isPresented: $showingUsageNotice, arrowEdge: .trailing) { UsageNoticePopover() }
            }
        } header: {
            SettingsSectionTitle(title: "使用须知")
        }
    }

    private func missingKeyNote(_ text: String) -> some View {
        InkLabel(text.localizedDisplay(for: appLanguage), kind: .problem, size: 13)
            .font(.caption)
            .foregroundStyle(Theme.warning)
    }

    /// The model is optional: without it this engine is simply unavailable.
    /// Laid out like a local dependency row; every check redraws the mark,
    /// so a check that changes nothing still shows it ran.
    private var localSpeechModelRow: some View {
        let installed = state.health?.localSpeech.qwen3 == true
        return HStack(spacing: 9) {
            InkGlyph(kind: installed ? .success : .problem, replay: speechModelChecks)
                .id(installed)
            VStack(alignment: .leading, spacing: 1) {
                Text((installed ? "模型已就绪" : "需要先下载模型").localizedDisplay(for: appLanguage))
                if !installed {
                    Text("约 880 MB，只需下载一次。在 Terminal 中下载并校验，完成后点 ↻ 重新检查。".localizedDisplay(for: appLanguage))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer()
            if !installed {
                Button("下载模型…".localizedDisplay(for: appLanguage)) { state.installLocalSpeechModel() }
                    .buttonStyle(InkButtonStyle())
            }
            if checkingSpeechModel {
                InkSpinner()
                    .frame(width: 14, height: 14)
                    .frame(width: 24, height: 24)
                    .accessibilityElement()
                    .accessibilityLabel("正在检查模型".localizedDisplay(for: appLanguage))
            } else {
                Button {
                    Task {
                        checkingSpeechModel = true
                        await state.refreshHealth()
                        checkingSpeechModel = false
                        speechModelChecks += 1
                    }
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.glass)
                .buttonBorderShape(.circle)
                .controlSize(.small)
                .help("重新检查".localizedDisplay(for: appLanguage))
                .accessibilityLabel("重新检查".localizedDisplay(for: appLanguage))
            }
        }
    }

    private var transcriptionEngineBinding: Binding<TranscriptionEngine> {
        stateBinding({ state.transcriptionEngine }, update: { await state.updateTranscriptionEngine($0) })
    }

    private var videoUnderstandingBinding: Binding<Bool> {
        stateBinding({ state.videoUnderstandingEnabled }, update: { await state.updateVideoUnderstandingEnabled($0) })
    }

    private var solidnessValueLabel: AppText { .localized("{percent}% 实色", ["percent": .number(percent(solidness))]) }

    private var blurValueLabel: AppText { .localized("{percent}% 模糊", ["percent": .number(percent(blur))]) }

    private func percent(_ fraction: Double) -> Int {
        Int((min(max(fraction, 0), 1) * 100).rounded())
    }

    private func appearanceLabel(_ rawValue: String) -> String {
        switch AppAppearance.resolved(rawValue) {
        case .dark: "深色"
        case .light: "浅色"
        case .system: "跟随系统"
        }
    }

    private var darkToneBinding: Binding<WindowDarkTone> {
        Binding(
            get: { WindowDarkTone.resolved(darkToneRawValue) },
            set: { darkToneRawValue = $0.rawValue }
        )
    }
}

private struct SettingsWorkspacePage: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        workspaceSection

        Section {
            Toggle(isOn: metadataContextBinding) {
                Text("链接相关的已有笔记".localizedDisplay(for: appLanguage))
                Text("在本机为知识库建索引。写新笔记时找出最多 5 篇相关笔记，把标题和相对路径发给整理模型，用来在新笔记里链接它们；不发送正文。".localizedDisplay(for: appLanguage))
            }
            .disabled(state.activeWorkspace == nil)
            Toggle(isOn: cloudContextBinding) {
                Text("同时发送相关笔记的正文摘录".localizedDisplay(for: appLanguage))
                Text("每篇最多 1,200 字、合计最多 6,000 字，只发给整理模型，联网搜索收不到。".localizedDisplay(for: appLanguage))
            }
            .disabled(state.activeWorkspace == nil || !(state.activeWorkspace?.metadataContextEnabled ?? false))
        } header: {
            SettingsSectionTitle(title: "关联已有笔记")
        }

        Section {
            Toggle(isOn: noteEvidenceBinding) {
                Text("在笔记属性中记录核实证据（evidence）".localizedDisplay(for: appLanguage))
                Text("列出联网核实查到的来源与结论。关闭后新笔记不写这一项；source、正文和质量提示照常保留，已保存的笔记不会改动。".localizedDisplay(for: appLanguage))
            }
            LabeledContent {
                GlassSegmentedControl(
                    values: NoteLanguagePreference.allCases,
                    selection: noteLanguageBinding,
                    equalWidths: false
                ) { preference in
                    Text(preference.settingsTitle.localizedDisplay(for: appLanguage))
                }
                .accessibilityLabel("笔记语言".localizedDisplay(for: appLanguage))
            } label: {
                Text("笔记语言".localizedDisplay(for: appLanguage))
                Text("只影响之后提交的视频，已提交的任务和已保存的笔记保持原来的语言。".localizedDisplay(for: appLanguage))
            }
        } header: {
            SettingsSectionTitle(title: "笔记内容")
        }

        if state.activeWorkspace != nil {
            Section {
                Button("重新运行设置引导") {
                    state.settingsPresented = false
                    state.repairActiveWorkspace()
                }
                .disabled(!state.canBeginSetupFlow)
            } footer: {
                Text("重新检查本地依赖、知识库和 API Key。可随时返回工作台，不会自动改动已有工作区。")
            }
        }
    }

    private var metadataContextBinding: Binding<Bool> {
        Binding(
            get: { state.activeWorkspace?.metadataContextEnabled ?? false },
            set: { enabled in
                // Read the cloud flag now, not when the task runs.
                let cloud = enabled && (state.activeWorkspace?.cloudContextEnabled ?? false)
                Task { _ = await state.updateVaultContext(metadataEnabled: enabled, cloudEnabled: cloud) }
            }
        )
    }

    private var cloudContextBinding: Binding<Bool> {
        stateBinding({ state.activeWorkspace?.cloudContextEnabled ?? false }) { enabled in
            await state.updateVaultContext(
                metadataEnabled: state.activeWorkspace?.metadataContextEnabled ?? false,
                cloudEnabled: enabled
            )
        }
    }

    private var noteEvidenceBinding: Binding<Bool> {
        stateBinding({ state.noteEvidenceEnabled }, update: { await state.updateNoteEvidenceEnabled($0) })
    }

    private var noteLanguageBinding: Binding<NoteLanguagePreference> {
        stateBinding({ state.noteLanguagePreference }, update: { await state.updateNoteLanguagePreference($0) })
    }

    private var workspaceSection: some View {
        Section {
            if let workspaceLoadError = state.workspaceLoadError {
                InkLabel(workspaceLoadError.localizedDisplay(for: appLanguage), kind: .problem, size: 14)
                    .font(.callout)
                    .foregroundStyle(Theme.warning)
                    .fixedSize(horizontal: false, vertical: true)
            }
            ForEach(state.workspaceProfiles) { profile in
                HStack {
                    InkDoodle(kind: .folder, size: 20)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(profile.name)
                        Text(profile.vaultPath).font(.caption)
                            .foregroundStyle(.secondary).lineLimit(1).truncationMode(.head)
                    }
                    Spacer()
                    if profile.id == state.activeWorkspace?.id {
                        VStack(alignment: .trailing, spacing: 2) {
                            InkLabel("当前".localizedDisplay(for: appLanguage), kind: .success, size: 12)
                                .font(.caption).foregroundStyle(Theme.positive)
                            if let sync = state.health?.vaultSync {
                                Text("已索引 {notes} 篇 · 上次变化 {changes} 项".localizedDisplay(
                                    for: appLanguage, ["notes": .number(sync.noteCount), "changes": .number(sync.changes)]
                                ))
                                    .font(.caption2).foregroundStyle(.secondary)
                                if let directorySyncAt = sync.directorySyncAt,
                                   !directorySyncAt.isEmpty {
                                    Text("目录同步 {time}".localizedDisplay(for: appLanguage, ["time": .verbatim(directorySyncAt)]))
                                        .font(.caption2).foregroundStyle(.secondary)
                                }
                                if let indexSyncAt = sync.indexSyncAt,
                                   !indexSyncAt.isEmpty {
                                    Text("索引同步 {time}".localizedDisplay(for: appLanguage, ["time": .verbatim(indexSyncAt)]))
                                        .font(.caption2).foregroundStyle(.secondary)
                                }
                                if let lastError = sync.lastError {
                                    InkLabel(lastError.resolved(appLanguage), kind: .problem, size: 11).font(.caption2).foregroundStyle(Theme.warning)
                                }
                            } else if let date = profile.lastSyncAt {
                                Text("最近同步 {time}".localizedDisplay(for: appLanguage, ["time": .verbatim(date)])).font(.caption2).foregroundStyle(.secondary)
                            }
                        }
                    } else {
                        Button("切换") { Task { await state.switchWorkspace(profile) } }
                            .disabled(!state.canBeginSetupFlow)
                    }
                }
            }
            HStack {
                Button("立即同步") { Task { await state.syncActiveWorkspace() } }
                    .disabled(state.activeWorkspace == nil)
                Button("完整重建索引") { Task { await state.rebuildActiveVaultIndex() } }
                    .disabled(state.activeWorkspace?.vaultIndexEnabled != true)
                Spacer()
                Button("添加工作区…") { state.settingsPresented = false; state.beginAddingWorkspace() }
                    .disabled(state.activeWorkspace == nil || !state.canBeginSetupFlow)
            }
        } header: {
            SettingsSectionTitle(title: "Obsidian 工作区")
        }
    }
}

/// Reads the live value from `state`; a change is handed to the async
/// updater, which persists it and publishes the result back.
@MainActor
private func stateBinding<Value>(
    _ get: @escaping @Sendable @MainActor () -> Value,
    update: @escaping @MainActor (Value) async -> Bool
) -> Binding<Value> {
    Binding(get: get, set: { value in Task { _ = await update(value) } })
}

private struct SettingsDependenciesPage: View {
    var body: some View {
        Section {
            LocalDependenciesSection(
                showsItemRecheck: true,
                showsReadyStatus: true,
                groupsInstallAndRecheck: false,
                recheckAllTitle: "全部重新检查"
            )
        } header: {
            SettingsSectionTitle(title: "本地依赖")
        }
    }
}

private struct SettingsAboutPage: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        Section {
            HStack(spacing: 14) {
                Image(nsImage: NSApp.applicationIconImage)
                    .resizable()
                    .frame(width: 52, height: 52)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 2) {
                    Text(verbatim: "Tidemark").font(.title3.weight(.semibold))
                    Text(versionText).font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                checkControl
            }
            if let status = updateStatus {
                updateRow(status)
            }
            if let failure = state.updateFailure {
                InkLabel(failure.resolved(appLanguage), kind: .problem, size: 13)
                    .font(.caption)
                    .foregroundStyle(Theme.warning)
                    .fixedSize(horizontal: false, vertical: true)
            }
        } header: {
            SettingsSectionTitle(title: "版本与更新")
        }

        Section {
            LabeledContent("作者".localizedDisplay(for: appLanguage)) {
                Link(destination: AppIdentity.authorPage) { InkLinkLabel(title: AppIdentity.author) }
            }
            LabeledContent("源代码".localizedDisplay(for: appLanguage)) {
                Link(destination: AppIdentity.repositoryPage) {
                    InkLinkLabel(title: "github.com/\(AppIdentity.repository)")
                }
            }
        } header: {
            SettingsSectionTitle(title: "作者与源代码")
        } footer: {
            Text("Tidemark 以 Apache-2.0 许可证开源，欢迎在 GitHub 反馈问题或参与改进。".localizedDisplay(for: appLanguage))
        }
    }

    private var versionText: String {
        guard let version = state.runningVersion else { return "开发版本".localizedDisplay(for: appLanguage) }
        return "版本 {version}".localizedDisplay(for: appLanguage, ["version": .verbatim(version.description)])
    }

    /// The check sits beside the version; once an update is found, the row
    /// below takes over.
    @ViewBuilder
    private var checkControl: some View {
        switch state.updateCheck {
        case .idle, .current:
            Button("检查更新".localizedDisplay(for: appLanguage)) { Task { await state.checkForUpdates() } }
                .buttonStyle(.glass)
                .help("从 GitHub Releases 查询有没有新版本".localizedDisplay(for: appLanguage))
        case .checking:
            InkSpinner()
                .frame(width: 14, height: 14)
                .frame(width: 24, height: 24)
                .accessibilityElement()
                .accessibilityLabel("正在检查更新…".localizedDisplay(for: appLanguage))
        case .available, .installing:
            EmptyView()
        }
    }

    /// What the last check found; nothing before one has run.
    private var updateStatus: (title: String, detail: String?)? {
        switch state.updateCheck {
        case .idle, .checking:
            return nil
        case .current:
            return ("已是最新版本".localizedDisplay(for: appLanguage), nil)
        case .available(let release):
            return (
                "发现新版本 {version}".localizedDisplay(for: appLanguage, ["version": .verbatim(release.version.description)]),
                "安装时 Tidemark 会退出，换上新版后自动重新打开。".localizedDisplay(for: appLanguage)
            )
        case .installing(let release):
            return (
                "正在下载并安装 {version}…".localizedDisplay(for: appLanguage, ["version": .verbatim(release.version.description)]),
                "完成后 Tidemark 会自动重新打开。".localizedDisplay(for: appLanguage)
            )
        }
    }

    /// Laid out like the local speech model row: a mark, what is known, and
    /// the one thing to do next.
    private func updateRow(_ status: (title: String, detail: String?)) -> some View {
        HStack(spacing: 9) {
            if state.updateCheck == .current {
                InkGlyph(kind: .success)
            }
            VStack(alignment: .leading, spacing: 1) {
                Text(status.title)
                if let detail = status.detail {
                    Text(detail)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if case .available(let release) = state.updateCheck {
                    Link(destination: release.page) {
                        InkLinkLabel(title: "更新说明".localizedDisplay(for: appLanguage)).font(.caption)
                    }
                }
            }
            Spacer()
            switch state.updateCheck {
            case .available:
                Button("下载并安装".localizedDisplay(for: appLanguage)) { Task { await state.installUpdate() } }
                    .buttonStyle(InkButtonStyle())
            case .installing:
                InkSpinner()
                    .frame(width: 14, height: 14)
                    .frame(width: 24, height: 24)
            case .idle, .checking, .current:
                EmptyView()
            }
        }
    }
}

/// A section title underlined with a short orange pen squiggle.  Each title
/// gets its own squiggle.
private struct SettingsSectionTitle: View {
    let title: String
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title.localizedDisplay(for: appLanguage))
            HandDrawnRule(
                style: .squiggle,
                color: Theme.handDrawnOrange,
                lineWidth: 1.4,
                seed: title.unicodeScalars.reduce(0) { $0 &+ Int($1.value) }
            )
            .frame(width: 26, height: 6)
        }
    }
}

/// Titled 0...1 slider with end captions, shared by the window backdrop
/// controls so transparency and blur read as one group.
private struct WindowBackdropSliderRow: View {
    let title: String
    @Binding var value: Double
    let valueLabel: AppText
    let minimumLabel: String
    let maximumLabel: String
    @Environment(\.appLanguage) private var appLanguage
    @Environment(\.isEnabled) private var isEnabled

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title.localizedDisplay(for: appLanguage))
                .foregroundStyle(isEnabled ? .primary : .secondary)
                .accessibilityHidden(true)
            // Without hidden labels a grouped form pushes the slider into the
            // trailing half, away from the end captions below it.
            Slider(value: $value, in: 0...1)
                .labelsHidden()
                .accessibilityLabel(title.localizedDisplay(for: appLanguage))
                .accessibilityValue(valueLabel.resolved(appLanguage))
            HStack {
                Text(minimumLabel.localizedDisplay(for: appLanguage))
                Spacer()
                Text(maximumLabel.localizedDisplay(for: appLanguage))
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            .accessibilityHidden(true)
        }
    }
}

private extension TranscriptionEngine {
    var settingsTitle: String {
        switch self {
        case .cloud: "云端百炼"
        case .qwen3: "本机 Qwen3-ASR"
        case .apple: "本机 Apple"
        }
    }

    var settingsDetail: String {
        switch self {
        case .cloud: "音频上传到阿里云百炼，用 qwen3-asr-flash-filetrans 转写，按音频时长计费。"
        case .qwen3: "在这台 Mac 上用 Qwen3-ASR 转写，音频不离开本机，不产生转写费用；速度取决于 CPU。"
        case .apple: "用 macOS 自带的语音识别在本机转写，音频不离开本机，不用下载 Tidemark 的模型；首次转写某种语言时，macOS 可能自行下载该语言的语音资源。"
        }
    }
}

private struct ModelSettingsError: AppTextError {
    let role: String
    let underlying: Error

    var text: AppText {
        .localized("{role}：{reason}", ["role": .localized(role), "reason": AppText(underlying)])
    }
}
