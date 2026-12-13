import Combine
import CryptoKit
import Darwin
import Foundation

struct BackendProcessStopper {
    let terminationGrace: TimeInterval
    let killGrace: TimeInterval

    init(terminationGrace: TimeInterval = 2, killGrace: TimeInterval = 1) {
        self.terminationGrace = terminationGrace
        self.killGrace = killGrace
    }

    static func isolatedProcessGroup(for child: Process) -> pid_t? {
        guard child.isRunning else { return nil }
        let processGroup = child.processIdentifier
        guard processGroup > 0, Darwin.getpgid(processGroup) == processGroup else { return nil }
        return processGroup
    }

    func isAlive(_ child: Process, verifiedProcessGroup: pid_t? = nil) -> Bool {
        let processGroup = Self.processGroup(of: child, verified: verifiedProcessGroup)
        return child.isRunning || groupExists(processGroup)
    }

    @discardableResult
    func stop(_ child: Process, verifiedProcessGroup: pid_t? = nil) async -> Bool {
        let processGroup = Self.processGroup(of: child, verified: verifiedProcessGroup)
        guard child.isRunning || groupExists(processGroup) else { return true }
        signal(SIGTERM, to: child, processGroup: processGroup)
        if await waitForExit(child, processGroup: processGroup, timeout: terminationGrace) { return true }
        signal(SIGKILL, to: child, processGroup: processGroup)
        _ = await waitForExit(child, processGroup: processGroup, timeout: killGrace)
        return !isAlive(child, verifiedProcessGroup: processGroup)
    }

    /// A group verified at launch still counts after the leader exits, so
    /// orphaned grandchildren can be signalled; otherwise re-verify now.
    private static func processGroup(of child: Process, verified: pid_t?) -> pid_t? {
        verified.flatMap { $0 == child.processIdentifier ? $0 : nil } ?? isolatedProcessGroup(for: child)
    }

    private func signal(_ value: Int32, to child: Process, processGroup: pid_t?) {
        if let processGroup, Darwin.kill(-processGroup, value) == 0 { return }
        if child.isRunning { _ = Darwin.kill(child.processIdentifier, value) }
    }

    private func groupExists(_ processGroup: pid_t?) -> Bool {
        guard let processGroup else { return false }
        if Darwin.kill(-processGroup, 0) == 0 { return true }
        return errno == EPERM
    }

    private func waitForExit(
        _ child: Process,
        processGroup: pid_t?,
        timeout: TimeInterval
    ) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while child.isRunning || groupExists(processGroup) {
            if Date() >= deadline { return false }
            try? await Task.sleep(for: .milliseconds(25))
        }
        return true
    }
}

@MainActor
final class BackendService: ObservableObject {
    enum Ownership: Equatable { case none, owned }

    @Published private(set) var ownership: Ownership = .none
    @Published private(set) var isStopping = false
    @Published private(set) var statusText = "正在检查服务"
    var onUnexpectedStop: (@MainActor () -> Void)?
    private var isStarting = false
    private var lifecycleGeneration: UInt64 = 0

    private let api: APIClient
    private let logsDirectory: URL
    private var process: Process?
    private var processGroupID: pid_t?
    private var logHandle: FileHandle?

    var hasManagedProcess: Bool { isStarting || process != nil }

    /// A pending launch or an exited child is not a worker we can query.
    var runningWorkerID: ObjectIdentifier? {
        guard !isStarting, ownership == .owned, let process, process.isRunning else { return nil }
        return ObjectIdentifier(process)
    }

    /// The user's real log directory. Only the App entry point reads it;
    /// tests pass a temporary one.
    static var userLogsDirectory: URL {
        FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appending(path: "Logs")
            .appending(path: WorkspaceStore.appIdentifier)
    }

    init(api: APIClient, logsDirectory: URL) {
        self.api = api
        self.logsDirectory = logsDirectory
    }

