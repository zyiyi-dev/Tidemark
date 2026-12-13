import AppKit

enum UpdateCheck: Equatable {
    case idle
    case checking
    case current
    case available(AppRelease)
    case installing(AppRelease)

    var isBusy: Bool {
        switch self {
        case .checking, .installing: true
        case .idle, .current, .available: false
        }
    }
}

/// Checking GitHub Releases for a newer version and installing it in place.
extension AppState {
    var updateAvailable: Bool {
        if case .available = updateCheck { return true }
        return false
    }

    /// Only when the person asks: nothing reaches GitHub on its own.
    func checkForUpdates() async {
        guard !updateCheck.isBusy else { return }
        guard let runningVersion else {
            updateFailure = "这个构建没有版本号，不能检查更新。"
            return
        }
        updateCheck = .checking
        updateFailure = nil
        do {
            let newest = try await releaseSource.newestRelease()
            updateCheck = newest.map { $0.version > runningVersion ? .available($0) : .current } ?? .current
        } catch {
            updateCheck = .idle
            updateFailure = .localized("检查更新失败：{reason}", ["reason": AppText(error)])
        }
    }

    /// Downloads and checks the release while everything keeps running, then
    /// stops the worker, swaps the bundle and reopens. Quitting would cut jobs
    /// short, so it waits until none is queued or running.
    func installUpdate(target: URL = Bundle.main.bundleURL) async {
        let installer = AppUpdateInstaller(target: target)
        await installUpdate(using: installer, prepare: installer.prepare) {
            // The new bundle is in place; should reopening fail, the person opens it.
            _ = try? installer.relaunchAfterExit()
            NSApp.terminate(nil)
        }
    }

    func installUpdate(
        using installer: AppUpdateInstaller,
        prepare: (AppRelease) async throws -> StagedUpdate,
        reopen: () -> Void
    ) async {
        guard case .available(let release) = updateCheck else { return }
        if let blocker = installer.blocker() {
            updateFailure = blocker
            return
        }
        updateCheck = .installing(release)
        updateFailure = nil
        do {
            guard let session = updateSession else { throw UpdateError.jobsUnconfirmed }
            let revision = try await idleRevision(in: session)
            let update = try await prepare(release)
            finalizingUpdate = true
            do {
                _ = try await idleRevision(in: session, atLeast: revision)
            } catch {
                try? FileManager.default.removeItem(at: update.folder)
                throw error
            }
            await prepareToQuit()
            do {
                try installer.replace(with: update)
            } catch {
                finalizingUpdate = false
                await retryStartup()
                throw error
            }
        } catch {
            updateCheck = .available(release)
            if !finalizingUpdate, error as? UpdateError == .jobsStarted {
                updateFailure = "有任务正在进行，等它们结束后再更新。"
            } else {
                updateFailure = .localized("更新没有完成：{reason}", ["reason": AppText(error)])
            }
            finalizingUpdate = false
            return
        }
        reopen()
    }

    private struct UpdateSession: Equatable {
        let epoch: UInt64
        let workspace: UUID?
        let worker: ObjectIdentifier?
    }

    /// No worker is a valid idle state on first run or a degraded workbench.
    /// A worker starting, stopping, or no longer trusted is not.
    private var updateSession: UpdateSession? {
        guard !shuttingDown, workerReplacements == 0, !backend.isStopping,
              startupPhase != .checking, startupPhase != .starting else { return nil }
        let worker = backend.runningWorkerID
        if backend.hasManagedProcess {
            guard worker != nil, health != nil else { return nil }
        } else {
            guard backend.ownership == .none, health == nil else { return nil }
        }
        return UpdateSession(epoch: sessionEpoch, workspace: activeWorkspace?.id, worker: worker)
    }

    /// History omits every active job. Probe the authenticated worker directly,
    /// without changing the displayed list, its filters or its stream cursor.
    private func idleRevision(in session: UpdateSession, atLeast minimum: Int = 0) async throws -> Int {
        func checkSession() throws {
            guard !Task.isCancelled, session == updateSession else { throw UpdateError.jobsUnconfirmed }
            guard !clawdLaunching, !isSubmitting, committingJobIDs.isEmpty, jobChangesInFlight == 0 else {
                throw UpdateError.jobsStarted
            }
        }

        try checkSession()
        guard session.worker != nil else { return 0 }
        guard (try? await api.health()) != nil else { throw UpdateError.jobsUnconfirmed }
        try checkSession()
        guard let current = try? await api.jobs(view: .current) else { throw UpdateError.jobsUnconfirmed }
        try checkSession()
        guard current.revision >= max(minimum, jobRevisions.observedRevision) else { throw UpdateError.jobsUnconfirmed }
        for job in current.jobs {
            if job.status.isActive { throw UpdateError.jobsStarted }
            if case .unknown = job.status { throw UpdateError.jobsUnconfirmed }
        }
        return current.revision
    }
}
