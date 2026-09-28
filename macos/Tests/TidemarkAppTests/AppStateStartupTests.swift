import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI

@MainActor
func testSubmittingStateRejectsReentrantRequests() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-submit-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }

    let client = makeClient()
    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("提交互斥期间不得创建第二个请求")
    }
    let state = isolatedAppState(root: root, client: client)
    state.startupPhase = .ready
    state.input = "https://v.douyin.com/reentrant/"
    state.isSubmitting = true

    await state.submit()

    try expect(state.isSubmitting, "重入调用不得释放已有提交状态")
    try expect(state.input == "https://v.douyin.com/reentrant/", "重入调用不得清空待提交内容")
    try expect(state.banner == nil, "重入调用应直接返回，不应产生错误横幅")
}

@MainActor
func testSubmitRejectsInvalidInputWithoutClearingOrRequesting() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-submit-invalid-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }

    let client = makeClient()
    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("无效输入不得发请求")
    }
    let state = isolatedAppState(root: root, client: client)
    state.startupPhase = .ready
    state.health = readyHealthStatus()

    state.input = "没有链接"
    await state.submit()
    try expect(state.input == "没有链接", "无效输入必须保留")
    try expect(state.banner?.message == "没有检测到有效的抖音链接。", "无链接时应给出明确原因")

    let tooMany = (1...21).map { "https://v.douyin.com/\($0)/" }.joined(separator: "\n")
    state.input = tooMany
    await state.submit()
    try expect(state.input == tooMany, "超限输入必须保留")
    try expect(state.banner?.message == "一次最多提交 20 条链接。", "超过 20 条必须在发请求前拒绝")

    state.startupPhase = .checking
    state.health = nil
    state.input = "https://v.douyin.com/x/"
    await state.submit()
    try expect(state.input == "https://v.douyin.com/x/", "工作台未就绪时不得清空输入")
    try expect(state.banner?.message == "工作台尚未就绪，请先解决上方提示。", "未就绪提交必须提示先处理横幅")
}

@MainActor
func testUnexpectedBackendStopBlocksSubmitAndClearsStaleHealth() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-backend-stop-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }

    let state = isolatedAppState(root: root)
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    try expect(state.canSubmit, "就绪工作台应允许提交")
    try expect(state.health?.ready == true, "模拟健康检查应为就绪")

    state.handleUnexpectedBackendStop()

    try expect(state.startupPhase == .ready, "已配置安装必须留在工作台")
    try expect(
        state.setupIssue == .backendFailed("后台服务意外退出"),
        "必须给出可重试的启动失败提示"
    )
    try expect(state.health == nil, "过期健康状态不得继续显示服务就绪")
    try expect(!state.serviceAppearsReady, "阻塞提示存在时状态指示不得继续显示就绪")
    try expect(!state.canSubmit, "后端意外退出后不得继续提交")

    state.setupIssue = .credentialMissing
    state.health = readyHealthStatus()
    try expect(!state.serviceAppearsReady, "过期健康检查不得压过当前的工作台阻塞提示")
    try expect(!state.canSubmit, "存在阻塞提示时不得提交")

    state.shuttingDown = true
    state.setupIssue = nil
    state.health = readyHealthStatus()
    state.handleUnexpectedBackendStop()
    try expect(state.setupIssue == nil, "退出过程中的进程结束不得覆盖为启动失败")
}

@MainActor
func testCancelAddingWorkspaceKeepsDeadBackendFromLookingReady() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-cancel-add-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }

    let state = isolatedAppState(root: root)
    state.activeWorkspace = WorkspaceProfile(
        id: UUID(),
        name: "现有工作区",
        vaultPath: root.appending(path: "vault").path,
        layoutMode: "progressive",
        fallbackPath: "待归类",
        categories: [],
        vaultIndexEnabled: false,
        cloudContextEnabled: false
    )
    state.dependencies = DependencyReport(items: DependencyKind.allCases.map {
        DependencyItem(kind: $0, available: true, detail: "ok")
    })
    state.credentialConfigured = true
    state.setupIssue = .backendFailed("后台服务意外退出")
    state.startupPhase = .onboarding
    state.isAddingWorkspace = true

    state.cancelAddingWorkspace()

    try expect(!state.isAddingWorkspace, "取消后应离开添加工作区流程")
    try expect(state.startupPhase == .ready, "已配置安装必须回到工作台")
    try expect(
        state.setupIssue == .backendFailed("后台服务意外退出"),
        "取消添加工作区必须保留后端已死的提示，不得清成就绪"
    )
    try expect(!state.canSubmit, "取消添加工作区不得在服务已死后重新开放提交")
    try expect(!state.serviceAppearsReady, "取消添加工作区不得恢复过期的就绪指示")
}

@MainActor
func testViewSwitchLoadsAtomicallyAndRejectsReentrantRequests() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-view-switch-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }

    let gate = ViewSwitchRequestGate()
    MockURLProtocol.handler = { request in
        if request.url?.path == "/api/jobs" {
            try expect(request.url?.query == "view=history", "首次切换必须请求历史视图")
            gate.blockJobRequest()
            return (response(for: request), [Data(#"{"jobs":[{"id":"history","status":"succeeded"}],"revision":0}"#.utf8)])
        }
        return (
            response(for: request),
            [settingsStatusJSON()]
        )
    }
    let state = isolatedAppState(root: root)
    state.jobs = [Job(id: "current", status: .queued)]

    let firstSwitch = Task { await state.switchView() }
    for _ in 0..<100 where gate.jobRequestCount == 0 {
        try? await Task.sleep(for: .milliseconds(10))
    }

    try expect(gate.jobRequestCount == 1, "首个历史请求未按时开始")
    try expect(state.isSwitchingView, "目标列表加载期间应锁住视图切换")
    try expect(state.view == .current, "历史数据返回前不得先切换布局")
    try expect(state.jobs.map(\.id) == ["current"], "历史数据返回前不得清空或错配当前列表")

    await state.switchView()
    try expect(gate.jobRequestCount == 1, "连续点击不得创建第二个历史请求")

    gate.proceed.signal()
    await firstSwitch.value

    try expect(!state.isSwitchingView, "切换完成后必须恢复按钮交互")
    try expect(state.view == .history, "数据就绪后应切换到历史视图")
    try expect(state.filter == .all, "切换视图后应重置当前任务筛选")
    try expect(state.jobs.map(\.id) == ["history"], "历史视图必须与历史数据一起提交")
    try expect(state.selectedHistoryDay == nil, "没有可归档记录时不应伪造日期选项")
    try expect(state.selectedJobID == nil, "没有可归档记录时不得选中任务")
    let calendar = Calendar.autoupdatingCurrent
    let today = calendar.startOfDay(for: Date())
    let start = HistoryArchive.windowStart(now: today, calendar: calendar)!
    let expectedDays = calendar.dateComponents([.day], from: start, to: today).day! + 1
    try expect(state.historyBuckets.count == expectedDays, "历史页必须覆盖五个自然月到今天")
}

@MainActor
func testResearchRefreshKeepsUnsavedDraftBody() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-research-refresh-edit-\(UUID().uuidString)")
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = makeClient()
    let state = isolatedAppState(root: root, client: client)
    state.health = readyHealthStatus()
    let job = Job(id: "research-refresh", status: .awaitingConfirmation)
    state.draftEdits[job.id] = DraftEdits(
        JobDraft(
            title: "草稿",
            category: "学习",
            unresolved: [],
            markdown: "---\ntitle: 草稿\n---\n# 草稿\n\n人工修改正文",
            targetPath: "",
            researchState: ResearchState(provider: "bailian", status: "completed")
        )
    )
    MockURLProtocol.handler = { request in
        try expect(request.url?.path.hasSuffix("/research") == true, "刷新应调用研究控制 API")
        let payload = #"{"id":"research-refresh","status":"awaiting_confirmation","details":{"research_state":{"provider":"firecrawl","status":"completed","search_count":9}},"revision":0}"#
        return (response(for: request, status: 202), [Data(payload.utf8)])
    }

    await state.controlResearch(job, action: .refresh, provider: .firecrawl)

    try expect(state.draftEdits[job.id]?.body == "# 草稿\n\n人工修改正文", "研究刷新不得覆盖未保存正文")
    try expect(state.committingJobIDs.isEmpty, "研究刷新请求结束必须释放互斥状态")
}

func testConfiguredInstallNeverFallsBackToOnboarding() throws {
    try expect(
        StartupPlanner.destination(hasWorkspace: false, dependenciesReady: true, credentialConfigured: true)
            == .onboarding,
        "只有没有工作区才算真正的首次设置"
    )
    try expect(
        StartupPlanner.destination(hasWorkspace: true, dependenciesReady: false, credentialConfigured: true)
            == .workbench(.dependenciesMissing),
        "缺依赖应落在工作台并给出提示"
    )
    try expect(
        StartupPlanner.destination(hasWorkspace: true, dependenciesReady: true, credentialConfigured: false)
            == .workbench(.credentialMissing),
        "缺凭证必须落在工作台，不得把已配置的用户困在只能退出的设置页"
    )
    try expect(
        StartupPlanner.destination(hasWorkspace: true, dependenciesReady: true, credentialConfigured: true)
            == .workbench(nil),
        "一切就绪时不应残留任何阻塞提示"
    )
    try expect(
        StartupPlanner.destination(hasWorkspace: true, dependenciesReady: false, credentialConfigured: false)
            == .workbench(.dependenciesMissing),
        "同时缺依赖和凭证时应先提示依赖，不得进入首次设置"
    )
    try expect(
        StartupPlanner.destination(hasWorkspace: false, dependenciesReady: false, credentialConfigured: false)
            == .onboarding,
        "没有工作区时即使缺依赖也是首次设置"
    )
}

func testSetupIssueKeepsStackTracesOutOfTheHeadline() throws {
    let trace = "工作台启动失败\n\nTraceback (most recent call last):\n"
        + String(repeating: "  File \"pipeline.py\", line 97, in start\n", count: 20)
    let failure = SetupIssue.backendFailed(trace)
    try expect(!failure.message.contains("Traceback"), "横幅正文不得直接铺开 Python 堆栈")
    try expect(!failure.message.contains("\n"), "横幅正文必须保持单行")
    try expect(failure.detail == trace, "完整日志应保留在详情里，而不是被丢弃")
    try expect(SetupIssue.credentialMissing.detail == nil, "没有细节的问题不应出现详情按钮")

    let missingVault = SetupIssue.vaultUnavailable(workspace: "e2e-vault", reason: "所选目录不存在或不可访问")
    try expect(missingVault.message.contains("e2e-vault"), "Vault 丢失时必须指明是哪个工作区")
    try expect(missingVault.detail == nil, "Vault 丢失是一句话就能说清的问题")
}

@MainActor
func testNeverConfiguredWorkspaceOpensOnboarding() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-never-configured-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    state.startupPhase = .ready

    await state.retryStartup()

    try expect(state.startupPhase == .onboarding, "没有工作区才是全屏引导")
    try expect(state.setupIssue == nil, "首次设置不得用工作台横幅代替引导")
}

