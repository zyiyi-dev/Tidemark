import Foundation

enum CredentialInput {
    static func isWellFormed(_ apiKey: String) -> Bool {
        apiKey.count >= 20 && !apiKey.contains(where: \.isWhitespace)
    }

    /// The Bailian key is optional: empty is accepted, anything typed must be well formed.
    static func isAcceptableBailianKey(_ apiKey: String) -> Bool {
        let key = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        return key.isEmpty || isWellFormed(key)
    }

    /// Empty means “not configured”. A non-empty key uses the worker rule: at least 8 Unicode
    /// scalars (Python code points) and no Python `str.isspace()` character, which is Unicode
    /// White_Space plus U+001C–U+001F.
    static func isAcceptableFirecrawlKey(_ key: String) -> Bool {
        key.isEmpty || (
            key.unicodeScalars.count >= 8
                && !key.unicodeScalars.contains {
                    $0.properties.isWhitespace || (0x1C...0x1F).contains($0.value)
                }
        )
    }
}

enum ModelRequestFormat: String, Codable, CaseIterable, Sendable {
    case dashscope = "dashscope_native"
    case anthropic = "anthropic_messages"
    case openAIChat = "openai_chat_completions"
    case openAIResponses = "openai_responses"
    case gemini = "gemini_generate_content"

    var label: String {
        switch self {
        case .dashscope: "阿里云百炼原生（DashScope）"
        case .anthropic: "Anthropic Messages"
        case .openAIChat: "OpenAI Chat Completions"
        case .openAIResponses: "OpenAI Responses API"
        case .gemini: "Gemini Native generateContent"
        }
    }

    var baseURLPlaceholder: String {
        switch self {
        case .dashscope: "例如：https://dashscope.aliyuncs.com/api/v1"
        case .anthropic: "例如：https://api.anthropic.com/v1"
        case .openAIChat, .openAIResponses: "例如：https://api.openai.com/v1"
        case .gemini: "例如：https://generativelanguage.googleapis.com/v1beta"
        }
    }
}

struct CustomModelConfiguration: Codable, Equatable, Sendable {
    let baseURL: String
    let apiKey: String
    let requestFormat: ModelRequestFormat
    let model: String

    enum CodingKeys: String, CodingKey {
        case baseURL = "base_url"
        case apiKey = "api_key"
        case requestFormat = "request_format"
        case model
    }
}

/// What the App persists and hands to the worker: the DashScope API Key, an
/// optional custom ingestion model, and an optional Firecrawl API Key. Each
/// one is optional; empty means not configured. Which of them the settings
/// actually need is decided by `CredentialRequirements`.
struct StoredCredentials: Equatable, Sendable {
    let apiKey: String
    let ingestionModel: CustomModelConfiguration?
    let firecrawlAPIKey: String

    init(apiKey: String = "", ingestionModel: CustomModelConfiguration? = nil, firecrawlAPIKey: String = "") {
        self.apiKey = apiKey
        self.ingestionModel = ingestionModel
        self.firecrawlAPIKey = firecrawlAPIKey
    }
}

/// `credentials.json` layout.
extension StoredCredentials: Codable {
    enum CodingKeys: String, CodingKey {
        case apiKey = "api_key"
        case modelConfigurations = "model_configs"
        case firecrawlAPIKey = "firecrawl_api_key"
    }

    /// `api_key` is optional by design: absent means no Bailian key, and the
    /// encoder leaves it out. A key that is present must not be empty.
    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let apiKey = try container.decodeIfPresent(String.self, forKey: .apiKey)
        if apiKey?.isEmpty == true {
            throw DecodingError.dataCorruptedError(forKey: .apiKey, in: container, debugDescription: "empty api_key")
        }
        self.apiKey = apiKey ?? ""
        ingestionModel = try container.decode(ModelConfigurations.self, forKey: .modelConfigurations).ingestion
        firecrawlAPIKey = try container.decode(String.self, forKey: .firecrawlAPIKey)
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        if !apiKey.isEmpty { try container.encode(apiKey, forKey: .apiKey) }
        try container.encode(ModelConfigurations(ingestion: ingestionModel), forKey: .modelConfigurations)
        try container.encode(firecrawlAPIKey, forKey: .firecrawlAPIKey)
    }
}

