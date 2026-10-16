import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI

func testDependencyReportReplacingKeepsOrderAndRecalculatesReady() throws {
    let items = DependencyKind.allCases.enumerated().map { index, kind in
        DependencyItem(kind: kind, available: index != 1, detail: "detail-\(index)")
    }
    let report = DependencyReport(items: items)
    try expect(report.items.map(\.kind) == Array(DependencyKind.allCases), "初始顺序应跟随 allCases")
    try expect(!report.ready, "有一项不可用时 ready 应为 false")

    let updatedPython = DependencyItem(kind: .python, available: true, detail: "Python 3.13.5")
    let replaced = report.replacing(updatedPython)
    try expect(replaced.items.map(\.kind) == Array(DependencyKind.allCases), "替换后不得改变排列顺序")
    try expect(replaced.items.count == items.count, "替换后不得增删依赖")
    try expect(replaced.items[1] == updatedPython, "应只替换对应类型")
    for (index, item) in replaced.items.enumerated() where item.kind != .python {
        try expect(item == items[index], "其他依赖不得被改写")
    }
    try expect(replaced.ready, "全部可用后 ready 应为 true")

    let broken = replaced.replacing(DependencyItem(kind: .ffmpeg, available: false, detail: "缺失"))
    try expect(!broken.ready, "替换为缺失后 ready 应为 false")
    try expect(broken.items[2].detail == "缺失", "应写入新的单项结果")
    try expect(broken.items[1].detail == "Python 3.13.5", "未替换项应保持原样")
}

private final class MissingDependencyFileManager: FileManager, @unchecked Sendable {
    override func isExecutableFile(atPath path: String) -> Bool { false }
    override func fileExists(atPath path: String) -> Bool { false }
}

private struct SilentCommandRunner: ReadOnlyCommandRunning {
    func output(executable: URL, arguments: [String]) -> String? { nil }
}

func testResourceBundleIsFoundInPackagedAndDevelopmentLayouts() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-resources-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let app = root.appending(path: "X.app")
    let resources = app.appending(path: "Contents/Resources")
    try manager.createDirectory(at: app.appending(path: "Contents/MacOS"), withIntermediateDirectories: true)
    try makeResourceBundle(in: resources)
    try Data("#!/bin/sh\n".utf8).write(to: app.appending(path: "Contents/MacOS/TidemarkApp"))
    try PropertyListSerialization.data(
        fromPropertyList: ["CFBundleExecutable": "TidemarkApp", "CFBundlePackageType": "APPL"],
        format: .xml,
        options: 0
    ).write(to: app.appending(path: "Contents/Info.plist"))
    let packaged = AppResources.locate(from: try unwrap(Bundle(url: app), "无法打开模拟 App"))
    try expect(
        packaged?.bundleURL.standardizedFileURL == resources.appending(path: AppResources.bundleName).standardizedFileURL,
        "打包后的 App 必须从 Contents/Resources 取资源包"
    )
    try expect(packaged?.url(forResource: "InstallDependencies", withExtension: "command") != nil, "资源包内必须能找到安装脚本")
    try expect(
        packaged?.url(forResource: "InstallLocalSpeechModel", withExtension: "command") != nil,
        "资源包内必须能找到本机转写模型的下载脚本"
    )

    let buildDirectory = root.appending(path: "release")
    try makeResourceBundle(in: buildDirectory)
    let development = AppResources.locate(from: try unwrap(Bundle(url: buildDirectory), "无法打开模拟构建目录"))
    try expect(development?.url(forResource: "InstallDependencies", withExtension: "command") != nil, "开发运行必须能找到可执行文件旁的资源包")
}

func testMissingResourceBundleIsNil() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-no-resources-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    try manager.createDirectory(at: root.appending(path: "X.app/Contents/Resources"), withIntermediateDirectories: true)
    let app = try unwrap(Bundle(url: root.appending(path: "X.app")), "无法打开模拟 App")
    try expect(AppResources.locate(from: app) == nil, "找不到资源包时必须返回 nil，不得崩溃")
}

