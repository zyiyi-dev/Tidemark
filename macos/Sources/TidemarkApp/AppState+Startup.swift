import Foundation

/// Launch, readiness decisions, and the owned worker's lifecycle.
extension AppState {
    func performInitialStartup() async {
        // No worker of this App runs yet, so no process can still import
        // from a runtime version the installer has since replaced.
        await Task.detached { [workspaceStore] in
            workspaceStore.removeUnusedRuntimeVersions()
        }.value
        await recheckDependencies()
        do {
            activeWorkspace = try workspaceStore.activeProfile()
        } catch {
            workspaceLoadError = error.localizedDescription
            show(AppText(error))
            reloadCredentialState()
            startupPhase = .onboarding
            return
        }
        reloadCredentialState()

        // A missing workspace is the only true first run.  Everything else is a
        // configured install that is temporarily missing something, and must
        // land on the workbench with an actionable banner rather than trapping
        // the user in a setup form with no way out.
        guard let profile = activeWorkspace else {
            startupPhase = .onboarding
            return
        }
        await prepareOnboardingContext(for: profile)
        guard await reconcileActiveWorkspace(force: true) else {
            if setupIssue == nil {
                enterWorkbench(with: .backendFailed(
                    activeWorkspace?.lastSyncError ?? "工作区同步失败"
                ))
            } else {
                health = nil
                startupPhase = .ready
            }
            return
        }
        await reevaluateReadiness()
    }

    @discardableResult
    func launchBackend() async -> Bool {
        guard !finalizingUpdate else { return false }
        return await replacingWorker { await relaunchBackend() }
    }

    private func relaunchBackend() async -> Bool {
        guard let profile = activeWorkspace else {
            startupPhase = .onboarding
            return false
        }
        // Adding, repairing, or retrying must not keep the previous worker,
        // which still holds the old Vault and data directory.
        invalidateSession()
        // Any later invalidation (another launch, a switch, the new worker
        // dying) hands the state to that path; this launch then leaves
        // everything as it is.
        let epoch = sessionEpoch
        await backend.stopOwnedService()
        guard epoch == sessionEpoch else { return false }
        let credentials: StoredCredentials?
        do { credentials = try credentialStore.load() }
        catch {
            blockSavedCredentials(AppText(error))
            enterWorkbench(with: .credentialBlocked(AppText(error)))
            return false
        }
        // Checked before launching: a Vault that moved or was deleted otherwise
        // surfaces as a Python traceback in the interface.
        let vault = await Task.detached { [vaultURL = profile.vaultURL] in
            VaultInspector.inspect(vaultURL, includeCategories: false)
        }.value
        guard epoch == sessionEpoch else { return false }
        guard vault.canUse else {
            vaultInspection = vault
            enterWorkbench(with: .vaultUnavailable(workspace: profile.name, reason: vault.message))
            return false
        }
        guard directoryExists(profile.vaultURL.appending(path: profile.fallbackPath), manager: .default) else {
            enterWorkbench(with: .fallbackMissing(workspace: profile.name, path: profile.fallbackPath))
            return false
        }
        startupPhase = .starting
        do {
            let launchTranscriptionEngine = transcriptionEngine
            let launchVideoUnderstandingEnabled = videoUnderstandingEnabled
            let launchNoteEvidenceEnabled = noteEvidenceEnabled
            let launchNoteLanguage = noteLanguage
            let started = try await backend.start(configuration: BackendLaunchConfiguration(
                profile: profile,
                dataDirectory: workspaceStore.dataDirectory(for: profile),
                manifestURL: workspaceStore.manifestURL(for: profile),
                runtimeDirectory: workspaceStore.runtimeDirectory(),
                modelsDirectory: workspaceStore.modelsDirectory(),
                credentials: credentials ?? StoredCredentials(),
                transcriptionEngine: launchTranscriptionEngine,
                videoUnderstandingEnabled: launchVideoUnderstandingEnabled,
                noteEvidenceEnabled: launchNoteEvidenceEnabled,
                noteLanguage: launchNoteLanguage
            ))
            guard epoch == sessionEpoch else { return false }
            health = started
            if transcriptionEngine != launchTranscriptionEngine {
                try await api.updateTranscriptionEngine(transcriptionEngine)
            }
            if videoUnderstandingEnabled != launchVideoUnderstandingEnabled {
                try await api.updateVideoUnderstandingEnabled(videoUnderstandingEnabled)
            }
            if noteEvidenceEnabled != launchNoteEvidenceEnabled {
                try await api.updateNoteEvidenceEnabled(noteEvidenceEnabled)
            }
            if noteLanguage != launchNoteLanguage {
                try await api.updateNoteLanguage(noteLanguage)
            }
            guard epoch == sessionEpoch else { return false }
            return await openWorkbenchOnStartedWorker()
        } catch {
            guard epoch == sessionEpoch else { return false }
            invalidateSession()
            enterWorkbench(with: .backendFailed(error.localizedDescription))
            return false
        }
    }

