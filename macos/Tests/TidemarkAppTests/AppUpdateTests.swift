import CryptoKit
import Foundation
import Security
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct AppUpdateTests {} }

/// Answers every check with the same release, or fails.
struct FixedReleases: ReleaseSource {
    let release: AppRelease?
    var fails = false

    init(_ release: AppRelease?, fails: Bool = false) {
        self.release = release
        self.fails = fails
    }

    func newestRelease() async throws -> AppRelease? {
        if fails { throw UpdateError.unreachable }
        return release
    }
}

func sampleRelease(_ version: String, sha256: String = String(repeating: "0", count: 64), size: Int = 1) -> AppRelease {
    AppRelease(
        version: AppVersion(version)!,
        page: URL(string: "https://github.com/\(AppIdentity.repository)/releases/tag/v\(version)")!,
        archive: URL(string: "https://github.com/\(AppIdentity.repository)/releases/download/v\(version)/tidemark-macos.zip")!,
        archiveSize: size,
        sha256: sha256
    )
}

extension AppTests.AppUpdateTests {
    @Test func testVersionsCompareByNumberAndOnlyTakeThreeParts() {
        #expect(AppVersion("v1.10.0")! > AppVersion("1.9.3")!, "按数字比较，不按字符串")
        #expect(AppVersion("1.2.3") == AppVersion("v1.2.3"), "tag 的 v 前缀不影响版本")
        #expect(AppVersion("v1.10.0")?.description == "1.10.0")
        for text in ["", "1.0", "1.0.0.1", "1.0.0-beta", "v1..0", "１.0.0", "+1.0.0", "nightly"] {
            #expect(AppVersion(text) == nil, "不是 MAJOR.MINOR.PATCH：\(text)")
        }
    }

    @Test func testNewestReleaseIsTheHighestPublishedOneWithAVerifiableArchive() throws {
        func asset(_ name: String = "tidemark-macos.zip", digest: String? = "sha256:\(String(repeating: "AB", count: 32))") -> [String: Any] {
            var asset: [String: Any] = ["name": name, "browser_download_url": "https://example.com/\(name)", "size": 42]
            if let digest { asset["digest"] = digest }
            return asset
        }
        func release(_ tag: String, draft: Bool = false, prerelease: Bool = true, assets: [[String: Any]]) -> [String: Any] {
            ["tag_name": tag, "draft": draft, "prerelease": prerelease, "html_url": "https://example.com/\(tag)", "assets": assets]
        }
        let feed = try JSONSerialization.data(withJSONObject: [
            release("v1.4.0", draft: true, assets: [asset()]),
            release("v1.3.0", assets: [asset(digest: nil)]),
            release("v1.2.0", assets: [asset("tidemark.cdx.json")]),
            release("nightly", assets: [asset()]),
            release("v1.1.0", assets: [asset("tidemark.cdx.json"), asset()]),
            release("v1.0.0", prerelease: false, assets: [asset()]),
        ])
        let newest = try #require(try GitHubReleases.newest(in: feed))
        #expect(newest.version == AppVersion("1.1.0"), "草稿、缺校验值、缺 App 包和非版本号的 tag 都不算；未公证的 Pre-release 算")
        #expect(newest.sha256 == String(repeating: "ab", count: 32), "校验值去掉 sha256: 前缀并转小写")
        #expect(newest.archive == URL(string: "https://example.com/tidemark-macos.zip"))
        #expect(newest.page == URL(string: "https://example.com/v1.1.0"))
        #expect(newest.archiveSize == 42)
        #expect(try GitHubReleases.newest(in: Data("[]".utf8)) == nil, "还没有发行版时没有更新")
        #expect(throws: UpdateError.unreadableFeed) { try GitHubReleases.newest(in: Data("{\"message\":\"Not Found\"}".utf8)) }
    }

