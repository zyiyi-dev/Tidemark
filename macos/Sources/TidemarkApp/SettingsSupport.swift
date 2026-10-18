import Foundation

extension AppState {
    /// Persists Vault context flags for the active workspace and relaunches an owned worker
    /// so the next organize cycle reads the new authorization. The local index follows the
    /// metadata switch: the relaunched worker builds it, or deletes it. Does not rewrite notes.
    func updateVaultContext(metadataEnabled: Bool, cloudEnabled: Bool) async -> Bool {
        guard let original = activeWorkspace else {
            show("请先完成工作区设置")
            return false
        }
        let resolvedCloud = cloudEnabled && metadataEnabled
        guard original.metadataContextEnabled != metadataEnabled
            || original.cloudContextEnabled != resolvedCloud else { return true }
        // The first index needs a full Markdown walk; it runs off the main
        // actor, and the result applies only to the workspace it scanned.
        var snapshot: [String: WorkspaceFileSnapshot]?
        if metadataEnabled, original.markdownSnapshot.isEmpty {
            let vault = original.vaultURL
            snapshot = await Task.detached { VaultInspector.markdownSnapshot(in: vault) }.value
        }
        guard var profile = activeWorkspace, profile.id == original.id,
              profile.vaultPath == original.vaultPath else { return false }
        profile.vaultIndexEnabled = metadataEnabled
        profile.cloudContextEnabled = resolvedCloud
        profile.metadataContextEnabled = metadataEnabled
        if !metadataEnabled {
            profile.markdownSnapshot = [:]
        } else if profile.markdownSnapshot.isEmpty, let snapshot {
            profile.markdownSnapshot = snapshot
        }
        do {
            try workspaceStore.save(profile)
            // A reconciliation still scanning must merge into this profile,
            // not restore the authorization it captured.
            vaultMutationGeneration &+= 1
            activeWorkspace = profile
            if backend.ownership == .owned {
                await retryStartup()
            }
            return true
        } catch {
            show(AppText(error))
            return false
        }
    }
}
