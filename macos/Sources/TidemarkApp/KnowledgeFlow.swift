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
        stageCode: String? = nil,
        timings: [String: Double]? = nil,
        progress: Double? = nil
    ) -> KnowledgeFlowStage {
        switch status {
        case .failed, .cancelled, .unknown:
            inferredStage(stageCode: stageCode, timings: timings, progress: progress)
        default:
            stage(for: status)
        }
    }

    static func snapshot(for job: Job) -> KnowledgeFlowSnapshot {
        snapshot(
            status: job.status,
            stageCode: job.stage.flatMap(workerStageCode),
            timings: job.details?.stageTimings,
            progress: job.progress
        )
    }

    static func snapshot(
        status: JobStatus,
        stageCode: String? = nil,
        timings: [String: Double]? = nil,
        progress: Double? = nil
    ) -> KnowledgeFlowSnapshot {
        KnowledgeFlowSnapshot(
            stage: stage(for: status, stageCode: stageCode, timings: timings, progress: progress),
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
        stageCode: String?,
        timings: [String: Double]?,
        progress: Double?
    ) -> KnowledgeFlowStage {
        if let stageCode, let stage = workerStages[stageCode] { return stage }
        if let progress { return stage(fromProgress: progress) }
        if let timings, let stage = stage(fromTimings: timings) { return stage }
        return .acquire
    }

    /// The worker's stage code; `stage.temp_cleaned` wraps the stage the job
    /// stopped at.
    private static func workerStageCode(_ stage: AppText) -> String? {
        if case .localized("stage.temp_cleaned", let parameters) = stage, let inner = parameters["stage"] {
            return workerStageCode(inner)
        }
        return stage.key
    }

    /// Where each worker stage code (backend/app/messages.py) sits on the
    /// track. The draft re-verification stages stay in 核实; "核实完成，正文编辑已保留"
    /// is past it.
    static let workerStages: [String: KnowledgeFlowStage] = [
        "stage.queued": .acquire,
        "stage.preparing": .acquire,
        "stage.recovering": .acquire,
        "stage.retry_queued": .acquire,
        "stage.duplicate_skipped": .acquire,
        "stage.waiting_download": .acquire,
        "stage.fetching_video": .acquire,
        "stage.cancelled": .acquire,
        "stage.waiting_transcription": .transcribe,
        "stage.waiting_local_transcription": .transcribe,
        "stage.transcribing_local": .transcribe,
        "stage.transcribing_local_progress": .transcribe,
        "stage.uploading_audio": .transcribe,
        "stage.transcribing_cloud": .transcribe,
        "stage.waiting_vision": .understand,
        "stage.vision_index": .understand,
        "stage.vision_glance": .understand,
        "stage.vision_look": .understand,
        "stage.vision_zoom": .understand,
        "stage.analyzing": .understand,
        "stage.analyzing_needs": .understand,
        "stage.waiting_organize": .understand,
        "stage.verifying": .verify,
        "stage.verifying_resumed": .verify,
        "stage.verifying_done": .verify,
        "stage.verifying_stopped": .verify,
        "stage.verifying_query": .verify,
        "stage.research_paused": .verify,
        "stage.draft_reverify_recovering": .verify,
        "stage.draft_reverifying": .verify,
        "stage.draft_research_paused": .verify,
        "stage.draft_reverify_failed": .verify,
        "stage.writing": .store,
        "stage.reviewing": .store,
        "stage.awaiting_confirmation": .store,
        "stage.quality_blocked": .store,
        "stage.succeeded": .store,
        "stage.succeeded_with_warnings": .store,
        "stage.succeeded_cleanup_pending": .store,
        "stage.draft_discarded": .store,
        "stage.draft_reverified": .store,
    ]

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

    private static func hasTiming(_ timings: [String: Double], _ keys: [String]) -> Bool {
        keys.contains { (timings[$0] ?? 0) > 0 }
    }
}

extension Job {
    var knowledgeFlow: KnowledgeFlowSnapshot { KnowledgeFlow.snapshot(for: self) }
}