@MainActor
func testConfiguredInstallWithMissingPrereqsLandsOnWorkbench() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-configured-broken-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    state.activeWorkspace = sampleProfile(vaultPath: root.appending(path: "vault").path)
    state.startupPhase = .checking

    state.dependencies = DependencyReport(items: DependencyKind.allCases.map {
        DependencyItem(kind: $0, available: false, detail: "missing")
    })
    state.credentialConfigured = true
    await state.retryStartup()
    try expect(state.startupPhase == .ready, "已配置但缺依赖必须留在工作台")
    try expect(state.setupIssue == .dependenciesMissing, "缺依赖必须给出可操作横幅")
    try expect(!state.canSubmit, "缺依赖时不得提交")

    state.dependencies = readyDependencies()
    state.credentialConfigured = false
    await state.retryStartup()
    try expect(state.startupPhase == .ready, "已配置但缺凭证必须留在工作台")
    try expect(state.setupIssue == .credentialMissing, "缺凭证必须给出可操作横幅")
    try expect(!state.canSubmit, "缺凭证时不得提交")

    state.dependencies = DependencyReport(items: DependencyKind.allCases.map {
        DependencyItem(kind: $0, available: false, detail: "missing")
    })
    await state.retryStartup()
    try expect(state.startupPhase == .ready, "同时缺依赖和凭证仍必须留在工作台")
    try expect(state.setupIssue == .dependenciesMissing, "同时缺失时应先提示依赖")
}

@MainActor
func testRetryStartupDuringOnboardingDoesNotLeaveSetup() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-onboarding-guard-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    state.activeWorkspace = sampleProfile(vaultPath: root.appending(path: "vault").path)
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    state.startupPhase = .onboarding

    await state.retryStartup()

    try expect(state.startupPhase == .onboarding, "引导页上的重试不得把用户踢出设置")
}

@MainActor
func testMissingVaultOnConfiguredInstallSurfacesActionableIssue() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-missing-vault-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    let profile = sampleProfile(name: "已配置工作区", vaultPath: root.appending(path: "gone-vault").path)
    state.activeWorkspace = profile
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.dependencies = readyDependencies()
    state.credentialConfigured = true

    let reconciled = await state.reconcileActiveWorkspace(force: true)
    try expect(!reconciled, "失踪 Vault 的同步必须失败")
    try expect(state.startupPhase == .ready, "已配置安装必须留在工作台")
    try expect(
        state.setupIssue == .vaultUnavailable(workspace: "已配置工作区", reason: "所选目录不存在或不可访问"),
        "失踪 Vault 必须给出可重新选择的横幅，而不是一条可关掉的提示"
    )
    try expect(!state.canSubmit, "Vault 不可用时不得提交")
    try expect(!state.serviceAppearsReady, "过期健康检查不得把失踪 Vault 显示为就绪")
    try expect(state.vaultInspection?.status == .unavailable, "必须保留检查结果，方便从横幅进入修复")
}

@MainActor
func testMissingFallbackOnConfiguredInstallSurfacesActionableIssue() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-missing-fallback-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let vault = root.appending(path: "vault")
    try manager.createDirectory(at: vault.appending(path: ".obsidian"), withIntermediateDirectories: true)
    let state = isolatedAppState(root: root)
    state.activeWorkspace = sampleProfile(name: "已配置工作区", vaultPath: vault.path)
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.dependencies = readyDependencies()
    state.credentialConfigured = true

    let reconciled = await state.reconcileActiveWorkspace(force: true)
    try expect(!reconciled, "低置信度目录缺失时同步必须失败")
    try expect(state.startupPhase == .ready, "已配置安装必须留在工作台")
    try expect(
        state.setupIssue == .fallbackMissing(workspace: "已配置工作区", path: "待归类"),
        "缺失待归类必须给出可恢复的横幅，而不是被启动失败盖住"
    )
    try expect(!state.canSubmit, "低置信度目录缺失时不得提交")
    try expect(!state.serviceAppearsReady, "过期健康检查不得盖住目录缺失")
}

@MainActor
func testCanSubmitRequiresSuccessfulHealthCheck() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-submit-health-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    state.startupPhase = .ready
    try expect(!state.canSubmit, "没有健康检查时不得把工作台当成可提交")

    state.health = readyHealthStatus()
    try expect(state.canSubmit, "健康检查通过后应允许提交")

    state.health?.vaultWritable = false
    try expect(!state.canSubmit, "Vault 只读时不得提交")
}

func testSetupIssueActionLabelsStayActionable() throws {
    try expect(SetupIssue.dependenciesMissing.actionLabel == "重新检测依赖", "缺依赖横幅必须带检测动作")
    try expect(SetupIssue.credentialMissing.actionLabel == "填写 API Key", "缺凭证横幅必须带填写动作")
    try expect(SetupIssue.vaultUnavailable(workspace: "w", reason: "gone").actionLabel == "重新选择 Vault", "Vault 丢失必须能重新选择")
    try expect(SetupIssue.fallbackMissing(workspace: "w", path: "待归类").actionLabel == "恢复目录", "默认待归类必须能恢复")
    try expect(SetupIssue.fallbackMissing(workspace: "w", path: "归档").actionLabel == "重新映射", "自定义低置信度目录必须能重新映射")
    try expect(SetupIssue.backendFailed("trace").actionLabel == "重试启动", "后端失败必须能重试")
}

func testPrerequisiteIssuesMapToTheirFix() throws {
    try expect(StartupPlanner.issue(for: readyHealthStatus(), workspace: "w") == nil, "前提齐全时没有提示")
    func issue(_ change: (inout SettingsStatus) -> Void) -> SetupIssue? {
        var status = readyHealthStatus()
        change(&status)
        return StartupPlanner.issue(for: status, workspace: "w")
    }
    try expect(issue { $0.credentialConfigured = false } == .credentialMissing, "缺凭证应引导填写 API Key")
    try expect(issue { $0.vaultAvailable = false } == .vaultUnavailable(workspace: "w", reason: "所选目录不存在或不可访问"), "Vault 不可用应引导重新选择")
    try expect(issue { $0.vaultWritable = false } == .vaultUnavailable(workspace: "w", reason: "Vault 目录不可写"), "Vault 只读应引导重新选择")
    try expect(issue { $0.runtimeAvailable = false } == .dependenciesMissing, "运行工具缺失应引导检测和安装依赖")
    try expect(
        issue { $0.skillAvailable = false } == .backendFailed("后台服务缺少笔记规则文件，请重新安装 Tidemark。"),
        "笔记规则缺失应给出可重试的提示"
    )
    let resources = URL(filePath: #filePath).deletingLastPathComponent()
        .appending(path: "../../Sources/TidemarkApp/Resources").standardizedFileURL
    for language in ["en", "zh-Hans"] {
        let strings = try String(contentsOf: resources.appending(path: "\(language).lproj/Localizable.strings"), encoding: .utf8)
        for reason in ["Vault 目录不可写", "后台服务缺少笔记规则文件，请重新安装 Tidemark。"] {
            try expect(strings.contains("\"\(reason)\" = "), "\(language) 资源缺少新提示：\(reason)")
        }
    }
}

func testEnglishVaultUnavailableKeepsWorkspaceNameAndReason() throws {
    let issue = SetupIssue.vaultUnavailable(workspace: "e2e-vault", reason: "所选目录不存在或不可访问")
    let english = AppLocalization.text(issue.message, language: .english)
    try expect(!english.isEmpty, "英文界面不得把 Vault 错误翻译成空字符串")
    try expect(english.contains("e2e-vault"), "英文界面必须保留工作区名称")
    try expect(english.contains("unavailable") || english.contains("Vault"), "英文界面必须保留不可用原因，不得吞掉错误")
}

@MainActor
func testBeginRepairingVaultCanReturnToWorkbenchWithIssueIntact() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-repair-return-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    state.activeWorkspace = sampleProfile(name: "已配置工作区", vaultPath: root.appending(path: "vault").path)
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    state.setupIssue = .vaultUnavailable(workspace: "已配置工作区", reason: "所选目录不存在或不可访问")
    state.startupPhase = .ready

    state.repairActiveWorkspace()
    try expect(state.startupPhase == .onboarding, "修复 Vault 应进入设置，但不是首次引导")
    try expect(!state.isAddingWorkspace, "修复现有工作区不得走添加路径")

    state.cancelAddingWorkspace()
    try expect(state.startupPhase == .ready, "返回后必须回到工作台")
    try expect(
        state.setupIssue == .vaultUnavailable(workspace: "已配置工作区", reason: "所选目录不存在或不可访问"),
        "返回工作台必须保留原来的可操作横幅"
    )
    try expect(!state.canSubmit, "未修好 Vault 前不得提交")
}

@MainActor
func testSubmissionPreservesFailuresAndConcurrentInput() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-submit-preserve-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: root) }
    let client = makeClient()
    let state = isolatedAppState(root: root, client: client)
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    let submitted = "https://v.douyin.com/good/\nhttps://v.douyin.com/bad/"
    for concurrentEdit in [false, true] {
        state.input = submitted
        MockURLProtocol.handler = { request in
            if concurrentEdit {
                let changed = DispatchSemaphore(value: 0)
                Task { @MainActor in
                    state.input = "https://v.douyin.com/new/"
                    changed.signal()
                }
                guard changed.wait(timeout: .now() + 2) == .success else { throw ContractFailure.failed("输入编辑未执行") }
            }
            let payload = #"{"jobs":[{"id":"good","status":"queued"}],"skipped":[],"failed":[{"url":"https://v.douyin.com/bad/","reason":"磁盘暂不可写"}]}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        await state.submit()
        try expect(state.input == (concurrentEdit ? "https://v.douyin.com/new/" : "https://v.douyin.com/bad/"), "部分失败和提交期间的新输入必须保留")
        try expect(state.submissionFailures.first?.reason == "磁盘暂不可写", "失败原因必须可查看和重试")
        try expect(!state.isSubmitting, "提交结束必须释放互斥")
    }
}

@MainActor
func testDraftEditsSurviveReloadAndReachCommit() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-draft-edit-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: root) }
    let client = makeClient()
    let state = isolatedAppState(root: root, client: client)
    state.health = readyHealthStatus()
    let job = Job(id: "draft", status: .awaitingConfirmation)
    MockURLProtocol.handler = { request in
        if request.url?.path.hasSuffix("/draft") == true {
            let payload = #"{"title":"原题","category":"待归类","unresolved":[],"markdown":"---\ntitle: 原题\n---\n# 原题\n\n原正文","target_path":""}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        let payload = try JSONSerialization.jsonObject(with: requestBodyData(request)) as? [String: Any]
        try expect(payload?["body"] as? String == "# 新题\n\n人工修正", "正文修改必须随确认提交")
        try expect(payload?["category"] as? String == "学习", "必须提交用户选择的目录")
        return (response(for: request), [Data(#"{"id":"draft","status":"succeeded"}"#.utf8)])
    }
    await state.loadDraft(job)
    try expect(state.draftEdits[job.id]?.body == "# 原题\n\n原正文", "编辑正文不得包含系统属性")
    state.draftEdits[job.id]?.body = "# 新题\n\n人工修正"
    await state.loadDraft(job)
    try expect(state.draftEdits[job.id]?.body == "# 新题\n\n人工修正", "重新加载不能覆盖人工修改")
    await state.commitDraft(job, title: "新题", category: "学习")
    try expect(state.draftEdits[job.id] == nil && state.committingJobIDs.isEmpty, "成功后清理草稿编辑状态")
}

@MainActor
func testWorkspaceSyncUsesEnvelopeWithoutHealthRequest() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-workspace-sync-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = makeClient()
    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("workspace_sync 不得再请求 /api/settings/status")
    }
    let state = isolatedAppState(root: root, client: client)
    state.health = readyHealthStatus()
    await state.applyStreamEvent(JobEventEnvelope(
        type: "workspace_sync",
        vaultSync: VaultSyncStatus(
            state: "idle",
            noteCount: 9,
            lastSyncAt: "now",
            lastError: "",
            changes: 2,
            directorySyncAt: "dir",
            indexSyncAt: "idx"
        ),
        revision: 8
    ))
    try expect(state.health?.vaultSync.noteCount == 9, "workspace_sync 必须写入 envelope 里的 vault_sync")
    try expect(state.health?.ready == true, "只更新同步状态时不得丢掉已有就绪字段")
}

@MainActor
func testSubmitDiscardsResultAfterSessionEpochChange() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-session-epoch-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = makeClient()
    let state = isolatedAppState(root: root, client: client)
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.input = "https://v.douyin.com/epoch/"
    MockURLProtocol.handler = { request in
        let started = DispatchSemaphore(value: 0)
        Task { @MainActor in
            state.handleUnexpectedBackendStop()
            started.signal()
        }
        guard started.wait(timeout: .now() + 2) == .success else {
            throw ContractFailure.failed("会话失效未执行")
        }
        let payload = #"{"jobs":[{"id":"stale-session","status":"queued"}],"skipped":[],"failed":[]}"#
        return (response(for: request, status: 202), [Data(payload.utf8)])
    }
    await state.submit()
    try expect(!state.jobs.contains(where: { $0.id == "stale-session" }), "sessionEpoch 变化后不得 upsert 在途提交")
    try expect(state.input == "https://v.douyin.com/epoch/", "被丢弃的提交不得改写输入")
}