    /// Runs once the worker proved its identity and `health` holds its status.
    /// Stops at any await after which the session moved on.
    func openWorkbenchOnStartedWorker() async -> Bool {
        let epoch = sessionEpoch
        activeCycleNeedsReconcile = true
        let reconciled = await reconcileActiveWorkspace(force: true)
        guard epoch == sessionEpoch else { return false }
        guard reconciled else {
            await backend.stopOwnedService()
            guard epoch == sessionEpoch else { return false }
            if let issue = setupIssue {
                enterWorkbench(with: issue)
            } else {
                enterWorkbench(with: .backendFailed(
                    activeWorkspace?.lastSyncError ?? "Vault 同步失败"
                ))
            }
            return false
        }
        setupIssue = prerequisiteIssue()
        startupPhase = .ready
        await refreshJobs(includeHealth: false)
        guard epoch == sessionEpoch else { return false }
        listenForEvents()
        return true
    }

    /// A trusted worker can still report a prerequisite it lacks. That is an
    /// issue with its own fix, not a ready workbench; the worker stays owned.
    func prerequisiteIssue() -> SetupIssue? {
        guard let health, let profile = activeWorkspace else { return nil }
        return StartupPlanner.issue(for: health, workspace: profile.name)
    }

    /// The engine or video setting changed on the running worker, which may
    /// change what it needs the Bailian key for. Other issues stay as they are.
    func refreshBailianKeyIssue() async {
        guard backend.ownership == .owned else { return }
        switch setupIssue {
        case nil, .bailianKeyMissing?:
            await refreshHealth()
            setupIssue = prerequisiteIssue()
        default:
            return
        }
    }

    /// Lands on the workbench in a degraded but fully navigable state.
    func enterWorkbench(with issue: SetupIssue) {
        health = nil
        setupIssue = issue
        startupPhase = .ready
    }

    /// Single decision point for "can the workbench actually run right now".
    /// Recomputed from scratch so a fixed prerequisite always clears the
    /// matching banner, and a still-missing one always replaces it.
    func reevaluateReadiness() async {
        guard !finalizingUpdate, startupPhase != .onboarding else { return }
        switch StartupPlanner.destination(
            hasWorkspace: activeWorkspace != nil,
            dependenciesReady: dependencies.ready,
            credentialBlockReason: credentialBlockReason
        ) {
        case .onboarding:
            startupPhase = .onboarding
        case .workbench(let issue?):
            enterWorkbench(with: issue)
        case .workbench(nil):
            await replacingWorker {
                // The old worker stops below; nothing may be submitted to it meanwhile.
                health = nil
                await backend.stopOwnedService()
                _ = await launchBackend()
            }
        }
    }

    /// Pre-fills the setup form from the saved profile so it is never an empty
    /// form whose only enabled control is "quit".
    private func prepareOnboardingContext(for profile: WorkspaceProfile) async {
        guard vaultInspection == nil else { return }
        let vault = profile.vaultURL
        vaultInspection = await Task.detached {
            VaultInspector.inspect(vault, includeCategories: false)
        }.value
    }

    func retryStartup() async {
        await reevaluateReadiness()
    }

    /// Re-read the credential file before deciding again. A blocked file should not open the refill form.
    func rereadCredentialsAndRetry() async {
        reloadCredentialState()
        await reevaluateReadiness()
    }

    /// Worker died after we had already adopted it.  Keep the workbench
    /// navigable, but drop stale health so submit and the status pill cannot
    /// keep claiming the service is ready.
    func handleUnexpectedBackendStop() {
        guard !shuttingDown else { return }
        invalidateSession()
        enterWorkbench(with: .backendFailed("后台服务意外退出"))
    }

    func prepareToQuit() async {
        invalidateSession()
        shuttingDown = backend.ownership == .owned
        await backend.stopOwnedService()
        shuttingDown = false
    }
}
