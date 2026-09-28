import Foundation

enum SearchProvider: String, Codable, CaseIterable, Sendable {
    case bailian
    case firecrawl

    var label: String {
        switch self {
        case .bailian: "百炼搜索"
        case .firecrawl: "Firecrawl"
        }
    }
}

enum ResearchAction: String, Codable, Sendable {
    case finish, resume, refresh
}

struct ResearchFindingSource: Equatable, Sendable {
    var title: String = ""
    var url: String = ""

    var displayTitle: String {
        title.isEmpty ? url : title
    }

    var link: URL? {
        guard let value = URL(string: url),
              let scheme = value.scheme?.lowercased(),
              scheme == "http" || scheme == "https" else { return nil }
        return value
    }
}

extension ResearchFindingSource: Decodable {}

struct ResearchFinding: Equatable, Sendable {
    var query: String = ""
    var status: String = ""
    var summary: String = ""
    var sources: [ResearchFindingSource] = []

    var hasContent: Bool {
        !query.isEmpty || !summary.isEmpty || !sources.isEmpty
    }

    var statusLabel: String {
        switch status {
        case "verified": "已核实"
        case "conflicted": "来源不符"
        case "unresolved": "未找到依据"
        default: status
        }
    }
}

extension ResearchFinding: Decodable {}

struct SearchTestResult: Equatable, Sendable {
    var ok: Bool
    var provider: String
    var message: String
}

extension SearchTestResult: Decodable {}

struct ResearchState: Equatable, Sendable {
    var provider: String = ""
    var status: String = ""
    var searchCount: Int = 0
    var readCount: Int = 0
    var elapsedSeconds: Double = 0
    var currentQuery: String = ""
    var stopReason: String = ""

    static let empty = ResearchState()

    var isPaused: Bool { status == "paused" }
    var isActiveResearch: Bool { status == "searching" || status == "reading" }
    var hasContent: Bool {
        !provider.isEmpty || !status.isEmpty || searchCount > 0 || readCount > 0
            || elapsedSeconds > 0 || !currentQuery.isEmpty || !stopReason.isEmpty
    }

    var statusLabel: String {
        switch status {
        case "idle": "未开始"
        case "searching": "检索中"
        case "reading": "读页中"
        case "paused": "已暂停"
        case "completed": "已完成"
        case "stopped": "已停止"
        default: status
        }
    }

    var providerLabel: String {
        SearchProvider(rawValue: provider)?.label ?? provider
    }

    var stopReasonLabel: String {
        switch stopReason {
        case "service_error": "搜索服务失败"
        default: stopReason
        }
    }
}

extension ResearchState: Decodable {
    enum CodingKeys: String, CodingKey {
        case provider, status
        case searchCount = "search_count"
        case readCount = "read_count"
        case elapsedSeconds = "elapsed_seconds"
        case currentQuery = "current_query"
        case stopReason = "stop_reason"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        provider = try container.decode(.provider, default: "")
        status = try container.decode(.status, default: "")
        searchCount = try container.decode(.searchCount, default: 0)
        readCount = try container.decode(.readCount, default: 0)
        elapsedSeconds = try container.decode(.elapsedSeconds, default: 0)
        currentQuery = try container.decode(.currentQuery, default: "")
        stopReason = try container.decode(.stopReason, default: "")
    }
}
