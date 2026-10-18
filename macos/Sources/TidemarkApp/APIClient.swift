import CryptoKit
import Foundation

enum APIClientError: AppTextError, Equatable, Sendable {
    case invalidResponse
    case server(status: Int, detail: AppText)
    case identityMismatch
    case submissionsRejected(CreateJobsResponse)

    var text: AppText {
        switch self {
        case .invalidResponse: "服务返回了无法识别的响应"
        case .server(_, let detail): detail
        case .identityMismatch: "本地服务身份不匹配，已拒绝连接"
        case .submissionsRejected(let response): response.detail ?? response.summaryBanner.message
        }
    }
}

/// Length caps copied from the worker request models.
enum RequestLimits {
    static let draftBodyMaxCharacters = 200_000

    static var draftBodyTooLongMessage: AppText {
        .localized("草稿正文过长，最多 {max} 个字符。", ["max": .number(draftBodyMaxCharacters)])
    }
}

actor APIClient {
    /// Idle timeout between SSE bytes. Keepalives arrive every 15s; a stuck
    /// half-open connection must reconnect instead of hanging forever.
    static let eventStreamIdleTimeout: TimeInterval = 60

    private let session: URLSession
    private let decoder = JSONDecoder()
    private let encoder = JSONEncoder()
    private var baseURL = URL(string: "http://127.0.0.1:1")!
    private var sessionToken = ""
    private var startupProofSecret = ""

    init(session: URLSession = APIClient.uncachedSession()) { self.session = session }

    /// Replies carry job lists and drafts, and the worker's port changes with
    /// every launch, so a cache on disk would only pile up copies of them.
    static func uncachedSession() -> URLSession {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        return URLSession(configuration: configuration)
    }

    func configure(baseURL: URL, sessionToken: String, startupProofSecret: String = "") {
        self.baseURL = baseURL
        self.sessionToken = sessionToken
        self.startupProofSecret = startupProofSecret
    }

    /// Post-adopt health check. Re-proves HMAC so a leftover listener that
    /// only copies `app_id` cannot stay "healthy" or keep receiving work.
    func health() async throws -> SettingsStatus {
        guard !startupProofSecret.isEmpty else { throw APIClientError.identityMismatch }
        return try await provenStatus(
            secret: startupProofSecret,
            includeAuthorization: true,
            timeout: nil
        )
    }

    /// Unauthenticated spawn probe. Short timeout, no Bearer, HMAC against the
    /// secret just written to the child stdin.
    func ready(startupProofSecret: String) async throws -> SettingsStatus {
        try await provenStatus(
            secret: startupProofSecret,
            includeAuthorization: false,
            timeout: 1.5
        )
    }

    func jobs(view: JobView) async throws -> JobListResponse {
        try await request(path: "/api/jobs?view=\(view.rawValue)")
    }

    func createJobs(text: String) async throws -> CreateJobsResponse {
        try await request(path: "/api/jobs", method: "POST", body: ["text": text]) { status, data in
            guard status == 503,
                  let response = try? self.decoder.decode(CreateJobsResponse.self, from: data),
                  response.jobs.isEmpty,
                  !response.failed.isEmpty else {
                return nil
            }
            return APIClientError.submissionsRejected(response)
        }
    }

    func retry(_ id: String) async throws -> JobActionResponse {
        try await request(path: "/api/jobs/\(id)/retry", method: "POST")
    }

    func cancel(_ id: String) async throws -> JobActionResponse {
        try await request(path: "/api/jobs/\(id)/cancel", method: "POST")
    }

    func stop(_ id: String) async throws -> JobActionResponse {
        try await request(path: "/api/jobs/\(id)/stop", method: "POST")
    }

    func clean(_ id: String) async throws -> JobActionResponse {
        try await request(path: "/api/jobs/\(id)/temp", method: "DELETE")
    }

    func delete(_ id: String) async throws {
        let _: JSONValue = try await request(path: "/api/jobs/\(id)", method: "DELETE")
    }

    func reveal(_ id: String) async throws -> NoteLocator {
        try await request(path: "/api/jobs/\(id)/reveal", method: "POST")
    }

    func draft(_ id: String) async throws -> JobDraft {
        try await request(path: "/api/jobs/\(id)/draft")
    }

    func controlResearch(
        _ id: String,
        action: ResearchAction,
        provider: SearchProvider? = nil
    ) async throws -> JobActionResponse {
        try await request(
            path: "/api/jobs/\(id)/research",
            method: "POST",
            body: ResearchActionPayload(action: action, provider: provider)
        )
    }

    /// Tests the saved Key the worker received over stdin; no Key travels in the request.
    func testSearch(provider: SearchProvider) async throws -> SearchTestResult {
        try await request(
            path: "/api/search/test",
            method: "POST",
            body: SearchTestPayload(provider: provider)
        )
    }

    func commit(
        _ id: String,
        title: String? = nil,
        category: String? = nil,
        confirmSuggestedCategory: Bool = false,
        draftBody: String? = nil
    ) async throws -> Job {
        let body = DraftCommitPayload(
            title: title?.isEmpty == false ? title : nil,
            category: category?.isEmpty == false ? category : nil,
            confirmSuggestedCategory: confirmSuggestedCategory,
            body: draftBody
        )
        return try await request(path: "/api/jobs/\(id)/commit", method: "POST", body: body)
    }

    func reconcileWorkspace() async throws -> WorkspaceSyncResponse {
        try await request(path: "/api/workspace/reconcile", method: "POST")
    }

    func discard(_ id: String) async throws -> Job {
        try await request(path: "/api/jobs/\(id)/discard", method: "POST")
    }

    func acknowledgeWarnings(_ id: String) async throws -> Job {
        try await request(path: "/api/jobs/\(id)/acknowledge-warnings", method: "POST")
    }

    func move(_ id: String, category: String, createNew: Bool) async throws -> CategoryMoveResult {
        struct Payload: Encodable {
            let job_id: String
            let path: String
            let create_new: Bool
        }
        let response: CategoryMoveResult = try await request(
            path: "/api/categories/confirm", method: "POST",
            body: Payload(job_id: id, path: category, create_new: createNew)
        )
        return response
    }

    func rebuildVaultIndex() async throws {
        let _: JSONValue = try await request(path: "/api/vault-index/rebuild", method: "POST")
    }

    func updateTranscriptionEngine(_ engine: TranscriptionEngine) async throws {
        let _: JSONValue = try await request(
            path: "/api/settings/asr-engine",
            method: "POST",
            body: ["asr_engine": engine.rawValue]
        )
    }

    func updateVideoUnderstandingEnabled(_ enabled: Bool) async throws {
        let _: JSONValue = try await request(
            path: "/api/settings/video-understanding",
            method: "POST",
            body: ["video_understanding_enabled": enabled]
        )
    }

    func updateNoteEvidenceEnabled(_ enabled: Bool) async throws {
        let _: JSONValue = try await request(
            path: "/api/settings/note-evidence",
            method: "POST",
            body: ["note_evidence_enabled": enabled]
        )
    }

    func updateNoteLanguage(_ language: String) async throws {
        let _: JSONValue = try await request(
            path: "/api/settings/note-language",
            method: "POST",
            body: ["note_language": language]
        )
    }

    func events() -> AsyncThrowingStream<JobEventEnvelope, Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    var request = URLRequest(url: baseURL.appending(path: "/api/events"))
                    request.timeoutInterval = Self.eventStreamIdleTimeout
                    request.setValue("Bearer \(sessionToken)", forHTTPHeaderField: "Authorization")
                    let (bytes, response) = try await session.bytes(for: request)
                    guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
                        throw APIClientError.invalidResponse
                    }
                    var parser = SSEParser()
                    let decoder = JSONDecoder()
                    func emit(_ event: SSEEvent) {
                        if event.dropped {
                            continuation.yield(.droppedEvent)
                            return
                        }
                        guard Self.streamEventNames.contains(event.name) else { return }
                        guard let data = event.data.data(using: .utf8),
                              var envelope = try? decoder.decode(JobEventEnvelope.self, from: data) else {
                            continuation.yield(.malformedEvent)
                            return
                        }
                        if envelope.type == nil || envelope.type?.isEmpty == true {
                            envelope.type = event.name
                        }
                        continuation.yield(envelope)
                    }
                    for try await byte in bytes {
                        if let event = parser.feed(byte) { emit(event) }
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    private static let streamEventNames: Set<String> = ["ready", "snapshot", "job", "reset"]

    private func request<Response: Decodable & Sendable>(path: String, method: String = "GET") async throws -> Response {
        try await request(path: path, method: method, body: Optional<[String: String]>.none, recover: nil)
    }

    private func provenStatus(
        secret: String,
        includeAuthorization: Bool,
        timeout: TimeInterval?
    ) async throws -> SettingsStatus {
        let challenge = UUID().uuidString.replacingOccurrences(of: "-", with: "")
            + UUID().uuidString.replacingOccurrences(of: "-", with: "")
        guard var components = URLComponents(
            url: baseURL.appending(path: "/api/settings/status"),
            resolvingAgainstBaseURL: false
        ) else {
            throw APIClientError.invalidResponse
        }
        components.queryItems = [URLQueryItem(name: "challenge", value: challenge)]
        guard let url = components.url else { throw APIClientError.invalidResponse }
        var request = URLRequest(url: url)
        if let timeout { request.timeoutInterval = timeout }
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if includeAuthorization {
            request.setValue("Bearer \(sessionToken)", forHTTPHeaderField: "Authorization")
        }
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            throw APIClientError.invalidResponse
        }
        guard let value = try? decoder.decode(SettingsStatus.self, from: data), value.identityMatches,
              let proof = value.startupProof,
              startupProofMatches(proof, challenge: challenge, secret: secret) else {
            throw APIClientError.identityMismatch
        }
        return value
    }

    private func startupProofMatches(_ proof: String, challenge: String, secret: String) -> Bool {
        guard proof.utf8.count == 64 else { return false }
        var bytes: [UInt8] = []
        bytes.reserveCapacity(32)
        var index = proof.startIndex
        while index < proof.endIndex {
            let next = proof.index(index, offsetBy: 2)
            guard let byte = UInt8(proof[index..<next], radix: 16) else { return false }
            bytes.append(byte)
            index = next
        }
        let key = SymmetricKey(data: Data(secret.utf8))
        return HMAC<SHA256>.isValidAuthenticationCode(
            Data(bytes), authenticating: Data(challenge.utf8), using: key
        )
    }

    private func request<Response: Decodable & Sendable, Body: Encodable & Sendable>(
        path: String,
        method: String,
        body: Body?,
        recover: ((Int, Data) -> Error?)? = nil
    ) async throws -> Response {
        guard let url = URL(string: path, relativeTo: baseURL) else { throw APIClientError.invalidResponse }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("Bearer \(sessionToken)", forHTTPHeaderField: "Authorization")
        if let body {
            request.httpBody = try encoder.encode(body)
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw APIClientError.invalidResponse }
        guard (200..<300).contains(http.statusCode) else {
            if let recovered = recover?(http.statusCode, data) {
                throw recovered
            }
            throw APIClientError.server(
                status: http.statusCode,
                detail: serverErrorDetail(status: http.statusCode, data: data)
            )
        }
        do { return try decoder.decode(Response.self, from: data) }
        catch { throw APIClientError.invalidResponse }
    }
}

