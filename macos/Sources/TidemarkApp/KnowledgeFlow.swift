import Foundation

/// Client-only visual mapping of `JobStatus` onto a five-stage knowledge track.
/// The worker still emits the original statuses; this never changes the API.
enum KnowledgeFlowStage: Int, CaseIterable, Comparable, Identifiable, Sendable {
    case acquire, transcribe, understand, verify, store

    var id: Int { rawValue }
    var label: String {
        switch self {
        case .acquire: "获取"
        case .transcribe: "转写"
        case .understand: "理解"
        case .verify: "核实"
        case .store: "入库"
        }
    }

    static func < (lhs: Self, rhs: Self) -> Bool { lhs.rawValue < rhs.rawValue }
}

enum KnowledgeFlowNodeKind: Equatable, Sendable {
    case pending, complete, current, warning, cancelled
}

struct KnowledgeFlowSnapshot: Equatable, Sendable {
    var stage: KnowledgeFlowStage
    var outcome: Outcome

    enum Outcome: Equatable, Sendable {
        case running, succeeded, warning, cancelled
    }

    func kind(for node: KnowledgeFlowStage) -> KnowledgeFlowNodeKind {
        if node < stage { return .complete }
        if node > stage { return outcome == .succeeded ? .complete : .pending }
        switch outcome {
        case .succeeded: return .complete
        case .warning: return .warning
        case .cancelled: return .cancelled
        case .running: return .current
        }
    }
}

enum KnowledgeFlow {
    /// Status-only mapping.  `organizing` is 入库, not 理解: the worker verifies
    /// before it organizes, and the track must never walk backwards.
    static func stage(for status: JobStatus) -> KnowledgeFlowStage {
        switch status {
        case .queued, .downloading: .acquire
        case .transcribing: .transcribe
        case .analyzing: .understand
        case .verifying: .verify
        case .organizing, .awaitingConfirmation, .succeeded, .needsAction: .store
        case .failed, .cancelled, .unknown: .acquire
        }
    }

    static func stage(
        for status: JobStatus,
        label: String? = nil,
        timings: [String: Double]? = nil,
        progress: Double? = nil
    ) -> KnowledgeFlowStage {
        switch status {
        case .failed, .cancelled, .unknown:
            inferredStage(label: label, timings: timings, progress: progress)
        default:
            stage(for: status)
        }
    }

    static func snapshot(for job: Job) -> KnowledgeFlowSnapshot {
        snapshot(
            status: job.status,
            label: job.stage,
            timings: job.details?.stageTimings,
            progress: job.progress
        )
    }

    static func snapshot(
        status: JobStatus,
        label: String? = nil,
        timings: [String: Double]? = nil,
        progress: Double? = nil
    ) -> KnowledgeFlowSnapshot {
        KnowledgeFlowSnapshot(
            stage: stage(for: status, label: label, timings: timings, progress: progress),
            outcome: outcome(for: status)
        )
    }

    static func outcome(for status: JobStatus) -> KnowledgeFlowSnapshot.Outcome {
        switch status {
        case .succeeded: .succeeded
        case .failed, .needsAction, .unknown: .warning
        case .cancelled: .cancelled
        default: .running
        }
    }

    /// Active stages only move forward within one run.  Terminal snapshots show
    /// the real node so a failure can stop on the stage that broke.  Leaving a
    /// resting status starts a new run: a retry is queued, and re-verifying a
    /// draft goes straight from awaiting confirmation to verifying.
    static func displayed(
        incoming: KnowledgeFlowStage,
        previousDisplayed: KnowledgeFlowStage?,
        previousStatus: JobStatus?,
        currentStatus: JobStatus
    ) -> KnowledgeFlowStage {
        if let previousStatus, !previousStatus.isActive, currentStatus.isActive { return incoming }
        if !currentStatus.isActive { return incoming }
        guard let previousDisplayed else { return incoming }
        return max(incoming, previousDisplayed)
    }

    /// Completion feedback plays once when a job first becomes succeeded.
    static func shouldCelebrate(
        from previous: JobStatus?,
        to current: JobStatus,
        alreadyPlayed: Bool
    ) -> Bool {
        guard !alreadyPlayed, current == .succeeded else { return false }
        guard let previous else { return false }
        return previous != .succeeded
    }

    /// A freshly queued retry must drop the previous completion animation.
    static func shouldResetProgress(from previous: JobStatus, to current: JobStatus) -> Bool {
        !previous.isActive && current == .queued
    }

    private static func inferredStage(
        label: String?,
        timings: [String: Double]?,
        progress: Double?
    ) -> KnowledgeFlowStage {
        if let label, let stage = stage(fromLabel: label) { return stage }
        if let progress { return stage(fromProgress: progress) }
        if let timings, let stage = stage(fromTimings: timings) { return stage }
        return .acquire
    }

    /// Worker labels whose keywords would land on the wrong node, matched by
    /// prefix first. `联网核实 <query>` carries free search text; "等待整理" waits
    /// for the analysis slot; the draft re-verification labels mention 草稿
    /// but stop in 核实.
    private static let labelPrefixes: [(String, KnowledgeFlowStage)] = [
        ("联网", .verify),
        ("分析字幕", .understand),
        ("等待整理", .understand),
        ("重新核实", .verify),
        ("恢复草稿核实", .verify),
        ("检索已暂停", .verify),
        ("核实完成", .store),
        ("复核", .store),
        ("已完成", .store),
        ("等待重试", .acquire),
    ]

    private static func stage(fromLabel label: String) -> KnowledgeFlowStage? {
        if let match = labelPrefixes.first(where: { label.hasPrefix($0.0) }) { return match.1 }
        if containsAny(label, ["质量门", "冲突", "写入", "入库", "整理", "生成", "草稿", "确认"]) { return .store }
        if containsAny(label, ["核实", "联网"]) { return .verify }
        if containsAny(label, ["分析", "理解"]) { return .understand }
        if label.contains("转写") { return .transcribe }
        if containsAny(label, ["下载", "获取", "排队", "准备", "等待恢复"]) { return .acquire }
        if containsAny(label, ["已跳过", "已取消"]) { return .acquire }
        return nil
    }

    static func timingKeys(for stage: KnowledgeFlowStage) -> [String] {
        switch stage {
        case .acquire: ["download"]
        case .transcribe: ["transcribe"]
        case .understand: ["analysis"]
        case .verify: ["search"]
        case .store: ["write", "organize", "render", "cleanup"]
        }
    }

    private static func stage(fromTimings timings: [String: Double]) -> KnowledgeFlowStage? {
        guard !timings.isEmpty else { return nil }
        for stage in KnowledgeFlowStage.allCases.reversed() {
            if hasTiming(timings, timingKeys(for: stage)) { return stage }
        }
        return nil
    }

    private static func stage(fromProgress progress: Double) -> KnowledgeFlowStage {
        switch progress {
        case ..<32: .acquire
        case ..<54: .transcribe
        case ..<70: .understand
        case ..<90: .verify
        default: .store
        }
    }

    private static func containsAny(_ text: String, _ needles: [String]) -> Bool {
        needles.contains(where: text.contains)
    }

    private static func hasTiming(_ timings: [String: Double], _ keys: [String]) -> Bool {
        keys.contains { (timings[$0] ?? 0) > 0 }
    }
}

extension Job {
    var knowledgeFlow: KnowledgeFlowSnapshot { KnowledgeFlow.snapshot(for: self) }
}

