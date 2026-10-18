import Foundation

enum NoteEvidenceOutput {
    static let storageKey = "noteEvidenceEnabled"

    static func resolved(_ stored: Any?) -> Bool {
        stored as? Bool ?? true
    }
}

struct SettingsStatus: Decodable, Equatable, Sendable {
    var appID: String
    var apiVersion: Int
    /// Settings the worker would run on Bailian without a key; empty when they can run.
    var bailianKeyMissingFor: [BailianFeature]
    var vaultAvailable: Bool
    var vaultWritable: Bool
    var notePolicyAvailable: Bool
    var runtimeAvailable: Bool
    var localSpeech: LocalSpeechAvailability
    var visionModel: String
    /// `null` unless the request carried a challenge.
    var startupProof: String?
    var vaultSync: VaultSyncStatus

    enum CodingKeys: String, CodingKey {
        case appID = "app_id", apiVersion = "api_version"
        case bailianKeyMissingFor = "bailian_key_missing_for"
        case vaultAvailable = "vault_available", vaultWritable = "vault_writable"
        case notePolicyAvailable = "note_policy_available"
        case runtimeAvailable = "runtime_available"
        case localSpeech = "local_asr_available"
        case visionModel = "vision_model"
        case startupProof = "startup_proof"
        case vaultSync = "vault_sync"
    }

    /// Worker's `API_VERSION` in `backend/app/main.py`.
    static let expectedAPIVersion = 3

    var identityMatches: Bool {
        appID == AppIdentity.bundleID && apiVersion == Self.expectedAPIVersion
    }

    /// Whether the worker can run at all. A missing Bailian key only blocks
    /// new submissions, through `StartupPlanner.issue(for:workspace:)`.
    var ready: Bool {
        vaultAvailable && vaultWritable && notePolicyAvailable && runtimeAvailable
    }

    func applyingVaultSync(_ sync: VaultSyncStatus) -> SettingsStatus {
        var status = self
        status.vaultSync = sync
        return status
    }
}

/// Which on-device engines can run now: the Qwen3-ASR model is an optional
/// download, and the Apple helper ships with the App.
struct LocalSpeechAvailability: Decodable, Equatable, Sendable {
    var qwen3: Bool
    var apple: Bool
}

struct VaultSyncStatus: Decodable, Equatable, Sendable {
    let state: String
    let noteCount: Int
    let lastSyncAt: String
    let lastError: AppText?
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

/// The categories the worker confirmed, beside the sync status it sends flat
/// in the same object.
struct WorkspaceSyncResponse: Decodable, Sendable {
    let ok: Bool
    let categories: [WorkspaceCategory]
    let sync: VaultSyncStatus

    enum CodingKeys: String, CodingKey { case ok, categories }

    init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        ok = try container.decode(Bool.self, forKey: .ok)
        categories = try container.decode([WorkspaceCategory].self, forKey: .categories)
        sync = try VaultSyncStatus(from: decoder)
    }
}