@MainActor
func testStaleSessionDropsWarningAcknowledgementAndReveal() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-stale-ack-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = makeClient()
    let state = isolatedAppState(root: root, client: client)
    state.health = readyHealthStatus()
    let job = Job(id: "old-workspace", status: .succeeded)
    func invalidatingHandler(status: Int, payload: String) -> @Sendable (URLRequest) throws -> (HTTPURLResponse, [Data]) {
        { request in
            let switched = DispatchSemaphore(value: 0)
            Task { @MainActor in
                // Stands in for switching workspace while the request is in flight.
                state.invalidateSession()
                switched.signal()
            }
            guard switched.wait(timeout: .now() + 2) == .success else {
                throw ContractFailure.failed("会话失效未执行")
            }
            return (response(for: request, status: status), [Data(payload.utf8)])
        }
    }

    MockURLProtocol.handler = invalidatingHandler(status: 200, payload: #"{"id":"old-workspace","status":"succeeded"}"#)
    await state.acknowledgeWarnings(job)
    try expect(state.jobs.isEmpty, "旧会话的人工核对回包不得插入新工作区列表")
    try expect(state.jobFeedback[job.id] == nil, "旧会话的人工核对不得留下反馈")

    MockURLProtocol.handler = invalidatingHandler(status: 500, payload: #"{"detail":"旧服务错误"}"#)
    await state.acknowledgeWarnings(job)
    try expect(state.jobFeedback[job.id] == nil, "旧会话的人工核对错误必须丢弃")
    await state.reveal(job)
    try expect(state.jobFeedback[job.id] == nil, "旧会话的打开笔记错误必须丢弃")
}

@MainActor
func testDiscardDraftIsBlockedWhileCommitting() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-discard-lock-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = makeClient()
    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("commit 在途时放弃不得发请求")
    }
    let state = isolatedAppState(root: root, client: client)
    state.health = readyHealthStatus()
    let job = Job(id: "draft", status: .awaitingConfirmation)
    state.committingJobIDs.insert(job.id)
    await state.discardDraft(job)
    try expect(state.jobFeedback[job.id]?.isError == true, "放弃与写入冲突时必须给出反馈")
    try expect(state.jobs.isEmpty, "冲突的放弃不得改任务列表")
}

@MainActor
func testRefreshDoesNotRequestHealth() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-refresh-health-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = makeClient()
    MockURLProtocol.handler = { request in
        try expect(request.url?.path == "/api/jobs", "refresh 默认不得请求 health")
        return (response(for: request), [Data(#"{"jobs":[],"revision":0}"#.utf8)])
    }
    let state = isolatedAppState(root: root, client: client)
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    await state.refresh()
    try expect(state.health?.ready == true, "refresh 不得因为没打 health 而丢掉已有状态")
}

#if TIDEMARK_DEPENDENCY_TESTS
@MainActor
func testLingeringWorkerIsNotReusedOnStart() async throws {
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    let client = makeClient()
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:55555")!,
        sessionToken: String(repeating: "t", count: 64),
        startupProofSecret: String(repeating: "p", count: 64)
    )
    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("停止失败后不得请求旧 worker health 或新端口")
    }
    defer { MockURLProtocol.handler = nil }
    let backend = BackendService(api: client, logsDirectory: FileManager.default.temporaryDirectory.appending(path: "tidemark-unused-logs-\(UUID().uuidString)"))
    backend.adoptOwnedProcessForTests(child)
    backend.testsShouldFailStop = true
    await backend.stopOwnedService()
    try expect(backend.ownership == .owned, "停不掉时不得谎报 ownership=.none")
    try expect(backend.lastStopFailed, "停止失败必须留下标记")
    try expect(child.isRunning, "测试假进程必须仍在运行")
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-linger-start-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: root) }
    do {
        _ = try await backend.start(configuration: dummyLaunchConfiguration(root: root))
        throw ContractFailure.failed("停止失败后 start 不得把旧 worker 当成新启动成功")
    } catch let error as ContractFailure {
        throw error
    } catch {
        try expect(
            error.localizedDescription.contains("未能停止"),
            "start 必须拒绝复用未停掉的旧 worker，实际：\(error.localizedDescription)"
        )
    }
    try expect(backend.ownership == .owned, "拒绝复用后仍应记住旧进程")
    try expect(child.isRunning, "拒绝复用不得去杀测试假进程")
}

@MainActor
func testRestoringFallbackDirectoryRestoresHealthOfOwnedWorker() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-restore-fallback-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let vault = try makeUsableVault(in: root, name: "vault")
    let secret = String(repeating: "p", count: 64)
    let client = makeClient()
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:55557")!,
        sessionToken: String(repeating: "t", count: 64),
        startupProofSecret: secret
    )
    let state = isolatedAppState(root: root, client: client)
    let healthStatus = LockedStatusCode(200)
    let switchesDuringHealth = LockedStatusCode(0)
    let newSessionIssue = SetupIssue.vaultUnavailable(workspace: "新工作区", reason: "所选目录不存在或不可访问")
    MockURLProtocol.handler = { request in
        if request.url?.path == "/api/workspace/reconcile" {
            let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":"","changes":0}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        try expect(request.url?.path == "/api/settings/status", "恢复后只应补一次 health")
        if switchesDuringHealth.value == 1 {
            let switched = DispatchSemaphore(value: 0)
            Task { @MainActor in
                // Stands in for switching to a workspace that has its own blocking issue.
                state.invalidateSession()
                state.setupIssue = newSessionIssue
                switched.signal()
            }
            guard switched.wait(timeout: .now() + 2) == .success else {
                throw ContractFailure.failed("会话失效未执行")
            }
        }
        let status = healthStatus.value
        guard status == 200 else { return (response(for: request, status: status), [Data(#"{"detail":"x"}"#.utf8)]) }
        let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value ?? ""
        let proof = HMAC<SHA256>.authenticationCode(for: Data(challenge.utf8), using: SymmetricKey(data: Data(secret.utf8)))
            .map { String(format: "%02x", $0) }.joined()
        return (response(for: request), [settingsStatusJSON(startupProof: proof)])
    }
    state.activeWorkspace = sampleProfile(name: "工作区", vaultPath: vault.path)
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)

    try manager.removeItem(at: vault.appending(path: "待归类"))
    _ = await state.reconcileActiveWorkspace(force: true)
    try expect(state.setupIssue == .fallbackMissing(workspace: "工作区", path: "待归类") && !state.canSubmit, "删除待归类后必须阻塞提交")
    await state.restoreFallbackDirectory()
    try expect(state.setupIssue == nil, "恢复目录后必须清除阻塞提示")
    try expect(state.health?.ready == true && state.canSubmit, "恢复目录后必须重新取得 health，开工不得一直禁用")

    try manager.removeItem(at: vault.appending(path: "待归类"))
    _ = await state.reconcileActiveWorkspace(force: true)
    healthStatus.value = 500
    await state.restoreFallbackDirectory()
    guard case .backendFailed = state.setupIssue else {
        throw ContractFailure.failed("恢复后 health 失败必须留下可重试的提示，实际：\(String(describing: state.setupIssue))")
    }
    try expect(!state.canSubmit, "health 失败时不得允许提交")

    try manager.removeItem(at: vault.appending(path: "待归类"))
    _ = await state.reconcileActiveWorkspace(force: true)
    healthStatus.value = 200
    switchesDuringHealth.value = 1
    await state.restoreFallbackDirectory()
    try expect(state.setupIssue == newSessionIssue, "会话已过期的恢复不得清掉新会话自己的阻塞提示")
}

@MainActor
func testSwitchWorkspaceDoesNotAdoptUnstoppableWorker() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-linger-switch-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let firstVault = try makeUsableVault(in: root, name: "vault-a")
    let secondVault = try makeUsableVault(in: root, name: "vault-b")
    let client = makeClient()
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:55556")!,
        sessionToken: String(repeating: "t", count: 64),
        startupProofSecret: String(repeating: "p", count: 64)
    )
    let requests = CapturedJSONObjects()
    MockURLProtocol.handler = { request in
        requests.append(["path": request.url?.path ?? ""], to: "requests")
        if request.url?.path == "/api/workspace/reconcile" {
            let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"},{"path":"only-A","parent_path":"","description":""}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":"","changes":0}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        return (response(for: request), [Data(#"{"id":"draft-A","status":"succeeded"}"#.utf8)])
    }
    let state = isolatedAppState(root: root, client: client)
    let first = sampleProfile(name: "工作区A", vaultPath: firstVault.path)
    let second = sampleProfile(name: "工作区B", vaultPath: secondVault.path)
    try state.workspaceStore.save(first)
    try state.workspaceStore.save(second)
    try state.workspaceStore.activate(first)
    try FileCredentialStore(manager: manager, root: root.appending(path: "credentials")).save(
        StoredCredentials(apiKey: "sk-test-existing-000000000000")
    )
    state.activeWorkspace = first
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    let draft = Job(id: "draft-A", status: .awaitingConfirmation)
    let failed = Job(id: "failed-A", status: .failed)
    let stored = Job(id: "stored-A", status: .succeeded, finalPath: firstVault.appending(path: "待归类/a.md").path)
    state.jobs = [draft, failed, stored]
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)
    state.backend.testsShouldFailStop = true
    await state.switchWorkspace(second)
    try expect(state.health == nil, "停止失败后不得保留或写回旧 health")
    guard case .backendFailed(let detail) = state.setupIssue else {
        throw ContractFailure.failed("切换工作区必须变成 backendFailed，实际：\(String(describing: state.setupIssue))")
    }
    try expect(detail.contains("未能停止"), "失败原因必须是未能停止，实际：\(detail)")
    try expect(state.backend.ownership == .owned, "旧 worker 仍在时不得改成 none")
    try expect(child.isRunning, "假进程必须仍在运行")
    try expect(state.activeWorkspace?.id == first.id, "旧 worker 未停时不得激活新工作区")
    let storedActiveID = try state.workspaceStore.activeProfile()?.id
    try expect(storedActiveID == first.id, "旧 worker 未停时不得改写活动工作区指针")
    let storedSecond = try state.workspaceStore.loadProfiles().first { $0.id == second.id }
    try expect(storedSecond?.categories.map(\.path) == ["待归类"], "不得把旧 worker 的分类写进新工作区")
    try expect(requests.items(named: "requests").isEmpty, "停止失败后不得向旧 worker 对账或发任何请求")

    await state.commitDraft(draft, title: "题", category: "待归类")
    await state.retry(failed)
    await state.move(stored, category: "待归类", createNew: false)
    await state.performConfirmation(.delete(failed))
    try expect(requests.items(named: "requests").isEmpty, "停止失败后不得向旧 worker 保存、重试、移动或删除任务")
    try expect(state.jobs.map(\.id) == ["draft-A", "failed-A", "stored-A"], "被阻止的操作不得改动任务列表")
}

@MainActor
func testOnboardingDoesNotSaveNewProfileWhileOldWorkerRuns() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-linger-onboard-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let firstVault = try makeUsableVault(in: root, name: "vault-a")
    let secondVault = try makeUsableVault(in: root, name: "vault-b")
    let client = try await ownedTestClient()
    MockURLProtocol.handler = { request in
        throw ContractFailure.failed("停止失败后不得请求旧 worker：\(request.url?.path ?? "")")
    }
    let state = isolatedAppState(root: root, client: client)
    let first = sampleProfile(name: "工作区A", vaultPath: firstVault.path)
    try state.workspaceStore.save(first)
    state.activeWorkspace = first
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.dependencies = readyDependencies()
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)
    state.backend.testsShouldFailStop = true

    for adding in [true, false] {
        if adding { state.beginAddingWorkspace() } else { state.repairActiveWorkspace() }
        await state.inspectVault(secondVault)
        let completed = await state.completeOnboarding(
            name: "工作区B",
            apiKey: "sk-test-existing-000000000000",
            selectedCategoryPaths: nil,
            fallbackPath: "待归类",
            vaultIndexEnabled: false,
            cloudContextEnabled: false
        )
        try expect(!completed, "旧 worker 未停时不得完成\(adding ? "添加" : "修复")工作区")
        try expect(state.activeWorkspace?.id == first.id && state.activeWorkspace?.vaultPath == firstVault.path, "旧 worker 未停时活动工作区必须保持原样")
        let profiles = try state.workspaceStore.loadProfiles()
        try expect(profiles.count == 1 && profiles.first?.vaultPath == firstVault.path, "旧 worker 未停时不得保存新工作区或改写 Vault")
        try expect(state.setupIssue == .backendFailed(BackendService.lingeringProcessMessage), "必须留下未能停止的阻塞状态")
        try expect(!state.canChangeJobs, "旧 worker 未停时不得允许任务变更")
    }
    try expect(child.isRunning, "测试假进程必须仍在运行")
}

/// Longest time the main actor went without running while `work` ran.
@MainActor
private func longestMainActorStall(during work: @escaping @MainActor () async -> Void) async -> Duration {
    final class Flag { var done = false }
    let flag = Flag()
    let clock = ContinuousClock()
    let task = Task { @MainActor in
        await work()
        flag.done = true
    }
    var last = clock.now
    var longest = Duration.zero
    while !flag.done {
        await Task.yield()
        let now = clock.now
        longest = max(longest, now - last)
        last = now
    }
    await task.value
    return longest
}

private func makeLargeVault(in root: URL) throws -> URL {
    let vault = try makeUsableVault(in: root, name: "large-vault")
    for folder in 0..<60 {
        let directory = vault.appending(path: "分类\(folder)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        for note in 0..<100 {
            try Data().write(to: directory.appending(path: "笔记\(note).md"))
        }
    }
    return vault
}

@MainActor
func testLargeVaultScansDoNotBlockTheMainActor() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-large-vault-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let vault = try makeLargeVault(in: root)
    let clock = ContinuousClock()
    let started = clock.now
    _ = VaultInspector.inspect(vault)
    _ = VaultInspector.markdownSnapshot(in: vault)
    // The slower of the two scans would block the main actor at least this long.
    let scan = (clock.now - started) / 2
    let client = try await ownedTestClient()
    MockURLProtocol.handler = { request in
        throw ContractFailure.failed("扫描测试不得请求 worker：\(request.url?.path ?? "")")
    }
    let state = isolatedAppState(root: root, client: client)
    state.dependencies = readyDependencies()

    let inspecting = await longestMainActorStall { await state.inspectVault(vault) }
    try expect(state.vaultInspection?.candidateCategories.count == 61, "后台检查的结果仍须写回")
    try expect(inspecting < scan / 2, "选择 Vault 时不得在主线程遍历目录：主线程停顿 \(inspecting)，扫描约 \(scan)")

    let profile = sampleProfile(name: "大工作区", vaultPath: vault.path)
    try state.workspaceStore.save(profile)
    state.activeWorkspace = profile
    var indexed = false
    let enabling = await longestMainActorStall {
        indexed = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: false)
    }
    try expect(indexed && state.activeWorkspace?.markdownSnapshot.count == 6_000, "首次开启索引仍须记录全部 Markdown 快照")
    try expect(enabling < scan / 2, "首次开启索引时不得在主线程遍历 Markdown：主线程停顿 \(enabling)，扫描约 \(scan)")

    // A worker that will not stop ends onboarding right after the snapshot,
    // before anything is saved or launched.
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)
    state.backend.testsShouldFailStop = true
    state.repairActiveWorkspace()
    await state.inspectVault(vault)
    let onboarding = await longestMainActorStall {
        _ = await state.completeOnboarding(
            name: "大工作区",
            apiKey: "sk-test-existing-000000000000",
            selectedCategoryPaths: nil,
            fallbackPath: "待归类",
            vaultIndexEnabled: true,
            cloudContextEnabled: false
        )
    }
    try expect(state.setupIssue == .backendFailed(BackendService.lingeringProcessMessage), "测试须走到快照之后的停止步骤")
    try expect(onboarding < scan / 2, "完成设置时不得在主线程遍历 Markdown：主线程停顿 \(onboarding)，扫描约 \(scan)")
}

