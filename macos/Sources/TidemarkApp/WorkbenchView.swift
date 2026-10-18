import SwiftUI

struct WorkbenchView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        NavigationSplitView {
            JobSidebar()
                .navigationSplitViewColumnWidth(min: 240, ideal: 290, max: 380)
        } detail: {
            JobDetailColumn()
        }
        .navigationTitle("Tidemark")
        .navigationSubtitle(Self.subtitle(workspaceName: state.activeWorkspace?.name, language: appLanguage))
        .toolbar { toolbarContent }
        // Content fades out under the toolbar instead of meeting a hairline.
        .scrollEdgeEffectStyle(.soft, for: .top)
        .overlay { if state.shuttingDown { safeStopOverlay } }
        .animation(Theme.motion(reduceMotion), value: state.banner)
        .animation(Theme.motion(reduceMotion), value: state.setupIssue)
        .animation(Theme.motion(reduceMotion), value: state.shuttingDown)
        .alert(item: $state.pendingConfirmation) { confirmation in
            Alert(
                title: Text(confirmation.title.localizedDisplay(for: appLanguage)),
                message: Text(confirmation.message.localizedDisplay(for: appLanguage)),
                primaryButton: .destructive(Text("确认".localizedDisplay(for: appLanguage))) {
                    Task { await state.performConfirmation(confirmation) }
                },
                secondaryButton: .cancel(Text("取消".localizedDisplay(for: appLanguage)))
            )
        }
    }

    /// The workspace name is the user's own text and is never translated.
    static func subtitle(workspaceName: String?, language: AppLanguage) -> String {
        workspaceName ?? "未选择工作区".localizedDisplay(for: language)
    }

    @ToolbarContentBuilder private var toolbarContent: some ToolbarContent {
        ToolbarItem(placement: .principal) { ServiceStatusIndicator() }
        ToolbarItem(placement: .primaryAction) {
            // Toolbar items stay visible above the Settings card; they must
            // not act behind it.
            RefreshToolbarButton()
                .disabled(state.settingsPresented)
        }
        ToolbarItem(placement: .primaryAction) {
            Button { state.settingsPresented = true } label: {
                Label { Text("设置".localizedDisplay(for: appLanguage)) } icon: {
                    InkSlidersIcon().overlay(alignment: .topTrailing) {
                        if state.updateAvailable { UpdateDot().offset(x: 3, y: -3) }
                    }
                }
            }
            .help((state.updateAvailable ? "设置（⌘,）：有新版本可以安装" : "设置（⌘,）").localizedDisplay(for: appLanguage))
            .disabled(state.settingsPresented)
        }
    }

    private var safeStopOverlay: some View {
        VStack(spacing: 12) {
            // Clawd curls up to sleep while the backend puts its work away.
            ClawdStage(mode: .sleeping, cell: 3, road: [.plain])
                .frame(width: 150)
            Text("正在安全停止任务").font(.headline)
            Text("等待后端完成文件操作并释放实例锁…")
                .font(.callout).foregroundStyle(.secondary)
        }
        .padding(28)
        .glassEffect(.regular.interactive(), in: .rect(cornerRadius: Theme.cornerRadius))
        .transition(
            reduceMotion
                ? .opacity
                : .opacity.combined(with: .scale(scale: Theme.overlayAppearScale))
        )
    }
}

private struct RefreshToolbarButton: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var spinToken = 0

    var body: some View {
        Button {
            spinToken += 1
            Task { await state.refresh() }
        } label: {
            Label {
                Text("刷新".localizedDisplay(for: appLanguage))
            } icon: {
                // The pen arrow takes one turn and draws itself again.
                InkIcon(kind: .refresh, replay: spinToken)
                    .rotationEffect(.degrees(Theme.allowsDisplacement(reduceMotion) ? Double(spinToken) * 360 : 0))
                    .animation(Theme.motion(reduceMotion, Theme.layout), value: spinToken)
            }
        }
        .help("重新拉取任务列表".localizedDisplay(for: appLanguage))
    }
}

