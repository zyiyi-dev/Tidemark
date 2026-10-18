import Foundation

extension KeyedDecodingContainer {
    /// For fields the worker legitimately omits (partial research state, an
    /// error-only `detail`). A missing or `null` key falls back to `fallback`;
    /// a present value of the wrong type still fails decoding.
    func decode<T: Decodable>(_ key: Key, default fallback: T) throws -> T {
        try decodeIfPresent(T.self, forKey: key) ?? fallback
    }
}

enum JobStatus: Hashable, Sendable {
    case queued, downloading, transcribing, analyzing, verifying, organizing
    case awaitingConfirmation
    case succeeded, needsAction, failed, cancelled
    case unknown(String)

    static let allCases: [JobStatus] = [
        .queued, .downloading, .transcribing, .analyzing, .verifying, .organizing,
        .awaitingConfirmation, .succeeded, .needsAction, .failed, .cancelled,
    ]

    var rawValue: String {
        switch self {
        case .queued: "queued"
        case .downloading: "downloading"
        case .transcribing: "transcribing"
        case .analyzing: "analyzing"
        case .verifying: "verifying"
        case .organizing: "organizing"
        case .awaitingConfirmation: "awaiting_confirmation"
        case .succeeded: "succeeded"
        case .needsAction: "needs_action"
        case .failed: "failed"
        case .cancelled: "cancelled"
        case .unknown(let raw): raw
        }
    }

    /// Statuses this client does not know yet stay visible as `.unknown`.
    init(rawValue: String) {
        self = Self.allCases.first { $0.rawValue == rawValue } ?? .unknown(rawValue)
    }

    var isActive: Bool {
        switch self {
        case .queued, .downloading, .transcribing, .analyzing, .verifying, .organizing: true
        default: false
        }
    }

    var isProcessing: Bool {
        switch self {
        case .downloading, .transcribing, .analyzing, .verifying, .organizing: true
        default: false
        }
    }

    var label: String {
        switch self {
        case .queued: "排队中"
        case .downloading: "下载中"
        case .transcribing: "转写中"
        case .analyzing: "分析中"
        case .verifying: "核实中"
        case .organizing: "整理中"
        case .awaitingConfirmation: "待确认"
        case .succeeded: "已完成"
        case .needsAction: "需要处理"
        case .failed: "失败"
        case .cancelled: "已取消"
        case .unknown(let raw): raw
        }
    }
}

extension JobStatus: Decodable {
    init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self.init(rawValue: raw)
    }
}

indirect enum JSONValue: Decodable, Equatable, Sendable {
    case string(String), number(Double), bool(Bool), object([String: JSONValue])
    case array([JSONValue]), null

    init(from decoder: Decoder) throws {
        let box = try decoder.singleValueContainer()
        if box.decodeNil() { self = .null }
        else if let value = try? box.decode(Bool.self) { self = .bool(value) }
        else if let value = try? box.decode(Double.self) { self = .number(value) }
        else if let value = try? box.decode(String.self) { self = .string(value) }
        else if let value = try? box.decode([String: JSONValue].self) { self = .object(value) }
        else { self = .array(try box.decode([JSONValue].self)) }
    }

    var stringValue: String? {
        if case .string(let value) = self { return value }
        return nil
    }
}

struct Job: Decodable, Identifiable, Equatable, Sendable {
    let id: String
    var sourceURL: String? = nil
    var canonicalURL: String? = nil
    var title: String? = nil
    var status: JobStatus
    var progress: Double? = nil
    var stage: AppText? = nil
    var error: AppText? = nil
    var createdAt: String? = nil
    var updatedAt: String? = nil
    var completedAt: String? = nil
    var searchCount: Int? = nil
    var inputTokens: Int? = nil
    var outputTokens: Int? = nil
    var asrSeconds: Double? = nil
    var finalPath: String? = nil
    var targetPath: String? = nil
    var details: JobDetails? = nil

    enum CodingKeys: String, CodingKey {
        case id, title, status, progress, stage, error, details
        case sourceURL = "source_url", canonicalURL = "canonical_url"
        case createdAt = "created_at", updatedAt = "updated_at", completedAt = "completed_at"
        case searchCount = "search_count", inputTokens = "input_tokens", outputTokens = "output_tokens"
        case asrSeconds = "asr_seconds", finalPath = "final_path", targetPath = "target_path"
    }

    var displayTitle: String { contentTitle ?? "等待获取视频标题" }

    /// A real title is video or model content and is shown as is, even when
    /// it happens to equal an App string; only the placeholder is translated.
    func displayTitle(for language: AppLanguage) -> String {
        contentTitle ?? "等待获取视频标题".localizedDisplay(for: language)
    }