@MainActor
func testLateVaultInspectionDoesNotReplaceANewerOne() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-late-inspection-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let large = try makeLargeVault(in: root)
    let small = try makeUsableVault(in: root, name: "small-vault")
    let state = isolatedAppState(root: root)

    func started(_ inspection: @escaping @MainActor () async -> Void) async -> Task<Void, Never> {
        let before = state.vaultInspectionRevision
        let task = Task { await inspection() }
        while state.vaultInspectionRevision == before { await Task.yield() }
        return task
    }
    let slow = await started { await state.inspectVault(large) }
    await state.inspectVault(small)
    await slow.value
    try expect(state.vaultInspection?.selectedURL.path == small.standardizedFileURL.path, "较早发起、较晚完成的检查不得覆盖较新的选择")

    let abandoned = await started { await state.inspectVault(large) }
    state.beginAddingWorkspace()
    await abandoned.value
    try expect(state.vaultInspection == nil, "换到新流程后，迟到的检查结果不得写回")
}

/// A full launch against a fake worker: the real `BackendService` spawns it,
/// hands over the bootstrap and checks the startup proof, with logs in a
/// temporary directory. The worker dies while the launch waits for the
/// workspace reconcile; that launch must not reopen the workbench.
@MainActor
func testWorkerDyingDuringLaunchReconcileKeepsTheFailure() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-launch-race-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    let overridden = ["TIDEMARK_BACKEND_ROOT", "TIDEMARK_PYTHON"]
    let saved = overridden.map { ProcessInfo.processInfo.environment[$0] }
    let backendRoot = root.appending(path: "backend")
    let pidFile = root.appending(path: "worker.pid")
    let secretFile = root.appending(path: "proof-secret")
    defer {
        if let pid = (try? String(contentsOf: pidFile, encoding: .utf8)).flatMap({ pid_t($0) }) {
            _ = Darwin.kill(-pid, SIGKILL)
        }
        for (name, value) in zip(overridden, saved) {
            if let value { setenv(name, value, 1) } else { unsetenv(name) }
        }
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let vault = try makeUsableVault(in: root, name: "vault")
    try manager.createDirectory(at: backendRoot.appending(path: ".venv/bin"), withIntermediateDirectories: true)
    try Data().write(to: backendRoot.appending(path: "run.py"))
    let python = backendRoot.appending(path: ".venv/bin/python")
    try Data("""
    #!/bin/sh
    exec /usr/bin/python3 -c '
    import json, os, sys, time
    try:
        os.setsid()
    except OSError:
        if os.getpgrp() != os.getpid():
            raise
    secret = json.loads(sys.stdin.readline())["startup_proof_secret"]
    for name, value in (("worker.pid", str(os.getpid())), ("proof-secret", secret)):
        path = os.path.join(sys.argv[1], name)
        with open(path + ".tmp", "w") as handle:
            handle.write(value)
        os.rename(path + ".tmp", path)
    time.sleep(60)
    ' "\(root.path)"

    """.utf8).write(to: python)
    try manager.setAttributes([.posixPermissions: 0o755], ofItemAtPath: python.path)
    setenv("TIDEMARK_BACKEND_ROOT", backendRoot.path, 1)
    unsetenv("TIDEMARK_PYTHON")

    @Sendable func waitForFile(_ url: URL) -> String? {
        let deadline = Date().addingTimeInterval(10)
        while Date() < deadline {
            if let text = try? String(contentsOf: url, encoding: .utf8) { return text }
            Thread.sleep(forTimeInterval: 0.02)
        }
        return nil
    }
    let stopped = DispatchSemaphore(value: 0)
    let requests = LockedFields()
    MockURLProtocol.handler = { request in
        let path = request.url?.path ?? ""
        requests.value[path] = ((requests.value[path] as? Int) ?? 0) + 1
        switch path {
        case "/api/settings/status":
            guard let secret = waitForFile(secretFile) else { throw ContractFailure.failed("假 worker 未收到启动参数") }
            let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "challenge" })?.value ?? ""
            let proof = HMAC<SHA256>.authenticationCode(for: Data(challenge.utf8), using: SymmetricKey(data: Data(secret.utf8)))
                .map { String(format: "%02x", $0) }.joined()
            return (response(for: request), [settingsStatusJSON(startupProof: proof)])
        case "/api/workspace/reconcile":
            guard let pid = waitForFile(pidFile).flatMap({ pid_t($0) }) else { throw ContractFailure.failed("假 worker 没有记录 pid") }
            _ = Darwin.kill(-pid, SIGKILL)
            guard stopped.wait(timeout: .now() + 10) == .success else { throw ContractFailure.failed("App 未察觉 worker 退出") }
            let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":"","changes":0}"#
            return (response(for: request), [Data(payload.utf8)])
        case "/api/jobs":
            return (response(for: request), [Data(#"{"jobs":[],"revision":0}"#.utf8)])
        case "/api/events":
            return (response(for: request), [])
        default:
            throw ContractFailure.failed("意外请求：\(path)")
        }
    }
    let state = isolatedAppState(root: root)
    let profile = sampleProfile(name: "工作区", vaultPath: vault.path)
    try state.workspaceStore.save(profile)
    try state.credentialStore.save(StoredCredentials(apiKey: "sk-test-0123456789abcdef0123"))
    state.activeWorkspace = profile
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    state.backend.onUnexpectedStop = { [weak state] in
        state?.handleUnexpectedBackendStop()
        stopped.signal()
    }

    let launched = await state.launchBackend()
    defer { state.invalidateSession() }
    try expect(
        manager.fileExists(atPath: root.appending(path: "logs/\(profile.id.uuidString.lowercased()).log").path),
        "启动日志必须写进注入的日志目录"
    )
    try expect((requests.value["/api/workspace/reconcile"] as? Int) == 1, "测试须走到启动后的工作区对账，实际：\(String(describing: state.setupIssue))")
    try expect(!launched, "worker 在对账期间退出后，这次启动不得报告成功")
    try expect(state.setupIssue == .backendFailed("后台服务意外退出"), "迟到的启动续程不得清掉 worker 退出的提示，实际：\(String(describing: state.setupIssue))")
    try expect(state.health == nil && !state.canSubmit, "worker 已退出时不得显示可提交")
    try expect(state.eventTask == nil, "已失效的启动不得为旧会话开事件流")
    try expect(requests.value["/api/jobs"] == nil, "已失效的启动不得再向旧会话拉任务")
}

@MainActor
func testVaultContextRevocationSurvivesInFlightReconciliation() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-context-race-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let vault = try makeUsableVault(in: root, name: "vault")
    let client = try await ownedTestClient()
    let gate = HeldRequestGate()
    let reconcileStatus = LockedStatusCode(200)
    MockURLProtocol.handler = { request in
        try expect(request.url?.path == "/api/workspace/reconcile", "只应请求工作区对账：\(request.url?.path ?? "")")
        gate.hold()
        let status = reconcileStatus.value
        guard status == 200 else { return (response(for: request, status: status), [Data(#"{"detail":"x"}"#.utf8)]) }
        let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":"","changes":0}"#
        return (response(for: request), [Data(payload.utf8)])
    }
    let state = isolatedAppState(root: root, client: client)
    var profile = sampleProfile(vaultPath: vault.path)
    profile.vaultIndexEnabled = true
    profile.cloudContextEnabled = true
    profile.metadataContextEnabled = true
    try state.workspaceStore.save(profile)
    state.activeWorkspace = profile
    state.startupPhase = .ready
    state.dependencies = readyDependencies()
    // No saved credential: the relaunch stops at the credential check instead of spawning a worker.
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)

    for status in [200, 500] {
        reconcileStatus.value = status
        let reconciling = Task { await state.reconcileActiveWorkspace(force: true) }
        try await gate.waitUntilHeld()
        let revoked = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: false)
        try expect(revoked, "撤销正文摘录必须成功")
        gate.release()
        _ = await reconciling.value
        try expect(state.activeWorkspace?.cloudContextEnabled == false, "对账（\(status)）不得用旧 profile 恢复已撤销的正文授权")
        let stored = try state.workspaceStore.activeProfile()
        try expect(stored?.cloudContextEnabled == false, "对账（\(status)）不得把旧授权写回磁盘")
        _ = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: true)
        try expect(state.activeWorkspace?.cloudContextEnabled == true, "下一轮前应重新授权")
    }
}

@MainActor
func testWorkspaceSwitchBlocksSubmitBeforeStoppingOldWorker() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-switch-submit-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let firstVault = try makeUsableVault(in: root, name: "vault-a")
    let secondVault = try makeUsableVault(in: root, name: "vault-b")
    let client = try await ownedTestClient()
    let gate = HeldRequestGate()
    let paths = CapturedJSONObjects()
    MockURLProtocol.handler = { request in
        paths.append(["path": request.url?.path ?? ""], to: "paths")
        try expect(request.url?.path == "/api/workspace/reconcile", "只应请求旧 worker 的对账：\(request.url?.path ?? "")")
        gate.hold()
        let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":"","changes":0}"#
        return (response(for: request), [Data(payload.utf8)])
    }
    let state = isolatedAppState(root: root, client: client)
    let first = sampleProfile(name: "工作区A", vaultPath: firstVault.path)
    let second = sampleProfile(name: "工作区B", vaultPath: secondVault.path)
    try state.workspaceStore.save(first)
    try state.workspaceStore.save(second)
    state.activeWorkspace = first
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.dependencies = readyDependencies()
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)

    let reconciling = Task { await state.reconcileActiveWorkspace(force: true) }
    try await gate.waitUntilHeld()
    try expect(state.canSubmit, "切换前应可提交")
    let switching = Task { await state.switchWorkspace(second) }
    let deadline = ContinuousClock.now.advanced(by: .seconds(2))
    while state.canSubmit, ContinuousClock.now < deadline { await Task.yield() }
    try expect(!state.canSubmit, "切换工作区等待期间不得提交到即将停止的旧 worker")
    await state.retry(Job(id: "a-job", status: .failed))
    await state.performConfirmation(.delete(Job(id: "a-job", status: .failed)))
    try expect(state.banner == nil && state.jobFeedback.isEmpty, "切换期间的任务变更必须在入口被阻止，而不是发出后失败")
    gate.release()
    _ = await reconciling.value
    await switching.value
    try expect(!state.canSubmit, "新 worker 未就绪时不得恢复可提交")
    try expect(paths.items(named: "paths").allSatisfy { $0["path"] as? String == "/api/workspace/reconcile" }, "切换期间不得向旧 worker 发任务变更")

    // Saving settings that need a restart stops the worker the same way.
    state.activeWorkspace = first
    state.startupPhase = .ready
    state.setupIssue = nil
    state.health = readyHealthStatus()
    state.credentialConfigured = true
    let restarted = try runningSleepProcess()
    defer { terminateTestProcess(restarted) }
    state.backend.adoptOwnedProcessForTests(restarted)
    let restarting = Task { await state.retryStartup() }
    let stopDeadline = ContinuousClock.now.advanced(by: .seconds(2))
    while !state.backend.isStopping, ContinuousClock.now < stopDeadline { await Task.yield() }
    try expect(state.backend.isStopping, "重启应先停止旧 worker")
    try expect(!state.canSubmit, "重启停止旧 worker 期间不得提交")
    await restarting.value
}