private struct ServiceStatusIndicator: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var visits = 0

    var body: some View {
        HStack(spacing: 7) {
            if isBusy {
                InkSpinner(lineWidth: 1.3)
                    .frame(width: 12, height: 12)
                    .foregroundStyle(color)
            } else {
                // Ticked off in pen once everything is ready, flagged when
                // not; drawn afresh for each status and when the pointer
                // comes by.
                InkGlyph(kind: state.serviceAppearsReady ? .success : .problem, size: 15, replay: visits)
                    .id(label)
            }
            Text(label.localizedDisplay(for: appLanguage))
                .font(.callout)
                .foregroundStyle(.secondary)
                .contentTransition(.opacity)
        }
        .padding(.horizontal, 8)
        .onHover { if $0 { visits += 1 } }
        .animation(Theme.motion(reduceMotion), value: label)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("服务状态：{status}".localizedDisplay(for: appLanguage, ["status": .localized(label)]))
    }

    private var isBusy: Bool { state.startupPhase == .starting || state.startupPhase == .checking }

    private var color: Color {
        if state.serviceAppearsReady { return Theme.positive }
        return isBusy ? Theme.running : Theme.warning
    }

    private var label: String {
        if state.serviceAppearsReady { return "服务与凭证就绪" }
        if case .bailianKeyMissing? = state.setupIssue { return "配置不完整" }
        if state.setupIssue != nil { return "服务未启动" }
        return state.backend.statusText
    }
}

/// Messages participate in layout rather than floating over it, so a long error
/// can never bury the task list underneath it.
struct MessagesInset: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        if state.setupIssue != nil || state.banner != nil {
            GlassEffectContainer {
                VStack(spacing: 8) {
                    if let issue = state.setupIssue { SetupIssueBanner(issue: issue) }
                    if let banner = state.banner { BannerView(banner: banner) }
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 12)
            .transition(Theme.insertFromAbove(reduceMotion, offset: Theme.bannerOffset))
        }
    }
}

private struct SetupIssueBanner: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.appLanguage) private var appLanguage
    @State private var showingDetail = false
    let issue: SetupIssue

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(alignment: .firstTextBaseline, spacing: 12) {
                InkGlyph(kind: .problem)
                    .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
                Text(issue.message.resolved(appLanguage)).font(.callout).textSelection(.enabled)
                Spacer(minLength: 12)
                if issue.detail != nil {
                    Button((showingDetail ? "隐藏详情" : "查看详情").localizedDisplay(for: appLanguage)) {
                        showingDetail.toggle()
                    }
                }
                if issue == .dependenciesMissing {
                    Button("安装缺失依赖".localizedDisplay(for: appLanguage)) { state.launchDependencyInstaller() }
                }
                if case .fallbackMissing(_, let path) = issue, path == "待归类" {
                    Button("重新映射".localizedDisplay(for: appLanguage)) { state.repairActiveWorkspace() }
                        .disabled(!state.canBeginSetupFlow)
                }
                Button(issue.actionLabel.localizedDisplay(for: appLanguage)) { resolve() }
                    .primaryActionStyle()
            }
            if case .bailianKeyMissing(let features) = issue {
                VStack(alignment: .leading, spacing: 3) {
                    ForEach(features, id: \.self) { feature in
                        Text(feature.remedy.localizedDisplay(for: appLanguage))
                    }
                }
                .font(.caption)
                .foregroundStyle(.secondary)
                .padding(.leading, 28)
            }
            if showingDetail, let detail = issue.detail {
                ScrollView {
                    Text(detail.localizedDisplay(for: appLanguage))
                        .font(Theme.numeric(.caption))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 150)
                .padding(9)
                .contentFill()
            }
        }
        .bannerChrome(tint: Theme.warning)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: showingDetail)
    }

    private func resolve() {
        switch issue {
        case .dependenciesMissing: Task { await state.recheckDependencies() }
        case .bailianKeyMissing: state.settingsPresented = true
        case .credentialBlocked: Task { await state.rereadCredentialsAndRetry() }
        case .vaultUnavailable: state.repairActiveWorkspace()
        case .fallbackMissing: Task { await state.restoreFallbackDirectory() }
        case .backendFailed: Task { await state.retryStartup() }
        }
    }
}

struct BannerView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage
    let banner: Banner

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            InkGlyph(kind: glyph)
                .alignmentGuide(.firstTextBaseline) { $0[VerticalAlignment.center] + 4 }
            Text(banner.message.resolved(appLanguage)).font(.callout).textSelection(.enabled)
            Spacer(minLength: 12)
            Button {
                state.dismissBanner()
            } label: {
                Image(systemName: "xmark").font(.caption)
            }
            .buttonStyle(.borderless)
            .accessibilityLabel("关闭提示".localizedDisplay(for: appLanguage))
        }
        .bannerChrome(tint: tint)
    }

    private var glyph: InkGlyph.Kind {
        switch banner.kind {
        case .success: .success
        case .error: .problem
        }
    }

    private var tint: Color {
        switch banner.kind {
        case .success: Theme.positive
        case .error: Theme.danger
        }
    }
}
