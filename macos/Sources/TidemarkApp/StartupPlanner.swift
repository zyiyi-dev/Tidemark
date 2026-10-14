import Foundation

/// A blocking condition on a configured install, reported on the workbench
/// together with the action that fixes it.
enum SetupIssue: Equatable, Sendable {
    case dependenciesMissing
    case credentialMissing
    /// The credential file is present, but it cannot be read or its permissions cannot be tightened.
    case credentialBlocked(String)
    case vaultUnavailable(workspace: String, reason: String)
    case fallbackMissing(workspace: String, path: String)
    case backendFailed(String)

    /// One readable line.  Anything longer belongs in `detail`, which the
    /// banner only reveals on request — a stack trace pasted into the interface
    /// is not an error message.
    var message: String {
        switch self {
        case .dependenciesMissing: "运行依赖尚未就绪，工作台暂时无法处理任务。"
        case .credentialMissing: "还没有可用的阿里云百炼 API Key。请在设置中填写。"
        case .credentialBlocked(let reason): reason
        case .vaultUnavailable(let workspace, let reason): "工作区「\(workspace)」的 Vault 不可用：\(reason)"
        case .fallbackMissing(let workspace, let path): "工作区「\(workspace)」的低置信度目录“\(path)”已被删除。"
        case .backendFailed: "本地服务启动失败，任务暂时无法处理。"
        }
    }

    var detail: String? {
        if case .backendFailed(let detail) = self { return detail }
        return nil
    }

    var actionLabel: String {
        switch self {
        case .dependenciesMissing: "重新检测依赖"
        case .credentialMissing: "填写 API Key"
        case .credentialBlocked: "重新读取凭证"
        case .vaultUnavailable: "重新选择 Vault"
        case .fallbackMissing(_, let path): path == "待归类" ? "恢复目录" : "重新映射"
        case .backendFailed: "重试启动"
        }
    }
}

enum StartupDestination: Equatable, Sendable {
    case onboarding
    /// `nil` means nothing is blocking; the backend can be launched.
    case workbench(SetupIssue?)
}

/// Decides where the App lands.
///
/// The rule that matters: only a missing workspace is a genuine first run.
/// A configured install that is temporarily missing a prerequisite must land on
/// the workbench with an actionable banner, because the setup form has no
/// enabled control in that state and would leave "quit" as the only exit.
enum StartupPlanner {
    static func destination(
        hasWorkspace: Bool,
        dependenciesReady: Bool,
        credentialConfigured: Bool,
        credentialBlockReason: String? = nil
    ) -> StartupDestination {
        guard hasWorkspace else { return .onboarding }
        if !dependenciesReady { return .workbench(.dependenciesMissing) }
        if let credentialBlockReason {
            return .workbench(.credentialBlocked(credentialBlockReason))
        }
        if !credentialConfigured { return .workbench(.credentialMissing) }
        return .workbench(nil)
    }

    /// The issue whose action fixes what a trusted worker reports missing.
    static func issue(for status: SettingsStatus, workspace: String) -> SetupIssue? {
        if !status.credentialConfigured { return .credentialMissing }
        if !status.vaultAvailable {
            return .vaultUnavailable(workspace: workspace, reason: "所选目录不存在或不可访问")
        }
        if !status.vaultWritable { return .vaultUnavailable(workspace: workspace, reason: "Vault 目录不可写") }
        if !status.runtimeAvailable { return .dependenciesMissing }
        if !status.notePolicyAvailable { return .backendFailed("后台服务缺少笔记规则文件，请重新安装 Tidemark。") }
        return nil
    }
}