@MainActor
func testLateSettingReplyFromReplacedWorkerIsDropped() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-late-setting-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = try await ownedTestClient()
    let gate = HeldRequestGate()
    MockURLProtocol.handler = { request in
        gate.hold()
        return (response(for: request), [Data("{}".utf8)])
    }
    let defaults = InMemoryPreferences()
    let state = AppState(
        api: client,
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)
    let updates: [(String, @MainActor () async -> Void)] = [
        ("download method", { _ = await state.updateDownloadMethod(.anonymousBrowser) }),
        ("download fallback", { _ = await state.updateDownloadFallbackEnabled(!state.downloadFallbackEnabled) }),
        ("note evidence", { _ = await state.updateNoteEvidenceEnabled(!state.noteEvidenceEnabled) }),
    ]
    let method = state.downloadMethod
    let fallback = state.downloadFallbackEnabled
    let evidence = state.noteEvidenceEnabled
    for (name, update) in updates {
        let updating = Task { await update() }
        try await gate.waitUntilHeld()
        // Stands in for a workspace switch or restart replacing the worker.
        state.invalidateSession()
        gate.release()
        await updating.value
        try expect(
            state.downloadMethod == method && state.downloadFallbackEnabled == fallback && state.noteEvidenceEnabled == evidence,
            "旧 worker 的迟到回包不得改动界面设置：\(name)"
        )
    }
    try expect(defaults.object(forKey: DownloadMethod.storageKey) == nil, "旧 worker 的迟到回包不得写入下载方式")
    try expect(defaults.object(forKey: DownloadFallback.storageKey) == nil, "旧 worker 的迟到回包不得写入下载后备")
    try expect(defaults.object(forKey: NoteEvidenceOutput.storageKey) == nil, "旧 worker 的迟到回包不得写入核实材料开关")

    let applied = Task { await state.updateNoteEvidenceEnabled(!evidence) }
    try await gate.waitUntilHeld()
    gate.release()
    let accepted = await applied.value
    try expect(accepted, "同一会话的回包应报告已应用")
    try expect(state.noteEvidenceEnabled == !evidence, "同一会话的回包仍须应用")
}

@MainActor
func testReversedSettingWhilePendingIsNotReportedAsApplied() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-reversed-setting-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = try await ownedTestClient()
    let gate = HeldRequestGate()
    let bodies = CapturedJSONObjects()
    MockURLProtocol.handler = { request in
        bodies.append((try? JSONSerialization.jsonObject(with: requestBodyData(request))) as? [String: Any] ?? [:], to: "bodies")
        gate.hold()
        return (response(for: request), [Data("{}".utf8)])
    }
    let defaults = InMemoryPreferences()
    let state = AppState(
        api: client,
        workspaceStore: WorkspaceStore(root: root.appending(path: "workspace")),
        credentialStore: FileCredentialStore(manager: manager, root: root.appending(path: "credentials")),
        defaults: defaults,
        logsDirectory: root.appending(path: "logs")
    )
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)
    try expect(state.noteEvidenceEnabled, "核实材料默认开启")

    let turningOff = Task { await state.updateNoteEvidenceEnabled(false) }
    try await gate.waitUntilHeld()
    try expect(state.pendingSettings == [.noteEvidence], "请求处理中必须把该设置标为待定，供界面禁用")
    let reversed = await state.updateNoteEvidenceEnabled(true)
    try expect(!reversed, "待定期间的反向选择不得因与未确认的旧值相同而报告成功")

    // Another setting is not held up by the pending one.
    let fallback = Task { await state.updateDownloadFallbackEnabled(false) }
    let deadline = ContinuousClock.now.advanced(by: .seconds(2))
    while !state.pendingSettings.contains(.downloadFallback), ContinuousClock.now < deadline { await Task.yield() }
    try expect(state.pendingSettings == [.noteEvidence, .downloadFallback], "另一项设置不得被待定的设置拒绝")
    gate.release()
    try await gate.waitUntilHeld()
    gate.release()
    let turnedOff = await turningOff.value
    let fallbackApplied = await fallback.value
    try expect(turnedOff && fallbackApplied, "同一会话的请求应各自完成")
    try expect(bodies.items(named: "bodies").count == 2, "被拒绝的反向选择不得发请求")
    try expect(!state.noteEvidenceEnabled && defaults.object(forKey: NoteEvidenceOutput.storageKey) as? Bool == false,
               "界面与本地偏好必须等于 worker 实际确认的值")
    try expect(!state.downloadFallbackEnabled, "另一项设置应照常落实")
    try expect(state.pendingSettings.isEmpty, "回包后必须解除禁用")

    let turningOn = Task { await state.updateNoteEvidenceEnabled(true) }
    try await gate.waitUntilHeld()
    gate.release()
    let turnedOn = await turningOn.value
    try expect(turnedOn && state.noteEvidenceEnabled, "解除禁用后可以再次改回")
}

@MainActor
func testTrustedWorkerReportingMissingPrerequisiteGetsActionableIssue() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-prerequisite-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let vault = try makeUsableVault(in: root, name: "vault")
    let secret = String(repeating: "p", count: 64)
    let client = makeClient()
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:55559")!,
        sessionToken: String(repeating: "t", count: 64),
        startupProofSecret: secret
    )
    let reported = LockedFields()
    MockURLProtocol.handler = { request in
        switch request.url?.path {
        case "/api/workspace/reconcile":
            let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":"","changes":0}"#
            return (response(for: request), [Data(payload.utf8)])
        case "/api/settings/status":
            let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "challenge" })?.value ?? ""
            let proof = HMAC<SHA256>.authenticationCode(for: Data(challenge.utf8), using: SymmetricKey(data: Data(secret.utf8)))
                .map { String(format: "%02x", $0) }.joined()
            return (response(for: request), [settingsStatusJSON(startupProof: proof, fields: reported.value)])
        case "/api/jobs":
            return (response(for: request), [Data(#"{"jobs":[],"revision":0}"#.utf8)])
        default:
            throw ContractFailure.failed("意外请求：\(request.url?.path ?? "")")
        }
    }
    let state = isolatedAppState(root: root, client: client)
    state.activeWorkspace = sampleProfile(name: "工作区", vaultPath: vault.path)
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)

    let cases: [([String: Any], SetupIssue)] = [
        (["vault_writable": false], .vaultUnavailable(workspace: "工作区", reason: "Vault 目录不可写")),
        (["runtime_available": false], .dependenciesMissing),
        (["skill_available": false], .backendFailed("后台服务缺少笔记规则文件，请重新安装 Tidemark。")),
    ]
    for (fields, issue) in cases {
        reported.value = fields
        try manager.removeItem(at: vault.appending(path: "待归类"))
        _ = await state.reconcileActiveWorkspace(force: true)
        await state.restoreFallbackDirectory()
        try expect(state.setupIssue == issue, "可信 worker 报告 \(fields.keys) 为 false 时必须给出可修复的提示，实际：\(String(describing: state.setupIssue))")
        try expect(state.health != nil && state.backend.ownership == .owned, "合法的 false 状态不得丢掉可信 worker")
        try expect(!state.canSubmit && !state.serviceAppearsReady, "前提不满足时不得提交或显示就绪")
    }
    reported.value = [:]
    try manager.removeItem(at: vault.appending(path: "待归类"))
    _ = await state.reconcileActiveWorkspace(force: true)
    await state.restoreFallbackDirectory()
    try expect(state.setupIssue == nil && state.canSubmit, "前提恢复后必须清除提示并允许提交")

    // The launch path: the worker answered the startup proof but lacks a prerequisite.
    var status = readyHealthStatus()
    status.runtimeAvailable = false
    state.health = status
    let launched = await state.openWorkbenchOnStartedWorker()
    state.invalidateSession()
    try expect(launched, "可信 worker 应被采用")
    try expect(state.setupIssue == .dependenciesMissing, "启动采用后仍须把缺失前提映射为提示，实际：\(String(describing: state.setupIssue))")
    try expect(state.startupPhase == .ready && state.health != nil && state.backend.ownership == .owned, "提示期间仍保留可信 worker")
    try expect(!state.canSubmit, "前提不满足时不得提交")
}
#endif