    func start(configuration: BackendLaunchConfiguration) async throws -> SettingsStatus {
        let launchGeneration = lifecycleGeneration
        while isStarting {
            try? await Task.sleep(for: .milliseconds(100))
        }
        guard launchGeneration == lifecycleGeneration else { throw CancellationError() }
        if let health = try await healthOfCurrentService() { return health }
        isStarting = true
        defer { isStarting = false }
        let worker = try workerFiles(configuration: configuration)
        let log = logsDirectory.appending(path: "\(configuration.profile.id.uuidString.lowercased()).log")
        try prepareLog(log)
        var lastLaunchError = ""

        // The port is only a candidate until the child has bound it.  Retry with
        // fresh credentials so a racing local listener can never be adopted.
        for _ in 0..<3 {
            guard launchGeneration == lifecycleGeneration else { throw CancellationError() }
            switch try await launchWorker(worker, configuration: configuration, log: log, generation: launchGeneration) {
            case .ready(let health):
                return health
            case .retry(let reason):
                if let reason { lastLaunchError = reason }
            }
        }
        let details = lastLaunchError.isEmpty ? recentLogText(log) : "\(lastLaunchError)\n\n\(recentLogText(log))"
        throw MessageError.message(.localized(
            "工作台启动失败\n\n{details}\n\n完整日志：\n{log}", ["details": .verbatim(details), "log": .verbatim(log.path)]
        ))
    }

    func stopOwnedService() async {
        lifecycleGeneration &+= 1
        while isStarting {
            try? await Task.sleep(for: .milliseconds(50))
        }
        guard let process else { return }
        isStopping = true
        statusText = "正在安全停止任务"
        await BackendProcessStopper().stop(process, verifiedProcessGroup: processGroupID)
        closeLog()
        self.process = nil
        self.processGroupID = nil
        ownership = .none
        isStopping = false
        statusText = "服务已停止"
    }

    #if DEBUG
    func adoptOwnedProcessForTests(_ child: Process) {
        process = child
        processGroupID = BackendProcessStopper.isolatedProcessGroup(for: child)
        ownership = .owned
        statusText = "自有服务已就绪"
    }
    #endif

    private enum LaunchOutcome {
        case ready(SettingsStatus)
        /// `reason` replaces the error reported if every attempt fails.
        case retry(reason: String?)
    }

    private struct WorkerFiles {
        let root: URL
        let python: URL
        let runFile: URL
    }

    /// Reuses or refuses the worker left by an earlier start; `nil` means a
    /// new worker must be launched.
    private func healthOfCurrentService() async throws -> SettingsStatus? {
        if let process, BackendProcessStopper().isAlive(process, verifiedProcessGroup: processGroupID) {
            if ownership == .owned {
                return try await api.health()
            }
            throw MessageError.message("后台服务仍在退出，请稍后重试")
        }
        if process != nil {
            closeLog()
            self.process = nil
            processGroupID = nil
        }
        if ownership != .none {
            return try await api.health()
        }
        return nil
    }

    private func workerFiles(configuration: BackendLaunchConfiguration) throws -> WorkerFiles {
        let root = try backendRoot()
        let python = try pythonExecutable(backendRoot: root, configuration: configuration)
        let runFile = root.appending(path: "run.py")
        guard FileManager.default.isExecutableFile(atPath: python.path) else {
            throw MessageError.message(.localized("没有找到 Python 环境：\n{path}\n请先按 README 安装依赖。", ["path": .verbatim(python.path)]))
        }
        guard FileManager.default.fileExists(atPath: runFile.path) else {
            throw MessageError.message(.localized("没有找到后端启动文件：\n{path}", ["path": .verbatim(runFile.path)]))
        }
        return WorkerFiles(root: root, python: python, runFile: runFile)
    }

