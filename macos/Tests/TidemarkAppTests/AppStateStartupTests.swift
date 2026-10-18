import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import Testing
@testable import TidemarkApp

private let reconcileReply = Data(#"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"now","last_error":null,"changes":0}"#.utf8)

extension AppTests { @Suite struct AppStateStartupTests {} }

extension AppTests.AppStateStartupTests {
    @MainActor
    @Test func testSubmittingStateRejectsReentrantRequests() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-submit-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let client = makeClient()
        MockURLProtocol.handler = { _ in
            throw unexpectedRequest("提交互斥期间不得创建第二个请求")
        }
        let state = isolatedAppState(root: root, client: client)
        state.startupPhase = .ready
        state.input = "https://v.douyin.com/reentrant/"
        state.isSubmitting = true

        await state.submit()

        #expect(state.isSubmitting, "重入调用不得释放已有提交状态")
        #expect(state.input == "https://v.douyin.com/reentrant/", "重入调用不得清空待提交内容")
        #expect(state.banner == nil, "重入调用应直接返回，不应产生错误横幅")
    }

    @MainActor
    @Test func testSubmitRejectsInvalidInputWithoutClearingOrRequesting() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-submit-invalid-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let client = makeClient()
        MockURLProtocol.handler = { _ in
            throw unexpectedRequest("无效输入不得发请求")
        }
        let state = isolatedAppState(root: root, client: client)
        state.startupPhase = .ready
        state.health = readyHealthStatus()

        state.input = "没有链接"
        await state.submit()
        #expect(state.input == "没有链接", "无效输入必须保留")
        #expect(state.banner?.message == "没有检测到有效的抖音、YouTube 或 B站链接。", "无链接时应给出明确原因")

        let tooMany = (1...21).map { "https://v.douyin.com/\($0)/" }.joined(separator: "\n")
        state.input = tooMany
        await state.submit()
        #expect(state.input == tooMany, "超限输入必须保留")
        #expect(state.banner?.message == "一次最多提交 20 条链接。", "超过 20 条必须在发请求前拒绝")

        state.startupPhase = .checking
        state.health = nil
        state.input = "https://v.douyin.com/x/"
        await state.submit()
        #expect(state.input == "https://v.douyin.com/x/", "工作台未就绪时不得清空输入")
        #expect(state.banner?.message == "工作台尚未就绪，请先解决上方提示。", "未就绪提交必须提示先处理横幅")
    }

    @MainActor
    @Test func testUnexpectedBackendStopBlocksSubmitAndClearsStaleHealth() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-backend-stop-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let state = isolatedAppState(root: root)
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        #expect(state.canSubmit, "就绪工作台应允许提交")
        #expect(state.health?.ready == true, "模拟健康检查应为就绪")

        state.handleUnexpectedBackendStop()

        #expect(state.startupPhase == .ready, "已配置安装必须留在工作台")
        #expect(
            state.setupIssue == .backendFailed("后台服务意外退出"),
            "必须给出可重试的启动失败提示"
        )
        #expect(state.health == nil, "过期健康状态不得继续显示服务就绪")
        #expect(!state.serviceAppearsReady, "阻塞提示存在时状态指示不得继续显示就绪")
        #expect(!state.canSubmit, "后端意外退出后不得继续提交")

        state.setupIssue = .bailianKeyMissing([.cloudTranscription])
        state.health = readyHealthStatus()
        #expect(!state.serviceAppearsReady, "过期健康检查不得压过当前的工作台阻塞提示")
        #expect(!state.canSubmit, "存在阻塞提示时不得提交")

        state.shuttingDown = true
        state.setupIssue = nil
        state.health = readyHealthStatus()
        state.handleUnexpectedBackendStop()
        #expect(state.setupIssue == nil, "退出过程中的进程结束不得覆盖为启动失败")
    }

    @MainActor
    @Test func testCancelAddingWorkspaceKeepsDeadBackendFromLookingReady() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-cancel-add-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let state = isolatedAppState(root: root)
        state.activeWorkspace = sampleProfile(name: "现有工作区", vaultPath: root.appending(path: "vault").path)
        state.dependencies = readyDependencies()
        state.setupIssue = .backendFailed("后台服务意外退出")
        state.startupPhase = .onboarding
        state.isAddingWorkspace = true

        state.cancelAddingWorkspace()

        #expect(!state.isAddingWorkspace, "取消后应离开添加工作区流程")
        #expect(state.startupPhase == .ready, "已配置安装必须回到工作台")
        #expect(
            state.setupIssue == .backendFailed("后台服务意外退出"),
            "取消添加工作区必须保留后端已死的提示，不得清成就绪"
        )
        #expect(!state.canSubmit, "取消添加工作区不得在服务已死后重新开放提交")
        #expect(!state.serviceAppearsReady, "取消添加工作区不得恢复过期的就绪指示")
    }

    @MainActor
    @Test func testViewSwitchLoadsAtomicallyAndRejectsReentrantRequests() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-view-switch-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let gate = ViewSwitchRequestGate()
        MockURLProtocol.handler = { request in
            if request.url?.path == "/api/jobs" {
                try #require(request.url?.query == "view=history", "首次切换必须请求历史视图")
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

        #expect(gate.jobRequestCount == 1, "首个历史请求未按时开始")
        #expect(state.isSwitchingView, "目标列表加载期间应锁住视图切换")
        #expect(state.view == .current, "历史数据返回前不得先切换布局")
        #expect(state.jobs.map(\.id) == ["current"], "历史数据返回前不得清空或错配当前列表")

        await state.switchView()
        #expect(gate.jobRequestCount == 1, "连续点击不得创建第二个历史请求")

        gate.proceed.signal()
        await firstSwitch.value

        #expect(!state.isSwitchingView, "切换完成后必须恢复按钮交互")
        #expect(state.view == .history, "数据就绪后应切换到历史视图")
        #expect(state.filter == .all, "切换视图后应重置当前任务筛选")
        #expect(state.jobs.map(\.id) == ["history"], "历史视图必须与历史数据一起提交")
        #expect(state.selectedHistoryDay == nil, "没有可归档记录时不应伪造日期选项")
        #expect(state.selectedJobID == nil, "没有可归档记录时不得选中任务")
        let calendar = Calendar.autoupdatingCurrent
        let today = calendar.startOfDay(for: Date())
        let start = HistoryArchive.windowStart(now: today, calendar: calendar)!
        let expectedDays = calendar.dateComponents([.day], from: start, to: today).day! + 1
        #expect(state.historyBuckets.count == expectedDays, "历史页必须覆盖五个自然月到今天")
    }

    @MainActor
    @Test func testResearchRefreshKeepsUnsavedDraftBody() async throws {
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
            try #require(request.url?.path.hasSuffix("/research") == true, "刷新应调用研究控制 API")
            let payload = #"{"id":"research-refresh","status":"awaiting_confirmation","details":{"research_state":{"provider":"firecrawl","status":"completed","search_count":9}},"revision":0}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }

        await state.controlResearch(job, action: .refresh, provider: .firecrawl)

        #expect(state.draftEdits[job.id]?.body == "# 草稿\n\n人工修改正文", "研究刷新不得覆盖未保存正文")
        #expect(state.committingJobIDs.isEmpty, "研究刷新请求结束必须释放互斥状态")
    }

    @Test func testConfiguredInstallNeverFallsBackToOnboarding() throws {
        #expect(
            StartupPlanner.destination(hasWorkspace: false, dependenciesReady: true) == .onboarding,
            "只有没有工作区才算真正的首次设置"
        )
        #expect(
            StartupPlanner.destination(hasWorkspace: true, dependenciesReady: false) == .workbench(.dependenciesMissing),
            "缺依赖应落在工作台并给出提示"
        )
        #expect(
            StartupPlanner.destination(hasWorkspace: true, dependenciesReady: true, credentialBlockReason: "不可读")
                == .workbench(.credentialBlocked("不可读")),
            "凭证文件读不了必须落在工作台，不得把已配置的用户困在只能退出的设置页"
        )
        #expect(
            StartupPlanner.destination(hasWorkspace: true, dependenciesReady: true) == .workbench(nil),
            "没有任何凭证也要启动 worker：需要哪些凭证由它按当前设置回答"
        )
        #expect(
            StartupPlanner.destination(hasWorkspace: true, dependenciesReady: false, credentialBlockReason: "不可读")
                == .workbench(.dependenciesMissing),
            "同时缺依赖和凭证时应先提示依赖，不得进入首次设置"
        )
        #expect(
            StartupPlanner.destination(hasWorkspace: false, dependenciesReady: false) == .onboarding,
            "没有工作区时即使缺依赖也是首次设置"
        )
    }

    @Test func testSetupIssueKeepsStackTracesOutOfTheHeadline() throws {
        let trace = "工作台启动失败\n\nTraceback (most recent call last):\n"
            + String(repeating: "  File \"pipeline.py\", line 97, in start\n", count: 20)
        let failure = SetupIssue.backendFailed(trace)
        #expect(!failure.message.resolved(.chinese).contains("Traceback"), "横幅正文不得直接铺开 Python 堆栈")
        #expect(!failure.message.resolved(.chinese).contains("\n"), "横幅正文必须保持单行")
        #expect(failure.detail == trace, "完整日志应保留在详情里，而不是被丢弃")
        #expect(SetupIssue.bailianKeyMissing([.builtInModel]).detail == nil, "没有细节的问题不应出现详情按钮")

        let missingVault = SetupIssue.vaultUnavailable(workspace: "e2e-vault", reason: "所选目录不存在或不可访问")
        #expect(missingVault.message.resolved(.chinese).contains("e2e-vault"), "Vault 丢失时必须指明是哪个工作区")
        #expect(missingVault.detail == nil, "Vault 丢失是一句话就能说清的问题")
    }

    @MainActor
    @Test func testNeverConfiguredWorkspaceOpensOnboarding() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-never-configured-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.dependencies = readyDependencies()
        state.startupPhase = .ready

        await state.retryStartup()

        #expect(state.startupPhase == .onboarding, "没有工作区才是全屏引导")
        #expect(state.setupIssue == nil, "首次设置不得用工作台横幅代替引导")
    }

    @MainActor
    @Test func testConfiguredInstallWithMissingPrereqsLandsOnWorkbench() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-configured-broken-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.activeWorkspace = sampleProfile(vaultPath: root.appending(path: "vault").path)
        state.startupPhase = .checking

        state.dependencies = DependencyReport(items: DependencyKind.allCases.map {
            DependencyItem(kind: $0, available: false, detail: "missing")
        })
        await state.retryStartup()
        #expect(state.startupPhase == .ready, "已配置但缺依赖必须留在工作台")
        #expect(state.setupIssue == .dependenciesMissing, "缺依赖必须给出可操作横幅")
        #expect(!state.canSubmit, "缺依赖时不得提交")
    }

    @MainActor
    @Test func testMissingBailianKeyBlocksOnlyNewSubmissions() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-missing-bailian-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.activeWorkspace = sampleProfile(vaultPath: root.appending(path: "vault").path)
        state.startupPhase = .ready
        var health = readyHealthStatus()
        health.bailianKeyMissingFor = [.cloudTranscription, .videoUnderstanding]
        state.health = health

        state.setupIssue = state.prerequisiteIssue()
        #expect(
            state.setupIssue == .bailianKeyMissing([.cloudTranscription, .videoUnderstanding]),
            "worker 报告缺百炼 Key 时，横幅必须列出具体是哪几项设置要用它"
        )
        #expect(!state.canSubmit, "设置需要百炼 Key 却没有时不得提交")
        #expect(state.canChangeJobs, "缺百炼 Key 不得挡住草稿写入、重试等已有任务的操作")
        #expect(!state.serviceAppearsReady, "配置不完整时状态指示不得显示就绪")

        state.health?.bailianKeyMissingFor = []
        state.setupIssue = state.prerequisiteIssue()
        #expect(state.setupIssue == nil && state.canSubmit, "改到不需要百炼的设置后，提交入口必须放开")
    }

    @MainActor
    @Test func testRetryStartupDuringOnboardingDoesNotLeaveSetup() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-onboarding-guard-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.activeWorkspace = sampleProfile(vaultPath: root.appending(path: "vault").path)
        state.dependencies = readyDependencies()
        state.startupPhase = .onboarding

        await state.retryStartup()

        #expect(state.startupPhase == .onboarding, "引导页上的重试不得把用户踢出设置")
    }

    @MainActor
    @Test func testMissingVaultOnConfiguredInstallSurfacesActionableIssue() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-missing-vault-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        let profile = sampleProfile(name: "已配置工作区", vaultPath: root.appending(path: "gone-vault").path)
        state.activeWorkspace = profile
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        state.dependencies = readyDependencies()

        let reconciled = await state.reconcileActiveWorkspace(force: true)
        #expect(!reconciled, "失踪 Vault 的同步必须失败")
        #expect(state.startupPhase == .ready, "已配置安装必须留在工作台")
        #expect(
            state.setupIssue == .vaultUnavailable(workspace: "已配置工作区", reason: "所选目录不存在或不可访问"),
            "失踪 Vault 必须给出可重新选择的横幅，而不是一条可关掉的提示"
        )
        #expect(!state.canSubmit, "Vault 不可用时不得提交")
        #expect(!state.serviceAppearsReady, "过期健康检查不得把失踪 Vault 显示为就绪")
        #expect(state.vaultInspection?.status == .unavailable, "必须保留检查结果，方便从横幅进入修复")
    }

    @MainActor
    @Test func testMissingFallbackOnConfiguredInstallSurfacesActionableIssue() async throws {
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

        let reconciled = await state.reconcileActiveWorkspace(force: true)
        #expect(!reconciled, "低置信度目录缺失时同步必须失败")
        #expect(state.startupPhase == .ready, "已配置安装必须留在工作台")
        #expect(
            state.setupIssue == .fallbackMissing(workspace: "已配置工作区", path: "待归类"),
            "缺失待归类必须给出可恢复的横幅，而不是被启动失败盖住"
        )
        #expect(!state.canSubmit, "低置信度目录缺失时不得提交")
        #expect(!state.serviceAppearsReady, "过期健康检查不得盖住目录缺失")
    }

    @MainActor
    @Test func testCanSubmitRequiresSuccessfulHealthCheck() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-submit-health-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.startupPhase = .ready
        #expect(!state.canSubmit, "没有健康检查时不得把工作台当成可提交")

        state.health = readyHealthStatus()
        #expect(state.canSubmit, "健康检查通过后应允许提交")

        state.health?.vaultWritable = false
        #expect(!state.canSubmit, "Vault 只读时不得提交")
    }

    @Test func testSetupIssueActionLabelsStayActionable() throws {
        #expect(SetupIssue.dependenciesMissing.actionLabel == "重新检测依赖", "缺依赖横幅必须带检测动作")
        #expect(SetupIssue.bailianKeyMissing([.bailianSearch]).actionLabel == "填写 API Key", "缺百炼 Key 横幅必须带填写动作")
        #expect(SetupIssue.vaultUnavailable(workspace: "w", reason: "gone").actionLabel == "重新选择 Vault", "Vault 丢失必须能重新选择")
        #expect(SetupIssue.fallbackMissing(workspace: "w", path: "待归类").actionLabel == "恢复目录", "默认待归类必须能恢复")
        #expect(SetupIssue.fallbackMissing(workspace: "w", path: "归档").actionLabel == "重新映射", "自定义低置信度目录必须能重新映射")
        #expect(SetupIssue.backendFailed("trace").actionLabel == "重试启动", "后端失败必须能重试")
    }

    @Test func testPrerequisiteIssuesMapToTheirFix() throws {
        #expect(StartupPlanner.issue(for: readyHealthStatus(), workspace: "w") == nil, "前提齐全时没有提示")
        func issue(_ change: (inout SettingsStatus) -> Void) -> SetupIssue? {
            var status = readyHealthStatus()
            change(&status)
            return StartupPlanner.issue(for: status, workspace: "w")
        }
        #expect(
            issue { $0.bailianKeyMissingFor = [.builtInModel] } == .bailianKeyMissing([.builtInModel]),
            "缺百炼 Key 应引导填写或改用其他服务"
        )
        #expect(
            issue { $0.bailianKeyMissingFor = [.builtInModel]; $0.vaultWritable = false }
                == .vaultUnavailable(workspace: "w", reason: "Vault 目录不可写"),
            "worker 跑不起来的前提优先于缺百炼 Key"
        )
        #expect(issue { $0.vaultAvailable = false } == .vaultUnavailable(workspace: "w", reason: "所选目录不存在或不可访问"), "Vault 不可用应引导重新选择")
        #expect(issue { $0.vaultWritable = false } == .vaultUnavailable(workspace: "w", reason: "Vault 目录不可写"), "Vault 只读应引导重新选择")
        #expect(issue { $0.runtimeAvailable = false } == .dependenciesMissing, "运行工具缺失应引导检测和安装依赖")
        #expect(
            issue { $0.notePolicyAvailable = false } == .backendFailed("后台服务缺少笔记规则文件，请重新安装 Tidemark。"),
            "笔记规则缺失应给出可重试的提示"
        )
        let resources = URL(filePath: #filePath).deletingLastPathComponent()
            .appending(path: "../../Sources/TidemarkApp/Resources").standardizedFileURL
        for language in ["en", "zh-Hans"] {
            let strings = try String(contentsOf: resources.appending(path: "\(language).lproj/Localizable.strings"), encoding: .utf8)
            let bailian = [SetupIssue.bailianKeyMissing([]).message.key ?? ""] + BailianFeature.allCases.map(\.remedy)
            for reason in ["Vault 目录不可写", "后台服务缺少笔记规则文件，请重新安装 Tidemark。"] + bailian {
                #expect(strings.contains("\"\(reason)\" = "), "\(language) 资源缺少新提示：\(reason)")
            }
        }
    }

    @Test func testEnglishVaultUnavailableKeepsWorkspaceNameAndReason() throws {
        let issue = SetupIssue.vaultUnavailable(workspace: "e2e-vault", reason: "所选目录不存在或不可访问")
        let english = issue.message.resolved(.english)
        #expect(!english.isEmpty, "英文界面不得把 Vault 错误翻译成空字符串")
        #expect(english.contains("e2e-vault"), "英文界面必须保留工作区名称")
        #expect(english.contains("unavailable") || english.contains("Vault"), "英文界面必须保留不可用原因，不得吞掉错误")
    }

    @MainActor
    @Test func testBeginRepairingVaultCanReturnToWorkbenchWithIssueIntact() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-repair-return-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.activeWorkspace = sampleProfile(name: "已配置工作区", vaultPath: root.appending(path: "vault").path)
        state.dependencies = readyDependencies()
        state.setupIssue = .vaultUnavailable(workspace: "已配置工作区", reason: "所选目录不存在或不可访问")
        state.startupPhase = .ready

        state.repairActiveWorkspace()
        #expect(state.startupPhase == .onboarding, "修复 Vault 应进入设置，但不是首次引导")
        #expect(!state.isAddingWorkspace, "修复现有工作区不得走添加路径")

        state.cancelAddingWorkspace()
        #expect(state.startupPhase == .ready, "返回后必须回到工作台")
        #expect(
            state.setupIssue == .vaultUnavailable(workspace: "已配置工作区", reason: "所选目录不存在或不可访问"),
            "返回工作台必须保留原来的可操作横幅"
        )
        #expect(!state.canSubmit, "未修好 Vault 前不得提交")
    }

    @MainActor
    @Test func testPartialSubmissionKeepsFailedLinks() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-submit-preserve-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        let state = isolatedAppState(root: root, client: makeClient())
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        state.input = "https://v.douyin.com/good/\nhttps://v.douyin.com/bad/"
        MockURLProtocol.handler = { request in
            let payload = #"{"jobs":[{"id":"good","status":"queued"}],"skipped":[],"failed":[{"url":"https://v.douyin.com/bad/","reason":{"code":"error.unexpected","params":{"detail":"磁盘暂不可写"}}}]}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        await state.submit()
        #expect(state.input == "https://v.douyin.com/bad/", "部分失败时失败的链接必须留在输入框")
        #expect(state.submissionFailures.first?.reason.resolved(.chinese) == "处理出错：磁盘暂不可写", "失败原因必须可查看和重试")
        #expect(!state.isSubmitting, "提交结束必须释放互斥")
    }

    @MainActor
    @Test func testDraftEditsSurviveReloadAndReachCommit() async throws {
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
            try #require(payload?["body"] as? String == "# 新题\n\n人工修正", "正文修改必须随确认提交")
            try #require(payload?["category"] as? String == "学习", "必须提交用户选择的目录")
            return (response(for: request), [Data(#"{"id":"draft","status":"succeeded"}"#.utf8)])
        }
        await state.loadDraft(job)
        #expect(state.draftEdits[job.id]?.body == "# 原题\n\n原正文", "编辑正文不得包含系统属性")
        state.draftEdits[job.id]?.body = "# 新题\n\n人工修正"
        await state.loadDraft(job)
        #expect(state.draftEdits[job.id]?.body == "# 新题\n\n人工修正", "重新加载不能覆盖人工修改")
        await state.commitDraft(job, title: "新题", category: "学习")
        #expect(state.draftEdits[job.id] == nil && state.committingJobIDs.isEmpty, "成功后清理草稿编辑状态")
    }

    @MainActor
    @Test func testWorkspaceSyncUsesEnvelopeWithoutHealthRequest() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-workspace-sync-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let client = makeClient()
        MockURLProtocol.handler = { _ in
            throw unexpectedRequest("workspace_sync 不得再请求 /api/settings/status")
        }
        let state = isolatedAppState(root: root, client: client)
        state.health = readyHealthStatus()
        await state.applyStreamEvent(JobEventEnvelope(
            type: "workspace_sync",
            vaultSync: VaultSyncStatus(
                state: "idle",
                noteCount: 9,
                lastSyncAt: "now",
                lastError: nil,
                changes: 2,
                directorySyncAt: "dir",
                indexSyncAt: "idx"
            ),
            revision: 8
        ))
        #expect(state.health?.vaultSync.noteCount == 9, "workspace_sync 必须写入 envelope 里的 vault_sync")
        #expect(state.health?.ready == true, "只更新同步状态时不得丢掉已有就绪字段")
    }

    @MainActor
    @Test func testSubmitDiscardsResultAfterSessionEpochChange() async throws {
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
            try whileInFlight { state.handleUnexpectedBackendStop() }
            let payload = #"{"jobs":[{"id":"stale-session","status":"queued"}],"skipped":[],"failed":[]}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        await state.submit()
        #expect(!state.jobs.contains(where: { $0.id == "stale-session" }), "sessionEpoch 变化后不得 upsert 在途提交")
        #expect(state.input == "https://v.douyin.com/epoch/", "被丢弃的提交不得改写输入")
    }

    @MainActor
    @Test func testDiscardDraftIsBlockedWhileCommitting() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-discard-lock-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let client = makeClient()
        MockURLProtocol.handler = { _ in
            throw unexpectedRequest("commit 在途时放弃不得发请求")
        }
        let state = isolatedAppState(root: root, client: client)
        state.health = readyHealthStatus()
        let job = Job(id: "draft", status: .awaitingConfirmation)
        state.committingJobIDs.insert(job.id)
        await state.discardDraft(job)
        #expect(state.jobFeedback[job.id]?.isError == true, "放弃与写入冲突时必须给出反馈")
        #expect(state.jobs.isEmpty, "冲突的放弃不得改任务列表")
    }

    @MainActor
    @Test func testRefreshDoesNotRequestHealth() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-refresh-health-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let client = makeClient()
        MockURLProtocol.handler = { request in
            try #require(request.url?.path == "/api/jobs", "refresh 默认不得请求 health")
            return (response(for: request), [Data(#"{"jobs":[],"revision":0}"#.utf8)])
        }
        let state = isolatedAppState(root: root, client: client)
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        await state.refresh()
        #expect(state.health?.ready == true, "refresh 不得因为没打 health 而丢掉已有状态")
    }

    @MainActor
    @Test func testReconcileShowsTheWorkersSyncStatusWithoutTheEventStream() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory
            .appending(path: "tidemark-reconcile-status-\(UUID().uuidString)")
            .resolvingSymlinksInPath()
        defer {
            try? manager.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let vault = try makeUsableVault(in: root, name: "vault")
        let client = makeClient()
        await client.configure(
            baseURL: URL(string: "http://127.0.0.1:55557")!,
            sessionToken: String(repeating: "t", count: 64),
            startupProofSecret: String(repeating: "p", count: 64)
        )
        let state = isolatedAppState(root: root, client: client)
        let syncedAt = "2026-10-18T04:31:16.825123+00:00"
        MockURLProtocol.handler = { request in
            try #require(request.url?.path == "/api/workspace/reconcile", "只应请求工作区对账：\(request.url?.path ?? "")")
            let reply = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":0,"last_sync_at":"\#(syncedAt)","last_error":null,"changes":3,"directory_sync_at":"\#(syncedAt)","index_sync_at":""}"#
            return (response(for: request), [Data(reply.utf8)])
        }
        state.activeWorkspace = sampleProfile(name: "工作区", vaultPath: vault.path)
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        state.dependencies = readyDependencies()
        let child = try runningSleepProcess()
        defer { terminateTestProcess(child) }
        state.backend.adoptOwnedProcessForTests(child)

        // At launch this runs before the event stream connects.
        #expect(await state.reconcileActiveWorkspace(force: true), "对账应成功")
        #expect(state.health?.vaultSync.changes == 3, "设置里的同步状态必须来自这次对账，而不是启动时的空状态")
        #expect(state.health?.vaultSync.directorySyncAt == syncedAt, "对账后必须显示目录同步时间")
    }

    @MainActor
    @Test func testRestoringFallbackDirectoryRestoresHealthOfOwnedWorker() async throws {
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
        let healthStatus = Locked(200)
        MockURLProtocol.handler = { request in
            if request.url?.path == "/api/workspace/reconcile" {
                return (response(for: request), [reconcileReply])
            }
            try #require(request.url?.path == "/api/settings/status", "恢复后只应补一次 health")
            let status = healthStatus.value
            guard status == 200 else { return (response(for: request, status: status), [Data(#"{"detail":"x"}"#.utf8)]) }
            return (response(for: request), [settingsStatusJSON(startupProof: startupProof(answering: request, secret: secret))])
        }
        state.activeWorkspace = sampleProfile(name: "工作区", vaultPath: vault.path)
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        state.dependencies = readyDependencies()
        let child = try runningSleepProcess()
        defer { terminateTestProcess(child) }
        state.backend.adoptOwnedProcessForTests(child)

        try manager.removeItem(at: vault.appending(path: "待归类"))
        _ = await state.reconcileActiveWorkspace(force: true)
        #expect(state.setupIssue == .fallbackMissing(workspace: "工作区", path: "待归类") && !state.canSubmit, "删除待归类后必须阻塞提交")
        await state.restoreFallbackDirectory()
        #expect(state.setupIssue == nil, "恢复目录后必须清除阻塞提示")
        #expect(state.health?.ready == true && state.canSubmit, "恢复目录后必须重新取得 health，开工不得一直禁用")

        try manager.removeItem(at: vault.appending(path: "待归类"))
        _ = await state.reconcileActiveWorkspace(force: true)
        healthStatus.value = 500
        await state.restoreFallbackDirectory()
        guard case .backendFailed = state.setupIssue else {
            Issue.record("恢复后 health 失败必须留下可重试的提示，实际：\(String(describing: state.setupIssue))")
            return
        }
        #expect(!state.canSubmit, "health 失败时不得允许提交")
    }

    /// CPU time spent on threads other than the main one while `work` ran.
    /// CPU time, not elapsed time: a busy machine stretches the work but does
    /// not move it between threads.
    @MainActor
    private func offMainCPUTime(during work: @MainActor () async -> Void) async -> Duration {
        let process = cpuTime(CLOCK_PROCESS_CPUTIME_ID)
        let main = cpuTime(CLOCK_THREAD_CPUTIME_ID)
        await work()
        return (cpuTime(CLOCK_PROCESS_CPUTIME_ID) - process) - (cpuTime(CLOCK_THREAD_CPUTIME_ID) - main)
    }

    /// CPU time `work` takes on the calling thread.
    private func threadCPUTime(of work: () -> Void) -> Duration {
        let started = cpuTime(CLOCK_THREAD_CPUTIME_ID)
        work()
        return cpuTime(CLOCK_THREAD_CPUTIME_ID) - started
    }

    private func cpuTime(_ clock: clockid_t) -> Duration {
        var time = timespec()
        clock_gettime(clock, &time)
        return .seconds(time.tv_sec) + .nanoseconds(time.tv_nsec)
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
    @Test func testLargeVaultScansDoNotBlockTheMainActor() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory
            .appending(path: "tidemark-large-vault-\(UUID().uuidString)")
            .resolvingSymlinksInPath()
        defer {
            try? manager.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let vault = try makeLargeVault(in: root)
        // What each walk costs on one thread. Done in the background, at least
        // half of it must show up on other threads; done on the main actor,
        // almost none would.
        let inspection = threadCPUTime { _ = VaultInspector.inspect(vault) }
        let snapshot = threadCPUTime { _ = VaultInspector.markdownSnapshot(in: vault) }
        let client = try await ownedTestClient()
        MockURLProtocol.handler = { request in
            throw unexpectedRequest("扫描测试不得请求 worker：\(request.url?.path ?? "")")
        }
        let state = isolatedAppState(root: root, client: client)
        state.dependencies = readyDependencies()

        let inspecting = await offMainCPUTime { await state.inspectVault(vault) }
        #expect(state.vaultInspection?.candidateCategories.count == 61, "后台检查的结果仍须写回")
        #expect(
            inspecting >= inspection / 2,
            "选择 Vault 时不得在主线程遍历目录：后台线程用时 \(inspecting)，遍历约 \(inspection)"
        )

        let profile = sampleProfile(name: "大工作区", vaultPath: vault.path)
        try state.workspaceStore.save(profile)
        state.activeWorkspace = profile
        var indexed = false
        let enabling = await offMainCPUTime {
            indexed = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: false)
        }
        #expect(indexed && state.activeWorkspace?.markdownSnapshot.count == 6_000, "首次开启索引仍须记录全部 Markdown 快照")
        #expect(
            enabling >= snapshot / 2,
            "首次开启索引时不得在主线程遍历 Markdown：后台线程用时 \(enabling)，遍历约 \(snapshot)"
        )

        // A malformed API key ends onboarding right after the snapshot, when the
        // key is saved, before the profile is saved or anything is launched.
        state.repairActiveWorkspace()
        await state.inspectVault(vault)
        let onboarding = await offMainCPUTime {
            _ = await state.completeOnboarding(
                name: "大工作区",
                apiKey: "too-short",
                selectedCategoryPaths: nil,
                fallbackPath: "待归类",
                vaultIndexEnabled: true,
                cloudContextEnabled: false
            )
        }
        #expect(state.banner?.message == CredentialError.invalidAPIKey.text, "测试须走到快照之后的凭证检查")
        #expect(
            onboarding >= snapshot / 2,
            "完成设置时不得在主线程遍历 Markdown：后台线程用时 \(onboarding)，遍历约 \(snapshot)"
        )
    }

    @MainActor
    @Test func testLateVaultInspectionDoesNotReplaceANewerOne() async throws {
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
        #expect(state.vaultInspection?.selectedURL.path == small.standardizedFileURL.path, "较早发起、较晚完成的检查不得覆盖较新的选择")

        let abandoned = await started { await state.inspectVault(large) }
        state.beginAddingWorkspace()
        await abandoned.value
        #expect(state.vaultInspection == nil, "换到新流程后，迟到的检查结果不得写回")
    }

    @MainActor
    @Test func testVaultContextRevocationSurvivesInFlightReconciliation() async throws {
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
        let reconcileStatus = Locked(200)
        MockURLProtocol.handler = { request in
            try #require(request.url?.path == "/api/workspace/reconcile", "只应请求工作区对账：\(request.url?.path ?? "")")
            gate.hold()
            let status = reconcileStatus.value
            guard status == 200 else { return (response(for: request, status: status), [Data(#"{"detail":"x"}"#.utf8)]) }
            return (response(for: request), [reconcileReply])
        }
        let state = isolatedAppState(root: root, client: client)
        var profile = sampleProfile(vaultPath: vault.path)
        profile.vaultIndexEnabled = true
        profile.cloudContextEnabled = true
        profile.metadataContextEnabled = true
        try state.workspaceStore.save(profile)
        state.activeWorkspace = profile
        state.startupPhase = .ready
        // Missing dependencies: readiness lands on .dependenciesMissing, so nothing is stopped or launched.
        state.dependencies = DependencyReport(items: DependencyKind.allCases.map {
            DependencyItem(kind: $0, available: false, detail: "missing")
        })
        let child = try runningSleepProcess()
        defer { terminateTestProcess(child) }
        state.backend.adoptOwnedProcessForTests(child)

        for status in [200, 500] {
            reconcileStatus.value = status
            let reconciling = Task { await state.reconcileActiveWorkspace(force: true) }
            try await gate.waitUntilHeld()
            let revoked = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: false)
            #expect(revoked, "撤销正文摘录必须成功")
            gate.release()
            _ = await reconciling.value
            #expect(state.activeWorkspace?.cloudContextEnabled == false, "对账（\(status)）不得用旧 profile 恢复已撤销的正文授权")
            let stored = try state.workspaceStore.activeProfile()
            #expect(stored?.cloudContextEnabled == false, "对账（\(status)）不得把旧授权写回磁盘")
            _ = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: true)
            #expect(state.activeWorkspace?.cloudContextEnabled == true, "下一轮前应重新授权")
        }
    }

    @MainActor
    @Test func testWorkspaceSwitchBlocksSubmitBeforeStoppingOldWorker() async throws {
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
            try #require(request.url?.path == "/api/workspace/reconcile", "只应请求旧 worker 的对账：\(request.url?.path ?? "")")
            gate.hold()
            return (response(for: request), [reconcileReply])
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
        #expect(state.canSubmit, "切换前应可提交")
        let switching = Task { await state.switchWorkspace(second) }
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while state.canSubmit, ContinuousClock.now < deadline { await Task.yield() }
        #expect(!state.canSubmit, "切换工作区等待期间不得提交到即将停止的旧 worker")
        await state.retry(Job(id: "a-job", status: .failed))
        await state.performConfirmation(.delete(Job(id: "a-job", status: .failed)))
        #expect(state.banner == nil && state.jobFeedback.isEmpty, "切换期间的任务变更必须在入口被阻止，而不是发出后失败")
        gate.release()
        _ = await reconciling.value
        await switching.value
        #expect(!state.canSubmit, "新 worker 未就绪时不得恢复可提交")
        #expect(paths.items(named: "paths").allSatisfy { $0["path"] as? String == "/api/workspace/reconcile" }, "切换期间不得向旧 worker 发任务变更")

        // Saving settings that need a restart stops the worker the same way.
        state.activeWorkspace = first
        state.startupPhase = .ready
        state.setupIssue = nil
        state.health = readyHealthStatus()
        let restarted = try runningSleepProcess()
        defer { terminateTestProcess(restarted) }
        state.backend.adoptOwnedProcessForTests(restarted)
        let restarting = Task { await state.retryStartup() }
        let stopDeadline = ContinuousClock.now.advanced(by: .seconds(2))
        while !state.backend.isStopping, ContinuousClock.now < stopDeadline { await Task.yield() }
        #expect(state.backend.isStopping, "重启应先停止旧 worker")
        #expect(!state.canSubmit, "重启停止旧 worker 期间不得提交")
        await restarting.value
    }

    @MainActor
    @Test func testTrustedWorkerReportingMissingPrerequisiteGetsActionableIssue() async throws {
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
        let reported = Locked<[String: Any]>([:])
        MockURLProtocol.handler = { request in
            switch request.url?.path {
            case "/api/workspace/reconcile":
                return (response(for: request), [reconcileReply])
            case "/api/settings/status":
                let proof = startupProof(answering: request, secret: secret)
                return (response(for: request), [settingsStatusJSON(startupProof: proof, fields: reported.value)])
            case "/api/jobs":
                return (response(for: request), [Data(#"{"jobs":[],"revision":0}"#.utf8)])
            default:
                throw unexpectedRequest("意外请求：\(request.url?.path ?? "")")
            }
        }
        let state = isolatedAppState(root: root, client: client)
        state.activeWorkspace = sampleProfile(name: "工作区", vaultPath: vault.path)
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        state.dependencies = readyDependencies()
        let child = try runningSleepProcess()
        defer { terminateTestProcess(child) }
        state.backend.adoptOwnedProcessForTests(child)

        let cases: [([String: Any], SetupIssue)] = [
            (["vault_writable": false], .vaultUnavailable(workspace: "工作区", reason: "Vault 目录不可写")),
            (["runtime_available": false], .dependenciesMissing),
            (["note_policy_available": false], .backendFailed("后台服务缺少笔记规则文件，请重新安装 Tidemark。")),
        ]
        for (fields, issue) in cases {
            reported.value = fields
            try manager.removeItem(at: vault.appending(path: "待归类"))
            _ = await state.reconcileActiveWorkspace(force: true)
            await state.restoreFallbackDirectory()
            #expect(state.setupIssue == issue, "可信 worker 报告 \(fields.keys) 为 false 时必须给出可修复的提示，实际：\(String(describing: state.setupIssue))")
            #expect(state.health != nil && state.backend.ownership == .owned, "合法的 false 状态不得丢掉可信 worker")
            #expect(!state.canSubmit && !state.serviceAppearsReady, "前提不满足时不得提交或显示就绪")
        }
        reported.value = [:]
        try manager.removeItem(at: vault.appending(path: "待归类"))
        _ = await state.reconcileActiveWorkspace(force: true)
        await state.restoreFallbackDirectory()
        #expect(state.setupIssue == nil && state.canSubmit, "前提恢复后必须清除提示并允许提交")

        // The launch path: the worker answered the startup proof but lacks a prerequisite.
        var status = readyHealthStatus()
        status.runtimeAvailable = false
        state.health = status
        let launched = await state.openWorkbenchOnStartedWorker()
        state.invalidateSession()
        #expect(launched, "可信 worker 应被采用")
        #expect(state.setupIssue == .dependenciesMissing, "启动采用后仍须把缺失前提映射为提示，实际：\(String(describing: state.setupIssue))")
        #expect(state.startupPhase == .ready && state.health != nil && state.backend.ownership == .owned, "提示期间仍保留可信 worker")
        #expect(!state.canSubmit, "前提不满足时不得提交")
    }

    @MainActor
    @Test func testSubmitDoesNotForceWorkspaceReconcile() async throws {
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
                return (response(for: request), [reconcileReply])
            }
            if request.httpMethod == "POST", request.url?.path == "/api/jobs" {
                let payload = #"{"jobs":[{"id":"new","status":"queued"}],"skipped":[],"failed":[]}"#
                return (response(for: request, status: 202), [Data(payload.utf8)])
            }
            throw unexpectedRequest("提交后不应再打 health 或其他接口：\(request.url?.absoluteString ?? "")")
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
        #expect(reconciled, "前置对账必须成功以便清除需要标记")
        #expect(captured.items(named: "reconcile").count == 1, "前置对账应只打一次")
        state.input = "https://v.douyin.com/new/"
        await state.submit()
        try await Task.sleep(for: .milliseconds(250))
        #expect(captured.items(named: "reconcile").count == 1, "提交不得把本周期标记成需要再扫 Vault")
        #expect(state.jobs.contains(where: { $0.id == "new" }), "提交本身仍须创建任务")
    }

    @MainActor
    @Test func testMoveFeedbackReportsIndexSync() async throws {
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
            let expected: AppText = needed ? "已移动，索引稍后同步" : "笔记已移动，内容保持不变"
            #expect(state.jobFeedback[job.id]?.message == expected, "移动反馈应为「\(expected)」，实际：\(state.jobFeedback[job.id]?.message.resolved(.chinese) ?? "无")")
            #expect(state.jobFeedback[job.id]?.isError == false, "移动成功不得标成错误")
            #expect(state.banner == nil, "移动结果必须挂在任务反馈上")
        }
    }

    @MainActor
    @Test func testOverlongDraftDoesNotRequestCommit() async throws {
        // The worker counts code points like Python's len: 100001 "é" written as
        // e + U+0301 are 200002 code points, though only 100001 characters.
        for body in [String(repeating: "文", count: 200_001), String(repeating: "e\u{301}", count: 100_001)] {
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
            edits.body = body
            state.draftEdits[job.id] = edits
            MockURLProtocol.handler = { request in
                captured.store(request)
                return (response(for: request), [Data(#"{"id":"draft","status":"succeeded"}"#.utf8)])
            }
            await state.commitDraft(job, title: "题", category: "待归类")
            #expect(captured.urlPath.isEmpty, "码点超过 200000 的草稿不得发请求")
            #expect(
                state.jobFeedback[job.id]?.message.resolved(.chinese) == "草稿正文过长，最多 200000 个字符。",
                "超长草稿应直接说明上限，实际：\(state.jobFeedback[job.id]?.message.resolved(.chinese) ?? "无")"
            )
            #expect(state.draftEdits[job.id]?.body == body, "被拒绝的正文必须留在编辑器里")
        }
    }

    @MainActor
    @Test func testAllFailedSubmissionKeepsInputAndListsEveryReason() async throws {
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
            {"detail":{"code":"submission.all_failed","params":{"failed":2,"first":{"code":"error.unexpected","params":{"detail":"链接已失效"}}}},"jobs":[],"skipped":[],"failed":[{"url":"https://v.douyin.com/aaaa111/","reason":{"code":"error.unexpected","params":{"detail":"链接已失效"}}},{"url":"https://v.douyin.com/bbbb222/","reason":{"code":"error.unexpected","params":{"detail":"磁盘暂不可写"}}}]}
            """
            return (response(for: request, status: 503), [Data(payload.utf8)])
        }
        await state.submit()
        #expect(state.input == original, "全部失败时必须保留原文")
        #expect(state.jobs.isEmpty, "全部失败时不得插入任务")
        #expect(
            state.submissionFailures.map(\.url) == ["https://v.douyin.com/aaaa111/", "https://v.douyin.com/bbbb222/"],
            "每条失败链接都要留下"
        )
        #expect(
            state.submissionFailures.map { $0.reason.resolved(.chinese) } == ["处理出错：链接已失效", "处理出错：磁盘暂不可写"],
            "每条失败链接都要有自己的原因，实际：\(state.submissionFailures.map { $0.reason.resolved(.chinese) })"
        )
    }

    @MainActor
    @Test func testJobActionFailuresStayOnTheOriginatingJob() async throws {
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
            (response(for: request, status: 409), [Data(#"{"detail":{"code":"job.busy","params":{}}}"#.utf8)])
        }
        func expectOnA(_ action: String) throws {
            #expect(state.selectedJobID == jobB.id, "\(action) 失败后不得改选中项")
            #expect(state.jobFeedback[jobA.id]?.isError == true, "\(action) 失败应记在任务甲")
            #expect(state.jobFeedback[jobA.id]?.message == .localized("job.busy"), "\(action) 应显示该任务的失败原因")
            #expect(state.jobFeedback[jobB.id] == nil, "\(action) 的失败不得出现在任务乙")
            #expect(state.banner == nil, "\(action) 的失败不得进全局横幅")
        }
        let actions: [(String, () async -> Void)] = [
            ("重试", { await state.retry(jobA) }),
            ("取消", { await state.cancel(jobA) }),
            ("清理", { await state.performConfirmation(.clean(jobA)) }),
            ("核对", { await state.acknowledgeWarnings(jobA) }),
            ("删除", { await state.performConfirmation(.delete(jobA)) }),
        ]
        for (name, action) in actions {
            state.jobFeedback = [:]
            state.banner = nil
            await action()
            try expectOnA(name)
        }
        state.jobs = [jobB]
        state.selectedJobID = jobB.id
        state.jobFeedback = [:]
        state.banner = nil
        await state.performConfirmation(.delete(jobA))
        #expect(state.jobFeedback[jobA.id] == nil, "列表里已经没有的任务不能只靠任务反馈")
        #expect(state.jobFeedback[jobB.id] == nil, "不可见任务的删除失败不得挂到当前任务")
        #expect(state.banner?.message.resolved(.chinese).contains("任务甲") == true, "任务不可见时横幅必须带标题，实际：\(state.banner?.message.resolved(.chinese) ?? "无")")
        #expect(state.banner?.message.resolved(.chinese).contains("任务正在处理，请稍后重试") == true, "不可见任务的横幅必须保留原因")
    }

    @MainActor
    @Test func testRepeatedFeedbackExpiresOnItsOwnTimer() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-feedback-timer-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        let jobID = "job"
        state.showFeedback(for: jobID, message: "同样的原因", isError: true, clearAfter: .milliseconds(100))
        let firstID = state.jobFeedback[jobID]?.id
        try await Task.sleep(for: .milliseconds(40))
        state.showFeedback(for: jobID, message: "同样的原因", isError: true, clearAfter: .milliseconds(800))
        let secondID = state.jobFeedback[jobID]?.id
        #expect(firstID != nil && secondID != nil && firstID != secondID, "两次相同文案必须是两条反馈")
        try await Task.sleep(for: .milliseconds(200))
        #expect(state.jobFeedback[jobID]?.id == secondID, "第一条计时不得清掉同文案的新反馈")
        try await Task.sleep(for: .milliseconds(900))
        #expect(state.jobFeedback[jobID] == nil, "第二条应在自己的计时结束后清除")
    }

    /// A reply to `/api/workspace/reconcile` with only the fallback folder.

    /// A value the test sets while mocked requests read it on the loader thread.
    private final class Locked<Value>: @unchecked Sendable {
        private let lock = NSLock()
        private var stored: Value

        init(_ value: Value) { stored = value }

        var value: Value {
            get { lock.lock(); defer { lock.unlock() }; return stored }
            set { lock.lock(); stored = newValue; lock.unlock() }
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
            while !takeHeld() {
                try #require(ContinuousClock.now < deadline, "模拟请求未到达")
                try await Task.sleep(for: .milliseconds(5))
            }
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

    private func makeUsableVault(in root: URL, name: String) throws -> URL {
        let vault = root.appending(path: name)
        try FileManager.default.createDirectory(at: vault.appending(path: ".obsidian"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: vault.appending(path: "待归类"), withIntermediateDirectories: true)
        return vault
    }

    /// A drop of several items feeds every link in it at once, in order, and an
    /// unreadable item does not turn the whole drop away.
    @MainActor
    @Test func testDroppingSeveralItemsFeedsClawdEveryLink() async throws {
        let providers = [
            NSItemProvider(object: "https://v.douyin.com/one/" as NSString),
            NSItemProvider(object: URL(string: "https://v.douyin.com/two/")! as NSURL),
        ]
        var accepted = false
        let fed: String = await withCheckedContinuation { continuation in
            accepted = ClawdFeeding.accept(providers) { continuation.resume(returning: $0) }
        }
        #expect(accepted, "可读的拖放必须接受")
        #expect(
            VideoLinkInput.urls(in: fed).map(\.absoluteString) == ["https://v.douyin.com/one/", "https://v.douyin.com/two/"],
            "一次拖入多项必须按顺序全部喂进去，实际：\(fed)"
        )
        #expect(
            ClawdFeeding.accept([NSItemProvider(), NSItemProvider(object: "https://v.douyin.com/three/" as NSString)]) { _ in },
            "首项不可读时不得拒绝整次拖放"
        )
        #expect(!ClawdFeeding.accept([NSItemProvider()]) { _ in }, "全都不可读的拖放必须拒绝")
    }

    /// Links fed to Clawd wait with him, one per line, without duplicates
    /// and at most 20; nothing reaches the network until 开工 submits them all.
    @MainActor
    @Test func testFeedingClawdFillsTheTrayUntilStart() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-feed-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let client = makeClient()
        MockURLProtocol.handler = { _ in throw unexpectedRequest("喂食时不得发请求") }
        let state = isolatedAppState(root: root, client: client)
        state.startupPhase = .ready
        state.health = readyHealthStatus()

        #expect(!state.feed("一段没有链接的文字"), "没有链接的内容不应喂进去")
        #expect(state.fedLinks.isEmpty && state.banner?.message == "没有检测到有效的抖音、YouTube 或 B站链接。", "无链接时应说明原因")
        #expect(state.feed("看看这个 https://v.douyin.com/one/ 复制打开"), "分享文本里的链接应喂进去")
        #expect(state.feed("https://v.douyin.com/two/"), "可以接着喂第二条")
        #expect(state.feedings == 2, "每次喂成功都应让 Clawd 吃一口")
        #expect(!state.feed("再来 https://v.douyin.com/one/"), "重复链接不应再喂")
        #expect(state.banner?.message == "这些链接已经喂给 Clawd 了。", "重复喂时应说明原因")
        #expect(state.fedLinks == ["https://v.douyin.com/one/", "https://v.douyin.com/two/"], "应按喂的顺序只留链接：\(state.fedLinks)")
        let many = (1...19).map { "https://v.douyin.com/\($0)/" }.joined(separator: " ")
        #expect(!state.feed(many), "超过 20 条不应喂进去")
        #expect(state.fedLinks.count == 2, "被拒绝的一批不得部分留下")
        state.removeFedLink("https://v.douyin.com/two/")
        #expect(state.fedLinks == ["https://v.douyin.com/one/"], "应能把一条链接拿出来")
        #expect(state.feed("https://v.douyin.com/two/"), "拿出来的链接可以重新喂")
        state.clawdLaunching = true
        #expect(!state.feed("https://v.douyin.com/three/"), "送件动画途中不得往这一批里喂")
        #expect(state.fedLinks == ["https://v.douyin.com/one/", "https://v.douyin.com/two/"], "送件途中的喂食不得混进这一批")
        state.clawdLaunching = false

        let captured = CapturedHTTPRequest()
        MockURLProtocol.handler = { request in
            captured.store(request)
            let payload = #"{"jobs":[{"id":"a","status":"queued"},{"id":"b","status":"queued"}],"skipped":[],"failed":[]}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        await state.submit()
        #expect(captured.urlPath == "/api/jobs", "开工必须走提交接口")
        #expect(captured.jsonBody["text"] == "https://v.douyin.com/one/\nhttps://v.douyin.com/two/", "开工应一次提交喂的全部链接")
        #expect(state.fedLinks.isEmpty, "提交成功后 Clawd 嘴里的链接应清空")
        #expect(state.jobs.map(\.id).sorted() == ["a", "b"], "新任务必须进入列表")
    }

    // MARK: Vault inspections across awaits

    /// Polls on the main actor until `condition` holds, so a test can act at the
    /// exact await a real flow is suspended at.
    @MainActor
    private func waitUntil(_ message: Comment, _ condition: () -> Bool) async throws {
        let deadline = ContinuousClock.now.advanced(by: .seconds(10))
        while !condition() {
            try #require(ContinuousClock.now < deadline, message)
            try await Task.sleep(for: .milliseconds(1))
        }
    }

    /// While the inspection of a newly picked Vault runs, the previous one
    /// still on screen must not be saved.
    @MainActor
    @Test func testFinishingSetupWaitsForPendingVaultInspection() async throws {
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
        state.startupPhase = .onboarding
        let before = state.vaultInspectionRevision
        let scan = Task { await state.inspectVault(large) }
        try await waitUntil("新检查未开始") { state.vaultInspectionRevision != before }
        #expect(state.vaultInspectionPending, "新选择的 Vault 检查在途时应标记为检查中")
        let completed = await state.completeOnboarding(
            name: "选了大 Vault", apiKey: "sk-test-01234567890123456789", selectedCategoryPaths: nil,
            fallbackPath: "待归类", vaultIndexEnabled: false, cloudContextEnabled: false
        )
        _ = await scan.value
        #expect(!completed, "新检查在途时不得完成设置")
        let savedProfiles = try state.workspaceStore.loadProfiles()
        #expect(savedProfiles.isEmpty, "新检查在途时不得保存旧 Vault 的工作区")
        #expect(!state.vaultInspectionPending, "检查采纳后不再处于检查中")
    }

    /// The setup form resets its folder choices only for an inspection that
    /// was adopted, never for one dropped because a newer pick won.
    @MainActor
    @Test func testDroppedVaultInspectionLeavesNewerChoicesAlone() async throws {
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
        #expect(state.vaultInspection?.selectedURL.path == small.standardizedFileURL.path, "较新的检查应保留")
        #expect(selection.isEmpty, "被丢弃的检查不得重置用户对较新 Vault 的选择，实际：\(selection.sorted())")
    }
}
