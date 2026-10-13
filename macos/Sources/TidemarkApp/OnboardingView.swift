import SwiftUI

struct OnboardingView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var workspaceName = ""
    @State private var apiKey = ""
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
        .onAppear { prefillFromActiveWorkspace() }
        .onChange(of: state.isAddingWorkspace) { _, adding in
            if !adding { prefillFromActiveWorkspace() }
        }
    }

    private var header: some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: 5) {
                Text(title.localizedDisplay(for: appLanguage)).font(.title.weight(.semibold))
                Text("检查过程只读。只有点击“完成设置”后，才会创建缺失的“待归类”目录。")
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
            SecureField(
                (state.credentialConfigured ? "阿里云百炼 API Key（已保存；留空保持）" : "阿里云百炼 API Key")
                    .localizedDisplay(for: appLanguage),
                text: $apiKey
            )
            Text("此 Key 用于 qwen3-asr-flash-filetrans 音频转写，并始终用于百炼搜索，即使整理模型使用自定义连接。未配置自定义整理模型时，也用于 deepseek-v4-flash-0731。凭证只在启动时通过私有管道交给自有后端。")
                .font(.caption).foregroundStyle(.secondary)
        } header: {
            Text("音频转写")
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
                Button("打开首次启动引导") { state.repairActiveWorkspace() }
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
        !state.dependencies.ready || !state.credentialConfigured
    }

    private var canFinish: Bool {
        if state.workspaceLoadError != nil { return false }
        guard !state.vaultInspectionPending, state.vaultInspection?.canUse == true, state.dependencies.ready else { return false }
        if state.isAddingWorkspace { return state.credentialConfigured }
        return CredentialInput.canSubmit(apiKey: apiKey, storedCredentialAvailable: state.credentialConfigured)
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