    /// One launch attempt: spawn, hand over the bootstrap on stdin, then wait
    /// for the HMAC startup proof and the isolated process group.
    private func launchWorker(
        _ worker: WorkerFiles,
        configuration: BackendLaunchConfiguration,
        log: URL,
        generation: UInt64
    ) async throws -> LaunchOutcome {
        let handle = try FileHandle(forWritingTo: log)
        try handle.seekToEnd()
        let controlPipe = Pipe()
        let child = workerProcess(worker, stdin: controlPipe, output: handle)

        let port = Int.random(in: 49_152...65_535)
        let token = randomSecret()
        let startupProofSecret = randomSecret()
        await api.configure(
            baseURL: URL(string: "http://127.0.0.1:\(port)")!,
            sessionToken: token,
            startupProofSecret: startupProofSecret
        )
        guard generation == lifecycleGeneration else {
            try? handle.close()
            throw CancellationError()
        }

        do {
            try child.run()
        } catch {
            try? controlPipe.fileHandleForWriting.close()
            try? handle.close()
            return .retry(reason: BackendLogSanitizer.sanitize(String(describing: error)))
        }

        // Publish the child before the stdin write so quit/stop during
        // bootstrap can still terminate the process we just spawned.
        process = child
        logHandle = handle
        statusText = "正在启动服务"
        watchTermination(of: child)

        do {
            let bootstrap = BackendBootstrapPayload(
                configuration: configuration,
                port: port,
                sessionToken: token,
                startupProofSecret: startupProofSecret
            )
            var data = try JSONEncoder().encode(bootstrap)
            data.append(0x0A)
            try controlPipe.fileHandleForWriting.write(contentsOf: data)
            try controlPipe.fileHandleForWriting.close()
        } catch {
            try? controlPipe.fileHandleForWriting.close()
            await abandon(child)
            return .retry(reason: BackendLogSanitizer.sanitize(String(describing: error)))
        }

        let readiness = await waitUntilReady(child, startupProofSecret: startupProofSecret, generation: generation)
        guard generation == lifecycleGeneration else {
            await abandon(child)
            throw CancellationError()
        }
        guard case .ready = readiness else {
            await abandon(child)
            return readiness
        }
        guard let processGroup = BackendProcessStopper.isolatedProcessGroup(for: child) else {
            await abandon(child)
            return .retry(reason: "后端进程组隔离校验失败")
        }
        processGroupID = processGroup
        ownership = .owned
        statusText = "自有服务已就绪"
        return readiness
    }

    private func workerProcess(_ worker: WorkerFiles, stdin controlPipe: Pipe, output handle: FileHandle) -> Process {
        let child = Process()
        child.executableURL = worker.python
        child.arguments = [worker.runFile.path]
        child.currentDirectoryURL = worker.root
        child.standardInput = controlPipe
        child.standardOutput = handle
        child.standardError = handle
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        environment["PYTHONUNBUFFERED"] = "1"
        // Bytecode written next to the bundled sources changes the App's
        // contents and invalidates its code signature.
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["TIDEMARK_MANAGED_PROCESS"] = "1"
        child.environment = environment
        return child
    }

    private func watchTermination(of child: Process) {
        child.terminationHandler = { [weak self, weak child] _ in
            Task { @MainActor in
                guard let self, let child, self.process === child else { return }
                let unexpectedProcessGroup = self.isStopping ? nil : self.processGroupID
                if let unexpectedProcessGroup {
                    await BackendProcessStopper(terminationGrace: 0, killGrace: 1).stop(
                        child,
                        verifiedProcessGroup: unexpectedProcessGroup
                    )
                }
                guard self.process === child else { return }
                self.closeLog()
                self.process = nil
                self.processGroupID = nil
                let wasOwned = self.ownership == .owned
                self.ownership = .none
                if !self.isStopping {
                    self.statusText = "后台服务意外退出"
                    if wasOwned { self.onUnexpectedStop?() }
                }
            }
        }
    }

    private func waitUntilReady(
        _ child: Process,
        startupProofSecret: String,
        generation: UInt64
    ) async -> LaunchOutcome {
        for _ in 0..<80 {
            guard generation == lifecycleGeneration else { break }
            do {
                return .ready(try await api.ready(startupProofSecret: startupProofSecret))
            } catch is APIClientError {
                // A responder without this launch's proof may own the port.
                // Do not wait for or adopt it; only terminate our child.
                return .retry(reason: "本地端口上的服务未通过启动证明")
            } catch {
                if !child.isRunning { break }
                try? await Task.sleep(for: .milliseconds(250))
            }
        }
        return .retry(reason: nil)
    }