    private var contentTitle: String? {
        if status == .awaitingConfirmation, let draft = details?.draftTitle, !draft.isEmpty {
            return draft
        }
        if let videoTitle = title.flatMap({ $0.isEmpty ? nil : $0 }) {
            return videoTitle
        }
        if let draft = details?.draftTitle, !draft.isEmpty {
            return draft
        }
        return nil
    }
    var link: String { canonicalURL.flatMap { $0.isEmpty ? nil : $0 } ?? sourceURL ?? "" }
    var tokenTotal: Int { (inputTokens ?? 0) + (outputTokens ?? 0) }
    var duplicateOf: String? { details?.duplicateOf }
    var tempCleaned: Bool { details?.tempCleaned == true }
    var category: String? { details?.category }
    var unresolvedCount: Int { details?.unresolved?.count ?? 0 }
    var unresolvedWarnings: [String] {
        details?.unresolved?.compactMap(\.stringValue)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty } ?? []
    }
    var canRetry: Bool { status == .failed || status == .needsAction }
    var canCancel: Bool { status == .queued }
    var canStop: Bool { [.downloading, .transcribing, .analyzing, .organizing].contains(status) }
    var canCommit: Bool { status == .awaitingConfirmation }
    var canDiscard: Bool { status == .awaitingConfirmation }
    var canDelete: Bool { status == .failed || status == .cancelled }
    var canClean: Bool {
        [.failed, .needsAction].contains(status) && !tempCleaned
    }
    var canReveal: Bool {
        (status == .succeeded && !(finalPath ?? "").isEmpty)
            || (status == .needsAction && !(targetPath ?? "").isEmpty)
            || (status == .cancelled && duplicateOf != nil)
    }
    var canAcknowledgeWarnings: Bool { status == .succeeded && !unresolvedWarnings.isEmpty && details?.warningsAcknowledged != true }
    var canMove: Bool { status == .succeeded && !(finalPath ?? "").isEmpty }
    var hasSuggestedCategory: Bool {
        !(details?.categoryCandidate ?? "").isEmpty
            && details?.categoryCandidate != details?.category
    }
    var researchState: ResearchState { details?.researchState ?? .empty }
    var researchFindings: [ResearchFinding] {
        (details?.researchFindings ?? []).filter(\.hasContent)
    }

    func liveResearchFindings(draft: JobDraft?) -> [ResearchFinding] {
        let live = researchFindings
        if !live.isEmpty { return live }
        return (draft?.researchFindings ?? []).filter(\.hasContent)
    }
    /// A re-verification streams its own state; the draft's copy is from the
    /// earlier round, so it only fills in when the job carries none.
    func liveResearchState(draft: JobDraft?) -> ResearchState {
        let live = researchState
        guard !live.hasContent, let drafted = draft?.researchState, drafted.hasContent else { return live }
        return drafted
    }
    var isResearchPaused: Bool { researchState.isPaused }
    /// `ResearchRefresh.research_action` accepts `finish` while a live control
    /// exists and the job is `analyzing` or `verifying`; the button is shown only
    /// for `verifying`, because research has not started during `analyzing`.
    /// `completed` / `stopped` are already snapshotted by `_ResearchSession.finish`
    /// or `stop`; the job can remain `verifying` while the stage still contains
    /// 联网. `paused` uses the separate resume/finish path.
    var canStopResearch: Bool {
        guard status == .verifying else { return false }
        switch researchState.status {
        case "paused", "completed", "stopped":
            return false
        default:
            return true
        }
    }
    var canControlPausedResearch: Bool {
        isResearchPaused && (status == .needsAction || status == .awaitingConfirmation)
    }
    var canRefreshResearch: Bool {
        status == .awaitingConfirmation && !isResearchPaused
    }
}

struct JobDetails: Decodable, Equatable, Sendable {
    var duplicateOf: String? = nil
    var tempCleaned: Bool? = nil
    var searchAttempts: Int? = nil
    var repairUsed: Bool? = nil
    var reviewUsed: Bool? = nil
    var reviewStatus: String? = nil
    var category: String? = nil
    var categoryCandidate: String? = nil
    var categoryReason: String? = nil
    var draftTitle: String? = nil
    var unresolved: [JSONValue]? = nil
    var stageTimings: [String: Double]? = nil
    var vaultMetadataMatches: Int? = nil
    var vaultExcerptMatches: Int? = nil
    var vaultExcerptChars: Int? = nil
    var authorPreferenceProvided: Bool? = nil
    var warningsAcknowledged: Bool? = nil
    var researchState: ResearchState? = nil
    var researchFindings: [ResearchFinding]? = nil
    /// Where the words came from: "subtitles", "cloud", "qwen3" or "apple".
    var transcriptSource: String? = nil
    /// Set only when the job read the picture; an error means it stopped short.
    var visualFindings: Int? = nil
    var visualError: AppText? = nil