/// The `model_configs` object shared by `credentials.json` and the worker's
/// stdin bootstrap.
struct ModelConfigurations: Codable, Equatable, Sendable {
    /// Optional by design: absent means no custom ingestion model, and the
    /// encoder leaves the key out.
    var ingestion: CustomModelConfiguration? = nil
}

/// Which saved credentials exist, without the secrets, so views can decide
/// without reading the credential file.
struct CredentialPresence: Equatable, Sendable {
    var bailianKey = false
    var customModel = false
    var firecrawlKey = false

    init(_ credentials: StoredCredentials?) {
        bailianKey = !(credentials?.apiKey ?? "").isEmpty
        customModel = credentials?.ingestionModel != nil
        firecrawlKey = !(credentials?.firecrawlAPIKey ?? "").isEmpty
    }
}

protocol CredentialStoring {
    func load() throws -> StoredCredentials?
    func save(_ credentials: StoredCredentials) throws
}

/// Credentials live in a `0600` file inside the App's Application Support
/// directory.
///
/// This App ships ad-hoc signed, so credential storage must survive a changed
/// code identity after a rebuild. A file owned by the user provides that
/// continuity. See SECURITY.md for the trade-off this makes.
struct FileCredentialStore: CredentialStoring {
    private let manager: FileManager
    private let directory: URL
    private let fileURL: URL

    init(manager: FileManager = .default, root: URL) {
        self.manager = manager
        self.directory = root
        self.fileURL = root.appending(path: "credentials.json")
    }

    func load() throws -> StoredCredentials? {
        guard manager.fileExists(atPath: fileURL.path) else { return nil }
        let data: Data
        do {
            data = try Data(contentsOf: fileURL)
        } catch {
            throw CredentialError.unreadableCredential
        }
        guard let credentials = try? JSONDecoder().decode(StoredCredentials.self, from: data) else {
            throw CredentialError.corruptRecord
        }
        try restrictPermissions()
        return credentials
    }

    func save(_ credentials: StoredCredentials) throws {
        let key = credentials.apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard CredentialInput.isAcceptableBailianKey(key) else { throw CredentialError.invalidAPIKey }
        let firecrawl = credentials.firecrawlAPIKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard CredentialInput.isAcceptableFirecrawlKey(firecrawl) else {
            throw CredentialError.invalidFirecrawlAPIKey
        }
        let credentials = StoredCredentials(
            apiKey: key,
            ingestionModel: credentials.ingestionModel,
            firecrawlAPIKey: firecrawl
        )
        try write(try JSONEncoder().encode(credentials))
    }

    private func write(_ data: Data) throws {
        do {
            try manager.createDirectory(
                at: directory,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
            // The temporary file is created with the final permissions so the
            // secret is never briefly readable by other local accounts.
            let temporary = directory.appending(path: ".credentials.\(UUID().uuidString).tmp")
            guard manager.createFile(
                atPath: temporary.path,
                contents: data,
                attributes: [.posixPermissions: 0o600]
            ) else {
                throw CredentialError.storage(.localized("无法写入凭证文件：{path}", ["path": .verbatim(temporary.path)]))
            }
            if manager.fileExists(atPath: fileURL.path) {
                _ = try manager.replaceItemAt(fileURL, withItemAt: temporary)
            } else {
                try manager.moveItem(at: temporary, to: fileURL)
            }
            try restrictPermissions()
        } catch let error as CredentialError {
            throw error
        } catch {
            throw CredentialError.storage(AppText(error))
        }
    }

    private func restrictPermissions() throws {
        do {
            try manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: fileURL.path)
            try manager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
        } catch let error as CredentialError {
            throw error
        } catch {
            throw CredentialError.permissionsNotPrivate
        }
    }
}

