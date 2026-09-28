import SwiftUI

/// Show/hide API Key field shared by Settings (DashScope, custom model, Firecrawl).
/// Hidden state uses `SecureField` so the stored value stays editable.
struct RevealableAPIKeyField: View {
    let title: String
    var prompt: String? = nil
    @Binding var text: String
    @Binding var revealed: Bool
    var onTextChange: ((String) -> Void)? = nil

    @Environment(\.appLanguage) private var appLanguage
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        HStack {
            Group {
                if revealed {
                    TextField(localizedTitle, text: $text, prompt: localizedPrompt)
                } else {
                    SecureField(localizedTitle, text: $text, prompt: localizedPrompt)
                }
            }
            .onChange(of: text) { _, newValue in
                onTextChange?(newValue)
            }
            Button {
                revealed.toggle()
            } label: {
                Image(systemName: revealed ? "eye" : "eye.slash")
                    .contentTransition(.symbolEffect(.replace))
            }
            .buttonStyle(.borderless)
            .disabled(text.isEmpty)
            .help(revealHelp.localizedDisplay(for: appLanguage))
            .accessibilityLabel(revealHelp.localizedDisplay(for: appLanguage))
            .animation(Theme.motion(reduceMotion, Theme.hover), value: revealed)
        }
    }

    private var revealHelp: String {
        revealed ? "隐藏 API Key" : "显示 API Key"
    }

    private var localizedTitle: String {
        title.localizedDisplay(for: appLanguage)
    }

    private var localizedPrompt: Text? {
        prompt.map { Text($0.localizedDisplay(for: appLanguage)) }
    }
}

/// Dependency rows and install copy shared by Settings and first-launch setup.
struct LocalDependenciesSection: View {
    var showsItemRecheck = false
    var showsReadyStatus = false
    var groupsInstallAndRecheck = false
    var recheckAllTitle = "全部重新检查"

    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        ForEach(state.dependencies.items) { item in
            HStack(spacing: 9) {
                InkGlyph(kind: item.available ? .success : .problem)
                    .id(item.available)
                VStack(alignment: .leading, spacing: 1) {
                    Text(item.kind.rawValue.localizedDisplay(for: appLanguage))
                    Text(item.detail.localizedDisplay(for: appLanguage))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
                Spacer()
                if showsItemRecheck {
                    itemRecheckControl(for: item)
                }
            }
        }
        if state.dependencies.ready {
            if showsReadyStatus {
                InkLabel("所有本地依赖已就绪".localizedDisplay(for: appLanguage), kind: .success)
                    .font(.callout)
                    .foregroundStyle(Theme.positive)
            }
        } else {
            Text("将执行：安装缺失的 Homebrew、python@3.13、ffmpeg、Google Chrome，并在 Application Support 创建 App 专用 venv。不会主动执行 brew upgrade、uninstall 或 cleanup；Homebrew 仍可能更新新公式依赖的基础包。")
                .font(.caption)
                .foregroundStyle(.secondary)
            if groupsInstallAndRecheck {
                HStack {
                    installButton
                    recheckAllButton
                }
            } else {
                installButton
            }
        }
        if !groupsInstallAndRecheck {
            recheckAllButton
        }
    }

    private var installButton: some View {
        Button("安装全部缺失依赖") { state.launchDependencyInstaller() }
    }

    private var recheckAllButton: some View {
        Button {
            Task { await state.recheckDependencies() }
        } label: {
            BusyLabel(title: recheckAllTitle, busy: state.dependencyCheckActivity == .all)
        }
        .disabled(state.dependencyCheckActivity != .idle)
    }

    @ViewBuilder
    private func itemRecheckControl(for item: DependencyItem) -> some View {
        if isChecking(item.kind) {
            InkSpinner()
                .frame(width: 14, height: 14)
                .frame(width: 24, height: 24)
                .accessibilityElement()
                .accessibilityLabel("正在检查\(item.kind.rawValue)".localizedDisplay(for: appLanguage))
        } else {
            Button {
                Task { await state.recheckDependency(item.kind) }
            } label: {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.glass)
            .buttonBorderShape(.circle)
            .controlSize(.small)
            .disabled(state.dependencyCheckActivity != .idle)
            .help("检查\(item.kind.rawValue)".localizedDisplay(for: appLanguage))
            .accessibilityLabel("检查\(item.kind.rawValue)".localizedDisplay(for: appLanguage))
        }
    }

    private func isChecking(_ kind: DependencyKind) -> Bool {
        switch state.dependencyCheckActivity {
        case .all: true
        case .item(let current): current == kind
        case .idle: false
        }
    }
}
