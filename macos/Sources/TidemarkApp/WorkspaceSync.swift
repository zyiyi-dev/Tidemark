import Foundation

/// Pure profile updates behind onboarding, workspace reconciliation, and
/// owned Vault mutations. `AppState` does the I/O and assigns the results.
enum WorkspaceSync {
    /// The profile onboarding saves. `existing` is the profile being repaired,
    /// or nil when adding a workspace; a repair keeps its id and an index the
    /// user kept after revoking metadata consent.
    /// `selectedPaths` is nil when the user was not shown the directories, so
    /// none of them count as excluded.
    static func onboardedProfile(
        replacing existing: WorkspaceProfile?,
        name: String,
        vault: URL,
        candidates: [WorkspaceCategory],
        selectedPaths: Set<String>?,
        fallbackPath: String,
        vaultIndexEnabled: Bool,
        cloudContextEnabled: Bool,
        markdownSnapshot: () -> [String: WorkspaceFileSnapshot]
    ) -> WorkspaceProfile {
        let selected = candidates.filter { selectedPaths?.contains($0.path) == true }
        let excluded = selectedPaths.map { paths in
            candidates.map(\.path).filter { !paths.contains($0) && $0 != fallbackPath }
        } ?? []
        var categories = selected
        if !categories.contains(where: { $0.path == fallbackPath }) {
            let fallback = candidates.first(where: { $0.path == fallbackPath })
                ?? WorkspaceCategory(path: fallbackPath, parentPath: "", description: "用户确认的低置信度内容目标")
            categories.insert(fallback, at: 0)
        }
        let maintainIndex = maintainsIndex(replacing: existing, vaultIndexEnabled: vaultIndexEnabled)
        return WorkspaceProfile(
            id: existing?.id ?? UUID(),
            name: name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? vault.lastPathComponent : name,
            vaultPath: vault.path,
            layoutMode: selected.isEmpty ? "progressive" : "existing_layout",
            fallbackPath: fallbackPath,
            categories: categories,
            vaultIndexEnabled: maintainIndex,
            cloudContextEnabled: cloudContextEnabled && vaultIndexEnabled,
            metadataContextEnabled: vaultIndexEnabled,
            directorySnapshot: categories.map(\.path).sorted(),
            markdownSnapshot: maintainIndex ? markdownSnapshot() : [:],
            excludedCategoryPaths: excluded
        )
    }

    /// Whether the onboarded profile keeps a local index, and so needs a Markdown snapshot.
    /// Revoking metadata consent in Settings keeps the index; a repair keeps it too.
    static func maintainsIndex(replacing existing: WorkspaceProfile?, vaultIndexEnabled: Bool) -> Bool {
        vaultIndexEnabled || (existing?.vaultIndexEnabled == true && existing?.metadataContextEnabled == false)
    }

    /// The profile after a scan that no Vault mutation raced, and whether it
    /// differs from `original` enough to be written back.
    static func reconciled(
        _ original: WorkspaceProfile,
        discovered: [WorkspaceCategory],
        markdown: [String: WorkspaceFileSnapshot],
        syncedAt: String
    ) -> (profile: WorkspaceProfile, changed: Bool) {
        var profile = original
        profile.categories = categoriesPreservingDescriptions(admitted(discovered, by: original), from: original.categories)
        profile.directorySnapshot = profile.categories.map(\.path).sorted()
        profile.markdownSnapshot = markdown
        profile.lastSyncAt = syncedAt
        profile.lastSyncError = nil
        let changed = original.directorySnapshot != profile.directorySnapshot
            || original.markdownSnapshot != markdown
            || original.categories != profile.categories
            || original.lastSyncError != nil
        return (profile, changed)
    }

    /// A commit, move, or Vault context change updated the profile during the
    /// scan, so its Markdown snapshot and authorization are newer than the
    /// scan's: only categories and sync time change.
    static func remerged(
        _ current: WorkspaceProfile,
        discovered: [WorkspaceCategory],
        syncedAt: String
    ) -> WorkspaceProfile {
        var profile = current
        profile.categories = categoriesPreservingDescriptions(admitted(discovered, by: current), from: current.categories)
        profile.directorySnapshot = profile.categories.map(\.path).sorted()
        profile.lastSyncAt = syncedAt
        profile.lastSyncError = nil
        return profile
    }

    /// Discovered directories minus the ones the user excluded; the fallback always stays.
    static func admitted(_ discovered: [WorkspaceCategory], by profile: WorkspaceProfile) -> [WorkspaceCategory] {
        let excluded = Set(profile.excludedCategoryPaths.map(categoryIdentity))
        return discovered.filter { $0.path == profile.fallbackPath || !excluded.contains(categoryIdentity($0.path)) }
    }

    /// Mirrors the worker's `_category_identity`: per-component NFKC, trimmed,
    /// casefolded, empty components dropped.
    static func categoryIdentity(_ path: String) -> String {
        path.split(separator: "/", omittingEmptySubsequences: false)
            .map {
                String($0).precomposedStringWithCompatibilityMapping
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                    .folding(options: .caseInsensitive, locale: nil)
            }
            .filter { !$0.isEmpty }
            .joined(separator: "/")
    }

    static func categoriesPreservingDescriptions(
        _ discovered: [WorkspaceCategory],
        from existing: [WorkspaceCategory]
    ) -> [WorkspaceCategory] {
        let descriptions = existing.reduce(into: [String: String]()) {
            $0[$1.path] = $1.description
        }
        return discovered.map {
            WorkspaceCategory(
                path: $0.path,
                parentPath: $0.parentPath,
                description: descriptions[$0.path] ?? $0.description
            )
        }
    }

    /// Records a user-confirmed category and every ancestor it created.
    static func addConfirmedCategory(_ rawPath: String?, to profile: inout WorkspaceProfile) {
        guard let path = rawPath?.trimmingCharacters(in: CharacterSet(charactersIn: " /")),
              !path.isEmpty else { return }
        let components = path.split(separator: "/").map(String.init)
        for depth in 1...components.count {
            let candidate = components.prefix(depth).joined(separator: "/")
            // A category the user confirms is no longer one they excluded.
            let identity = categoryIdentity(candidate)
            profile.excludedCategoryPaths.removeAll { categoryIdentity($0) == identity }
            guard !profile.categories.contains(where: { $0.path == candidate }) else { continue }
            let parent = components.prefix(depth - 1).joined(separator: "/")
            profile.categories.append(WorkspaceCategory(
                path: candidate,
                parentPath: parent,
                description: "用户确认的新分类：\(candidate)"
            ))
        }
        profile.categories.sort {
            $0.path.localizedStandardCompare($1.path) == .orderedAscending
        }
        profile.directorySnapshot = profile.categories.map(\.path).sorted()
    }

    static func relativeVaultPath(absolutePath: String, vault: URL) -> String? {
        let root = vault.standardizedFileURL.path
        let path = URL(filePath: absolutePath).standardizedFileURL.path
        let prefix = root.hasSuffix("/") ? root : root + "/"
        guard path.hasPrefix(prefix) else { return nil }
        return String(path.dropFirst(prefix.count))
    }
}