    /// Stops a child this launch spawned but will not adopt.
    private func abandon(_ child: Process) async {
        if process === child { process = nil }
        await BackendProcessStopper().stop(child)
        closeLog()
        processGroupID = nil
        ownership = .none
    }

    private func randomSecret() -> String { BackendSecrets.randomHex() }

    private func backendRoot() throws -> URL {
        let environment = ProcessInfo.processInfo.environment
        var candidates: [String] = []
        if let explicit = environment["TIDEMARK_BACKEND_ROOT"] { candidates.append(explicit) }
        if let resources = Bundle.main.resourceURL { candidates.append(resources.appending(path: "Backend").path) }
        candidates.append(FileManager.default.currentDirectoryPath + "/backend")
        candidates.append(FileManager.default.currentDirectoryPath + "/../backend")
        for path in candidates {
            let url = URL(filePath: path).standardizedFileURL
            if FileManager.default.fileExists(atPath: url.appending(path: "run.py").path) { return url }
        }
        throw MessageError.message("无法定位 backend 目录。请设置 TIDEMARK_BACKEND_ROOT。")
    }

    private func pythonExecutable(
        backendRoot: URL,
        configuration: BackendLaunchConfiguration
    ) throws -> URL {
        let environment = ProcessInfo.processInfo.environment
        let candidates = [
            environment["TIDEMARK_PYTHON"].map { URL(filePath: $0) },
            environment["TIDEMARK_BACKEND_ROOT"].map { URL(filePath: $0).appending(path: ".venv/bin/python") },
            configuration.runtimeDirectory.appending(path: "bin/python"),
            backendRoot.appending(path: ".venv/bin/python"),
        ].compactMap { $0 }
        if let executable = candidates.first(where: { FileManager.default.isExecutableFile(atPath: $0.path) }) {
            return executable
        }
        throw MessageError.message("没有找到 App 专用 Python 环境，请先在引导中安装缺失依赖。")
    }

    private func prepareLog(_ log: URL) throws {
        let manager = FileManager.default
        try manager.createDirectory(at: log.deletingLastPathComponent(), withIntermediateDirectories: true)
        if let size = try? log.resourceValues(forKeys: [.fileSizeKey]).fileSize, size > 2_097_152 {
            let backup = URL(filePath: log.path + ".1")
            if manager.fileExists(atPath: backup.path) { try manager.removeItem(at: backup) }
            try manager.moveItem(at: log, to: backup)
        }
        if !manager.fileExists(atPath: log.path) { manager.createFile(atPath: log.path, contents: nil) }
    }

    private func closeLog() {
        try? logHandle?.close()
        logHandle = nil
    }

    private func recentLogText(_ log: URL) -> String {
        guard let text = try? String(contentsOf: log, encoding: .utf8) else { return "无法读取启动日志。" }
        let tail = text.split(separator: "\n", omittingEmptySubsequences: false).suffix(16).joined(separator: "\n")
        return BackendLogSanitizer.sanitize(tail.isEmpty ? "日志中没有错误信息。" : tail)
    }
}

enum BackendSecrets {
    /// 32 CSPRNG bytes as 64 hex chars (256-bit Bearer / HMAC proof secret).
    static func randomHex() -> String {
        let key = SymmetricKey(size: .bits256)
        return key.withUnsafeBytes { raw in
            raw.map { String(format: "%02x", $0) }.joined()
        }
    }
}

enum BackendLogSanitizer {
    static func sanitize(_ text: String) -> String {
        var sanitized = text
        let replacements: [(String, String)] = [
            ("sk-[A-Za-z0-9_-]{8,}", "sk-***"),
            ("(?i)(api[_ -]?key[\\\"'=:\\s]+)[^\\s,;]+", "$1***"),
            ("(?i)(session[_ -]?token[\\\"'=:\\s]+)[^\\s,;]+", "$1***"),
            ("(?i)(startup[_ -]?proof(?:_secret)?[\\\"'=:\\s]+)[^\\s,;]+", "$1***"),
            ("(?i)(bearer\\s+)[A-Za-z0-9._\\-]+", "$1***"),
        ]
        for (pattern, template) in replacements {
            guard let expression = try? NSRegularExpression(pattern: pattern) else { continue }
            let range = NSRange(sanitized.startIndex..., in: sanitized)
            sanitized = expression.stringByReplacingMatches(
                in: sanitized, range: range, withTemplate: template
            )
        }
        return String(sanitized.prefix(2_400))
    }
}