/// Resolves what to persist when a form leaves fields blank.
///
/// An empty API Key field means "keep the stored one", or none if nothing is
/// stored; an empty Firecrawl API Key means the same unless the user
/// explicitly asked to clear it.
enum CredentialUpdate {
    static func resolve(
        apiKey: String,
        ingestionModel: CustomModelConfiguration? = nil,
        firecrawlAPIKey: String = "",
        clearFirecrawlAPIKey: Bool = false,
        current: StoredCredentials?
    ) throws -> StoredCredentials {
        let key = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let firecrawl = firecrawlAPIKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let resolvedKey = key.isEmpty ? (current?.apiKey ?? "") : key
        let resolvedFirecrawl: String
        if clearFirecrawlAPIKey { resolvedFirecrawl = "" }
        else if firecrawl.isEmpty { resolvedFirecrawl = current?.firecrawlAPIKey ?? "" }
        else { resolvedFirecrawl = firecrawl }
        guard CredentialInput.isAcceptableFirecrawlKey(resolvedFirecrawl) else {
            throw CredentialError.invalidFirecrawlAPIKey
        }
        return StoredCredentials(
            apiKey: resolvedKey,
            ingestionModel: ingestionModel,
            firecrawlAPIKey: resolvedFirecrawl
        )
    }
}

enum ModelConfigurationInput {
    static func resolve(
        baseURL: String,
        apiKey: String,
        requestFormat: ModelRequestFormat,
        model: String
    ) throws -> CustomModelConfiguration? {
        let url = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        let key = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let model = model.trimmingCharacters(in: .whitespacesAndNewlines)
        if url.isEmpty && key.isEmpty && model.isEmpty { return nil }
        guard !url.isEmpty, !key.isEmpty, !model.isEmpty else {
            throw CredentialError.incompleteModelConfiguration
        }
        guard let endpoint = URL(string: url),
              let scheme = endpoint.scheme?.lowercased(),
              ["http", "https"].contains(scheme),
              let host = endpoint.host,
              endpoint.user == nil,
              endpoint.password == nil,
              endpoint.query == nil,
              endpoint.fragment == nil,
              portIsValid(endpoint.port) else {
            throw CredentialError.invalidModelURL
        }
        // Match Python ipaddress: no leading zeros, so 127.000.000.001 is not loopback.
        let loopbackHost = host.lowercased() == "localhost" || isStrictLoopback(host)
        guard scheme == "https" || loopbackHost else {
            throw CredentialError.insecureModelURL
        }
        guard key.count >= 8, !key.contains(where: \.isWhitespace) else {
            throw CredentialError.invalidModelAPIKey
        }
        return CustomModelConfiguration(baseURL: url, apiKey: key, requestFormat: requestFormat, model: model)
    }

    private static func portIsValid(_ port: Int?) -> Bool {
        guard let port else { return true }
        return (0...65535).contains(port)
    }

    private static func isStrictLoopback(_ host: String) -> Bool {
        if host == "::1" { return true }
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4, parts[0] == "127" else { return false }
        return parts.allSatisfy { part in
            if part.count > 1 && part.hasPrefix("0") { return false }
            return part.allSatisfy { $0.isASCII && $0.isNumber } && UInt8(part) != nil
        }
    }
}

enum CredentialError: AppTextError {
    case invalidAPIKey
    case corruptRecord
    case storage(AppText)
    case incompleteModelConfiguration
    case invalidModelURL
    case insecureModelURL
    case invalidModelAPIKey
    case invalidFirecrawlAPIKey
    case unreadableCredential
    case permissionsNotPrivate

    var text: AppText {
        switch self {
        case .invalidAPIKey: "API Key 格式无效"
        case .corruptRecord: "本地凭证文件已损坏，请重新填写 API Key"
        case .storage(let reason): .localized("无法保存凭证：{reason}", ["reason": reason])
        case .incompleteModelConfiguration: "自定义模型须同时填写接口地址、API Key 和模型名"
        case .invalidModelURL: "自定义模型 URL 必须是有效地址，且不能包含账号、查询参数或片段"
        case .insecureModelURL: "远程自定义模型 URL 必须使用 HTTPS；仅本机回环地址可使用 HTTP"
        case .invalidModelAPIKey: "自定义模型 API Key 至少需要 8 个字符，且不能包含空白字符"
        case .invalidFirecrawlAPIKey: "Firecrawl API Key 至少需要 8 个字符，且不能包含空白字符"
        case .unreadableCredential: "无法读取本地凭证文件。请检查文件权限；修好之前不会要求重新填写 API Key。"
        case .permissionsNotPrivate: "无法将凭证文件权限收紧为仅当前用户可读写。请修复权限后再继续使用。"
        }
    }
}