@MainActor
func testStaleSessionDropsDeleteSearchTestAndIndexRebuild() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-stale-delete-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let state = isolatedAppState(root: root, client: makeClient())
    var profile = sampleProfile(vaultPath: root.appending(path: "vault").path)
    profile.vaultIndexEnabled = true
    state.activeWorkspace = profile
    let job = Job(id: "old-job", title: "old-title", status: .failed)
    func invalidatingHandler(status: Int, payload: String) -> @Sendable (URLRequest) throws -> (HTTPURLResponse, [Data]) {
        { request in
            let switched = DispatchSemaphore(value: 0)
            Task { @MainActor in
                // Stands in for switching workspace while the request is in flight.
                state.invalidateSession()
                switched.signal()
            }
            guard switched.wait(timeout: .now() + 2) == .success else {
                throw ContractFailure.failed("会话失效未执行")
            }
            return (response(for: request, status: status), [Data(payload.utf8)])
        }
    }
    for (status, payload) in [(200, #"{"ok":true,"provider":"bailian","message":"old-worker-ok"}"#), (500, #"{"detail":"old-worker-error"}"#)] {
        state.health = readyHealthStatus()
        state.jobs = []
        state.banner = nil
        state.jobFeedback = [:]
        MockURLProtocol.handler = invalidatingHandler(status: status, payload: status == 200 ? "{}" : payload)
        await state.performConfirmation(.delete(job))
        try expect(state.banner == nil && state.jobFeedback.isEmpty, "旧会话的删除回包（\(status)）不得在新工作区留下横幅或反馈")

        state.jobs = [job]
        await state.performConfirmation(.delete(job))
        try expect(state.jobs.map(\.id) == ["old-job"], "旧会话的删除回包（\(status)）不得改动新工作区列表")
        try expect(state.banner == nil && state.jobFeedback.isEmpty, "旧会话的删除回包（\(status)）不得留下反馈")

        MockURLProtocol.handler = invalidatingHandler(status: status, payload: payload)
        let result = await state.testSearch(provider: .bailian)
        try expect(result == nil, "旧会话的搜索测试结果（\(status)）不得显示，实际：\(String(describing: result))")

        MockURLProtocol.handler = invalidatingHandler(status: status, payload: status == 200 ? "{}" : payload)
        await state.rebuildActiveVaultIndex()
        try expect(state.banner == nil, "旧会话的重建索引回包（\(status)）不得留下横幅，实际：\(state.banner?.message ?? "")")
    }
}

@MainActor
func testSubmitDoesNotForceWorkspaceReconcile() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-submit-reconcile-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let vault = try makeUsableVault(in: root, name: "vault")
    let client = makeClient()
    let captured = CapturedJSONObjects()
    MockURLProtocol.handler = { request in
        if request.url?.path == "/api/workspace/reconcile" {
            captured.append(["path": request.url?.path ?? ""], to: "reconcile")
            let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":"","changes":0}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        if request.httpMethod == "POST", request.url?.path == "/api/jobs" {
            let payload = #"{"jobs":[{"id":"new","status":"queued"}],"skipped":[],"failed":[]}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        throw ContractFailure.failed("提交后不应再打 health 或其他接口：\(request.url?.absoluteString ?? "")")
    }
    let state = isolatedAppState(root: root, client: client)
    let profile = sampleProfile(vaultPath: vault.path)
    try state.workspaceStore.save(profile)
    state.activeWorkspace = profile
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)
    let reconciled = await state.reconcileActiveWorkspace(force: true)
    try expect(reconciled, "前置对账必须成功以便清除需要标记")
    try expect(captured.items(named: "reconcile").count == 1, "前置对账应只打一次")
    state.input = "https://v.douyin.com/new/"
    await state.submit()
    try await Task.sleep(for: .milliseconds(250))
    try expect(captured.items(named: "reconcile").count == 1, "提交不得把本周期标记成需要再扫 Vault")
    try expect(state.jobs.contains(where: { $0.id == "new" }), "提交本身仍须创建任务")
}

@MainActor
func testMoveFeedbackReportsIndexSync() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-move-index-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let state = isolatedAppState(root: root, client: makeClient())
    state.health = readyHealthStatus()
    let job = Job(id: "moved", title: "笔记", status: .succeeded, finalPath: "/tmp/vault/旧/note.md")
    for needed in [true, false] {
        MockURLProtocol.handler = { request in
            let flag = needed ? "true" : "false"
            let payload = #"{"job":{"id":"moved","status":"succeeded","title":"笔记","final_path":"/tmp/vault/新/note.md"},"index_sync_needed":\#(flag)}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        state.banner = nil
        state.jobFeedback = [:]
        await state.move(job, category: "技术/笔记", createNew: false)
        let expected = needed ? "已移动，索引稍后同步" : "笔记已移动，内容保持不变"
        try expect(state.jobFeedback[job.id]?.message == expected, "移动反馈应为「\(expected)」，实际：\(state.jobFeedback[job.id]?.message ?? "无")")
        try expect(state.jobFeedback[job.id]?.isError == false, "移动成功不得标成错误")
        try expect(state.banner == nil, "移动结果必须挂在任务反馈上")
    }
}