private func makeResourceBundle(in directory: URL) throws {
    let bundle = directory.appending(path: AppResources.bundleName)
    try FileManager.default.createDirectory(at: bundle, withIntermediateDirectories: true)
    for script in ["InstallDependencies.command", "InstallLocalSpeechModel.command"] {
        try Data("#!/bin/zsh\n".utf8).write(to: bundle.appending(path: script))
    }
}

private func unwrap<T>(_ value: T?, _ message: String) throws -> T {
    guard let value else { throw ContractFailure.failed(message) }
    return value
}

func testDependencyCheckerCheckReturnsEveryKindInDeclaredOrder() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-dep-check-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let checker = DependencyChecker(
        manager: MissingDependencyFileManager(),
        runner: SilentCommandRunner(),
        workspaceStore: WorkspaceStore(root: root)
    )
    let report = checker.check()
    try expect(DependencyKind.allCases.count == 6, "DependencyKind 必须覆盖 6 项本地依赖")
    try expect(report.items.map(\.kind) == Array(DependencyKind.allCases), "全量检测必须按 allCases 顺序返回")
    try expect(!report.ready, "探测全部失败时不得标记为就绪")
    try expect(checker.check(.homebrew).kind == .homebrew, "单项检测必须返回对应类型")
}

private final class AvailableDependencyFileManager: FileManager, @unchecked Sendable {
    override func isExecutableFile(atPath path: String) -> Bool { true }
}

private final class RecordingCommandRunner: ReadOnlyCommandRunning, @unchecked Sendable {
    private let lock = NSLock()
    private var calls: [[String]] = []

    func output(executable: URL, arguments: [String]) -> String? {
        lock.lock()
        calls.append(arguments)
        lock.unlock()
        return ""
    }

    var recorded: [[String]] {
        lock.lock()
        defer { lock.unlock() }
        return calls
    }
}

func testRuntimeImportProbeDoesNotWriteBytecode() throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-dep-bytecode-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: root) }
    let runner = RecordingCommandRunner()
    let checker = DependencyChecker(
        manager: AvailableDependencyFileManager(),
        runner: runner,
        workspaceStore: WorkspaceStore(root: root)
    )
    try expect(checker.check(.runtime).available, "模拟依赖齐全时 App Python 环境应可用")
    try expect(runner.recorded.count == 1, "App Python 环境只应探测一次")
    try expect(runner.recorded[0].first == "-B", "只读的 import 探针不得写 __pycache__ 字节码")
}

func testRuntimeBuiltFromAnotherLockNeedsReinstall() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-runtime-lock-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let lock = root.appending(path: "requirements.runtime.lock")
    try manager.createDirectory(at: root, withIntermediateDirectories: true)
    try Data("fastapi==1.0 --hash=sha256:00\n".utf8).write(to: lock)
    let digest = SHA256.hash(data: try Data(contentsOf: lock)).map { String(format: "%02x", $0) }.joined()

    func install(_ name: String) throws {
        let runtime = root.appending(path: "Runtime/versions/\(name)")
        try manager.createDirectory(at: runtime.appending(path: "bin"), withIntermediateDirectories: true)
        try manager.createSymbolicLink(at: runtime.appending(path: "bin/python"), withDestinationURL: URL(filePath: "/usr/bin/true"))
        try Data("{\"schema_version\":1,\"runtime_path\":\"\(runtime.path)\"}".utf8)
            .write(to: root.appending(path: "Runtime/manifest.json"))
    }
    func checker(lock: URL?, runner: RecordingCommandRunner) -> DependencyChecker {
        DependencyChecker(runner: runner, workspaceStore: WorkspaceStore(root: root), runtimeLock: lock)
    }

    try install(String(repeating: "0", count: 64) + "-101")
    let staleRunner = RecordingCommandRunner()
    let stale = checker(lock: lock, runner: staleRunner).check(.runtime)
    try expect(!stale.available, "按旧依赖锁安装的运行环境必须要求重新安装")
    try expect(stale.detail.contains("重新安装"), "提示必须说明需要重新安装")
    try expect(staleRunner.recorded.isEmpty, "已知过期时不必再跑 import 探针")
    try expect(checker(lock: nil, runner: RecordingCommandRunner()).check(.runtime).available, "没有自带依赖锁的开发运行不做比对")

    try install(digest + "-102")
    try expect(checker(lock: lock, runner: RecordingCommandRunner()).check(.runtime).available, "按当前依赖锁安装的运行环境应可用")
}

