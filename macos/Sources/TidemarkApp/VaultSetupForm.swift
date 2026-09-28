import AppKit
import SwiftUI

/// Shared Vault picker used by first-launch setup and the lightweight add-workspace flow.
struct VaultSetupForm: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @Binding var workspaceName: String
    @Binding var selectedCategoryPaths: Set<String>
    @Binding var fallbackPath: String
    /// Lightweight add hides the folder picker, but still explains that a missing
    /// Inbox (`待归类`) is created only after the user confirms finish.
    var compactCategoryControls: Bool = false

    var body: some View {
        Section {
            HStack {
                Button("使用已有 Obsidian 知识库") { chooseVault() }
                Button("新建 Obsidian 知识库") { createVault() }
                if let inspection = state.vaultInspection {
                    InkLabel(inspection.message.localizedDisplay(for: appLanguage), kind: inspection.canUse ? .success : .problem, size: 13)
                    .font(.caption)
                    .foregroundStyle(inspection.canUse ? Theme.positive : Theme.warning)
                    .transition(Theme.insertFromBelow(reduceMotion, offset: Theme.messageOffset))
                }
            }
            if let inspection = state.vaultInspection {
                Text(inspection.selectedURL.path)
                    .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                if inspection.status == .subfolder, let suggestion = inspection.suggestedVaultURL {
                    Button("使用上级 Vault：\(suggestion.lastPathComponent)".localizedDisplay(for: appLanguage)) {
                        Task {
                            if await state.acceptSuggestedVault() { resetCategorySelection() }
                        }
                    }
                }
                if inspection.status == .notVault {
                    HStack {
                        Button("在 Obsidian 中打开") { state.openVaultSetupInObsidian() }
                        Button("重新检测") {
                            Task {
                                if await state.reinspectSelectedVault() { resetCategorySelection() }
                            }
                        }
                    }
                    Text("在 Obsidian 中选择“将文件夹作为仓库打开”，然后返回此处。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if inspection.canUse {
                    if compactCategoryControls {
                        fallbackCreationNotice(inspection)
                    } else {
                        categoryControls(inspection)
                    }
                }
            }
            TextField("工作区名称（可选）", text: $workspaceName)
        } header: {
            Text("Obsidian Vault")
        }
    }

    @ViewBuilder
    private func categoryControls(_ inspection: VaultInspection) -> some View {
        Text((inspection.candidateCategories.isEmpty
             ? "这是空 Vault 或尚无分类；将渐进建立目录。"
             : "将复用 \(inspection.candidateCategories.count) 个现有目录，不移动旧笔记。").localizedDisplay(for: appLanguage))
            .font(.caption).foregroundStyle(.secondary)
        if !inspection.candidateCategories.isEmpty {
            DisclosureGroup("确认允许作为输出分类的目录") {
                ForEach(inspection.candidateCategories) { category in
                    Toggle(category.path, isOn: categoryBinding(category.path))
                }
            }
            Picker("低置信度内容写入", selection: $fallbackPath) {
                Text((inspection.fallbackExists ? "待归类" : "新建“待归类”").localizedDisplay(for: appLanguage))
                    .tag("待归类")
                ForEach(inspection.candidateCategories) { category in
                    Text(category.path).tag(category.path)
                }
            }
        } else {
            fallbackCreationNotice(inspection)
        }
    }

    @ViewBuilder
    private func fallbackCreationNotice(_ inspection: VaultInspection) -> some View {
        if inspection.fallbackExists {
            Text("低置信度内容将写入待归类。完成前不会新建目录。")
                .font(.caption).foregroundStyle(.secondary)
        } else {
            Label("完成设置时将新建：待归类/", systemImage: "folder.badge.plus")
                .font(.caption).foregroundStyle(Theme.warning)
        }
    }

    private func chooseVault() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = false
        panel.message = "选择 Obsidian Vault 根目录；检查过程不会写入".localizedDisplay(for: appLanguage)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        if workspaceName.isEmpty { workspaceName = url.lastPathComponent }
        Task {
            if await state.inspectVault(url) { resetCategorySelection() }
        }
    }

    private func createVault() {
        let panel = NSSavePanel()
        panel.canCreateDirectories = true
        panel.nameFieldStringValue = "我的知识库".localizedDisplay(for: appLanguage)
        panel.prompt = "创建".localizedDisplay(for: appLanguage)
        panel.message = "选择保存位置并输入新的 Obsidian 知识库名称".localizedDisplay(for: appLanguage)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        workspaceName = url.lastPathComponent
        Task {
            if await state.createVaultDirectory(url) { resetCategorySelection() }
        }
    }

    private func resetCategorySelection() {
        selectedCategoryPaths = Set(state.vaultInspection?.candidateCategories.map(\.path) ?? [])
        fallbackPath = "待归类"
    }

    private func categoryBinding(_ path: String) -> Binding<Bool> {
        Binding(
            get: { selectedCategoryPaths.contains(path) },
            set: { enabled in
                if enabled { selectedCategoryPaths.insert(path) }
                else if fallbackPath != path { selectedCategoryPaths.remove(path) }
            }
        )
    }
}