struct CategoryMoveResult: Decodable, Sendable {
    var job: Job
    var indexSyncNeeded: Bool

    enum CodingKeys: String, CodingKey {
        case job
        case indexSyncNeeded = "index_sync_needed"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        job = try container.decode(Job.self, forKey: .job)
        indexSyncNeeded = try container.decodeIfPresent(Bool.self, forKey: .indexSyncNeeded) ?? false
    }
}

/// The worker's `detail` is a message; FastAPI's own request validation sends
/// a list of field issues instead, and anything else is shown as is.
private func serverErrorDetail(status: Int, data: Data) -> AppText {
    struct Reply: Decodable { let detail: AppText }
    if let reply = try? JSONDecoder().decode(Reply.self, from: data) {
        return reply.detail
    }
    guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let detail = object["detail"] else {
        return String(data: data, encoding: .utf8).map(AppText.verbatim)
            ?? .localized("请求失败（HTTP {status}）", ["status": .number(status)])
    }
    if let text = detail as? String {
        return .verbatim(text)
    }
    let issues = (detail as? [Any] ?? []).compactMap { item in
        (item as? [String: Any]).map(validationMessage(from:))
    }
    switch issues.count {
    case 0: return "请求参数不符合要求。"
    case 1: return issues[0]
    default: return .list(issues)
    }
}

