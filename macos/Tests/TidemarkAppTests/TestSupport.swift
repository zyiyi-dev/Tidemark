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
        let data: Data
        if let body = request.httpBody, !body.isEmpty {
            data = body
        } else if let stream = request.httpBodyStream {
            stream.open()
            defer { stream.close() }
            var collected = Data()
            let buffer = UnsafeMutablePointer<UInt8>.allocate(capacity: 1024)
            defer { buffer.deallocate() }
            while stream.hasBytesAvailable {
                let count = stream.read(buffer, maxLength: 1024)
                if count <= 0 { break }
                collected.append(buffer, count: count)
            }
            data = collected
        } else {
            data = Data()
        }
        return (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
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
        credentialConfigured: true,
        vaultAvailable: true,
        vaultWritable: true,
        skillAvailable: true,
        runtimeAvailable: true,
        startupProof: nil,
        vaultSync: VaultSyncStatus(
            state: "idle", noteCount: 0, lastSyncAt: "", lastError: "", changes: 0,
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
        "credential_configured": true,
        "vault_available": true,
        "vault_writable": true,
        "skill_available": true,
        "runtime_available": true,
        "vault_sync": ["state": "idle", "note_count": 0, "last_sync_at": "", "last_error": "", "changes": 0],
        "startup_proof": startupProof.map { $0 as Any } ?? NSNull(),
    ]
    object.merge(fields) { $1 }
    removing.forEach { object.removeValue(forKey: $0) }
    return try! JSONSerialization.data(withJSONObject: object)
}

func readyDependencies() -> DependencyReport {
    DependencyReport(items: DependencyKind.allCases.map {
        DependencyItem(kind: $0, available: true, detail: "ok")
    })
}

@MainActor
func isolatedAppState(root: URL, client: APIClient = makeClient()) -> AppState {
    AppState(
        api: client,
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace")),
        credentialStore: FileCredentialStore(manager: FileManager.default, root: root.appending(path: "credentials")),
        defaults: InMemoryPreferences(),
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