func testBackendSecretsAre256BitHex() throws {
    let first = BackendSecrets.randomHex()
    let second = BackendSecrets.randomHex()
    try expect(first.count == 64 && second.count == 64, "启动令牌必须是 256 bit 的 64 位十六进制")
    try expect(first != second, "连续两次生成不得碰撞")
    try expect(
        first.allSatisfy(\.isHexDigit) && second.allSatisfy(\.isHexDigit),
        "启动令牌必须是十六进制"
    )
}

func testBackendLogSanitizerRedactsTokens() throws {
    let secret = String(repeating: "ab", count: 32)
    let apiKey = "sk-" + "live-abcdefghijklmnop"
    let text = "api_key=\(secret) session_token=\(secret) startup_proof_secret=\(secret) Bearer \(secret) \(apiKey)"
    let sanitized = BackendLogSanitizer.sanitize(text)
    try expect(!sanitized.contains(secret), "启动日志不得把会话令牌或 HMAC 密钥带进界面")
    try expect(!sanitized.contains(apiKey), "sk- 形式的 API Key 必须被遮住")
    try expect(sanitized.contains("***"), "脱敏后应留下占位")
}

#if TIDEMARK_DEPENDENCY_TESTS
func testReadOnlyCommandRunnerTimesOutWithoutBlockingStdout() throws {
    let runner = SystemReadOnlyCommandRunner(timeout: 0.15, terminationGrace: 0.15)
    let started = Date()
    let hanging = runner.output(
        executable: URL(filePath: "/bin/sh"),
        arguments: ["-c", "while :; do sleep 1; done"]
    )
    try expect(hanging == nil, "超时命令不得被当作依赖可用")
    try expect(Date().timeIntervalSince(started) < 1, "依赖检测命令必须在超时后返回")

    let output = runner.output(
        executable: URL(filePath: "/bin/sh"),
        arguments: ["-c", "/usr/bin/yes x | /usr/bin/head -c 131072; printf probe"]
    )
    try expect(output?.hasSuffix("probe") == true, "大量 stdout 不得阻塞依赖检测")

    // The command exits at once, but a helper it started keeps stdout open.
    let inheritedStarted = Date()
    let inherited = runner.output(
        executable: URL(filePath: "/bin/sh"),
        arguments: ["-c", "/bin/sleep 2 & printf probe"]
    )
    try expect(Date().timeIntervalSince(inheritedStarted) < 1, "子进程继承 stdout 时整次检测仍须在期限内返回")
    try expect(inherited == "probe", "命令退出前已输出的内容不得丢失，实际：\(String(describing: inherited))")

    let hungStarted = Date()
    let hungWithHelper = runner.output(
        executable: URL(filePath: "/bin/sh"),
        arguments: ["-c", "/bin/sleep 2 & printf partial; while :; do sleep 1; done"]
    )
    try expect(hungWithHelper == nil, "命令自身超时不得被当作依赖可用")
    try expect(Date().timeIntervalSince(hungStarted) < 1, "命令挂住且子进程持有 stdout 时也须在期限内返回")
}