    enum CodingKeys: String, CodingKey {
        case duplicateOf = "duplicate_of", tempCleaned = "temp_cleaned"
        case searchAttempts = "search_attempts", repairUsed = "repair_used"
        case reviewUsed = "review_used"
        case reviewStatus = "review_status", category, categoryCandidate = "category_candidate"
        case categoryReason = "category_reason"
        case draftTitle = "draft_title"
        case unresolved, stageTimings = "stage_timings"
        case vaultMetadataMatches = "vault_metadata_matches"
        case vaultExcerptMatches = "vault_excerpt_matches"
        case vaultExcerptChars = "vault_excerpt_chars"
        case authorPreferenceProvided = "author_preference_provided"
        case warningsAcknowledged = "warnings_acknowledged"
        case researchState = "research_state"
        case researchFindings = "research_findings"
        case transcriptSource = "transcript_source"
        case visualFindings = "visual_findings", visualError = "visual_error"
    }
}

struct JobDraft: Decodable, Equatable, Sendable {
    var title: String
    var category: String
    var unresolved: [String] = []
    var markdown: String
    var targetPath: String
    var researchState: ResearchState? = nil
    var researchFindings: [ResearchFinding]? = nil

    enum CodingKeys: String, CodingKey {
        case title, category, unresolved, markdown
        case targetPath = "target_path"
        case researchState = "research_state"
        case researchFindings = "research_findings"
    }
}

struct DraftEdits: Equatable, Sendable {
    var title: String
    var category: String
    var body: String

    init(_ draft: JobDraft) {
        title = draft.title
        category = draft.category
        let lines = draft.markdown.components(separatedBy: "\n")
        if lines.first == "---", let closing = lines.dropFirst().firstIndex(of: "---") {
            body = lines.dropFirst(closing + 1).joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        } else {
            body = draft.markdown
        }
    }
}

struct SubmissionFailure: Identifiable, Equatable, Sendable {
    var id: String { url }
    let url: String
    let reason: AppText
}

struct JobListResponse: Decodable, Sendable {
    let jobs: [Job]
    /// Event revision sampled before the jobs were read, as in the SSE snapshot.
    let revision: Int
}

/// A job action's reply: the job, plus the event revision sampled before the
/// action ran, as in `JobListResponse`.
struct JobActionResponse: Decodable, Sendable {
    let job: Job
    let revision: Int

    private enum CodingKeys: String, CodingKey { case revision }

    init(from decoder: Decoder) throws {
        job = try Job(from: decoder)
        revision = try decoder.container(keyedBy: CodingKeys.self).decode(Int.self, forKey: .revision)
    }
}

struct JobSubmissionItem: Equatable, Sendable {
    var url: String = ""
    var reason: AppText? = nil
}

extension JobSubmissionItem: Decodable {}

struct CreateJobsResponse: Equatable, Sendable {
    let jobs: [Job]
    let skipped: [JobSubmissionItem]
    let failed: [JobSubmissionItem]
    var detail: AppText? = nil
    /// Event revision sampled before the jobs were created.
    var revision: Int? = nil
}

extension CreateJobsResponse: Decodable {
    enum CodingKeys: String, CodingKey { case jobs, skipped, failed, detail, revision }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        jobs = try container.decode([Job].self, forKey: .jobs)
        skipped = try container.decode([JobSubmissionItem].self, forKey: .skipped)
        failed = try container.decode([JobSubmissionItem].self, forKey: .failed)
        detail = try container.decodeIfPresent(AppText.self, forKey: .detail)
        revision = try container.decodeIfPresent(Int.self, forKey: .revision)
    }
}

struct JobEventEnvelope: Decodable, Sendable {
    var type: String? = nil
    var job: Job? = nil
    var jobs: [Job]? = nil
    var vaultSync: VaultSyncStatus? = nil
    var revision: Int? = nil
    var malformed: Bool = false

    enum CodingKeys: String, CodingKey {
        case type, job, jobs, revision
        case vaultSync = "vault_sync"
    }

    static var malformedEvent: JobEventEnvelope { JobEventEnvelope(malformed: true) }
    /// An event too large to buffer (such as a big snapshot) is recovered like
    /// a reset: the client refetches the list over HTTP.
    static var droppedEvent: JobEventEnvelope { JobEventEnvelope(type: "reset") }
}

struct NoteLocator: Decodable, Sendable {
    let vaultName: String
    let relativePath: String
    let absolutePath: String

    enum CodingKeys: String, CodingKey {
        case vaultName = "vault_name"
        case relativePath = "relative_path"
        case absolutePath = "absolute_path"
    }
}
