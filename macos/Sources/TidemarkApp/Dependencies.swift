import AppKit
import CoreServices
import CryptoKit
import Darwin
import Foundation

enum DependencyKind: String, CaseIterable, Codable, Sendable {
    case homebrew = "Homebrew"
    case python = "Python 3.13"
    case ffmpeg = "FFmpeg / ffprobe"
    case browser = "Google Chrome / Chromium"
    case runtime = "App Python 环境"
    case obsidian = "Obsidian"
}

struct DependencyItem: Identifiable, Equatable, Sendable {
    let kind: DependencyKind
    let available: Bool
    let detail: String
    var id: String { kind.rawValue }
}

struct DependencyReport: Equatable, Sendable {
    let items: [DependencyItem]
    var ready: Bool { items.allSatisfy(\.available) }

    static let checking = DependencyReport(items: DependencyKind.allCases.map {
        DependencyItem(kind: $0, available: false, detail: "正在检测")
    })

    func replacing(_ item: DependencyItem) -> DependencyReport {
        DependencyReport(items: items.map { $0.kind == item.kind ? item : $0 })
    }
}

enum DependencyCheckActivity: Equatable, Sendable {
    case idle
    case all
    case item(DependencyKind)
}

protocol ReadOnlyCommandRunning: Sendable {
    func output(executable: URL, arguments: [String]) -> String?
}

struct SystemReadOnlyCommandRunner: ReadOnlyCommandRunning {
    let timeout: TimeInterval
    let terminationGrace: TimeInterval

    init(timeout: TimeInterval = 10, terminationGrace: TimeInterval = 1) {
        self.timeout = timeout
        self.terminationGrace = terminationGrace
    }

    /// One deadline covers the command and its output. A helper that inherited
    /// stdout can hold the pipe open after the command exits; reading stops at
    /// the deadline, and what the command printed before exiting still counts.
    func output(executable: URL, arguments: [String]) -> String? {
        let process = Process()
        let pipe = Pipe()
        process.executableURL = executable
        process.arguments = arguments
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        do { try process.run() } catch { return nil }
        let reader = pipe.fileHandleForReading
        defer { try? reader.close() }

        let deadline = Date().addingTimeInterval(timeout)
        let data = read(reader.fileDescriptor, until: deadline)
        guard wait(for: process, until: deadline) else {
            stop(process)
            return nil
        }
        guard process.terminationStatus == 0 else { return nil }
        return String(data: data, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func read(_ descriptor: Int32, until deadline: Date) -> Data {
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 65_536)
        while true {
            let remaining = deadline.timeIntervalSinceNow
            guard remaining > 0 else { return data }
            var poller = pollfd(fd: descriptor, events: Int16(POLLIN), revents: 0)
            let ready = Darwin.poll(&poller, 1, Int32(min(remaining, 0.05) * 1000) + 1)
            if ready < 0, errno == EINTR { continue }
            guard ready >= 0 else { return data }
            guard ready > 0 else { continue }
            let count = buffer.withUnsafeMutableBytes { Darwin.read(descriptor, $0.baseAddress, $0.count) }
            if count > 0 {
                data.append(contentsOf: buffer[..<count])
            } else if count == 0 || errno != EINTR {
                return data
            }
        }
    }

    private func wait(for process: Process, until deadline: Date) -> Bool {
        while process.isRunning {
            if Date() >= deadline { return false }
            Thread.sleep(forTimeInterval: 0.01)
        }
        return true
    }

    private func stop(_ process: Process) {
        process.terminate()
        guard !wait(for: process, until: Date().addingTimeInterval(terminationGrace)) else { return }
        _ = Darwin.kill(process.processIdentifier, SIGKILL)
        process.waitUntilExit()
    }
}

struct DependencyChecker: @unchecked Sendable {
    let manager: FileManager
    let runner: any ReadOnlyCommandRunning
    let workspaceStore: WorkspaceStore
    /// The dependency lock this App ships; the installer builds the runtime from it.
    let runtimeLock: URL?

    init(
        manager: FileManager = .default,
        runner: any ReadOnlyCommandRunning = SystemReadOnlyCommandRunner(),
        workspaceStore: WorkspaceStore,
        runtimeLock: URL? = Bundle.main.resourceURL?.appending(path: "Backend/requirements.runtime.lock")
    ) {
        self.manager = manager
        self.runner = runner
        self.workspaceStore = workspaceStore
        self.runtimeLock = runtimeLock
    }

    func check() -> DependencyReport {
        DependencyReport(items: DependencyKind.allCases.map { check($0) })
    }

    func check(_ kind: DependencyKind) -> DependencyItem {
        if kind == .runtime, runtimeBuiltFromAnotherLock() {
            return DependencyItem(kind: kind, available: false, detail: "App 更新了运行依赖，需要重新安装 App Python 环境")
        }
        let found = switch kind {
        case .homebrew: homebrew()
        case .python: python()
        case .ffmpeg: ffmpeg()
        case .browser: browser()
        case .runtime: runtime()
        case .obsidian: obsidian()
        }
        return DependencyItem(kind: kind, available: found != nil, detail: found ?? Self.missingDetail(kind))
    }

    private static func missingDetail(_ kind: DependencyKind) -> String {
        switch kind {
        case .homebrew: "未检测到 /opt/homebrew/bin/brew"
        case .python: "需要 Homebrew Python 3.13"
        case .ffmpeg: "需要 brew install ffmpeg"
        case .browser: "需要可执行的 Google Chrome 或 Chromium"
        case .runtime: "需要创建 App 专用 Python 环境"
        case .obsidian: "请安装 Obsidian 并注册 obsidian:// URL handler"
        }
    }

