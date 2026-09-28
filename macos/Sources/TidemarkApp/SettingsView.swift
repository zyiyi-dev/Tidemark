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
    @State private var message = ""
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
        if testingProvider != nil || state.dependencyCheckActivity != .idle { return .verifying }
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
    @State private var apiKey = ""
    @State private var revealAPIKey = false
    @State private var ingestionBaseURL = ""
    @State private var ingestionAPIKey = ""
    @State private var revealIngestionAPIKey = false
    @State private var ingestionRequestFormat: ModelRequestFormat = .dashscope
    @State private var ingestionModel = ""
    @State private var firecrawlAPIKey = ""
    @State private var revealFirecrawlAPIKey = false
    @State private var clearFirecrawlAPIKey = false
    @State private var searchTestResult: SearchTestResult?
    @Binding var savePhase: PrimaryActionPhase
    @Binding var testingProvider: SearchProvider?
    @Binding var message: String
    @Binding var messageIsError: Bool

    var body: some View {
        apiSections
            .onAppear {
                loadStoredFields()
                revealAPIKey = apiKey.isEmpty
            }
    }

    @ViewBuilder
    private var apiSections: some View {
        Section {
            RevealableAPIKeyField(title: "API Key", text: $apiKey, revealed: $revealAPIKey)
                .disabled(isSaving)
            Text("此 API Key 用于 qwen3-asr-flash-filetrans 音频转写，并始终用于百炼搜索，即使整理模型使用自定义连接。未配置自定义整理模型时，也用于 deepseek-v4-flash。")
                .font(.caption).foregroundStyle(.secondary)
            Text("凭证保存在 Application Support 目录下权限 0600 的文件里，不进入代码、SQLite 或 UserDefaults。")
                .font(.caption).foregroundStyle(.secondary)
        } header: {
            Text("音频转写")
        }

        modelConfigurationSection
            .disabled(isSaving)

        searchServiceSection

        Section {
            HStack {
                Spacer()
                Button { Task { await save() } } label: {
                    PrimaryActionLabel(
                        phase: savePhase,
                        title: savePhase == .submitting ? "正在保存" : savePhase == .success ? "已保存" : "保存连接配置"
                    )
                }
                .primaryActionStyle(phase: savePhase)
                .disabled(savePhase != .idle)
            }
        }

        if !message.isEmpty {
            InkLabel(message.localizedDisplay(for: appLanguage), kind: messageIsError ? .problem : .success)
                .feedbackStyle(isError: messageIsError)
                .transition(Theme.insertFromAbove(reduceMotion, offset: Theme.messageOffset))
        }
    }

    /// A successful save reloads the stored fields, which would drop anything
    /// typed while it ran, so the fields wait for it.
    private var isSaving: Bool { savePhase == .submitting }

    private var savedSearchProvider: SearchProvider {
        state.hasFirecrawlAPIKey ? .firecrawl : .bailian
    }

    private var unsavedSearchNote: String? {
        if clearFirecrawlAPIKey { return "未保存：保存后改用百炼搜索" }
        if !firecrawlAPIKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return "未保存：保存后改用 Firecrawl"
        }
        return nil
    }

    @ViewBuilder
    private var searchServiceSection: some View {
        Section {
            Text(
                (savedSearchProvider == .firecrawl ? "当前生效：Firecrawl" : "当前生效：百炼搜索")
                    .localizedDisplay(for: appLanguage)
            )
            .font(.callout)
            Text("未配置 Firecrawl 时生效百炼原生搜索；配置后生效 Firecrawl Search/Scrape。失败不会静默切换。")
                .font(.caption).foregroundStyle(.secondary)
            RevealableAPIKeyField(
                title: "Firecrawl API Key",
                prompt: "未保存输入；留空保持已保存服务",
                text: $firecrawlAPIKey,
                revealed: $revealFirecrawlAPIKey,
                onTextChange: { newValue in
                    // Blank input keeps the saved key, so it cannot undo removing it.
                    if !newValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { clearFirecrawlAPIKey = false }
                }
            )
            .disabled(isSaving)
            if let note = unsavedSearchNote {
                Text(note.localizedDisplay(for: appLanguage))
                    .font(.caption)
                    .foregroundStyle(Theme.warning)
            }
            HStack {
                Button("清除已保存的 Firecrawl Key") {
                    firecrawlAPIKey = ""
                    revealFirecrawlAPIKey = true
                    clearFirecrawlAPIKey = true
                }
                .disabled(isSaving || (!state.hasFirecrawlAPIKey && !clearFirecrawlAPIKey))
                Spacer()
            }
            HStack {
                searchTestButton(.bailian, title: "测试百炼搜索")
                searchTestButton(.firecrawl, title: "测试 Firecrawl")
            }
            if firecrawlTestNeedsSave {
                Text("先保存再测试：测试 Firecrawl 只使用已保存的 Key。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if let result = searchTestResult {
                InkLabel(searchTestSummary(result).localizedDisplay(for: appLanguage), kind: result.ok ? .success : .problem)
                    .feedbackStyle(isError: !result.ok)
            }
        } header: {
            Text("搜索服务")
        }
    }

    private func searchTestButton(_ provider: SearchProvider, title: String) -> some View {
        Button {
            Task { await testSearch(provider) }
        } label: {
            BusyLabel(title: title, busy: testingProvider == provider)
        }
        .disabled(testingProvider != nil || savePhase != .idle || (provider == .firecrawl && firecrawlTestNeedsSave))
    }

    /// The worker only holds the saved Key, so typed or cleared input is
    /// saved before it can be tested.
    private var firecrawlTestNeedsSave: Bool {
        clearFirecrawlAPIKey || !firecrawlAPIKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private func searchTestSummary(_ result: SearchTestResult) -> String {
        let name = SearchProvider(rawValue: result.provider)?.label ?? result.provider
        let status = result.ok ? "可用" : "失败"
        if result.message.isEmpty { return "\(name) \(status)" }
        return "\(name) \(status)：\(result.message)"
    }

    private func testSearch(_ provider: SearchProvider) async {
        guard testingProvider == nil else { return }
        if provider == .firecrawl, !state.hasFirecrawlAPIKey {
            searchTestResult = SearchTestResult(
                ok: false,
                provider: provider.rawValue,
                message: "请先填写 Firecrawl API Key"
            )
            return
        }
        testingProvider = provider
        searchTestResult = await state.testSearch(provider: provider)
        testingProvider = nil
    }

    private func save() async {
        guard savePhase == .idle else { return }
        savePhase = .submitting
        let success: Bool
        do {
            let ingestion: CustomModelConfiguration?
            do {
                ingestion = try ModelConfigurationInput.resolve(
                    baseURL: ingestionBaseURL,
                    apiKey: ingestionAPIKey,
                    requestFormat: ingestionRequestFormat,
                    model: ingestionModel
                )
            } catch {
                throw ModelSettingsError(role: "整理模型", underlying: error)
            }
            success = await state.saveSettings(
                apiKey: apiKey,
                ingestionModel: ingestion,
                firecrawlAPIKey: firecrawlAPIKey,
                clearFirecrawlAPIKey: clearFirecrawlAPIKey
            )
        } catch {
            state.show(error.localizedDescription)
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

    private func loadStoredFields() {
        let stored: StoredCredentials?
        do {
            stored = try state.storedCredentials()
        } catch {
            message = error.localizedDescription
            messageIsError = true
            state.show(error.localizedDescription)
            return
        }
        guard let stored else { return }
        apiKey = stored.apiKey
        ingestionBaseURL = stored.ingestionModel?.baseURL ?? ""
        ingestionAPIKey = stored.ingestionModel?.apiKey ?? ""
        ingestionRequestFormat = stored.ingestionModel?.requestFormat ?? .dashscope
        ingestionModel = stored.ingestionModel?.model ?? ""
        firecrawlAPIKey = ""
        clearFirecrawlAPIKey = false
        revealFirecrawlAPIKey = true
    }

    private func report() {
        message = state.banner?.message ?? ""
        messageIsError = state.banner?.kind == .error
    }

    private var modelConfigurationSection: some View {
        Section {
            TextField(
                "自定义 URL",
                text: $ingestionBaseURL,
                prompt: Text(ingestionRequestFormat.baseURLPlaceholder.localizedDisplay(for: appLanguage))
            )
                .textContentType(.URL)
            RevealableAPIKeyField(
                title: "自定义 API Key",
                prompt: "默认：阿里云百炼 API Key",
                text: $ingestionAPIKey,
                revealed: $revealIngestionAPIKey
            )
            Picker("请求格式", selection: $ingestionRequestFormat) {
                ForEach(ModelRequestFormat.allCases, id: \.self) { format in
                    Text(format.label.localizedDisplay(for: appLanguage)).tag(format)
                }
            }
            .pickerStyle(.menu)
            TextField(
                "模型名",
                text: $ingestionModel,
                prompt: Text("默认：".localizedDisplay(for: appLanguage) + "deepseek-v4-flash")
            )
            if ingestionRequestFormat != .dashscope {
                Text("此模型用于整理与分类；联网核实使用下方配置的搜索服务。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Text(
                "全部留空时，默认通过阿里云百炼 API 调用 DeepSeek V4 Flash 进行整理、分类与证据判断。".localizedDisplay(for: appLanguage)
                    + " "
                    + "如使用自定义模型，须同时填写 URL、API Key 和模型名。".localizedDisplay(for: appLanguage)
            )
                .font(.caption)
                .foregroundStyle(.secondary)
        } header: {
            Text("整理模型".localizedDisplay(for: appLanguage))
        }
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
            Text("语言".localizedDisplay(for: appLanguage))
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
            Text("外观".localizedDisplay(for: appLanguage))
        }

        Section {
            LabeledContent {
                GlassSegmentedControl(
                    values: [DownloadMethod.ytDlp, DownloadMethod.anonymousBrowser],
                    selection: downloadMethodBinding,
                    equalWidths: false
                ) { method in
                    Text((method == .ytDlp ? "yt-dlp" : "匿名 Chrome").localizedDisplay(for: appLanguage))
                }
                .accessibilityLabel("视频下载方式".localizedDisplay(for: appLanguage))
                .disabled(state.pendingSettings.contains(.downloadMethod))
            } label: {
                Text("视频下载方式".localizedDisplay(for: appLanguage))
            }
            Toggle("失败时尝试另一种方式", isOn: downloadFallbackBinding)
                .disabled(state.pendingSettings.contains(.downloadFallback))
            Text("所选方式始终优先。关闭后，失败不再改用另一种方式。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var downloadMethodBinding: Binding<DownloadMethod> {
        stateBinding({ state.downloadMethod }, update: { await state.updateDownloadMethod($0) })
    }

    private var downloadFallbackBinding: Binding<Bool> {
        stateBinding({ state.downloadFallbackEnabled }, update: { await state.updateDownloadFallbackEnabled($0) })
    }

    private var solidnessValueLabel: String { "\(percent(solidness))% 实色" }

    private var blurValueLabel: String { "\(percent(blur))% 模糊" }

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
            Toggle("使用本地索引关联笔记", isOn: metadataContextBinding)
                .disabled(state.activeWorkspace == nil)
            Text("最多向整理模型发送 5 篇相关笔记的标题和相对路径，不发送正文。")
                .font(.caption).foregroundStyle(.secondary)
            Toggle("参考相关笔记正文（最多 5 篇、总计 6,000 字）", isOn: cloudContextBinding)
                .disabled(state.activeWorkspace == nil || !(state.activeWorkspace?.metadataContextEnabled ?? false))
            Text("联网搜索不会收到 Vault 片段；仅本应用生成的笔记可由你确认后移动。")
                .font(.caption).foregroundStyle(.secondary)
        } header: {
            Text("Vault 上下文")
        }

        Section {
            Toggle("在笔记中保留 evidence", isOn: noteEvidenceBinding)
                .disabled(state.pendingSettings.contains(.noteEvidence))
            Text("关闭后，新写入的笔记不含 evidence 元数据；核实、来源和质量提示不受影响，也不改写已保存笔记。")
                .font(.caption).foregroundStyle(.secondary)
        }

        if state.activeWorkspace != nil {
            Section {
                Button("首次启动引导") {
                    state.settingsPresented = false
                    state.repairActiveWorkspace()
                }
                .disabled(!state.canBeginSetupFlow)
            } footer: {
                Text("进入完整设置页。可随时返回工作台；已有工作区不会被自动改动。")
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

    private var workspaceSection: some View {
        Section {
            if let workspaceLoadError = state.workspaceLoadError {
                Text(workspaceLoadError.localizedDisplay(for: appLanguage))
                    .font(.callout)
                    .foregroundStyle(Theme.warning)
                    .fixedSize(horizontal: false, vertical: true)
            }
            ForEach(state.workspaceProfiles) { profile in
                HStack {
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
                                Text("已索引 \(sync.noteCount) 篇 · 上次变化 \(sync.changes) 项".localizedDisplay(for: appLanguage))
                                    .font(.caption2).foregroundStyle(.secondary)
                                if let directorySyncAt = sync.directorySyncAt,
                                   !directorySyncAt.isEmpty {
                                    Text("目录同步 \(directorySyncAt)".localizedDisplay(for: appLanguage))
                                        .font(.caption2).foregroundStyle(.secondary)
                                }
                                if let indexSyncAt = sync.indexSyncAt,
                                   !indexSyncAt.isEmpty {
                                    Text("索引同步 \(indexSyncAt)".localizedDisplay(for: appLanguage))
                                        .font(.caption2).foregroundStyle(.secondary)
                                }
                                if !sync.lastError.isEmpty {
                                    Text(sync.lastError).font(.caption2).foregroundStyle(Theme.warning)
                                }
                            } else if let date = profile.lastSyncAt {
                                Text("最近同步 \(date)".localizedDisplay(for: appLanguage)).font(.caption2).foregroundStyle(.secondary)
                            }
                        }
                    } else {
                        Button("切换") { Task { await state.switchWorkspace(profile) } }
                    }
                }
            }
            HStack {
                Button("立即同步") { Task { await state.syncActiveWorkspace() } }
                    .disabled(state.activeWorkspace == nil)
                Button("完整重建索引") { Task { await state.rebuildActiveVaultIndex() } }
                    .disabled(state.activeWorkspace?.vaultIndexEnabled != true)
            }
            Button("添加工作区…") { state.settingsPresented = false; state.beginAddingWorkspace() }
                .disabled(state.activeWorkspace == nil || !state.canBeginSetupFlow)
        } header: {
            Label("Obsidian 工作区", systemImage: "folder")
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
            Text("本地依赖")
        }
    }
}

/// Titled 0...1 slider with end captions, shared by the window backdrop
/// controls so transparency and blur read as one group.
private struct WindowBackdropSliderRow: View {
    let title: String
    @Binding var value: Double
    let valueLabel: String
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
                .accessibilityValue(valueLabel.localizedDisplay(for: appLanguage))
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

private struct ModelSettingsError: LocalizedError {
    let role: String
    let underlying: Error

    var errorDescription: String? {
        "\(role)：\(underlying.localizedDescription)"
    }
}
