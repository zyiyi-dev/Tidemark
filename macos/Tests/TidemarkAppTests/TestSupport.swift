import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI

final class MockURLProtocol: URLProtocol, @unchecked Sendable {
    nonisolated(unsafe) static var handler: (@Sendable (URLRequest) throws -> (HTTPURLResponse, [Data]))?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            guard let handler = Self.handler else { throw ContractFailure.failed("缺少模拟响应") }
            let (response, chunks) = try handler(request)
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            for chunk in chunks { client?.urlProtocol(self, didLoad: chunk) }
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }
    override func stopLoading() {}
}

final class CapturedJSONObjects: @unchecked Sendable {
    private let lock = NSLock()
    private var store: [String: [[String: Any]]] = [:]

    func append(_ item: [String: Any], to name: String) {
        lock.lock()
        store[name, default: []].append(item)
        lock.unlock()
    }

    func items(named name: String) -> [[String: Any]] {
        lock.lock()
        defer { lock.unlock() }
        return store[name] ?? []
    }
}

final class CapturedHTTPRequest: @unchecked Sendable {
    private let lock = NSLock()
    private var path = ""
    private var method = ""
    private var body: [String: Any] = [:]

    func store(_ request: URLRequest) {
        let parsed = jsonObject(from: request)
        lock.lock()
        path = request.url?.path ?? ""
        method = request.httpMethod ?? ""
        body = parsed
        lock.unlock()
    }

    var urlPath: String {
        lock.lock(); defer { lock.unlock() }
        return path
    }

    var httpMethod: String {
        lock.lock(); defer { lock.unlock() }
        return method
    }

    var jsonBody: [String: String] {
        lock.lock(); defer { lock.unlock() }
        return body as? [String: String] ?? [:]
    }

    var jsonFields: [String: Any] {
        lock.lock(); defer { lock.unlock() }
        return body
    }

    private func jsonObject(from request: URLRequest) -> [String: Any] {
        (try? JSONSerialization.jsonObject(with: requestBodyData(request)) as? [String: Any]) ?? [:]
    }
}

final class ViewSwitchRequestGate: @unchecked Sendable {
    let proceed = DispatchSemaphore(value: 0)
    private let lock = NSLock()
    private var jobRequests = 0

    func blockJobRequest() {
        lock.lock()
        jobRequests += 1
        lock.unlock()
        proceed.wait()
    }

    var jobRequestCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return jobRequests
    }
}

enum ContractFailure: Error, CustomStringConvertible {
    case failed(String)
    var description: String { if case .failed(let message) = self { message } else { "" } }
}

func expect(_ condition: @autoclosure () -> Bool, _ message: String) throws {
    if !condition() { throw ContractFailure.failed(message) }
}

func makeClient() -> APIClient {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [MockURLProtocol.self]
    return APIClient(session: URLSession(configuration: configuration))
}

func readyHealthStatus() -> SettingsStatus {
    SettingsStatus(
        appID: AppIdentity.bundleID,
        apiVersion: SettingsStatus.expectedAPIVersion,
        bailianKeyMissingFor: [],
        vaultAvailable: true,
        vaultWritable: true,
        notePolicyAvailable: true,
        runtimeAvailable: true,
        localSpeech: LocalSpeechAvailability(qwen3: false, apple: true),
        visionModel: "qwen3.8-flash",
        startupProof: nil,
        vaultSync: VaultSyncStatus(
            state: "idle", noteCount: 0, lastSyncAt: "", lastError: nil, changes: 0,
            directorySyncAt: nil, indexSyncAt: nil
        )
    )
}

