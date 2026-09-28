import AppKit
import Foundation

/// Vault setup, workspace switching, and keeping the active profile in step
/// with the Vault on disk.
extension AppState {
    /// Walks the selection off the main actor, so a large or slow Vault never
    /// freezes the window. The result is dropped if another inspection was
    /// requested or set meanwhile, such as a later pick or a workspace switch.
    /// False when the result was dropped, so the caller leaves alone what
    /// the user did with the newer one.
    @discardableResult
    func inspectVault(_ url: URL) async -> Bool {
        vaultInspectionRevision &+= 1
        let revision = vaultInspectionRevision
        pendingVaultInspectionRevision = revision
        let inspection = await Task.detached { VaultInspector.inspect(url) }.value
        guard revision == vaultInspectionRevision else { return false }
        vaultInspection = inspection
        return true
    }

    /// True while the latest requested inspection is still running: the
    /// inspection on screen then describes a Vault the user has moved away from.
    var vaultInspectionPending: Bool {
        pendingVaultInspectionRevision == vaultInspectionRevision
    }

    @discardableResult
    func createVaultDirectory(_ url: URL) async -> Bool {
        do {
            guard !FileManager.default.fileExists(atPath: url.path) else {
                throw MessageError.message("目标目录已存在，请换一个名称或选择已有 Vault")
            }
            try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
            guard await inspectVault(url) else { return false }
            openVaultSetupInObsidian()
            return true
        } catch { show(error.localizedDescription); return false }
    }

