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
        guard case .available(let release) = updateCheck else { return }
        let installer = AppUpdateInstaller(target: target)
        if let blocker = installer.blocker() {
            updateFailure = blocker
            return
        }
        guard !hasActiveJobs else {
            updateFailure = "有任务正在进行，等它们结束后再更新。"
            return
        }
        updateCheck = .installing(release)
        updateFailure = nil
        do {
            let update = try await installer.prepare(release)
            guard !hasActiveJobs else {
                try? FileManager.default.removeItem(at: update.folder)
                throw UpdateError.jobsStarted
            }
            await prepareToQuit()
            do {
                try installer.replace(with: update)
            } catch {
                await retryStartup()
                throw error
            }
        } catch {
            updateCheck = .available(release)
            updateFailure = .localized("更新没有完成：{reason}", ["reason": AppText(error)])
            return
        }
        // The new bundle is in place; should reopening fail, the person opens it.
        _ = try? installer.relaunchAfterExit()
        NSApp.terminate(nil)
    }

    private var hasActiveJobs: Bool { jobs.contains { $0.status.isActive } }
}
