import Foundation

struct WorkspaceCategory: Codable, Hashable, Identifiable, Sendable {
    let path: String
    let parentPath: String
    let description: String

    var id: String { path }

    enum CodingKeys: String, CodingKey {
        case path, description
        case parentPath = "parent_path"
    }
}

struct WorkspaceProfile: Codable, Identifiable, Sendable {
    let id: UUID
    var name: String
    var vaultPath: String
    var layoutMode: String
    var fallbackPath: String
    var categories: [WorkspaceCategory]
    var vaultIndexEnabled: Bool
    var cloudContextEnabled: Bool
    var metadataContextEnabled = false
    var directorySnapshot: [String] = []
    var markdownSnapshot: [String: WorkspaceFileSnapshot] = [:]
    /// Optional by design: nil until the first sync, and nil again once a
    /// sync succeeds; the encoder leaves nil keys out. The defaults above are
    /// for the memberwise initializer only: synthesized decoding still
    /// requires every non-optional key.
    var lastSyncAt: String? = nil
    var lastSyncError: String? = nil
    /// Directories the user unticked at setup; reconciliation never registers them.
    var excludedCategoryPaths: [String] = []

    var vaultURL: URL { URL(filePath: vaultPath).standardizedFileURL }

    enum CodingKeys: String, CodingKey {
        case id, name, categories
        case vaultPath = "vault_path"
        case layoutMode = "layout_mode"
        case fallbackPath = "fallback_path"
        case vaultIndexEnabled = "vault_index_enabled"
        case cloudContextEnabled = "cloud_context_enabled"
        case metadataContextEnabled = "vault_metadata_context_enabled"
        case directorySnapshot = "directory_snapshot"
        case markdownSnapshot = "markdown_snapshot"
        case lastSyncAt = "last_sync_at"
        case lastSyncError = "last_sync_error"
        case excludedCategoryPaths = "excluded_category_paths"
    }
}

struct WorkspaceFileSnapshot: Codable, Equatable, Sendable {
    let size: Int64
    let modifiedAt: Double

    enum CodingKeys: String, CodingKey {
        case size
        case modifiedAt = "modified_at"
    }
}

struct VaultReconciliationSnapshot: Sendable {
    let categories: [WorkspaceCategory]
    let markdown: [String: WorkspaceFileSnapshot]
}

struct WorkspaceManifest: Codable, Sendable {
    let schemaVersion: Int
    let workspaceID: UUID
    let vaultPath: String
    let layoutMode: String
    let fallbackPath: String
    let categories: [WorkspaceCategory]
    let vaultIndexEnabled: Bool
    let cloudContextEnabled: Bool
    let vaultMetadataContextEnabled: Bool
    let directorySnapshot: [String]
    /// Optional for the same reason as on `WorkspaceProfile`.
    let lastSyncAt: String?
    let lastSyncError: String?
    let authorCategories: [String: String]
    let excludedCategoryPaths: [String]

    enum CodingKeys: String, CodingKey {
        case categories
        case schemaVersion = "schema_version"
        case workspaceID = "workspace_id"
        case vaultPath = "vault_path"
        case layoutMode = "layout_mode"
        case fallbackPath = "fallback_path"
        case vaultIndexEnabled = "vault_index_enabled"
        case cloudContextEnabled = "cloud_context_enabled"
        case vaultMetadataContextEnabled = "vault_metadata_context_enabled"
        case directorySnapshot = "directory_snapshot"
        case lastSyncAt = "last_sync_at"
        case lastSyncError = "last_sync_error"
        case authorCategories = "author_categories"
        case excludedCategoryPaths = "excluded_category_paths"
    }
}

enum VaultInspectionStatus: String, Sendable {
    case confirmed
    case subfolder
    case notVault
    case unavailable
    case unsafe
}

struct VaultInspection: Sendable {
    let status: VaultInspectionStatus
    let selectedURL: URL
    let vaultURL: URL?
    let suggestedVaultURL: URL?
    let fallbackExists: Bool
    let candidateCategories: [WorkspaceCategory]
    let message: AppText

    var canUse: Bool { status == .confirmed && vaultURL != nil }
}

func directoryExists(_ url: URL, manager: FileManager) -> Bool {
    var isDirectory: ObjCBool = false
    return manager.fileExists(atPath: url.path, isDirectory: &isDirectory) && isDirectory.boolValue
}

enum VaultInspector {
    private static let excluded = Set([".obsidian", ".trash", ".git", "Clippings"])