    /// A bundle like the release's: the identifier and version the archive
    /// must carry, ad-hoc signed the way the release workflow signs it.
    private func signedArchive(version: String, in root: URL, tamper: Bool = false) throws -> (archive: URL, release: AppRelease) {
        let manager = FileManager.default
        let app = root.appending(path: "build/Tidemark.app")
        try manager.createDirectory(at: app.appending(path: "Contents/MacOS"), withIntermediateDirectories: true)
        try manager.createDirectory(at: app.appending(path: "Contents/Resources"), withIntermediateDirectories: true)
        let info: [String: Any] = [
            "CFBundleIdentifier": AppIdentity.bundleID,
            "CFBundleShortVersionString": version,
            "CFBundleExecutable": "TidemarkApp",
            "CFBundlePackageType": "APPL",
        ]
        try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
            .write(to: app.appending(path: "Contents/Info.plist"))
        try manager.copyItem(at: URL(filePath: "/usr/bin/true"), to: app.appending(path: "Contents/MacOS/TidemarkApp"))
        try Data("资源".utf8).write(to: app.appending(path: "Contents/Resources/note.txt"))
        try run("/usr/bin/codesign", ["--force", "--sign", "-", app.path])
        if tamper { try Data("签名之后加的".utf8).write(to: app.appending(path: "Contents/Resources/added.txt")) }
        let archive = root.appending(path: "tidemark-macos.zip")
        try run("/usr/bin/ditto", ["-c", "-k", "--keepParent", app.path, archive.path])
        let data = try Data(contentsOf: archive)
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        return (archive, sampleRelease(version, sha256: digest, size: data.count))
    }

    private func run(_ tool: String, _ arguments: [String]) throws {
        let process = Process()
        process.executableURL = URL(filePath: tool)
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        try process.run()
        process.waitUntilExit()
        try #require(process.terminationStatus == 0, "\(tool) 失败")
    }