/// A complete `/api/settings/status` reply as the current worker sends it.
/// `fields` replaces or adds keys; `removing` drops them.
func settingsStatusJSON(
    appID: String = AppIdentity.bundleID,
    apiVersion: Int = SettingsStatus.expectedAPIVersion,
    startupProof: String? = nil,
    fields: [String: Any] = [:],
    removing: Set<String> = []
) -> Data {
    var object: [String: Any] = [
        "app_id": appID,
        "api_version": apiVersion,
        "bailian_key_missing_for": [String](),
        "vault_available": true,
        "vault_writable": true,
        "note_policy_available": true,
        "runtime_available": true,
        "local_asr_available": ["qwen3": false, "apple": true],
        "vision_model": "qwen3.8-flash",
        "vault_sync": ["state": "idle", "note_count": 0, "last_sync_at": "", "last_error": NSNull(), "changes": 0],
        "startup_proof": startupProof.map { $0 as Any } ?? NSNull(),
    ]
    object.merge(fields) { $1 }
    removing.forEach { object.removeValue(forKey: $0) }
    return try! JSONSerialization.data(withJSONObject: object)
}

/// The proof a worker holding `secret` returns for the request's startup challenge.
func startupProof(answering request: URLRequest, secret: String) -> String {
    let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
        .queryItems?.first(where: { $0.name == "challenge" })?.value ?? ""
    let code = HMAC<SHA256>.authenticationCode(for: Data(challenge.utf8), using: SymmetricKey(data: Data(secret.utf8)))
    return code.map { String(format: "%02x", $0) }.joined()
}

/// Runs `change` on the main actor from a mocked request's loader thread and
/// waits for it, so the change lands while the request is in flight.
func whileInFlight(_ change: @escaping @MainActor () async -> Void) throws {
    let done = DispatchSemaphore(value: 0)
    Task { @MainActor in
        await change()
        done.signal()
    }
    guard done.wait(timeout: .now() + 2) == .success else {
        throw ContractFailure.failed("请求在途期间的改动未执行")
    }
}

/// The view as PNG, drawn the way AppKit caches it for display.
@MainActor
func pngSnapshot(of view: NSView, name: String) throws -> Data {
    guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else {
        throw ContractFailure.failed("\(name) 必须能离线渲染")
    }
    view.cacheDisplay(in: view.bounds, to: bitmap)
    guard let png = bitmap.representation(using: .png, properties: [:]) else {
        throw ContractFailure.failed("\(name) 预览导出失败")
    }
    return png
}

func runningSleepProcess() throws -> Process {
    let child = Process()
    child.executableURL = URL(filePath: "/bin/sleep")
    child.arguments = ["30"]
    try child.run()
    return child
}

func terminateTestProcess(_ child: Process) {
    if child.isRunning {
        child.terminate()
        child.waitUntilExit()
    }
}

func readyDependencies() -> DependencyReport {
    DependencyReport(items: DependencyKind.allCases.map {
        DependencyItem(kind: $0, available: true, detail: "ok")
    })
}

@MainActor
func isolatedAppState(
    root: URL,
    client: APIClient = makeClient(),
    defaults: any PreferenceStore = InMemoryPreferences()
) -> AppState {
    AppState(
        api: client,
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace")),
        credentialStore: FileCredentialStore(manager: FileManager.default, root: root.appending(path: "credentials")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
}

func sampleProfile(id: UUID = UUID(), name: String = "已配置工作区", vaultPath: String) -> WorkspaceProfile {
    WorkspaceProfile(
        id: id,
        name: name,
        vaultPath: vaultPath,
        layoutMode: "progressive",
        fallbackPath: "待归类",
        categories: [WorkspaceCategory(path: "待归类", parentPath: "", description: "低置信度")],
        vaultIndexEnabled: false,
        cloudContextEnabled: false
    )
}

func response(for request: URLRequest, status: Int = 200) -> HTTPURLResponse {
    HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
}

func requestBodyData(_ request: URLRequest) -> Data {
    if let data = request.httpBody { return data }
    guard let stream = request.httpBodyStream else { return Data() }
    stream.open()
    defer { stream.close() }
    var result = Data()
    var bytes = [UInt8](repeating: 0, count: 4096)
    while stream.hasBytesAvailable {
        let count = stream.read(&bytes, maxLength: bytes.count)
        if count <= 0 { break }
        result.append(contentsOf: bytes.prefix(count))
    }
    return result
}
