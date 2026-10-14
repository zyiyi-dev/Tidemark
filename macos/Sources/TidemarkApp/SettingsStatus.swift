import Foundation

enum NoteEvidenceOutput {
    static let storageKey = "noteEvidenceEnabled"

    /// The App only ever stores a Bool; anything else falls back to on.
    static func resolved(_ stored: Any?) -> Bool {
        stored as? Bool ?? true
    }
}

struct SettingsStatus: Decodable, Equatable, Sendable {
    var appID: String
    var apiVersion: Int
    var credentialConfigured: Bool
    var vaultAvailable: Bool
    var vaultWritable: Bool
    var notePolicyAvailable: Bool
    var runtimeAvailable: Bool
    /// `null` unless the request carried a challenge.
    var startupProof: String?
    var vaultSync: VaultSyncStatus

    enum CodingKeys: String, CodingKey {
        case appID = "app_id", apiVersion = "api_version"
        case credentialConfigured = "credential_configured"
        case vaultAvailable = "vault_available", vaultWritable = "vault_writable"
        case notePolicyAvailable = "note_policy_available"
        case runtimeAvailable = "runtime_available"
        case startupProof = "startup_proof"
        case vaultSync = "vault_sync"
    }

    /// Worker's `API_VERSION` in `backend/app/main.py`.
    static let expectedAPIVersion = 1

    var identityMatches: Bool {
        appID == AppIdentity.bundleID && apiVersion == Self.expectedAPIVersion
    }

    var ready: Bool {
        credentialConfigured && vaultAvailable && vaultWritable && notePolicyAvailable && runtimeAvailable
    }

    func applyingVaultSync(_ sync: VaultSyncStatus) -> SettingsStatus {
        var status = self
        status.vaultSync = sync
        return status
    }
}

struct VaultSyncStatus: Decodable, Equatable, Sendable {
    let state: String
    let noteCount: Int
    let lastSyncAt: String
    let lastError: String
    let changes: Int
    let directorySyncAt: String?
    let indexSyncAt: String?

    enum CodingKeys: String, CodingKey {
        case state, changes
        case noteCount = "note_count"
        case lastSyncAt = "last_sync_at"
        case lastError = "last_error"
        case directorySyncAt = "directory_sync_at"
        case indexSyncAt = "index_sync_at"
    }
}

struct WorkspaceSyncResponse: Decodable, Sendable {
    let ok: Bool
    let categories: [WorkspaceCategory]
    let state: String
    let noteCount: Int
    let lastSyncAt: String
    let lastError: String
    let changes: Int

    enum CodingKeys: String, CodingKey {
        case ok, categories, state, changes
        case noteCount = "note_count"
        case lastSyncAt = "last_sync_at"
        case lastError = "last_error"
    }
}