    private func temporaryRoot() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-update-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        return root
    }

    @Test func testUnpackAcceptsOnlyTheRecordedArchiveOfAValidlySignedBundle() throws {
        let root = try temporaryRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let installer = AppUpdateInstaller(target: root.appending(path: "Applications/Tidemark.app"))
        let (archive, release) = try signedArchive(version: "1.2.0", in: root.appending(path: "good"))
        func unpack(_ release: AppRelease, _ archive: URL, requirement: SecRequirement? = nil) throws -> URL {
            let folder = root.appending(path: "work-\(UUID().uuidString)")
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            return try installer.unpack(archive, of: release, into: folder, requirement: requirement)
        }

        let app = try unpack(release, archive)
        #expect(app.lastPathComponent == "Tidemark.app")
        #expect(FileManager.default.fileExists(atPath: app.appending(path: "Contents/MacOS/TidemarkApp").path))

        #expect(throws: UpdateError.archiveMismatch, "校验值不符") {
            try unpack(sampleRelease("1.2.0", sha256: String(repeating: "f", count: 64), size: release.archiveSize), archive)
        }
        #expect(throws: UpdateError.archiveMismatch, "大小不符") {
            try unpack(sampleRelease("1.2.0", sha256: release.sha256, size: release.archiveSize + 1), archive)
        }
        #expect(throws: UpdateError.unexpectedArchive, "包里的版本与发行版不符") {
            try unpack(sampleRelease("1.3.0", sha256: release.sha256, size: release.archiveSize), archive)
        }
        let tampered = try signedArchive(version: "1.2.0", in: root.appending(path: "tampered"), tamper: true)
        #expect(throws: UpdateError.invalidSignature, "签名之后改过的包") { try unpack(tampered.release, tampered.archive) }
        var team: SecRequirement?
        #expect(SecRequirementCreateWithString("anchor apple generic and certificate leaf[subject.OU] = \"ABCDE12345\"" as CFString, [], &team) == errSecSuccess)
        #expect(throws: UpdateError.invalidSignature, "Developer ID 版本只接受同一团队签名的新版") {
            try unpack(release, archive, requirement: team)
        }
    }

    @Test func testReplaceSwapsTheWholeBundleAndPutsTheOldOneBackOnFailure() throws {
        let manager = FileManager.default
        let root = try temporaryRoot()
        defer { try? manager.removeItem(at: root) }
        let applications = root.appending(path: "Applications")
        let target = applications.appending(path: "Tidemark.app")
        func bundle(_ marker: String, at url: URL) throws {
            try manager.createDirectory(at: url, withIntermediateDirectories: true)
            try Data(marker.utf8).write(to: url.appending(path: "marker"))
        }
        func marker() throws -> String { try String(contentsOf: target.appending(path: "marker"), encoding: .utf8) }
        try bundle("old", at: target)
        let installer = AppUpdateInstaller(target: target)
        #expect(installer.blocker() == nil, "可写目录里的 .app 可以自我更新")

        let folder = root.appending(path: "staged")
        try bundle("new", at: folder.appending(path: "unpacked/Tidemark.app"))
        try installer.replace(with: StagedUpdate(app: folder.appending(path: "unpacked/Tidemark.app"), folder: folder))
        #expect(try marker() == "new", "原位置换成新版")
        #expect(try manager.contentsOfDirectory(atPath: applications.path) == ["Tidemark.app"], "旧版不留在原目录")
        #expect(!manager.fileExists(atPath: folder.path), "下载用的临时目录已删")

        let missing = StagedUpdate(app: folder.appending(path: "unpacked/Tidemark.app"), folder: folder)
        #expect(throws: (any Error).self) { try installer.replace(with: missing) }
        #expect(try marker() == "new", "新版放不进去时旧版回到原位")
        #expect(try manager.contentsOfDirectory(atPath: applications.path) == ["Tidemark.app"])
    }

    @Test func testOnlyAPackagedAppInAWritableFolderUpdatesItself() throws {
        let manager = FileManager.default
        let root = try temporaryRoot()
        defer {
            try? manager.setAttributes([.posixPermissions: 0o755], ofItemAtPath: root.appending(path: "locked").path)
            try? manager.removeItem(at: root)
        }
        #expect(AppUpdateInstaller(target: root.appending(path: "debug")).blocker() == "只有打包好的 App 能自动更新。")
        let translocated = URL(filePath: "/private/var/folders/x/AppTranslocation/ABC/d/Tidemark.app")
        #expect(AppUpdateInstaller(target: translocated).blocker()?.key?.contains("临时隔离位置") == true)
        let locked = root.appending(path: "locked")
        try manager.createDirectory(at: locked, withIntermediateDirectories: true)
        try manager.setAttributes([.posixPermissions: 0o555], ofItemAtPath: locked.path)
        #expect(
            AppUpdateInstaller(target: locked.appending(path: "Tidemark.app")).blocker()
                == .localized("没有权限替换「{folder}」里的 Tidemark，请在 GitHub 下载新版手动替换。", ["folder": .verbatim(locked.path)])
        )
    }

    @Test func testReopeningWaitsUntilTheOldProcessHasExited() async throws {
        let sleeper = Process()
        sleeper.executableURL = URL(filePath: "/bin/sleep")
        sleeper.arguments = ["30"]
        try sleeper.run()
        defer { if sleeper.isRunning { sleeper.terminate() } }
        // A target that does not exist: `open` finds nothing to launch.
        let target = FileManager.default.temporaryDirectory.appending(path: "tidemark-missing-\(UUID().uuidString).app")
        let waiter = try AppUpdateInstaller(target: target).relaunchAfterExit(of: sleeper.processIdentifier)
        try await Task.sleep(for: .milliseconds(600))
        #expect(waiter.isRunning, "旧进程还在时不得打开新版")
        sleeper.terminate()
        for _ in 0..<50 where waiter.isRunning { try await Task.sleep(for: .milliseconds(100)) }
        #expect(!waiter.isRunning, "旧进程退出后才去打开新版")
    }

    @MainActor
    @Test func testCheckReportsANewerReleaseOrWhyItFailed() async throws {
        let root = try temporaryRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let newer = sampleRelease("1.1.0")
        let state = isolatedAppState(root: root, releases: FixedReleases(newer))
        state.runningVersion = AppVersion("1.0.0")
        await state.checkForUpdates()
        #expect(state.updateCheck == .available(newer))
        #expect(state.updateAvailable, "查到新版后设置按钮和「关于」页签显示橙点")

        let older = isolatedAppState(root: root, releases: FixedReleases(sampleRelease("0.9.0")))
        older.runningVersion = AppVersion("1.0.0")
        await older.checkForUpdates()
        #expect(older.updateCheck == .current, "发行版比当前旧时视为最新")

        let offline = isolatedAppState(root: root, releases: FixedReleases(nil, fails: true))
        offline.runningVersion = AppVersion("1.0.0")
        await offline.checkForUpdates()
        #expect(offline.updateCheck == .idle)
        #expect(offline.updateFailure == .localized("检查更新失败：{reason}", ["reason": UpdateError.unreachable.text]))

        let unversioned = isolatedAppState(root: root)
        unversioned.runningVersion = nil
        await unversioned.checkForUpdates()
        #expect(unversioned.updateFailure == "这个构建没有版本号，不能检查更新。")
        #expect(unversioned.updateCheck == .idle)
    }

    @MainActor
    @Test func testInstallWaitsForQueuedAndRunningJobs() async throws {
        let fixture = try await UpdateFixture(root: temporaryRoot())
        defer { fixture.close() }
        let state = fixture.state
        state.presentHistory([Job(id: "done", status: .succeeded)])
        for status in JobStatus.allCases where status.isActive {
            fixture.answerJobs(#"{"jobs":[{"id":"busy","status":"\#(status.rawValue)"}],"revision":5}"#)
            await fixture.install()
            #expect(state.updateFailure == "有任务正在进行，等它们结束后再更新。")
            #expect(state.updateCheck == .available(fixture.release))
            #expect(state.view == .history && state.jobs.map(\.id) == ["done"])
        }
        #expect(fixture.downloads == 0 && fixture.child?.isRunning == true)

        await state.installUpdate(target: fixture.root.appending(path: "debug"))
        #expect(state.updateFailure == "只有打包好的 App 能自动更新。", "装不了的位置先说明原因")
    }

    @MainActor
    @Test func testInstallRequiresAnAuthoritativeCurrentList() async throws {
        let fixture = try await UpdateFixture(root: temporaryRoot())
        defer { fixture.close() }
        let state = fixture.state
        await state.applyStreamEvent(JobEventEnvelope(type: "snapshot", jobs: [], revision: 6))
        for reply in ["{}", #"{"jobs":[],"revision":5}"#, #"{"jobs":[{"id":"a","status":"new"}],"revision":6}"#] {
            fixture.answerJobs(reply)
            await fixture.install()
            #expect(state.updateFailure == fixture.unconfirmed)
        }
        fixture.answerJobs(proofSecret: "another-worker")
        await fixture.install()
        #expect(state.updateFailure == fixture.unconfirmed)
        state.health = nil
        fixture.answerJobs()
        await fixture.install()
        #expect(state.updateFailure == fixture.unconfirmed)
        #expect(fixture.downloads == 0 && fixture.child?.isRunning == true)
    }

    @MainActor
    @Test func testInstallRechecksAfterDownloadWithoutStoppingAnUncertainWorker() async throws {
        let fixture = try await UpdateFixture(root: temporaryRoot())
        defer { fixture.close() }
        let state = fixture.state
        state.presentHistory([Job(id: "done", status: .succeeded)])
        for reply in [#"{"jobs":[{"id":"a","status":"queued"}],"revision":8}"#, #"{"jobs":[],"revision":6}"#, "{}"] {
            fixture.answerJobs()
            await fixture.install {
                #expect(state.canSubmit, "下载时工作台照常使用")
                fixture.answerJobs(reply)
            }
            #expect(!fixture.reopened && fixture.child?.isRunning == true)
            #expect(state.updateCheck == .available(fixture.release) && state.updateFailure != nil)
            #expect(!FileManager.default.fileExists(atPath: fixture.staging.path))
            #expect(state.canSubmit && state.canBeginSetupFlow && state.view == .history)
        }
        fixture.answerJobs()
        await fixture.install {
            fixture.answerJobs {
                await state.applyStreamEvent(JobEventEnvelope(
                    type: "job", job: Job(id: "late", status: .queued), revision: 9
                ))
            }
        }
        #expect(fixture.downloads == 4 && state.updateFailure == fixture.unconfirmed)
        #expect(!fixture.reopened && fixture.child?.isRunning == true)
        #expect(state.jobs.map(\.id) == ["done"])
    }

    @MainActor
    @Test func testInstallRejectsChangedSessionsAndPendingLaunches() async throws {
        let fixture = try await UpdateFixture(root: temporaryRoot())
        defer { fixture.close() }
        let state = fixture.state
        fixture.answerJobs()
        await state.replacingWorker { await fixture.install() }
        state.clawdLaunching = true
        await fixture.install()
        state.clawdLaunching = false
        #expect(fixture.downloads == 0)

        await fixture.install { state.activeWorkspace = sampleProfile(vaultPath: fixture.root.path) }
        #expect(state.updateFailure == fixture.unconfirmed)
        await fixture.install {
            fixture.answerJobs { state.invalidateSession() }
        }
        #expect(state.updateFailure == fixture.unconfirmed)
        #expect(fixture.downloads == 2 && !fixture.reopened && fixture.child?.isRunning == true)
        #expect(!FileManager.default.fileExists(atPath: fixture.staging.path))
    }

    @MainActor
    @Test func testAnInFlightRetryCannotRaceAnIdleCheck() async throws {
        let fixture = try await UpdateFixture(root: temporaryRoot())
        defer { fixture.close() }
        MockURLProtocol.handler = { request in
            try #require(request.url?.path == "/api/jobs/a/retry")
            try whileInFlight { await fixture.install() }
            return (response(for: request), [Data(#"{"id":"a","status":"queued","revision":7}"#.utf8)])
        }
        await fixture.state.retry(Job(id: "a", status: .failed))
        #expect(fixture.state.updateFailure == "有任务正在进行，等它们结束后再更新。")
        #expect(fixture.downloads == 0 && fixture.child?.isRunning == true)
        #expect(fixture.state.jobChangesInFlight == 0)
    }

    @MainActor
    @Test func testIdleWorkerStopsOnlyAfterFinalCheckAndFirstRunNeedsNoWorker() async throws {
        for owned in [true, false] {
            let fixture = try await UpdateFixture(root: temporaryRoot(), owned: owned)
            defer { fixture.close() }
            let state = fixture.state
            if owned {
                state.jobs = [Job(id: "stale", status: .queued)]
                fixture.answerJobs()
            } else {
                state.startupPhase = .checking
                await fixture.install()
                #expect(fixture.downloads == 0 && state.updateFailure == fixture.unconfirmed)
                state.startupPhase = .onboarding
            }
            await fixture.install {
                if owned {
                    fixture.answerJobs {
                        #expect(!state.canChangeJobs && !state.canBeginSetupFlow)
                        #expect(await state.launchBackend() == false)
                        #expect(fixture.child?.isRunning == true)
                    }
                }
            }
            #expect(fixture.downloads == 1 && fixture.reopened)
            #expect(state.backend.ownership == .none && !state.shuttingDown)
            #expect(fixture.child?.isRunning != true)
            #expect(FileManager.default.fileExists(atPath: fixture.root.appending(path: "Tidemark.app/new").path))
        }
    }
}

/// Real local swap and owned-child shutdown, but no download or AppKit exit.
@MainActor
private final class UpdateFixture {
    let root: URL
    let state: AppState
    let child: Process?
    let release = sampleRelease("1.1.0")
    var downloads = 0
    var reopened = false
    var staging: URL { root.appending(path: "staging") }
    var unconfirmed: AppText { .localized("更新没有完成：{reason}", ["reason": UpdateError.jobsUnconfirmed.text]) }

    init(root: URL, owned: Bool = true) async throws {
        self.root = root
        try FileManager.default.createDirectory(at: root.appending(path: "Tidemark.app"), withIntermediateDirectories: true)
        state = isolatedAppState(root: root)
        child = owned ? try runningSleepProcess() : nil
        state.updateCheck = .available(release)
        if let child {
            state.backend.adoptOwnedProcessForTests(child)
            state.startupPhase = .ready
            state.health = readyHealthStatus()
            await state.api.configure(
                baseURL: URL(string: "http://127.0.0.1:55557")!, sessionToken: "test", startupProofSecret: "owned"
            )
        }
    }

    func close() {
        MockURLProtocol.handler = nil
        if let child { terminateTestProcess(child) }
        try? FileManager.default.removeItem(at: root)
    }

    func answerJobs(
        _ json: String = #"{"jobs":[],"revision":7}"#,
        proofSecret: String = "owned",
        beforeReply: (@MainActor @Sendable () async -> Void)? = nil
    ) {
        MockURLProtocol.handler = { request in
            if request.url?.path == "/api/settings/status" {
                let proof = startupProof(answering: request, secret: proofSecret)
                return (response(for: request), [settingsStatusJSON(startupProof: proof)])
            }
            try #require(request.url?.path == "/api/jobs" && request.url?.query == "view=current")
            if let beforeReply { try whileInFlight(beforeReply) }
            return (response(for: request), [Data(json.utf8)])
        }
    }

    func install(duringDownload: () async -> Void = {}) async {
        let installer = AppUpdateInstaller(target: root.appending(path: "Tidemark.app"))
        await state.installUpdate(using: installer, prepare: { _ in
            downloads += 1
            await duringDownload()
            let app = staging.appending(path: "Tidemark.app")
            try FileManager.default.createDirectory(at: app.appending(path: "new"), withIntermediateDirectories: true)
            return StagedUpdate(app: app, folder: staging)
        }, reopen: { reopened = true })
    }
}