    // Each probe returns the detail shown when the dependency is usable, or
    // `nil` when it is missing.

    private var brewExecutable: URL { URL(filePath: "/opt/homebrew/bin/brew") }

    private var brewAvailable: Bool { manager.isExecutableFile(atPath: brewExecutable.path) }

    private func homebrew() -> String? {
        brewAvailable ? brewExecutable.path : nil
    }

    private func python() -> String? {
        let python = brewAvailable
            ? runner.output(executable: brewExecutable, arguments: ["--prefix", "python@3.13"])
                .map { URL(filePath: $0).appending(path: "bin/python3.13") }
            : nil
        return python.flatMap {
            manager.isExecutableFile(atPath: $0.path)
                ? runner.output(executable: $0, arguments: ["--version"])
                : nil
        }
    }

    private func ffmpeg() -> String? {
        let ffmpeg = URL(filePath: "/opt/homebrew/bin/ffmpeg")
        let ffprobe = URL(filePath: "/opt/homebrew/bin/ffprobe")
        let available = manager.isExecutableFile(atPath: ffmpeg.path)
            && manager.isExecutableFile(atPath: ffprobe.path)
            && runner.output(executable: ffmpeg, arguments: [
                "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", "sine=frequency=440:duration=0.02", "-c:a", "pcm_s16le", "-f", "null", "-",
            ]) != nil
            && runner.output(executable: ffprobe, arguments: ["-hide_banner", "-version"]) != nil
        return available ? "ffmpeg 与 ffprobe 可执行" : nil
    }

    private func browser() -> String? {
        let browserPaths = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
        guard let browser = browserPaths.first(where: manager.isExecutableFile(atPath:)),
              runner.output(executable: URL(filePath: browser), arguments: ["--version"]) != nil
        else { return nil }
        return browser
    }

    private func runtime() -> String? {
        let packagedRuntime = workspaceStore.runtimeDirectory().appending(path: "bin/python")
        let developmentRuntime = ProcessInfo.processInfo.environment["TIDEMARK_BACKEND_ROOT"]
            .map { URL(filePath: $0).appending(path: ".venv/bin/python") }
        let runtimePython = [packagedRuntime, developmentRuntime].compactMap { $0 }.first {
            manager.isExecutableFile(atPath: $0.path)
        } ?? packagedRuntime
        let available = manager.isExecutableFile(atPath: runtimePython.path)
            && runner.output(executable: runtimePython, arguments: ["-B", "-c", "import fastapi, uvicorn, websockets, yt_dlp"]) != nil
        return available ? runtimePython.path : nil
    }

    /// The installer names each runtime version `<sha256 of the lock>-<pid>`. A
    /// runtime built from an older App's lock still passes the import probe, so
    /// only the name shows it. Without a shipped lock (development runs) or an
    /// installer-named version there is nothing to compare.
    private func runtimeBuiltFromAnotherLock() -> Bool {
        guard let runtimeLock, let lock = try? Data(contentsOf: runtimeLock) else { return false }
        let version = workspaceStore.runtimeDirectory().lastPathComponent
        guard WorkspaceStore.runtimeInstallerPID(version) != nil else { return false }
        let digest = SHA256.hash(data: lock).map { String(format: "%02x", $0) }.joined()
        return !version.hasPrefix(digest + "-")
    }

    private func obsidian() -> String? {
        let obsidianApp = [
            "/Applications/Obsidian.app",
            manager.homeDirectoryForCurrentUser.appending(path: "Applications/Obsidian.app").path,
        ].first(where: manager.fileExists(atPath:))
        let obsidianHandler = URL(string: "obsidian://open").flatMap { url in
            LSCopyDefaultApplicationURLForURL(url as CFURL, .all, nil)?.takeRetainedValue() as URL?
        }
        guard obsidianApp != nil, let obsidianHandler else { return nil }
        return obsidianHandler.path
    }
}

protocol DependencyInstallOpening {
    func open(_ url: URL) -> Bool
}

struct WorkspaceDependencyInstallOpener: DependencyInstallOpening {
    func open(_ url: URL) -> Bool { NSWorkspace.shared.open(url) }
}

struct DependencyInstaller {
    let opener: any DependencyInstallOpening

    init(opener: any DependencyInstallOpening = WorkspaceDependencyInstallOpener()) {
        self.opener = opener
    }

    func launch() throws {
        guard let script = AppResources.bundle?.url(forResource: "InstallDependencies", withExtension: "command") else {
            throw DependencyError.missingInstaller
        }
        guard opener.open(script) else { throw DependencyError.cannotOpenTerminal }
    }
}

/// The optional Qwen3-ASR model is a separate download the user starts, in Terminal like the dependencies.
struct LocalSpeechModelInstaller {
    let opener: any DependencyInstallOpening

    init(opener: any DependencyInstallOpening = WorkspaceDependencyInstallOpener()) {
        self.opener = opener
    }

    func launch() throws {
        guard let script = AppResources.bundle?.url(forResource: "InstallLocalSpeechModel", withExtension: "command") else {
            throw DependencyError.missingInstaller
        }
        guard opener.open(script) else { throw DependencyError.cannotOpenTerminal }
    }
}

enum DependencyError: LocalizedError {
    case missingInstaller
    case cannotOpenTerminal

    var errorDescription: String? {
        switch self {
        case .missingInstaller: "安装脚本未包含在 App 中，请重新下载"
        case .cannotOpenTerminal: "无法在 Terminal 中打开安装脚本"
        }
    }
}