    static func inspect(
        _ selection: URL,
        manager: FileManager = .default,
        includeCategories: Bool = true
    ) -> VaultInspection {
        let selected = selection.standardizedFileURL
        let resolved = selected.resolvingSymlinksInPath().standardizedFileURL
        guard resolved == selected else {
            return result(.unsafe, selected, message: "Vault 根目录不能是符号链接")
        }
        var isDirectory: ObjCBool = false
        guard manager.fileExists(atPath: selected.path, isDirectory: &isDirectory), isDirectory.boolValue else {
            return result(.unavailable, selected, message: "所选目录不存在或不可访问")
        }
        let home = manager.homeDirectoryForCurrentUser.standardizedFileURL
        guard selected.path != "/", selected != home, !excluded.contains(selected.lastPathComponent) else {
            return result(.unsafe, selected, message: "所选目录范围过宽或属于保留目录")
        }
        if validObsidianMarker(in: selected, manager: manager) {
            let categories = includeCategories
                ? categoryCandidates(in: selected, manager: manager)
                : []
            let fallback = selected.appending(path: "待归类")
            return VaultInspection(
                status: .confirmed,
                selectedURL: selected,
                vaultURL: selected,
                suggestedVaultURL: nil,
                fallbackExists: directoryExists(fallback, manager: manager),
                candidateCategories: categories,
                message: categories.isEmpty ? "已识别 Vault；尚未发现可复用分类" : "已识别可复用的现有目录"
            )
        }
        var parent = selected.deletingLastPathComponent()
        while parent.path.count >= home.path.count {
            if validObsidianMarker(in: parent, manager: manager) {
                return VaultInspection(
                    status: .subfolder,
                    selectedURL: selected,
                    vaultURL: nil,
                    suggestedVaultURL: parent,
                    fallbackExists: false,
                    candidateCategories: [],
                    message: .localized("检测到上级 Obsidian Vault：{name}", ["name": .verbatim(parent.lastPathComponent)])
                )
            }
            let next = parent.deletingLastPathComponent()
            if next == parent { break }
            parent = next
        }
        return VaultInspection(
            status: .notVault,
            selectedURL: selected,
            vaultURL: nil,
            suggestedVaultURL: nil,
            fallbackExists: false,
            candidateCategories: [],
            message: "这还不是 Obsidian 知识库"
        )
    }

    static func createFallback(in vault: URL, manager: FileManager = .default) throws {
        let root = vault.standardizedFileURL
        guard validObsidianMarker(in: root, manager: manager) else {
            throw MessageError.message("所选目录不是有效的 Obsidian Vault")
        }
        let target = root.appending(path: "待归类")
        var isDirectory: ObjCBool = false
        if manager.fileExists(atPath: target.path, isDirectory: &isDirectory) {
            guard isDirectory.boolValue,
                  target.resolvingSymlinksInPath().standardizedFileURL == target.standardizedFileURL else {
                throw MessageError.message("待归类路径存在冲突")
            }
            return
        }
        try manager.createDirectory(at: target, withIntermediateDirectories: false)
    }

    static func categoryCandidates(in vault: URL, manager: FileManager = .default) -> [WorkspaceCategory] {
        var result: [WorkspaceCategory] = []
        try? walk(vault, manager: manager, strict: false, includeMarkdown: false) { entry in
            if case .directory(let category) = entry { result.append(category) }
        }
        return sortedCategories(result)
    }

    static func markdownSnapshot(in vault: URL, manager: FileManager = .default) -> [String: WorkspaceFileSnapshot] {
        var result: [String: WorkspaceFileSnapshot] = [:]
        try? walk(vault.standardizedFileURL, manager: manager, strict: false, includeMarkdown: true) { entry in
            if case .markdown(let path, let snapshot) = entry { result[path] = snapshot }
        }
        return result
    }

    static func reconciliationSnapshot(
        in vault: URL,
        includeMarkdown: Bool,
        manager: FileManager = .default
    ) throws -> VaultReconciliationSnapshot {
        var categories: [WorkspaceCategory] = []
        var markdown: [String: WorkspaceFileSnapshot] = [:]
        try walk(vault.standardizedFileURL, manager: manager, strict: true, includeMarkdown: includeMarkdown) { entry in
            switch entry {
            case .directory(let category): categories.append(category)
            case .markdown(let path, let snapshot): markdown[path] = snapshot
            }
        }
        return VaultReconciliationSnapshot(categories: sortedCategories(categories), markdown: markdown)
    }

    static func markdownFileSnapshot(
        at url: URL,
        manager: FileManager = .default
    ) -> WorkspaceFileSnapshot? {
        guard url.pathExtension.lowercased() == "md" else { return nil }
        let values = try? url.resourceValues(forKeys: [
            .isRegularFileKey, .isSymbolicLinkKey,
            .fileSizeKey, .contentModificationDateKey,
        ])
        guard values?.isRegularFile == true, values?.isSymbolicLink != true else { return nil }
        return fileSnapshot(values)
    }