struct BackendLaunchConfiguration: Sendable {
    let profile: WorkspaceProfile
    let dataDirectory: URL
    let manifestURL: URL
    let runtimeDirectory: URL
    let modelsDirectory: URL
    let credentials: StoredCredentials
    let transcriptionEngine: TranscriptionEngine
    let videoUnderstandingEnabled: Bool
    let noteEvidenceEnabled: Bool
    /// `zh` or `en`, already resolved from the preference.
    let noteLanguage: String
    /// The Apple speech helper the App ships next to its own executable; "" when it is not there.
    var speechHelperPath: String = {
        guard let helper = Bundle.main.executableURL?.deletingLastPathComponent().appending(path: "TidemarkSpeech"),
              FileManager.default.isExecutableFile(atPath: helper.path) else { return "" }
        return helper.path
    }()
}

private struct BackendBootstrapPayload: Encodable {
    let port: Int
    let dataDirectory: String
    let vaultPath: String
    let categoryManifest: String
    let fallbackPath: String
    let vaultIndexEnabled: Bool
    let vaultMetadataContextEnabled: Bool
    let vaultContextEnabled: Bool
    let apiKey: String
    let modelConfigurations: ModelConfigurations
    let firecrawlAPIKey: String
    let noteEvidenceEnabled: Bool
    let noteLanguage: String
    let transcriptionEngine: TranscriptionEngine
    let videoUnderstandingEnabled: Bool
    let modelsDirectory: String
    let speechHelperPath: String
    let sessionToken: String
    let startupProofSecret: String

    init(configuration: BackendLaunchConfiguration, port: Int, sessionToken: String, startupProofSecret: String) {
        self.port = port
        dataDirectory = configuration.dataDirectory.path
        vaultPath = configuration.profile.vaultPath
        categoryManifest = configuration.manifestURL.path
        fallbackPath = configuration.profile.fallbackPath
        vaultIndexEnabled = configuration.profile.vaultIndexEnabled
        vaultMetadataContextEnabled = configuration.profile.metadataContextEnabled
        vaultContextEnabled = configuration.profile.cloudContextEnabled
        apiKey = configuration.credentials.apiKey
        modelConfigurations = ModelConfigurations(ingestion: configuration.credentials.ingestionModel)
        firecrawlAPIKey = configuration.credentials.firecrawlAPIKey
        noteEvidenceEnabled = configuration.noteEvidenceEnabled
        noteLanguage = configuration.noteLanguage
        transcriptionEngine = configuration.transcriptionEngine
        videoUnderstandingEnabled = configuration.videoUnderstandingEnabled
        modelsDirectory = configuration.modelsDirectory.path
        speechHelperPath = configuration.speechHelperPath
        self.sessionToken = sessionToken
        self.startupProofSecret = startupProofSecret
    }

    enum CodingKeys: String, CodingKey {
        case port
        case dataDirectory = "data_dir"
        case vaultPath = "vault_path"
        case categoryManifest = "category_manifest"
        case fallbackPath = "fallback_path"
        case vaultIndexEnabled = "vault_index_enabled"
        case vaultMetadataContextEnabled = "vault_metadata_context_enabled"
        case vaultContextEnabled = "vault_context_enabled"
        case apiKey = "api_key"
        case modelConfigurations = "model_configs"
        case firecrawlAPIKey = "firecrawl_api_key"
        case noteEvidenceEnabled = "note_evidence_enabled"
        case noteLanguage = "note_language"
        case transcriptionEngine = "asr_engine"
        case videoUnderstandingEnabled = "video_understanding_enabled"
        case modelsDirectory = "models_dir"
        case speechHelperPath = "speech_helper_path"
        case sessionToken = "session_token"
        case startupProofSecret = "startup_proof_secret"
    }
}