private func validationMessage(from issue: [String: Any]) -> AppText {
    let loc = issue["loc"] as? [Any] ?? []
    let field = loc.compactMap { $0 as? String }.last ?? ""
    let label = validationFieldLabel(field)
    let type = issue["type"] as? String ?? ""
    let context = issue["ctx"] as? [String: Any]
    switch type {
    case "string_too_long":
        if let max = jsonInt(context?["max_length"]) {
            if field == "body", max == RequestLimits.draftBodyMaxCharacters {
                return RequestLimits.draftBodyTooLongMessage
            }
            return .localized("{field}过长，最多 {max} 个字符。", ["field": label, "max": .number(max)])
        }
        return .localized("{field}过长。", ["field": label])
    case "string_too_short":
        if let min = jsonInt(context?["min_length"]) {
            return .localized("{field}过短，至少 {min} 个字符。", ["field": label, "min": .number(min)])
        }
        return .localized("{field}过短。", ["field": label])
    case "missing":
        return .localized("{field}不能为空。", ["field": label])
    default:
        return .localized("{field}不符合要求。", ["field": label])
    }
}

private func validationFieldLabel(_ name: String) -> AppText {
    switch name {
    case "body": "草稿正文"
    case "text": "提交内容"
    case "title": "标题"
    case "category": "分类"
    case "path": "目录"
    case "provider": "搜索服务"
    case "action": "检索操作"
    case "asr_engine": "转写方式"
    case "video_understanding_enabled": "视频理解"
    case "note_evidence_enabled": "笔记证据"
    case "note_language": "笔记语言"
    case "confirm_suggested_category": "确认建议分类"
    case "": "请求参数"
    default: .verbatim(name)
    }
}

private func jsonInt(_ value: Any?) -> Int? {
    switch value {
    case let number as Int:
        return number
    case let number as NSNumber:
        return number.intValue
    default:
        return nil
    }
}

private struct DraftCommitPayload: Encodable, Sendable {
    let title: String?
    let category: String?
    let confirmSuggestedCategory: Bool
    let body: String?

    enum CodingKeys: String, CodingKey {
        case title, category, body
        case confirmSuggestedCategory = "confirm_suggested_category"
    }
}

// Synthesized encoding omits `nil` fields, which the worker treats as "not sent".

private struct ResearchActionPayload: Encodable, Sendable {
    let action: ResearchAction
    let provider: SearchProvider?
}

private struct SearchTestPayload: Encodable, Sendable {
    let provider: SearchProvider
}