    private enum VaultEntry {
        case directory(WorkspaceCategory)
        case markdown(path: String, snapshot: WorkspaceFileSnapshot)
    }

    private static let directoryKeys: Set<URLResourceKey> = [.isDirectoryKey, .isSymbolicLinkKey]
    private static let markdownKeys = directoryKeys.union([.fileSizeKey, .contentModificationDateKey])

    /// Depth-first walk shared by category discovery and Markdown snapshots.
    /// Hidden and reserved names are skipped, symbolic links are never
    /// followed, and only directories whose name is a safe category component
    /// are entered. `strict` rethrows listing errors; otherwise an unreadable
    /// directory is skipped and an entry without attributes counts as a file.
    /// Without `includeMarkdown`, files are neither visited nor measured.
    private static func walk(
        _ root: URL,
        manager: FileManager,
        strict: Bool,
        includeMarkdown: Bool,
        _ visit: (VaultEntry) -> Void
    ) throws {
        let walkKeys = includeMarkdown ? markdownKeys : directoryKeys
        func walkDirectory(_ directory: URL, relativeParent: String) throws {
            let urls: [URL]
            do {
                urls = try manager.contentsOfDirectory(
                    at: directory,
                    includingPropertiesForKeys: Array(walkKeys),
                    options: [.skipsHiddenFiles]
                )
            } catch {
                if strict { throw error }
                return
            }
            for url in urls {
                let name = url.lastPathComponent
                guard visibleComponent(name) else { continue }
                let values: URLResourceValues?
                do { values = try url.resourceValues(forKeys: walkKeys) }
                catch {
                    if strict { throw error }
                    values = nil
                }
                guard values?.isSymbolicLink != true else { continue }
                let relative = relativeParent.isEmpty ? name : "\(relativeParent)/\(name)"
                if values?.isDirectory == true {
                    guard safeComponent(name) else { continue }
                    visit(.directory(WorkspaceCategory(
                        path: relative,
                        parentPath: relativeParent,
                        description: "用户确认的现有目录：\(relative)"
                    )))
                    try walkDirectory(url, relativeParent: relative)
                } else if includeMarkdown, url.pathExtension.lowercased() == "md" {
                    visit(.markdown(path: relative, snapshot: fileSnapshot(values)))
                }
            }
        }
        try walkDirectory(root, relativeParent: "")
    }

    private static func fileSnapshot(_ values: URLResourceValues?) -> WorkspaceFileSnapshot {
        WorkspaceFileSnapshot(
            size: Int64(values?.fileSize ?? 0),
            modifiedAt: values?.contentModificationDate?.timeIntervalSince1970 ?? 0
        )
    }

    private static func sortedCategories(_ categories: [WorkspaceCategory]) -> [WorkspaceCategory] {
        categories.sorted { $0.path.localizedStandardCompare($1.path) == .orderedAscending }
    }

    private static func safeComponent(_ component: String) -> Bool {
        visibleComponent(component)
            && isPrintablePathComponent(component)
            && isPrintablePathComponent(component.precomposedStringWithCompatibilityMapping)
    }

    /// Reserved and hidden names are compared after NFKC, so fullwidth Clippings cannot be selected.
    private static func visibleComponent(_ component: String) -> Bool {
        opensAsCategory(component)
            && opensAsCategory(component.precomposedStringWithCompatibilityMapping)
    }

    private static func opensAsCategory(_ component: String) -> Bool {
        !component.hasPrefix(".") && !excluded.contains(component)
    }

    private static func isPrintablePathComponent(_ component: String) -> Bool {
        !component.contains("\\") && component.unicodeScalars.allSatisfy { $0.value >= 32 }
    }

    private static func validObsidianMarker(in root: URL, manager: FileManager) -> Bool {
        let marker = root.appending(path: ".obsidian")
        return directoryExists(marker, manager: manager)
            && marker.resolvingSymlinksInPath().standardizedFileURL == marker.standardizedFileURL
    }

    private static func result(_ status: VaultInspectionStatus, _ selected: URL, message: AppText) -> VaultInspection {
        VaultInspection(status: status, selectedURL: selected, vaultURL: nil, suggestedVaultURL: nil, fallbackExists: false, candidateCategories: [], message: message)
    }
}

enum WorkspaceProfileLoadError: LocalizedError, Equatable {
    case unreadable
    case undecodable