    func openVaultSetupInObsidian() {
        guard let url = vaultInspection?.selectedURL else { return }
        NSWorkspace.shared.activateFileViewerSelecting([url])
        guard let appURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "md.obsidian") else {
            show("未找到 Obsidian，请先安装后再试。")
            return
        }
        NSWorkspace.shared.openApplication(at: appURL, configuration: .init())
    }

    @discardableResult
    func reinspectSelectedVault() async -> Bool {
        guard let selected = vaultInspection?.selectedURL else { return false }
        return await inspectVault(selected)
    }

    @discardableResult
    func acceptSuggestedVault() async -> Bool {
        guard let suggestion = vaultInspection?.suggestedVaultURL else { return false }
        return await inspectVault(suggestion)
    }

    /// Setup flows wait while a worker is stopped or replaced: that launch
    /// or switch still owns the phase and would close the flow when it lands.
    var canBeginSetupFlow: Bool { workerReplacements == 0 }

    func beginAddingWorkspace() {
        guard canBeginSetupFlow else { return }
        isAddingWorkspace = true
        vaultInspection = nil
        startupPhase = .onboarding
    }

    /// Re-points the existing workspace at a new Vault.
    ///
    /// Distinct from `beginAddingWorkspace`: `completeOnboarding` reuses the
    /// active profile's id only while `isAddingWorkspace` is false, so repairing
    /// a moved Vault must not go through the "add" path or the user ends up with
    /// a second workspace and the broken one still there.
    func repairActiveWorkspace() {
        guard activeWorkspace != nil, canBeginSetupFlow else { return }
        isAddingWorkspace = false
        vaultInspection = nil
        startupPhase = .onboarding
    }

    func cancelAddingWorkspace() {
        guard activeWorkspace != nil else { return }
        isAddingWorkspace = false
        if case .workbench(let issue) = StartupPlanner.destination(
            hasWorkspace: true,
            dependenciesReady: dependencies.ready,
            credentialConfigured: credentialConfigured
        ) {
            if let issue {
                enterWorkbench(with: issue)
            } else if setupIssue == nil && backend.ownership != .owned {
                enterWorkbench(with: .backendFailed(backend.statusText))
            } else {
                startupPhase = .ready
            }
        }
    }

    func switchWorkspace(_ profile: WorkspaceProfile) async {
        guard profile.id != activeWorkspace?.id else { return }
        let inspection = VaultInspector.inspect(
            profile.vaultURL,
            includeCategories: false
        )
        guard inspection.canUse else { show(inspection.message); return }
        await replacingWorker {
            // The old worker stops below; nothing may be submitted to it
            // meanwhile, and a reply it sends now must not count as health.
            health = nil
            invalidateSession()
            // A later switch, launch or worker exit takes over from here.
            let epoch = sessionEpoch
            do {
                await waitForReconciliation()
                guard epoch == sessionEpoch else { return }
                await backend.stopOwnedService()
                guard epoch == sessionEpoch else { return }
                // A worker that is still running holds this workspace's Vault:
                // stay on it, blocked, rather than adopt the next one.
                guard !backend.lastStopFailed else {
                    enterWorkbench(with: .backendFailed(BackendService.lingeringProcessMessage))
                    return
                }
                try workspaceStore.activate(profile)
                activeWorkspace = profile
                vaultInspection = inspection
                activeCycleNeedsReconcile = true
                guard await reconcileActiveWorkspace(force: true) else {
                    guard epoch == sessionEpoch else { return }
                    // A launch this switch interrupted left the phase to it.
                    enterWorkbench(with: setupIssue ?? .backendFailed(
                        activeWorkspace?.lastSyncError ?? "工作区同步失败"
                    ))
                    return
                }
                guard epoch == sessionEpoch else { return }
                _ = await launchBackend()
            } catch { show(error.localizedDescription) }
        }
    }

    func completeOnboarding(
        name: String,
        apiKey: String,
        selectedCategoryPaths: Set<String>?,
        fallbackPath: String,
        vaultIndexEnabled: Bool,
        cloudContextEnabled: Bool
    ) async -> Bool {
        guard dependencies.ready else {
            show("请先安装并重新检测所有运行依赖。")
            return false
        }
        guard !vaultInspectionPending,
              let inspection = vaultInspection, inspection.canUse, let vault = inspection.vaultURL else {
            show("请先选择有效的 Obsidian Vault。")
            return false
        }
        let revision = vaultInspectionRevision
        await waitForReconciliation()
        let existing = isAddingWorkspace ? nil : activeWorkspace
        let markdown = WorkspaceSync.maintainsIndex(replacing: existing, vaultIndexEnabled: vaultIndexEnabled)
            ? await Task.detached { VaultInspector.markdownSnapshot(in: vault) }.value
            : [:]
        // The scan ran off the main actor: a Vault picked or inspected again,
        // or a workspace switched meanwhile, is not what this snapshot describes.
        guard revision == vaultInspectionRevision,
              (isAddingWorkspace ? nil : activeWorkspace)?.id == existing?.id else { return false }
        do {
            guard fallbackPath == "待归类" || inspection.candidateCategories.contains(where: { $0.path == fallbackPath }) else {
                throw MessageError.message("低置信度目标目录无效")
            }
            if fallbackPath == "待归类", !inspection.fallbackExists { try VaultInspector.createFallback(in: vault) }
            let profile = WorkspaceSync.onboardedProfile(
                replacing: existing,
                name: name,
                vault: vault,
                candidates: inspection.candidateCategories,
                selectedPaths: selectedCategoryPaths,
                fallbackPath: fallbackPath,
                vaultIndexEnabled: vaultIndexEnabled,
                cloudContextEnabled: cloudContextEnabled
            ) { markdown }
            let currentCredentials = try credentialStore.load()
            let credentials = try CredentialUpdate.resolve(
                apiKey: apiKey,
                ingestionModel: currentCredentials?.ingestionModel,
                firecrawlAPIKey: currentCredentials?.firecrawlAPIKey ?? "",
                current: currentCredentials
            )
            return try await replacingWorker {
                // The running worker holds the previous Vault; the new profile
                // is saved only once it has stopped.
                health = nil
                invalidateSession()
                await backend.stopOwnedService()
                guard !backend.lastStopFailed else {
                    setupIssue = .backendFailed(BackendService.lingeringProcessMessage)
                    throw MessageError.message(BackendService.lingeringProcessMessage)
                }
                try credentialStore.save(credentials)
                try workspaceStore.save(profile)
                activeWorkspace = profile
                activeCycleNeedsReconcile = true
                isAddingWorkspace = false
                recordSavedCredentials(credentials)
                return await launchBackend()
            }
        } catch {
            show(error.localizedDescription)
            return false
        }
    }

    func applicationDidBecomeActive() {
        guard hasStarted else { return }
        if startupPhase == .onboarding {
            Task { await reinspectSelectedVault() }
            return
        }
        activeCycleNeedsReconcile = true
        Task { _ = await reconcileActiveWorkspace() }
    }

    func syncActiveWorkspace() async {
        activeCycleNeedsReconcile = true
        if await reconcileActiveWorkspace(force: true) {
            show("工作区已同步", kind: .success)
        }
    }

    func rebuildActiveVaultIndex() async {
        guard activeWorkspace?.vaultIndexEnabled == true else { return }
        do {
            guard try await inCurrentSession({ try await api.rebuildVaultIndex() }) != nil else { return }
            show("本地索引已完整重建", kind: .success)
        } catch { show(error.localizedDescription) }
    }

    func restoreFallbackDirectory() async {
        guard let profile = activeWorkspace else { return }
        guard profile.fallbackPath == "待归类" else {
            repairActiveWorkspace()
            return
        }
        do {
            try VaultInspector.createFallback(in: profile.vaultURL)
            activeCycleNeedsReconcile = true
            if backend.ownership == .owned {
                _ = await reconcileActiveWorkspace(force: true)
            } else {
                setupIssue = nil
                await reevaluateReadiness()
            }
        } catch { show(error.localizedDescription) }
    }

    @discardableResult
    func reconcileActiveWorkspace(force: Bool = false) async -> Bool {
        guard let profile = activeWorkspace else { return true }
        if !force, !activeCycleNeedsReconcile { return true }
        if let task = reconciliationTask,
           reconciliationWorkspaceID == profile.id {
            return await task.value
        }
        await waitForReconciliation()
        let token = UUID()
        let task = Task { @MainActor [weak self] in
            guard let self else { return false }
            return await self.performWorkspaceReconciliation(profile)
        }
        reconciliationTask = task
        reconciliationToken = token
        reconciliationWorkspaceID = profile.id
        let result = await task.value
        if reconciliationToken == token {
            clearReconciliation()
            if result, activeWorkspace?.id == profile.id { activeCycleNeedsReconcile = false }
        }
        return result
    }

    func waitForReconciliation() async {
        guard let task = reconciliationTask else { return }
        let token = reconciliationToken
        _ = await task.value
        if reconciliationToken == token { clearReconciliation() }
    }

    private func clearReconciliation() {
        reconciliationTask = nil
        reconciliationToken = nil
        reconciliationWorkspaceID = nil
    }

    private func performWorkspaceReconciliation(_ original: WorkspaceProfile) async -> Bool {
        let mutationAtStart = vaultMutationGeneration
        let inspection = await Task.detached {
            VaultInspector.inspect(original.vaultURL, includeCategories: false)
        }.value
        guard inspection.canUse, let vault = inspection.vaultURL else {
            vaultInspection = inspection
            health = nil
            setupIssue = .vaultUnavailable(workspace: original.name, reason: inspection.message)
            show(inspection.message)
            return false
        }
        let snapshot: VaultReconciliationSnapshot
        do {
            snapshot = try await Task.detached {
                try VaultInspector.reconciliationSnapshot(
                    in: vault,
                    includeMarkdown: original.vaultIndexEnabled
                )
            }.value
        } catch {
            let reason = "工作区扫描失败：\(error.localizedDescription)"
            health = nil
            setupIssue = .vaultUnavailable(workspace: original.name, reason: reason)
            show(reason)
            return false
        }
        var discovered = snapshot.categories
        guard discovered.contains(where: { $0.path == original.fallbackPath }) else {
            let reason = "低置信度目录“\(original.fallbackPath)”已被删除；请恢复目录或重新配置工作区。"
            health = nil
            setupIssue = .fallbackMissing(
                workspace: original.name,
                path: original.fallbackPath
            )
            show(reason)
            return false
        }
        let markdownSnapshot = snapshot.markdown
        do {
            let workerOwned = backend.ownership == .owned
            if workerOwned {
                let response = try await api.reconcileWorkspace()
                discovered = response.categories
            }
            guard activeWorkspace?.id == original.id else { return false }
            let syncedAt = syncDateFormatter.string(from: Date())
            if vaultMutationGeneration != mutationAtStart, let current = activeWorkspace {
                let profile = WorkspaceSync.remerged(current, discovered: discovered, syncedAt: syncedAt)
                try saveReconciledProfile(profile, workerOwned: workerOwned)
                activeWorkspace = profile
            } else {
                let (profile, changed) = WorkspaceSync.reconciled(
                    original,
                    discovered: discovered,
                    markdown: markdownSnapshot,
                    syncedAt: syncedAt
                )
                if changed {
                    try saveReconciledProfile(profile, workerOwned: workerOwned)
                }
                activeWorkspace = profile
            }
            switch setupIssue {
            case .vaultUnavailable?, .fallbackMissing?:
                // The blocking failure dropped health, and ordinary refreshes
                // never fetch it, so the recovered worker must prove itself again.
                if workerOwned, !(await restoreHealthAfterRecovery()) { return true }
                setupIssue = prerequisiteIssue()
            default: break
            }
            return true
        } catch {
            guard var profile = activeWorkspace, profile.id == original.id else { return false }
            profile.lastSyncError = error.localizedDescription
            try? saveReconciledProfile(profile, workerOwned: backend.ownership == .owned)
            activeWorkspace = profile
            show("工作区同步失败：\(error.localizedDescription)")
            return false
        }
    }

    /// False when the check failed and left a retryable issue in place, or the
    /// session moved on and its issue belongs to the new session.
    private func restoreHealthAfterRecovery() async -> Bool {
        do {
            guard let status = try await inCurrentSession({ try await api.health() }) else { return false }
            health = status
            return true
        } catch {
            enterWorkbench(with: .backendFailed(error.localizedDescription))
            return false
        }
    }

    private func saveReconciledProfile(_ profile: WorkspaceProfile, workerOwned: Bool) throws {
        if workerOwned {
            try workspaceStore.saveProfileState(profile)
        } else {
            try workspaceStore.save(profile)
        }
    }

    func recordOwnedVaultMutation(
        _ job: Job,
        removingAbsolutePath: String? = nil,
        addingCategory: String? = nil
    ) {
        guard var profile = activeWorkspace else { return }
        let vault = profile.vaultURL
        var markdown = profile.markdownSnapshot
        if let removingAbsolutePath,
           let relative = WorkspaceSync.relativeVaultPath(absolutePath: removingAbsolutePath, vault: vault) {
            markdown.removeValue(forKey: relative)
        }
        if profile.vaultIndexEnabled {
            if let finalPath = job.finalPath,
               let relative = WorkspaceSync.relativeVaultPath(absolutePath: finalPath, vault: vault),
               let file = VaultInspector.markdownFileSnapshot(at: URL(filePath: finalPath)) {
                markdown[relative] = file
            } else {
                activeCycleNeedsReconcile = true
            }
        }
        WorkspaceSync.addConfirmedCategory(addingCategory, to: &profile)
        profile.markdownSnapshot = markdown
        do {
            try workspaceStore.saveProfileState(profile)
            activeWorkspace = profile
        } catch {
            show("本地工作区状态更新失败：\(error.localizedDescription)")
            activeCycleNeedsReconcile = true
        }
    }
}