@MainActor
func testOverlongDraftDoesNotRequestCommit() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-draft-limit-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let captured = CapturedHTTPRequest()
    let state = isolatedAppState(root: root, client: makeClient())
    state.health = readyHealthStatus()
    let job = Job(id: "draft", status: .awaitingConfirmation)
    var edits = DraftEdits(JobDraft(title: "题", category: "待归类", markdown: "正文", targetPath: ""))
    edits.body = String(repeating: "文", count: 200_001)
    state.draftEdits[job.id] = edits
    MockURLProtocol.handler = { request in
        captured.store(request)
        return (response(for: request), [Data(#"{"id":"draft","status":"succeeded"}"#.utf8)])
    }
    await state.commitDraft(job, title: "题", category: "待归类")
    try expect(captured.urlPath.isEmpty, "超过 200000 字的草稿不得发请求")
    try expect(
        state.jobFeedback[job.id]?.message == "草稿正文过长，最多 200000 个字符。",
        "超长草稿应直接说明上限，实际：\(state.jobFeedback[job.id]?.message ?? "无")"
    )
    try expect(state.draftEdits[job.id]?.body.count == 200_001, "被拒绝的正文必须留在编辑器里")
}

@MainActor
func testCombiningCharacterDraftCountsCodePoints() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-draft-scalars-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let captured = CapturedHTTPRequest()
    let state = isolatedAppState(root: root, client: makeClient())
    state.health = readyHealthStatus()
    let job = Job(id: "draft", status: .awaitingConfirmation)
    var edits = DraftEdits(JobDraft(title: "题", category: "待归类", markdown: "正文", targetPath: ""))
    // 100001 个字符簇、200002 个码点：Python 的 len 按码点计数。
    edits.body = String(repeating: "e\u{301}", count: 100_001)
    state.draftEdits[job.id] = edits
    MockURLProtocol.handler = { request in
        captured.store(request)
        return (response(for: request), [Data(#"{"id":"draft","status":"succeeded"}"#.utf8)])
    }
    await state.commitDraft(job, title: "题", category: "待归类")
    try expect(captured.urlPath.isEmpty, "码点超过 200000 的草稿不得发请求")
    try expect(
        state.jobFeedback[job.id]?.message == "草稿正文过长，最多 200000 个字符。",
        "码点超限应直接说明上限，实际：\(state.jobFeedback[job.id]?.message ?? "无")"
    )
}

@MainActor
func testAllFailedSubmissionKeepsInputAndListsEveryReason() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-submit-503-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let state = isolatedAppState(root: root, client: makeClient())
    state.startupPhase = .ready
    state.health = readyHealthStatus()
    let original = "请看 https://v.douyin.com/aaaa111/ 和 https://v.douyin.com/bbbb222/"
    state.input = original
    MockURLProtocol.handler = { request in
        let payload = """
        {"detail":"2 条链接提交失败，未创建新任务；首个错误：链接已失效。输入内容已保留，可再次提交。","jobs":[],"skipped":[],"failed":[{"url":"https://v.douyin.com/aaaa111/","reason":"链接已失效"},{"url":"https://v.douyin.com/bbbb222/","reason":"磁盘暂不可写"}]}
        """
        return (response(for: request, status: 503), [Data(payload.utf8)])
    }
    await state.submit()
    try expect(state.input == original, "全部失败时必须保留原文")
    try expect(state.jobs.isEmpty, "全部失败时不得插入任务")
    try expect(
        state.submissionFailures.map(\.url) == ["https://v.douyin.com/aaaa111/", "https://v.douyin.com/bbbb222/"],
        "每条失败链接都要留下"
    )
    try expect(
        state.submissionFailures.map(\.reason) == ["链接已失效", "磁盘暂不可写"],
        "每条失败链接都要有自己的原因，实际：\(state.submissionFailures.map(\.reason))"
    )
}

@MainActor
func testJobActionFailuresStayOnTheOriginatingJob() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-job-feedback-\(UUID().uuidString)")
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let state = isolatedAppState(root: root, client: makeClient())
    state.health = readyHealthStatus()
    let jobA = Job(id: "job-a", title: "任务甲", status: .failed)
    let jobB = Job(id: "job-b", title: "任务乙", status: .failed)
    state.jobs = [jobA, jobB]
    state.selectedJobID = jobB.id
    MockURLProtocol.handler = { request in
        (response(for: request, status: 409), [Data(#"{"detail":"任务正在处理，请稍后重试"}"#.utf8)])
    }
    func expectOnA(_ action: String) throws {
        try expect(state.selectedJobID == jobB.id, "\(action) 失败后不得改选中项")
        try expect(state.jobFeedback[jobA.id]?.isError == true, "\(action) 失败应记在任务甲")
        try expect(state.jobFeedback[jobA.id]?.message == "任务正在处理，请稍后重试", "\(action) 应显示该任务的失败原因")
        try expect(state.jobFeedback[jobB.id] == nil, "\(action) 的失败不得出现在任务乙")
        try expect(state.banner == nil, "\(action) 的失败不得进全局横幅")
    }
    state.jobFeedback = [:]
    state.banner = nil
    await state.retry(jobA)
    try expectOnA("重试")
    state.jobFeedback = [:]
    state.banner = nil
    await state.cancel(jobA)
    try expectOnA("取消")
    state.jobFeedback = [:]
    state.banner = nil
    await state.performConfirmation(.clean(jobA))
    try expectOnA("清理")
    state.jobFeedback = [:]
    state.banner = nil
    await state.acknowledgeWarnings(jobA)
    try expectOnA("核对")
    state.jobFeedback = [:]
    state.banner = nil
    await state.performConfirmation(.delete(jobA))
    try expectOnA("删除")
    state.jobs = [jobB]
    state.selectedJobID = jobB.id
    state.jobFeedback = [:]
    state.banner = nil
    await state.performConfirmation(.delete(jobA))
    try expect(state.jobFeedback[jobA.id] == nil, "列表里已经没有的任务不能只靠任务反馈")
    try expect(state.jobFeedback[jobB.id] == nil, "不可见任务的删除失败不得挂到当前任务")
    try expect(state.banner?.message.contains("任务甲") == true, "任务不可见时横幅必须带标题，实际：\(state.banner?.message ?? "无")")
    try expect(state.banner?.message.contains("任务正在处理，请稍后重试") == true, "不可见任务的横幅必须保留原因")
}

@MainActor
func testRepeatedFeedbackExpiresOnItsOwnTimer() async throws {
    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-feedback-timer-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    let jobID = "job"
    state.showFeedback(for: jobID, message: "同样的原因", isError: true, clearAfter: .milliseconds(100))
    let firstID = state.jobFeedback[jobID]?.id
    try await Task.sleep(for: .milliseconds(40))
    state.showFeedback(for: jobID, message: "同样的原因", isError: true, clearAfter: .milliseconds(800))
    let secondID = state.jobFeedback[jobID]?.id
    try expect(firstID != nil && secondID != nil && firstID != secondID, "两次相同文案必须是两条反馈")
    try await Task.sleep(for: .milliseconds(200))
    try expect(state.jobFeedback[jobID]?.id == secondID, "第一条计时不得清掉同文案的新反馈")
    try await Task.sleep(for: .milliseconds(900))
    try expect(state.jobFeedback[jobID] == nil, "第二条应在自己的计时结束后清除")
}

private final class LockedStatusCode: @unchecked Sendable {
    private let lock = NSLock()
    private var code: Int

    init(_ code: Int) { self.code = code }

    var value: Int {
        get { lock.lock(); defer { lock.unlock() }; return code }
        set { lock.lock(); code = newValue; lock.unlock() }
    }
}

private final class LockedFields: @unchecked Sendable {
    private let lock = NSLock()
    private var fields: [String: Any] = [:]

    var value: [String: Any] {
        get { lock.lock(); defer { lock.unlock() }; return fields }
        set { lock.lock(); fields = newValue; lock.unlock() }
    }
}

/// Holds each mocked request on the loader thread until the test releases it.
private final class HeldRequestGate: @unchecked Sendable {
    private let proceed = DispatchSemaphore(value: 0)
    private let lock = NSLock()
    private var held = 0

    func hold() {
        lock.lock()
        held += 1
        lock.unlock()
        proceed.wait()
    }

    /// Polls rather than blocks: the request is issued from the main actor.
    func waitUntilHeld() async throws {
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while ContinuousClock.now < deadline {
            if takeHeld() { return }
            try await Task.sleep(for: .milliseconds(5))
        }
        throw ContractFailure.failed("模拟请求未到达")
    }

    private func takeHeld() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard held > 0 else { return false }
        held -= 1
        return true
    }

    func release() { proceed.signal() }
}

private func ownedTestClient() async throws -> APIClient {
    let client = makeClient()
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:55558")!,
        sessionToken: String(repeating: "t", count: 64),
        startupProofSecret: String(repeating: "p", count: 64)
    )
    return client
}

private func runningSleepProcess() throws -> Process {
    let child = Process()
    child.executableURL = URL(filePath: "/bin/sleep")
    child.arguments = ["30"]
    try child.run()
    return child
}

private func terminateTestProcess(_ child: Process) {
    if child.isRunning {
        child.terminate()
        child.waitUntilExit()
    }
}

private func makeUsableVault(in root: URL, name: String) throws -> URL {
    let vault = root.appending(path: name)
    try FileManager.default.createDirectory(at: vault.appending(path: ".obsidian"), withIntermediateDirectories: true)
    try FileManager.default.createDirectory(at: vault.appending(path: "待归类"), withIntermediateDirectories: true)
    return vault
}

private func dummyLaunchConfiguration(root: URL) -> BackendLaunchConfiguration {
    BackendLaunchConfiguration(
        profile: sampleProfile(vaultPath: root.appending(path: "vault").path),
        dataDirectory: root.appending(path: "data"),
        manifestURL: root.appending(path: "workspace.json"),
        runtimeDirectory: root.appending(path: "runtime"),
        credentials: StoredCredentials(apiKey: "sk-test-0123456789abcdef0123"),
        downloadMethod: .ytDlp,
        downloadFallbackEnabled: true,
        noteEvidenceEnabled: true
    )
}

/// A drop of several items feeds every link in it at once, in order, and an
/// unreadable item does not turn the whole drop away.
@MainActor
func testDroppingSeveralItemsFeedsClawdEveryLink() async throws {
    let providers = [
        NSItemProvider(object: "https://v.douyin.com/one/" as NSString),
        NSItemProvider(object: URL(string: "https://v.douyin.com/two/")! as NSURL),
    ]
    var accepted = false
    let fed: String = await withCheckedContinuation { continuation in
        accepted = ClawdFeeding.accept(providers) { continuation.resume(returning: $0) }
    }
    try expect(accepted, "可读的拖放必须接受")
    try expect(
        DouyinInput.urls(in: fed).map(\.absoluteString) == ["https://v.douyin.com/one/", "https://v.douyin.com/two/"],
        "一次拖入多项必须按顺序全部喂进去，实际：\(fed)"
    )
    try expect(
        ClawdFeeding.accept([NSItemProvider(), NSItemProvider(object: "https://v.douyin.com/three/" as NSString)]) { _ in },
        "首项不可读时不得拒绝整次拖放"
    )
    try expect(!ClawdFeeding.accept([NSItemProvider()]) { _ in }, "全都不可读的拖放必须拒绝")
}

/// Links fed to Clawd wait with him, one per line, without duplicates
/// and at most 20; nothing reaches the network until 开工 submits them all.
@MainActor
func testFeedingClawdFillsTheTrayUntilStart() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-feed-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }

    let client = makeClient()
    MockURLProtocol.handler = { _ in throw ContractFailure.failed("喂食时不得发请求") }
    let state = isolatedAppState(root: root, client: client)
    state.startupPhase = .ready
    state.health = readyHealthStatus()

    try expect(!state.feed("一段没有链接的文字"), "没有链接的内容不应喂进去")
    try expect(state.fedLinks.isEmpty && state.banner?.message == "没有检测到有效的抖音链接。", "无链接时应说明原因")
    try expect(state.feed("看看这个 https://v.douyin.com/one/ 复制打开"), "分享文本里的链接应喂进去")
    try expect(state.feed("https://v.douyin.com/two/"), "可以接着喂第二条")
    try expect(state.feedings == 2, "每次喂成功都应让 Clawd 吃一口")
    try expect(!state.feed("再来 https://v.douyin.com/one/"), "重复链接不应再喂")
    try expect(state.banner?.message == "这些链接已经喂给 Clawd 了。", "重复喂时应说明原因")
    try expect(state.fedLinks == ["https://v.douyin.com/one/", "https://v.douyin.com/two/"], "应按喂的顺序只留链接：\(state.fedLinks)")
    let many = (1...19).map { "https://v.douyin.com/\($0)/" }.joined(separator: " ")
    try expect(!state.feed(many), "超过 20 条不应喂进去")
    try expect(state.fedLinks.count == 2, "被拒绝的一批不得部分留下")
    state.removeFedLink("https://v.douyin.com/two/")
    try expect(state.fedLinks == ["https://v.douyin.com/one/"], "应能把一条链接拿出来")
    try expect(state.feed("https://v.douyin.com/two/"), "拿出来的链接可以重新喂")
    state.clawdLaunching = true
    try expect(!state.feed("https://v.douyin.com/three/"), "送件动画途中不得往这一批里喂")
    try expect(state.fedLinks == ["https://v.douyin.com/one/", "https://v.douyin.com/two/"], "送件途中的喂食不得混进这一批")
    state.clawdLaunching = false

    let captured = CapturedHTTPRequest()
    MockURLProtocol.handler = { request in
        captured.store(request)
        let payload = #"{"jobs":[{"id":"a","status":"queued"},{"id":"b","status":"queued"}],"skipped":[],"failed":[]}"#
        return (response(for: request, status: 202), [Data(payload.utf8)])
    }
    await state.submit()
    try expect(captured.urlPath == "/api/jobs", "开工必须走提交接口")
    try expect(captured.jsonBody["text"] == "https://v.douyin.com/one/\nhttps://v.douyin.com/two/", "开工应一次提交喂的全部链接")
    try expect(state.fedLinks.isEmpty, "提交成功后 Clawd 嘴里的链接应清空")
    try expect(state.jobs.map(\.id).sorted() == ["a", "b"], "新任务必须进入列表")
}

// MARK: Session handoffs across awaits

/// Polls on the main actor until `condition` holds, so a test can act at the
/// exact await a real flow is suspended at.
@MainActor
private func waitUntil(_ message: String, _ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now.advanced(by: .seconds(10))
    while !condition() {
        if ContinuousClock.now >= deadline { throw ContractFailure.failed(message) }
        try await Task.sleep(for: .milliseconds(1))
    }
}

/// A health reply already on its way when a switch starts belongs to the
/// worker being left: it must not reopen submit, nor may anything be sent.
@MainActor
func testLateHealthDuringSwitchDoesNotReopenSubmit() async throws {
    let root = FileManager.default.temporaryDirectory
        .appending(path: "tidemark-switch-health-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let client = try await ownedTestClient()
    let state = isolatedAppState(root: root, client: client)
    let first = sampleProfile(name: "工作区A", vaultPath: try makeUsableVault(in: root, name: "vault-a").path)
    let second = sampleProfile(name: "工作区B", vaultPath: try makeUsableVault(in: root, name: "vault-b").path)
    try state.workspaceStore.save(first)
    try state.workspaceStore.save(second)
    try state.workspaceStore.activate(first)
    state.activeWorkspace = first
    state.health = readyHealthStatus()
    state.startupPhase = .ready
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    let child = try runningSleepProcess()
    defer { terminateTestProcess(child) }
    state.backend.adoptOwnedProcessForTests(child)
    // The old worker cannot be stopped, so the switch stays on A afterwards.
    state.backend.testsShouldFailStop = true
    let reconcile = HeldRequestGate()
    state.reconciliationWorkspaceID = first.id
    state.reconciliationTask = Task {
        await Task.detached { reconcile.hold() }.value
        return true
    }
    try await reconcile.waitUntilHeld()

    let healthGate = HeldRequestGate()
    let requests = CapturedJSONObjects()
    MockURLProtocol.handler = { request in
        let path = request.url?.path ?? ""
        requests.append(["path": path, "method": request.httpMethod ?? ""], to: "requests")
        if path == "/api/settings/status" {
            healthGate.hold()
            let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "challenge" })?.value ?? ""
            let proof = HMAC<SHA256>.authenticationCode(
                for: Data(challenge.utf8),
                using: SymmetricKey(data: Data(String(repeating: "p", count: 64).utf8))
            ).map { String(format: "%02x", $0) }.joined()
            return (response(for: request), [settingsStatusJSON(startupProof: proof)])
        }
        if request.httpMethod == "POST" {
            let payload = #"{"jobs":[{"id":"new-A","status":"queued"}],"created":["https://v.douyin.com/sample/"],"failed":[],"revision":0}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        return (response(for: request), [Data(#"{"jobs":[],"revision":0}"#.utf8)])
    }
    let refreshing = Task { await state.refreshJobs(includeHealth: true) }
    try await healthGate.waitUntilHeld()
    let switching = Task { await state.switchWorkspace(second) }
    try await waitUntil("切换未开始") { state.workerReplacements > 0 }
    healthGate.release()
    await refreshing.value
    try expect(state.health == nil, "切换开始后旧 worker 迟到的 health 不得写回")
    try expect(!state.canSubmit, "切换等待期间不得恢复可提交")
    state.input = "https://v.douyin.com/sample/"
    await state.submit()
    let posts = requests.items(named: "requests").filter { $0["method"] as? String == "POST" }
    try expect(posts.isEmpty, "切换等待期间不得向旧 worker 提交任务，实际：\(posts)")
    reconcile.release()
    await switching.value
    await state.waitForReconciliation()
}

/// A save or move that waited for a reconcile must not be sent once the
/// worker it was aimed at exited meanwhile.
@MainActor
func testJobChangeWaitingForReconcileIsDroppedWhenWorkerExits() async throws {
    let root = FileManager.default.temporaryDirectory
        .appending(path: "tidemark-commit-wait-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? FileManager.default.removeItem(at: root)
        MockURLProtocol.handler = nil
    }
    let requests = CapturedJSONObjects()
    MockURLProtocol.handler = { request in
        requests.append(["path": request.url?.path ?? ""], to: "requests")
        let payload = #"{"job":{"id":"job-A","status":"succeeded","final_path":"/tmp/vault/新/note.md"},"index_sync_needed":false,"id":"job-A","status":"succeeded"}"#
        return (response(for: request), [Data(payload.utf8)])
    }
    let draft = Job(id: "job-A", status: .awaitingConfirmation)
    let note = Job(id: "job-A", title: "笔记", status: .succeeded, finalPath: "/tmp/vault/旧/note.md")
    for (label, job) in [("保存", draft), ("移动", note)] {
        let state = isolatedAppState(root: root)
        let profile = sampleProfile(vaultPath: try makeUsableVault(in: root, name: "vault").path)
        try state.workspaceStore.save(profile)
        state.activeWorkspace = profile
        state.health = readyHealthStatus()
        state.startupPhase = .ready
        state.jobs = [job]
        let reconcile = HeldRequestGate()
        state.reconciliationTask = Task {
            await Task.detached { reconcile.hold() }.value
            return true
        }
        try await reconcile.waitUntilHeld()
        let acting = Task {
            if job.canCommit {
                await state.commitDraft(job, title: "样本", category: "待归类")
            } else {
                await state.move(job, category: "新", createNew: false)
            }
        }
        try await waitUntil("\(label)未进入对账等待") { state.committingJobIDs.contains(job.id) }
        state.handleUnexpectedBackendStop()
        reconcile.release()
        await acting.value
        try expect(requests.items(named: "requests").isEmpty, "\(label)等待对账期间 worker 退出后不得再发请求：\(requests.items(named: "requests"))")
        try expect(state.jobs.first?.status == job.status, "\(label)的过期结果不得写进任务列表")
    }
}

/// Two switches waiting on the same reconcile: the one asked for last wins,
/// in memory and on disk.
@MainActor
func testOverlappingSwitchesKeepTheLastChoice() async throws {
    let root = FileManager.default.temporaryDirectory
        .appending(path: "tidemark-double-switch-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? FileManager.default.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    let profiles = try ["vault-a", "vault-b", "vault-c"].map {
        sampleProfile(name: $0, vaultPath: try makeUsableVault(in: root, name: $0).path)
    }
    for profile in profiles { try state.workspaceStore.save(profile) }
    try state.workspaceStore.activate(profiles[0])
    state.activeWorkspace = profiles[0]
    state.startupPhase = .ready
    // Configured but blocked, so no worker is launched after the switch.
    state.setupIssue = .credentialMissing
    let reconcile = HeldRequestGate()
    state.reconciliationWorkspaceID = profiles[0].id
    state.reconciliationTask = Task {
        await Task.detached { reconcile.hold() }.value
        return true
    }
    try await reconcile.waitUntilHeld()
    let toB = Task { await state.switchWorkspace(profiles[1]) }
    try await waitUntil("切换 B 未开始") { state.workerReplacements == 1 }
    let toC = Task { await state.switchWorkspace(profiles[2]) }
    try await waitUntil("切换 C 未开始") { state.workerReplacements == 2 }
    reconcile.release()
    await toB.value
    await toC.value
    try expect(state.activeWorkspace?.id == profiles[2].id, "最后一次选择 C 不得被较早的 B 覆盖，实际：\(state.activeWorkspace?.name ?? "nil")")
    let onDisk = try state.workspaceStore.activeProfile()
    try expect(onDisk?.id == profiles[2].id, "磁盘上的活动工作区也必须是 C")
}

/// While the inspection of a newly picked Vault runs, the previous one
/// still on screen must not be saved.
@MainActor
func testFinishingSetupWaitsForPendingVaultInspection() async throws {
    let root = FileManager.default.temporaryDirectory
        .appending(path: "tidemark-pending-inspection-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    let saved = ProcessInfo.processInfo.environment["TIDEMARK_BACKEND_ROOT"]
    setenv("TIDEMARK_BACKEND_ROOT", root.appending(path: "no-backend").path, 1)
    defer {
        if let saved { setenv("TIDEMARK_BACKEND_ROOT", saved, 1) } else { unsetenv("TIDEMARK_BACKEND_ROOT") }
        try? FileManager.default.removeItem(at: root)
    }
    let first = try makeUsableVault(in: root, name: "vault-a")
    let large = try makeLargeVault(in: root)
    let state = isolatedAppState(root: root)
    await state.inspectVault(first)
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    state.startupPhase = .onboarding
    let before = state.vaultInspectionRevision
    let scan = Task { await state.inspectVault(large) }
    try await waitUntil("新检查未开始") { state.vaultInspectionRevision != before }
    try expect(state.vaultInspectionPending, "新选择的 Vault 检查在途时应标记为检查中")
    let completed = await state.completeOnboarding(
        name: "选了大 Vault", apiKey: "sk-test-01234567890123456789", selectedCategoryPaths: nil,
        fallbackPath: "待归类", vaultIndexEnabled: false, cloudContextEnabled: false
    )
    _ = await scan.value
    try expect(!completed, "新检查在途时不得完成设置")
    let savedProfiles = try state.workspaceStore.loadProfiles()
    try expect(savedProfiles.isEmpty, "新检查在途时不得保存旧 Vault 的工作区")
    try expect(!state.vaultInspectionPending, "检查采纳后不再处于检查中")
}

/// The setup form resets its folder choices only for an inspection that
/// was adopted, never for one dropped because a newer pick won.
@MainActor
func testDroppedVaultInspectionLeavesNewerChoicesAlone() async throws {
    let root = FileManager.default.temporaryDirectory
        .appending(path: "tidemark-dropped-inspection-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? FileManager.default.removeItem(at: root) }
    let large = try makeLargeVault(in: root)
    let small = try makeUsableVault(in: root, name: "small-vault")
    let state = isolatedAppState(root: root)
    // Mirrors VaultSetupForm: reset the choices only after an adopted inspection.
    var selection: Set<String> = ["用户勾选"]
    func reset() { selection = Set(state.vaultInspection?.candidateCategories.map(\.path) ?? []) }
    let before = state.vaultInspectionRevision
    let slow = Task { if await state.inspectVault(large) { reset() } }
    try await waitUntil("慢检查未开始") { state.vaultInspectionRevision != before }
    if await state.inspectVault(small) { reset() }
    selection = [] // The user unticks the newer Vault's folders.
    await slow.value
    try expect(state.vaultInspection?.selectedURL.path == small.standardizedFileURL.path, "较新的检查应保留")
    try expect(selection.isEmpty, "被丢弃的检查不得重置用户对较新 Vault 的选择，实际：\(selection.sorted())")
}

/// A launch whose reconcile failed is still stopping its worker: setup
/// flows wait for it rather than be closed when it lands.
@MainActor
func testFailedLaunchStopDoesNotCloseANewSetupFlow() async throws {
    let root = FileManager.default.temporaryDirectory
        .appending(path: "tidemark-open-stop-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? FileManager.default.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    state.activeWorkspace = sampleProfile(vaultPath: try makeUsableVault(in: root, name: "vault").path)
    state.health = readyHealthStatus()
    state.startupPhase = .starting
    let child = Process()
    child.executableURL = URL(filePath: "/bin/sh")
    child.arguments = ["-c", "trap '' TERM; exec /bin/sleep 20"]
    try child.run()
    defer {
        if child.isRunning {
            _ = Darwin.kill(child.processIdentifier, SIGKILL)
            child.waitUntilExit()
        }
    }
    // Let the shell install its handler before the stop sends SIGTERM.
    try await Task.sleep(for: .milliseconds(50))
    state.backend.adoptOwnedProcessForTests(child)
    state.setupIssue = .fallbackMissing(workspace: "工作区", path: "待归类")
    state.reconciliationWorkspaceID = state.activeWorkspace!.id
    state.reconciliationTask = Task { false }
    // As in launchBackend, the open runs inside the worker replacement.
    let opening = Task { await state.replacingWorker { await state.openWorkbenchOnStartedWorker() } }
    try await waitUntil("失败的启动未开始停服") { state.backend.isStopping }
    try expect(!state.canBeginSetupFlow, "停服期间不得开始添加或修复流程")
    state.beginAddingWorkspace()
    let opened = await opening.value
    try expect(!opened, "对账失败的启动不得报告成功")
    try expect(!state.isAddingWorkspace && state.startupPhase == .ready, "停服期间的添加入口不得留下被旧续程关掉的流程，实际：\(state.startupPhase) adding=\(state.isAddingWorkspace)")
    try expect(state.setupIssue == .fallbackMissing(workspace: "工作区", path: "待归类"), "失败的启动应保留可操作的提示")
    try expect(state.canBeginSetupFlow, "停服结束后应能开始添加流程")
}

/// A switch that interrupted a launch owns the phase from then on: when the
/// target workspace fails its reconcile, the workbench must not stay starting.
@MainActor
func testSwitchFailingAfterInterruptedLaunchLeavesStarting() async throws {
    let root = FileManager.default.temporaryDirectory
        .appending(path: "tidemark-switch-starting-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? FileManager.default.removeItem(at: root) }
    let state = isolatedAppState(root: root)
    let first = sampleProfile(name: "工作区A", vaultPath: try makeUsableVault(in: root, name: "vault-a").path)
    let secondVault = try makeUsableVault(in: root, name: "vault-b")
    try FileManager.default.removeItem(at: secondVault.appending(path: "待归类"))
    let second = sampleProfile(name: "工作区B", vaultPath: secondVault.path)
    try state.workspaceStore.save(first)
    try state.workspaceStore.save(second)
    try state.workspaceStore.activate(first)
    state.activeWorkspace = first
    state.dependencies = readyDependencies()
    state.credentialConfigured = true
    // A launch of A was under way; the switch invalidates it, so it returns
    // without touching the phase.
    state.startupPhase = .starting
    await state.switchWorkspace(second)
    try expect(state.activeWorkspace?.id == second.id, "应已切到 B")
    try expect(state.setupIssue == .fallbackMissing(workspace: "工作区B", path: "待归类"), "B 缺少待归类应给出可操作提示，实际：\(String(describing: state.setupIssue))")
    try expect(state.startupPhase == .ready, "切换失败后不得残留启动中，实际：\(state.startupPhase)")
}