    var errorDescription: String? {
        switch self {
        case .unreadable:
            "无法读取工作区配置 profiles.json。请检查文件权限；这不是尚未设置，修好之前不会覆盖原文件。"
        case .undecodable:
            "工作区配置 profiles.json 已损坏，无法解析。请先修复该文件；这不是尚未设置，修好之前不会覆盖原文件。"
        }
    }
}

/// Immutable paths only, so the store is `Sendable` without a lock: every
/// file operation goes through the thread-safe shared `FileManager`, and
/// writes replace whole files atomically.
final class WorkspaceStore: Sendable {
    static let appIdentifier = AppIdentity.bundleID
    /// The user's real data directory. Only the App entry point reads it;
    /// tests hand every store a temporary root.
    static var applicationSupportDirectory: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appending(path: appIdentifier)
    }

    private let root: URL
    private let profilesURL: URL

    private var manager: FileManager { .default }

    init(root: URL) {
        self.root = root
        self.profilesURL = root.appending(path: "profiles.json")
    }

    /// A missing file is an empty workspace. Read and decode failures must not look like that,
    /// because saving would then replace the original bytes.
    func loadProfiles() throws -> [WorkspaceProfile] {
        guard manager.fileExists(atPath: profilesURL.path) else { return [] }
        guard let data = try? Data(contentsOf: profilesURL) else { throw WorkspaceProfileLoadError.unreadable }
        guard let profiles = try? JSONDecoder().decode([WorkspaceProfile].self, from: data) else {
            throw WorkspaceProfileLoadError.undecodable
        }
        return profiles
    }

    func activeProfile() throws -> WorkspaceProfile? {
        let profiles = try loadProfiles()
        guard let active = try? String(contentsOf: root.appending(path: "active-workspace"), encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines),
              let id = UUID(uuidString: active) else { return profiles.first }
        return profiles.first { $0.id == id } ?? profiles.first
    }

    /// An existing manifest is checked before anything is written, so one it
    /// cannot read leaves workspace.json, profiles.json and the active
    /// pointer unchanged.
    func save(_ profile: WorkspaceProfile) throws {
        let authorCategories = try existingAuthorCategories(for: profile)
        try saveProfileState(profile)
        let manifest = WorkspaceManifest(
            schemaVersion: 1,
            workspaceID: profile.id,
            vaultPath: profile.vaultPath,
            layoutMode: profile.layoutMode,
            fallbackPath: profile.fallbackPath,
            categories: profile.categories,
            vaultIndexEnabled: profile.vaultIndexEnabled,
            cloudContextEnabled: profile.cloudContextEnabled,
            vaultMetadataContextEnabled: profile.metadataContextEnabled,
            directorySnapshot: profile.directorySnapshot,
            lastSyncAt: profile.lastSyncAt,
            lastSyncError: profile.lastSyncError,
            authorCategories: authorCategories,
            excludedCategoryPaths: profile.excludedCategoryPaths
        )
        try atomicWrite(try JSONEncoder.pretty.encode(manifest), to: manifestURL(for: profile))
    }

    func saveProfileState(_ profile: WorkspaceProfile) throws {
        var profiles = try loadProfiles()
        try manager.createDirectory(at: root, withIntermediateDirectories: true)
        if let index = profiles.firstIndex(where: { $0.id == profile.id }) { profiles[index] = profile }
        else { profiles.append(profile) }
        try atomicWrite(try JSONEncoder.pretty.encode(profiles), to: profilesURL)
        try atomicWrite(Data(profile.id.uuidString.utf8), to: root.appending(path: "active-workspace"))
        let dataDirectory = dataDirectory(for: profile)
        try manager.createDirectory(at: dataDirectory, withIntermediateDirectories: true)
    }

    /// The worker maintains the author mapping, so it is carried over from the
    /// current manifest; a missing manifest has none.
    private func existingAuthorCategories(for profile: WorkspaceProfile) throws -> [String: String] {
        let url = manifestURL(for: profile)
        guard manager.fileExists(atPath: url.path) else { return [:] }
        guard let data = try? Data(contentsOf: url),
              let manifest = try? JSONDecoder().decode(WorkspaceManifest.self, from: data),
              manifest.schemaVersion == 1 else {
            throw MessageError.message("工作区配置 workspace.json 无法读取或版本不受支持，未做任何修改。")
        }
        return manifest.authorCategories
    }

    func activate(_ profile: WorkspaceProfile) throws {
        guard try loadProfiles().contains(where: { $0.id == profile.id }) else {
            throw MessageError.message("工作区不存在")
        }
        try manager.createDirectory(at: root, withIntermediateDirectories: true)
        try atomicWrite(Data(profile.id.uuidString.utf8), to: root.appending(path: "active-workspace"))
    }

    func dataDirectory(for profile: WorkspaceProfile) -> URL {
        root.appending(path: "Workspaces").appending(path: profile.id.uuidString.lowercased())
    }

    func manifestURL(for profile: WorkspaceProfile) -> URL { dataDirectory(for: profile).appending(path: "workspace.json") }
    /// Where InstallLocalSpeechModel.command puts the optional Qwen3-ASR model.
    func modelsDirectory() -> URL { root.appending(path: "Models") }
    func runtimeDirectory() -> URL {
        let manifestURL = root.appending(path: "Runtime/manifest.json")
        if let data = try? Data(contentsOf: manifestURL),
           let manifest = try? JSONDecoder().decode(RuntimeManifest.self, from: data),
           manifest.schemaVersion == 1 {
            let candidate = URL(filePath: manifest.runtimePath).standardizedFileURL
            let versions = root.appending(path: "Runtime/versions").standardizedFileURL
            if versions.path == candidate.deletingLastPathComponent().path,
               manager.isExecutableFile(atPath: candidate.appending(path: "bin/python").path) {
                return candidate
            }
        }
        return root.appending(path: "Runtime/unconfigured")
    }

    /// Removes the runtime versions the manifest no longer points at.
    ///
    /// The installer never does this itself: it runs in Terminal while the
    /// App's worker may still import from the previous version. The App calls
    /// this once at launch, before it starts any worker. Only real directories
    /// named `<sha256>-<pid>` directly under `Runtime/versions` are removed;
    /// links, staging directories and other names stay, and so does a version
    /// whose installer is still running, since it may be about to become
    /// current. Without a usable manifest nothing is removed.
    ///
    /// An installer publishes its manifest before it exits, so the manifest
    /// is read again for each candidate only after its installer is seen to
    /// have exited: a version published while the cleanup ran is then current.
    func removeUnusedRuntimeVersions() {
        let runtime = root.appending(path: "Runtime")
        let versions = runtime.appending(path: "versions")
        guard currentRuntimeVersion(in: versions) != nil,
              isRealDirectory(runtime), isRealDirectory(versions),
              let entries = try? manager.contentsOfDirectory(at: versions, includingPropertiesForKeys: nil)
        else { return }
        for entry in entries {
            guard let installer = Self.runtimeInstallerPID(entry.lastPathComponent),
                  isRealDirectory(entry),
                  !processExists(installer) else { continue }
            // Read the manifest again for each entry: an installer may publish a new version meanwhile.
            guard let current = currentRuntimeVersion(in: versions) else { return }
            guard entry.lastPathComponent != current else { continue }
            try? manager.removeItem(at: entry)
        }
    }

    /// The version directory name the manifest points at, or nil without a usable manifest.
    private func currentRuntimeVersion(in versions: URL) -> String? {
        let current = runtimeDirectory().standardizedFileURL
        guard current.deletingLastPathComponent().path == versions.standardizedFileURL.path else { return nil }
        return current.lastPathComponent
    }

    /// The installer's pid from a `<sha256>-<pid>` version name, or nil for any other name.
    static func runtimeInstallerPID(_ name: String) -> pid_t? {
        let parts = name.split(separator: "-", omittingEmptySubsequences: false)
        guard parts.count == 2, parts[0].count == 64,
              parts[0].allSatisfy({ ("0"..."9").contains($0) || ("a"..."f").contains($0) }),
              !parts[1].isEmpty, parts[1].allSatisfy({ ("0"..."9").contains($0) })
        else { return nil }
        return pid_t(parts[1])
    }

    private func isRealDirectory(_ url: URL) -> Bool {
        let values = try? url.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        return values?.isDirectory == true && values?.isSymbolicLink != true
    }

    private func processExists(_ pid: pid_t) -> Bool {
        kill(pid, 0) == 0 || errno == EPERM
    }

    private func atomicWrite(_ data: Data, to target: URL) throws {
        let temporary = target.deletingLastPathComponent().appending(path: ".\(target.lastPathComponent).\(UUID().uuidString).tmp")
        try data.write(to: temporary, options: .atomic)
        if manager.fileExists(atPath: target.path) { _ = try manager.replaceItemAt(target, withItemAt: temporary) }
        else { try manager.moveItem(at: temporary, to: target) }
    }
}

private struct RuntimeManifest: Codable {
    let schemaVersion: Int
    let runtimePath: String

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case runtimePath = "runtime_path"
    }
}

private extension JSONEncoder {
    static var pretty: JSONEncoder {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        return encoder
    }
}