private func processExists(_ pid: pid_t) -> Bool {
    if Darwin.kill(pid, 0) == 0 { return true }
    return errno == EPERM
}

private func waitForProcessExit(_ pid: pid_t, timeout: TimeInterval) async -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while processExists(pid), Date() < deadline {
        try? await Task.sleep(for: .milliseconds(25))
    }
    return !processExists(pid)
}

private func assertBackendProcessGroupStops(parentIgnoresTerm: Bool) async throws {
    let child = Process()
    let readyPipe = Pipe()
    let parentSignalSetup = parentIgnoresTerm
        ? "signal.signal(signal.SIGTERM, signal.SIG_IGN)"
        : "signal.signal(signal.SIGTERM, signal.SIG_DFL)"
    child.executableURL = URL(filePath: "/usr/bin/python3")
    child.arguments = [
        "-c",
        """
        import os, signal, subprocess, sys, time
        try:
            os.setsid()
        except OSError:
            if os.getpgrp() != os.getpid():
                raise
        descendant = subprocess.Popen(
            [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('x', flush=True); time.sleep(60)"],
            stdout=subprocess.PIPE,
        )
        if descendant.stdout.read(1) != b"x":
            raise SystemExit(2)
        \(parentSignalSetup)
        print(f"ready {os.getpid()} {os.getpgrp()} {descendant.pid}", flush=True)
        while True:
            time.sleep(1)
        """,
    ]
    child.standardOutput = readyPipe
    child.standardError = FileHandle.nullDevice
    try child.run()
    var isolatedGroup: pid_t?
    defer {
        if let isolatedGroup {
            _ = Darwin.kill(-isolatedGroup, SIGKILL)
        } else if child.isRunning {
            _ = Darwin.kill(child.processIdentifier, SIGKILL)
        }
        if child.isRunning {
            child.waitUntilExit()
        }
        try? readyPipe.fileHandleForReading.close()
    }
    let ready = readyPipe.fileHandleForReading.availableData
    let fields = String(decoding: ready, as: UTF8.self)
        .trimmingCharacters(in: .whitespacesAndNewlines)
        .split(separator: " ")
    try expect(fields.count == 4 && fields[0] == "ready", "进程组测试子进程未就绪")
    guard fields.count == 4,
          let leaderPID = pid_t(fields[1]),
          let groupPID = pid_t(fields[2]),
          let descendantPID = pid_t(fields[3]) else {
        throw ContractFailure.failed("无法解析进程组测试子进程信息")
    }
    try expect(leaderPID == child.processIdentifier && groupPID == leaderPID, "测试后端必须位于独立进程组")
    isolatedGroup = groupPID

    let started = Date()
    await BackendProcessStopper(terminationGrace: 0.1, killGrace: 0.5).stop(child)
    try expect(!child.isRunning, "停止后端时必须有界终止父进程")
    let descendantExited = await waitForProcessExit(descendantPID, timeout: 0.5)
    try expect(descendantExited, "后端停止后不得遗留常驻子进程")
    try expect(Date().timeIntervalSince(started) < 1, "停止后端子进程必须有界完成")
}

func testBackendProcessStopperCleansProcessGroups() async throws {
    try await assertBackendProcessGroupStops(parentIgnoresTerm: true)
    try await assertBackendProcessGroupStops(parentIgnoresTerm: false)
}

@MainActor
func testStopOwnedServiceDoesNotKillUnrelatedProcesses() async throws {
    let backend = BackendService(api: makeClient(), logsDirectory: FileManager.default.temporaryDirectory.appending(path: "tidemark-unused-logs-\(UUID().uuidString)"))
    let victim = try runningSleepProcess()
    defer { terminateTestProcess(victim) }
    await backend.stopOwnedService()
    try expect(backend.ownership == .none, "从未启动过的服务不得变成已占用")
    try expect(victim.isRunning, "App 只能停止自己启动的 worker")
}
#endif
