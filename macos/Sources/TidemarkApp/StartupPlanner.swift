import Foundation

/// A blocking condition on a configured install, reported on the workbench
/// together with the action that fixes it.
enum SetupIssue: Equatable, Sendable {
    case dependenciesMissing
    /// The running worker's settings call Bailian, but no Bailian key is saved.
    /// It blocks new submissions only; the worker keeps running.
    case bailianKeyMissing([BailianFeature])
    /// The credential file is present, but it cannot be read or its permissions cannot be tightened.
    case credentialBlocked(AppText)
    case vaultUnavailable(workspace: String, reason: AppText)
    case fallbackMissing(workspace: String, path: String)
    case backendFailed(String)

    /// One readable line.  Anything longer belongs in `detail`, which the
    /// banner only reveals on request — a stack trace pasted into the interface
    /// is not an error message.
    var message: AppText {
        switch self {
        case .dependenciesMissing: "运行依赖尚未就绪，工作台暂时无法处理任务。"
        case .bailianKeyMissing: "当前设置要用阿里云百炼 API Key，但还没有填写，暂时不能开工。请在设置里填写，或把下面这些改成不需要百炼的选项。"
        case .credentialBlocked(let reason): reason
        case .vaultUnavailable(let workspace, let reason):
            .localized("工作区「{workspace}」的 Vault 不可用：{reason}", ["workspace": .verbatim(workspace), "reason": reason])
        case .fallbackMissing(let workspace, let path):
            .localized("工作区「{workspace}」的低置信度目录“{path}”已被删除。", ["workspace": .verbatim(workspace), "path": .verbatim(path)])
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
        case .bailianKeyMissing: "填写 API Key"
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
        credentialBlockReason: AppText? = nil
    ) -> StartupDestination {
        guard hasWorkspace else { return .onboarding }
        if !dependenciesReady { return .workbench(.dependenciesMissing) }
        if let credentialBlockReason {
            return .workbench(.credentialBlocked(credentialBlockReason))
        }
        // No credential is required to launch: which ones the settings need is
        // the running worker's answer, read in `issue(for:workspace:)`.
        return .workbench(nil)
    }

    /// The issue whose action fixes what a trusted worker reports missing.
    static func issue(for status: SettingsStatus, workspace: String) -> SetupIssue? {
        if !status.vaultAvailable {
            return .vaultUnavailable(workspace: workspace, reason: "所选目录不存在或不可访问")
        }
        if !status.vaultWritable { return .vaultUnavailable(workspace: workspace, reason: "Vault 目录不可写") }
        if !status.runtimeAvailable { return .dependenciesMissing }
        if !status.notePolicyAvailable { return .backendFailed("后台服务缺少笔记规则文件，请重新安装 Tidemark。") }
        if !status.bailianKeyMissingFor.isEmpty { return .bailianKeyMissing(status.bailianKeyMissingFor) }
        return nil
    }
}

/// A setting that calls Alibaba Cloud Model Studio with the Bailian key. The
/// raw values are the worker's `BAILIAN_FEATURES`, in the same order.
enum BailianFeature: String, CaseIterable, Decodable, Sendable {
    case cloudTranscription = "cloud_asr"
    case builtInModel = "builtin_model"
    case bailianSearch = "bailian_search"
    case videoUnderstanding = "video_understanding"

    /// What needs the key, and where to switch it to something that does not.
    var remedy: String {
        switch self {
        case .cloudTranscription: "云端转写：可在「设置 → 通用」改用本机转写"
        case .builtInModel: "内置整理模型：可在「设置 → API 配置」改用自定义整理模型"
        case .bailianSearch: "百炼搜索：可在「设置 → API 配置」改用 Firecrawl"
        case .videoUnderstanding: "视频理解：可在「设置 → 通用」关闭"
        }
    }
}

/// The one place the App decides which settings need the Bailian key.
/// `bailian_features` in `runtime_credentials.py` is the worker's twin, and
/// `backend/tests/fixtures/bailian_key_requirements.json` holds both to the
/// same answers.
enum CredentialRequirements {
    static func bailianFeatures(
        transcriptionEngine: TranscriptionEngine,
        videoUnderstandingEnabled: Bool,
        customModelConfigured: Bool,
        firecrawlConfigured: Bool
    ) -> [BailianFeature] {
        BailianFeature.allCases.filter { feature in
            switch feature {
            case .cloudTranscription: transcriptionEngine == .cloud
            case .builtInModel: !customModelConfigured
            case .bailianSearch: !firecrawlConfigured
            case .videoUnderstanding: videoUnderstandingEnabled
            }
        }
    }

    /// The features these settings would run on Bailian without a key; empty when they can run.
    static func bailianKeyMissingFor(
        hasBailianKey: Bool,
        transcriptionEngine: TranscriptionEngine,
        videoUnderstandingEnabled: Bool,
        customModelConfigured: Bool,
        firecrawlConfigured: Bool
    ) -> [BailianFeature] {
        guard !hasBailianKey else { return [] }
        return bailianFeatures(
            transcriptionEngine: transcriptionEngine,
            videoUnderstandingEnabled: videoUnderstandingEnabled,
            customModelConfigured: customModelConfigured,
            firecrawlConfigured: firecrawlConfigured
        )
    }
}
