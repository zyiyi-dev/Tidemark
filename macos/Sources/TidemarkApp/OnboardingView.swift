import SwiftUI

struct OnboardingView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var workspaceName = ""
    @State private var apiKey = ""
    @State private var revealAPIKey = true
    /// The key already on this Mac, filled into the field so a reinstall
    /// shows what it will keep using.
    @State private var savedAPIKey = ""
    @State private var selectedCategoryPaths: Set<String> = []
    @State private var fallbackPath = "待归类"
    @State private var completing = false

    var body: some View {
        VStack(spacing: 0) {
            header
            // Clawd's road stands in for the rule under the header.
            LivelyClawd(mode: clawdMode, cell: 2.4, road: [.plain], greets: true)
                .padding(.horizontal, 24)
            Form {
                if let workspaceLoadError = state.workspaceLoadError {
                    Section {
                        Text(workspaceLoadError.localizedDisplay(for: appLanguage))
                            .foregroundStyle(Theme.warning)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                if !state.isAddingWorkspace {
                    dependencySection
                }
                VaultSetupForm(
                    workspaceName: $workspaceName,
                    selectedCategoryPaths: $selectedCategoryPaths,
                    fallbackPath: $fallbackPath,
                    compactCategoryControls: state.isAddingWorkspace
                )
                if !state.isAddingWorkspace {
                    credentialSection
                    Section {
                        UsageNoticePoints()
                    } header: {
                        UsageNoticeTitle()
                    }
                }
            }
            .formStyle(.grouped)
            .scrollContentBackground(.hidden)
            HandDrawnRule()
                .frame(height: 4)
                .padding(.horizontal, 24)
            footer
        }
        .animation(Theme.motion(reduceMotion, Theme.layout), value: state.dependencies)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: state.vaultInspection?.selectedURL)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: state.banner)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: title)
        .animation(Theme.motion(reduceMotion, Theme.layout), value: state.isAddingWorkspace)
        .onAppear {
            prefillFromActiveWorkspace()
            prefillSavedAPIKey()
        }
        .onChange(of: state.isAddingWorkspace) { _, adding in
            if !adding {
                prefillFromActiveWorkspace()
                prefillSavedAPIKey()
            }
        }
    }

    private var header: some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: 5) {
                Text(title.localizedDisplay(for: appLanguage)).font(.title.weight(.semibold))
                Text(subtitle.localizedDisplay(for: appLanguage))
                    .font(.callout).foregroundStyle(.secondary)
            }
            Spacer()
            // Always reachable once a workspace exists, so setup can never be a
            // dead end that only "quit" escapes.
            if state.activeWorkspace != nil {
                Button("返回工作台") { state.cancelAddingWorkspace() }
                    .disabled(completing)
            }
        }
        .padding(.horizontal, 24).padding(.vertical, 18)
    }

    private var dependencySection: some View {
        Section {
            LocalDependenciesSection(
                showsItemRecheck: false,
                showsReadyStatus: false,
                groupsInstallAndRecheck: true,
                recheckAllTitle: "重新检测"
            )
        } header: {
            Text("本地依赖")
        }
    }

    private var credentialSection: some View {
        Section {
            RevealableAPIKeyField(title: "API Key", prompt: "推荐填写", text: $apiKey, revealed: $revealAPIKey)
            VStack(alignment: .leading, spacing: 4) {
                if !savedAPIKey.isEmpty, apiKey == savedAPIKey {
                    Text("已填入这台 Mac 上保存过的 Key（删除 App 不会删除它）。可以直接使用，也可以换成新的。")
                }
                let missing = state.bailianKeyMissingFor(
                    hasBailianKey: !apiKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                        || state.savedCredentials.bailianKey
                )
                if missing.isEmpty {
                    Text("推荐填写：默认设置直接可用，语音转文字、笔记整理和联网核实都用它。完成设置后，可在“设置 → API 配置”中改用自定义模型或 Firecrawl。")
                } else {
                    Text("推荐填写，默认设置直接可用。也可以留空完成设置，但开工前要在设置里改好下面几项：")
                    ForEach(missing, id: \.self) { feature in
                        Text(feature.remedy.localizedDisplay(for: appLanguage))
                            .foregroundStyle(Theme.warning)
                    }
                }
            }
            .font(.caption).foregroundStyle(.secondary)
        } header: {
            Text("阿里云百炼 API Key")
        }
    }

    private var footer: some View {
        HStack(spacing: 12) {
            if let banner = state.banner {
                InkLabel(banner.message.localizedDisplay(for: appLanguage), kind: banner.kind == .success ? .success : .problem)
                    .feedbackStyle(isError: banner.kind != .success)
                    .transition(Theme.insertFromAbove(reduceMotion, offset: Theme.messageOffset))
            }
            if state.isAddingWorkspace, needsFullSetupBeforeAdding {
                Button("打开完整设置引导") { state.repairActiveWorkspace() }
                    .disabled(completing)
            }
            Spacer()
            Button {
                Task { await finish() }
            } label: {
                BusyLabel(title: completing ? "正在启动" : "完成设置", busy: completing)
                    .frame(minWidth: 74)
            }
            .primaryActionStyle(phase: completing ? .submitting : .idle)
            .disabled(completing || !canFinish)
        }
        .padding(.horizontal, 24).padding(.vertical, 16)
    }

    /// Clawd walks the setup with you: he carries the finish, frets over an
    /// error, checks along with the dependency check, and holds up the page
    /// waving once everything is ready to finish.
    private var clawdMode: ClawdStage.Mode {
        if completing { return .storing }
        if state.banner?.kind == .error || state.workspaceLoadError != nil { return .trouble }
        if state.dependencyCheckActivity != .idle { return .verifying }
        return canFinish ? .asking : .idle
    }

    private var needsFullSetupBeforeAdding: Bool {
        !state.dependencies.ready
    }

    private var canFinish: Bool {
        if state.workspaceLoadError != nil { return false }
        guard !state.vaultInspectionPending, state.vaultInspection?.canUse == true, state.dependencies.ready else { return false }
        if state.isAddingWorkspace { return true }
        return CredentialInput.isAcceptableBailianKey(apiKey)
    }

    private var subtitle: String {
        state.isAddingWorkspace
            ? "选择要添加的 Obsidian 知识库。检查只读，点击“完成设置”后才会创建缺失的“待归类”目录。"
            : "依次确认本地依赖、Obsidian 知识库和阿里云百炼 API Key。检查只读，点击“完成设置”后才会创建缺失的“待归类”目录。"
    }

    private var title: String {
        if state.isAddingWorkspace { return "添加工作区" }
        if state.workspaceLoadError != nil { return "工作区配置无法读取" }
        return state.activeWorkspace == nil ? "开始设置" : "重新配置工作区"
    }

    /// Re-entering setup from an existing install should show that install, not
    /// a blank form whose submit button can never enable.
    /// `repairActiveWorkspace()` clears inspection; restore the saved Vault so
    /// First-Launch Setup is not an empty picker and Finish stays actionable.
    private func prefillFromActiveWorkspace() {
        guard !state.isAddingWorkspace, let profile = state.activeWorkspace else { return }
        if workspaceName.isEmpty { workspaceName = profile.name }
        fallbackPath = profile.fallbackPath
        if selectedCategoryPaths.isEmpty {
            selectedCategoryPaths = Set(profile.categories.map(\.path))
        }
        if state.vaultInspection == nil {
            Task { await state.inspectVault(profile.vaultURL) }
        }
    }

    private func prefillSavedAPIKey() {
        guard !state.isAddingWorkspace, apiKey.isEmpty,
              let saved = try? state.storedCredentials()?.apiKey else { return }
        savedAPIKey = saved
        apiKey = saved
        revealAPIKey = false
    }

    private func finish() async {
        completing = true
        let adding = state.isAddingWorkspace
        _ = await state.completeOnboarding(
            name: workspaceName,
            apiKey: adding ? "" : apiKey,
            selectedCategoryPaths: adding ? nil : selectedCategoryPaths,
            fallbackPath: adding ? "待归类" : fallbackPath,
            vaultIndexEnabled: adding ? false : (state.activeWorkspace?.metadataContextEnabled ?? false),
            cloudContextEnabled: adding ? false : (state.activeWorkspace?.cloudContextEnabled ?? false)
        )
        completing = false
    }
}
