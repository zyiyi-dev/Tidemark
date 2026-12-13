import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct JobListHistoryTests {} }

extension AppTests.JobListHistoryTests {
    @Test func testJobCompatibilityAndPermissions() throws {
        let data = Data(#"{"id":"j1","status":"failed","unknown":"ignored","details":{"duplicate_of":"j0","unresolved":["x"],"future_metric":{"x":1}}}"#.utf8)
        let job = try JSONDecoder().decode(Job.self, from: data)
        #expect(job.title == nil, "缺少可选字段时应成功解码")
        #expect(job.duplicateOf == "j0" && job.unresolvedCount == 1, "details 嵌套字段解码错误")
        #expect(job.unresolvedWarnings == ["x"], "质量提示全文应可从 details.unresolved 读出")
        #expect(job.canRetry && job.canClean && !job.canCancel, "失败任务操作权限错误")

        let queued = Job(id: "q", status: .queued)
        let duplicate = Job(id: "d", status: .cancelled, details: JobDetails(duplicateOf: "winner"))
        #expect(queued.canCancel && !queued.canRetry, "排队任务操作权限错误")
        #expect(duplicate.canReveal, "重复任务应允许跳转已录入笔记")

        let needsAction = Job(id: "n", status: .needsAction, targetPath: "/tmp/conflict.md")
        let succeeded = Job(id: "s", status: .succeeded, finalPath: "/tmp/note.md")
        let cancelled = Job(id: "c", status: .cancelled, details: JobDetails(tempCleaned: false))
        #expect(needsAction.canRetry && needsAction.canClean && needsAction.canReveal && !needsAction.canDelete, "需处理任务权限错误")
        #expect(!succeeded.canRetry && succeeded.canReveal && !succeeded.canDelete, "成功任务权限错误")
        #expect(succeeded.canMove && !needsAction.canMove && !queued.canMove && !duplicate.canMove, "只允许移动成功任务的笔记")
        #expect(!succeeded.canAcknowledgeWarnings, "没有质量提示时不得去掉警告")
        #expect(cancelled.canDelete && !cancelled.canClean && !cancelled.canRetry, "取消任务应可删除且不得再单独清理临时文件")
        #expect(duplicate.canDelete && !duplicate.canClean, "重复取消任务也应只提供删除入口")
        #expect(!queued.canDelete && !queued.canClean, "排队任务不得删除或清理")

        let warned = Job(
            id: "w",
            status: .succeeded,
            finalPath: "/tmp/note.md",
            details: JobDetails(
                category: "待归类",
                categoryCandidate: "软件工程/交付",
                unresolved: [.string("仍需人工确认")]
            )
        )
        var acknowledged = warned
        acknowledged.details?.warningsAcknowledged = true
        #expect(!acknowledged.canAcknowledgeWarnings, "已核对的记录不得重复提示核对")
        #expect(warned.canAcknowledgeWarnings, "成功且有质量提示时应允许去掉警告")
        #expect(!needsAction.canAcknowledgeWarnings, "未成功任务不得去掉警告")

        let awaitingData = Data(#"{"id":"a1","status":"awaiting_confirmation","target_path":"/tmp/note.md","details":{"draft_title":"草稿标题","category":"Java","unresolved":["待核实"]}}"#.utf8)
        let awaiting = try JSONDecoder().decode(Job.self, from: awaitingData)
        #expect(awaiting.status == .awaitingConfirmation, "待确认状态解码错误")
        #expect(awaiting.status.label == "待确认", "待确认状态文案错误")
        #expect(!awaiting.status.isActive && !awaiting.status.isProcessing, "待确认不得算作活动或处理中")
        #expect(awaiting.canCommit && awaiting.canDiscard, "待确认应可写入或放弃")
        #expect(!awaiting.canRetry && !awaiting.canReveal && !awaiting.canCancel && !awaiting.canClean && !awaiting.canDelete, "待确认不得当成重试、揭示、清理或删除")
        #expect(awaiting.displayTitle == "草稿标题", "待确认应显示草稿标题")
        #expect(JobFilter.attention.matches(awaiting, view: .current), "待确认应出现在需处理筛选")

        let processing = Job(id: "p", status: .organizing)
        #expect(processing.displayTitle == "等待获取视频标题", "处理中且无标题时应显示占位文案")
        let succeededWithoutVideoTitle = Job(
            id: "s2",
            status: .succeeded,
            details: JobDetails(draftTitle: "整理后的笔记标题")
        )
        #expect(
            succeededWithoutVideoTitle.displayTitle == "整理后的笔记标题",
            "原视频标题缺失时应回退到笔记标题，而不是一直显示占位文案"
        )
        let succeededWithVideoTitle = Job(
            id: "s3",
            title: "抖音作品文案",
            status: .succeeded,
            details: JobDetails(draftTitle: "整理后的笔记标题")
        )
        #expect(
            succeededWithVideoTitle.displayTitle == "抖音作品文案",
            "已拿到原视频标题时应优先显示原标题"
        )
        // "设置" is App text with an English entry; as a video title it is content.
        #expect(AppLocalization.text("设置", language: .english) != "设置", "样例须能被界面文案翻译，检测才有意义")
        let messageLikeTitle = Job(id: "s4", title: "设置", status: .succeeded)
        #expect(messageLikeTitle.displayTitle(for: .english) == "设置", "真实标题恰好匹配界面文案时也不得翻译")
        #expect(processing.displayTitle(for: .chinese) == "等待获取视频标题", "无标题时仍显示占位文案")
    }

    @Test func testJobStatusDistinguishesQueuedFromProcessing() throws {
        let processing: Set<JobStatus> = [
            .downloading, .transcribing, .analyzing, .verifying, .organizing,
        ]
        for status in JobStatus.allCases {
            #expect(
                status.isProcessing == processing.contains(status),
                "\(status.rawValue) 的处理中语义错误"
            )
        }
        #expect(JobStatus.queued.isActive, "排队任务应保留现有活动态语义")
    }

    private struct WorkbenchCaptureRoot: View {
        @ObservedObject var state: AppState
        var scheme: ColorScheme

        var body: some View {
            WorkbenchView()
                .environmentObject(state)
                .environment(\.appLanguage, .chinese)
                .environment(\.colorScheme, scheme)
                .preferredColorScheme(scheme)
                .background(Theme.surface)
        }
    }

    @MainActor
    @Test func testNativeSidebarSelection() throws {
        _ = NSApplication.shared
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-sidebar-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.jobs = [Job(id: "first", title: "First video", status: .queued), Job(id: "second", title: "Second video", status: .failed)]
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 700),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer {
            NSApp.appearance = nil
            window.close()
        }
        func settle(_ view: NSView) {
            view.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.3))
        }
        func findTable(_ view: NSView) -> NSTableView? {
            if let table = view as? NSTableView { return table }
            return view.subviews.lazy.compactMap { findTable($0) }.first
        }
        func install(_ scheme: ColorScheme) -> NSHostingView<WorkbenchCaptureRoot> {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            NSApp.appearance = appearance
            window.appearance = appearance
            let host = NSHostingView(rootView: WorkbenchCaptureRoot(state: state, scheme: scheme))
            host.appearance = appearance
            window.contentView = host
            settle(host)
            return host
        }
        func requireTable(_ host: NSView) throws -> NSTableView {
            try #require(findTable(host), "侧边栏未生成原生任务列表")
        }
        let capture = ProcessInfo.processInfo.environment["TIDEMARK_CAPTURE_UI"] == "1"
        func captureWorkbench(_ name: String, scheme: ColorScheme) throws {
            guard capture else { return }
            let host = install(scheme)
            settle(host)
            let png = try pngSnapshot(of: host, name: "工作台")
            let directory = manager.temporaryDirectory.appending(path: "tidemark-workbench-\(UUID().uuidString)")
            try manager.createDirectory(at: directory, withIntermediateDirectories: true)
            let path = directory.appending(path: "\(name).png")
            try png.write(to: path)
            print("工作台检查图：\(path.path)")
        }
        var host = install(.dark)
        var table = try requireTable(host)
        // Two jobs, then the pen flourish that closes today's list.
        #expect(table.numberOfRows == 3, "侧边栏应展示两条任务和列表结尾")
        table.selectRowIndexes(IndexSet(integer: 0), byExtendingSelection: false)
        settle(host)
        table.selectRowIndexes(IndexSet(integer: 2), byExtendingSelection: false)
        settle(host)
        #expect(state.selectedJobID == "first", "点列表结尾不得改变或清空所选任务")
        table.selectRowIndexes(IndexSet(integer: 1), byExtendingSelection: false)
        settle(host)
        #expect(state.selectedJobID == "second", "原生列表选择第二行必须传回任务状态")
        try captureWorkbench("second-dark", scheme: .dark)
        try captureWorkbench("second-light", scheme: .light)
        host = install(.dark)
        table = try requireTable(host)
        table.selectRowIndexes(IndexSet(integer: 0), byExtendingSelection: false)
        settle(host)
        #expect(state.selectedJobID == "first", "原生列表必须支持返回第一行")
        try captureWorkbench("first-dark", scheme: .dark)
        try captureWorkbench("first-light", scheme: .light)
        host = install(.dark)
        table = try requireTable(host)
        state.filter = .attention
        settle(host)
        #expect(state.selectedJobID == "second", "筛选后必须选择需处理任务")
        try captureWorkbench("attention-dark", scheme: .dark)
        try captureWorkbench("attention-light", scheme: .light)
        host = install(.dark)
        table = try requireTable(host)
        #expect(table.numberOfRows == 2 && table.selectedRow == 0, "筛选后的原生高亮必须与详情选择一致")
        table.deselectAll(nil)
        settle(host)
        #expect(state.selectedJobID == "second", "原生列表清除选择时不能让非空详情消失")
    }

    @MainActor
    @Test func testVisibleJobSelectionStaysInSync() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-selection-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        let active = Job(id: "active", status: .downloading)
        let draft = Job(id: "draft", status: .awaitingConfirmation)
        let success = Job(id: "success", status: .succeeded)
        state.jobs = [active, draft, success]
        #expect(state.selectedJobID == "active", "加载任务后应自动选择首条可见任务")
        state.selectedJobID = "draft"
        state.selectJob(nil)
        #expect(state.selectedJobID == "draft", "列表短暂清空选择不得丢失仍可见的选中任务")
        state.jobs = [active, draft, success]
        #expect(state.selectedJobID == "draft", "刷新不得把用户选择重置为首条")
        state.filter = .succeeded
        #expect(state.selectedJobID == "success", "成功筛选必须立即选择可见任务，无需依赖侧边栏出现")
        state.filter = .attention
        #expect(state.selectedJobID == "draft", "需处理筛选应展示草稿详情")
        state.filter = .active
        #expect(state.selectedJobID == "active", "处理中筛选应展示活动任务")
        state.jobs = [Job(id: "active", status: .awaitingConfirmation), draft, success]
        #expect(state.selectedJobID == nil, "任务离开当前筛选时应清空选中项")
        state.filter = .attention
        #expect(state.selectedJobID != nil, "从空筛选返回时应恢复详情")
        state.selectedJobID = "draft"
        state.filter = .all
        #expect(state.selectedJobID == "draft", "仍可见的选择应跨筛选保留")
        state.jobs = []
        #expect(state.selectedJobID == nil, "清空列表不得留下过期选择")
    }

    @MainActor
    @Test func testNewTaskShowsWelcomeUntilAJobIsPicked() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-new-task-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        MockURLProtocol.handler = { request in
            if request.httpMethod == "DELETE" {
                return (response(for: request), [Data(#"{}"#.utf8)])
            }
            throw unexpectedRequest("新建整理不得请求其他接口")
        }
        let state = isolatedAppState(root: root)
        state.health = readyHealthStatus()
        let active = Job(id: "active", status: .downloading)
        let done = Job(id: "done", status: .succeeded)
        let stale = Job(id: "stale", status: .cancelled)
        state.jobs = [active, done, stale]
        #expect(state.selectedJobID == "active", "有任务时默认选中首条")

        await state.startNewTask()
        #expect(state.composingNewTask && state.selectedJobID == nil, "新建整理必须清空选择，让详情区回到欢迎页")
        #expect(state.newTaskRequests == 1, "每次新建都要计数，欢迎页才能重新招呼并聚焦输入框")
        state.jobs = [active, done, stale]
        state.selectJob(nil)
        state.filter = .succeeded
        state.filter = .all
        #expect(state.selectedJobID == nil, "刷新、列表清空绑定或切换筛选都不得把选择拉回首条")
        await state.performConfirmation(.delete(stale))
        #expect(state.composingNewTask && state.selectedJobID == nil, "新建页上删除别的任务不得跳走")

        state.selectJob("done")
        #expect(!state.composingNewTask && state.selectedJobID == "done", "点选任务即结束新建页")
        await state.startNewTask()
        #expect(state.newTaskRequests == 2, "再次新建应再次计数")
        state.selectedJobID = "active"
        #expect(!state.composingNewTask, "提交或其他路径选中任务后应离开新建页")
    }

    @MainActor
    @Test func testSubmitRevealsNewJobsEvenIfCurrentFilterWouldHideThem() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-submit-filter-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let client = makeClient()
        MockURLProtocol.handler = { request in
            try #require(request.url?.path == "/api/jobs", "提交必须打到创建接口")
            let payload = #"{"jobs":[{"id":"new","status":"queued"}],"skipped":[],"failed":[]}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        let state = isolatedAppState(root: root, client: client)
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        state.filter = .succeeded
        state.jobs = [Job(id: "old", status: .succeeded, completedAt: "2026-08-23T12:00:00+08:00")]
        state.selectedJobID = "old"
        state.input = "https://v.douyin.com/new/"

        await state.submit()

        #expect(state.input.isEmpty, "提交成功后应清空输入")
        #expect(state.jobs.contains(where: { $0.id == "new" }), "新任务必须进入列表")
        #expect(state.filteredJobs.contains(where: { $0.id == "new" }), "新任务必须在当前筛选下可见")
        #expect(state.selectedJobID == "new", "提交后应选中新任务，用户才能看到处理进度")
    }

    private func singaporeCalendar() -> Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "Asia/Singapore")!
        calendar.locale = Locale(identifier: "zh_CN")
        return calendar
    }

    private func calendarDate(_ year: Int, _ month: Int, _ day: Int, calendar: Calendar) -> Date {
        calendar.date(from: DateComponents(year: year, month: month, day: day))!
    }

    private func localCompletedAt(daysAgo: Int, hour: Int, minute: Int = 0, calendar: Calendar = .autoupdatingCurrent) -> String {
        let day = calendar.date(byAdding: .day, value: -daysAgo, to: calendar.startOfDay(for: Date()))!
        let instant = calendar.date(byAdding: DateComponents(hour: hour, minute: minute), to: day)!
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withColonSeparatorInTimeZone]
        formatter.timeZone = calendar.timeZone
        return formatter.string(from: instant)
    }

    private func historyJob(id: String, daysAgo: Int, hour: Int, minute: Int = 0) -> Job {
        Job(id: id, status: .succeeded, completedAt: localCompletedAt(daysAgo: daysAgo, hour: hour, minute: minute))
    }

    @Test func testISOStampLocalDateTimeTextUsesTargetTimeZone() throws {
        let losAngeles = try #require(TimeZone(identifier: "America/Los_Angeles"), "测试必须能创建洛杉矶时区")
        for zoneless in ["2026-09-14T12:59:00", "2026-09-14T12:59:00.123456", "2026-09-14 12:59:00"] {
            #expect(ISOStamp.parse(zoneless) == nil, "不带时区的时间不是当前格式，必须解析失败：\(zoneless)")
        }
        #expect(ISOStamp.parse("not-a-date") == nil && ISOStamp.parse("") == nil, "无效时间必须返回 nil")
        #expect(
            ISOStamp.localDateTimeText("2026-09-14T12:59:00Z", timeZone: losAngeles) == "2026-09-14 05:59",
            "UTC 2026-09-14 12:59 在洛杉矶夏令时应显示为 05:59"
        )
        #expect(
            ISOStamp.localDateTimeText("2026-01-15T12:59:00Z", timeZone: losAngeles) == "2026-01-15 04:59",
            "洛杉矶冬令时应使用 UTC-8"
        )
        #expect(
            ISOStamp.localDateTimeText("2026-09-14T00:30:00Z", timeZone: losAngeles) == "2026-09-13 17:30",
            "时区转换跨日期时应显示前一天"
        )
        #expect(
            ISOStamp.localDateTimeText("2026-09-14T00:59:00.123456+00:00", timeZone: losAngeles) == "2026-09-13 17:59",
            "带偏移和小数秒的 ISO 时间应正确格式化并忽略小数秒显示"
        )
        #expect(
            ISOStamp.localDateTimeText("2026-09-14T05:59:00-07:00", timeZone: losAngeles) == "2026-09-14 05:59",
            "带负时区偏移的 ISO 时间应按其绝对时刻转换"
        )
        #expect(
            ISOStamp.localDateTimeText("not-a-timestamp", timeZone: losAngeles) == nil,
            "无效时间不得生成本地显示文本"
        )
        #expect(
            ISOStamp.localDateTimeText(nil, timeZone: losAngeles) == nil,
            "缺失时间不得生成本地显示文本"
        )
    }

    @Test func testHistoryArchiveUsesLocalCalendarAndFiveCalendarMonths() throws {
        let calendar = singaporeCalendar()
        let january = calendar.date(from: DateComponents(year: 2027, month: 1, day: 15))!
        let leapYearJune = calendar.date(from: DateComponents(year: 2024, month: 6, day: 30))!
        #expect(
            HistoryArchive.windowStart(now: january, calendar: calendar)
                == calendarDate(2026, 9, 1, calendar: calendar),
            "五个月窗口必须正确跨年"
        )
        #expect(
            HistoryArchive.windowStart(now: leapYearJune, calendar: calendar)
                == calendarDate(2024, 2, 1, calendar: calendar),
            "五个月窗口必须包含闰年二月"
        )
        let now = calendar.date(from: DateComponents(year: 2026, month: 8, day: 11, hour: 18, minute: 30))!
        let jobs = [
            Job(id: "today", status: .succeeded, completedAt: "2026-08-10T16:00:00+00:00"),
            Job(id: "today-late", status: .succeeded, completedAt: "2026-08-11T09:00:00+08:00"),
            Job(id: "yesterday", status: .succeeded, completedAt: "2026-08-10T15:59:59+00:00"),
            Job(id: "window-start", status: .succeeded, completedAt: "2026-04-01T00:00:00+08:00"),
            Job(id: "before-window", status: .succeeded, completedAt: "2026-03-31T15:59:59+00:00"),
            Job(id: "missing", status: .succeeded, updatedAt: "2026-08-10T18:00:00+08:00", completedAt: "not-a-timestamp"),
        ]
        let buckets = HistoryArchive.buckets(jobs: jobs, now: now, calendar: calendar)
        #expect(buckets.count == 133, "4 月 1 日到 8 月 11 日必须生成 133 个连续日期桶")
        #expect(
            calendar.isDate(buckets[0].day, inSameDayAs: calendarDate(2026, 4, 1, calendar: calendar)),
            "日期桶最左侧必须是五个月窗口首月的第一天"
        )
        #expect(
            calendar.isDate(buckets.last!.day, inSameDayAs: now),
            "日期桶最右侧必须是今天"
        )
        for index in 1..<buckets.count {
            let expected = calendar.date(byAdding: .day, value: 1, to: buckets[index - 1].day)
            #expect(buckets[index].day == expected, "日期桶必须按从旧到新连续排列")
        }

        let today = buckets.last!
        let todayIDs = today.jobs.map(\.id)
        let windowStartIDs = buckets[0].jobs.map(\.id)
        #expect(today.count == 2 && todayIDs == ["today-late", "today"], "今天应按录入时间倒序计数")
        #expect(buckets[buckets.count - 2].count == 2, "昨天应计入 UTC 边界前的记录和回退时间戳")
        #expect(windowStartIDs == ["window-start"], "五个月窗口起点当天必须保留")
        #expect(!buckets.contains(where: { $0.jobs.contains(where: { $0.id == "before-window" }) }), "窗口起点之前的记录不得进入历史")
        #expect(HistoryArchive.availableBuckets(in: buckets).map(\.day).count == 3, "日期选项只能包含有录入的日期")
        #expect(today.menuTitle(calendar: calendar) == "8 月 11 日 · 2 条", "中文日期和计数保持原样")
        #expect(today.menuTitle(calendar: calendar, language: .english) == "8/11 · 2 entries", "英文日期选项不得含中文")
        #expect(
            today.accessibilityLabel(isSelected: true, calendar: calendar, language: .english)
                == "2026/8/11, 2 entries, selected",
            "英文热力图无障碍标签不得含中文"
        )

        #expect(HistoryArchive.defaultDay(in: buckets) == today.day, "首次进入应选择最近非空日期")
        #expect(
            HistoryArchive.latestJobID(on: today.day, jobs: jobs, calendar: calendar) == "today-late",
            "应选中该日最新记录"
        )

        let emptyDay = buckets[1].day
        #expect(buckets[1].count == 0, "用于空日期断言的桶必须为空")
        let keptEmpty = HistoryArchive.reconciledDay(selected: emptyDay, buckets: buckets, calendar: calendar)
        #expect(keptEmpty == today.day, "空日期不得成为选择项，应回退到最近非空日期")
        let expired = calendarDate(2026, 3, 31, calendar: calendar)
        let fallback = HistoryArchive.reconciledDay(selected: expired, buckets: buckets, calendar: calendar)
        #expect(fallback == today.day, "离开窗口的日期应回退到最近非空日期")

        let emptyBuckets = HistoryArchive.buckets(jobs: [], now: now, calendar: calendar)
        #expect(HistoryArchive.defaultDay(in: emptyBuckets) == nil, "没有记录时日期选择必须为空")
    }

    @Test func testHistoryWindowUsesGregorianMonthsUnderOtherCalendars() throws {
        var persian = Calendar(identifier: .persian)
        persian.timeZone = singaporeCalendar().timeZone
        let gregorian = singaporeCalendar()
        let now = gregorian.date(from: DateComponents(year: 2026, month: 9, day: 29, hour: 12))!
        #expect(
            HistoryArchive.windowStart(now: now, calendar: persian) == calendarDate(2026, 5, 1, calendar: gregorian),
            "系统历法不是公历时，历史窗口仍须与 worker 一样从公历五个月前的一号开始"
        )
        let jobs = [Job(id: "may", status: .succeeded, completedAt: "2026-05-10T12:00:00+08:00")]
        let buckets = HistoryArchive.buckets(jobs: jobs, now: now, calendar: persian)
        #expect(
            buckets.contains(where: { $0.jobs.map(\.id) == ["may"] }),
            "worker 返回的公历窗口内记录不得被本地历法的窗口过滤掉"
        )
    }

    @Test func testResearchStatusPrefersLiveJobStateOverCachedDraft() throws {
        let draft = JobDraft(
            title: "草稿",
            category: "学习",
            unresolved: [],
            markdown: "# 草稿",
            targetPath: "",
            researchState: ResearchState(provider: "bailian", status: "completed", searchCount: 3)
        )
        var job = Job(id: "re-verify", status: .verifying)
        job.details = JobDetails(researchState: ResearchState(provider: "firecrawl", status: "searching", searchCount: 1))
        #expect(
            job.liveResearchState(draft: draft).status == "searching",
            "重新核实时状态卡必须显示实时的检索状态，而不是上一轮草稿的完成状态"
        )
        let idle = Job(id: "first-draft", status: .awaitingConfirmation)
        #expect(
            idle.liveResearchState(draft: draft).status == "completed",
            "任务本身没有检索状态时才回退到草稿缓存"
        )
    }

    @Test func testHistoryActivityLayoutUsesSundayRowsAndWeekColumns() throws {
        let calendar = singaporeCalendar()
        let now = calendar.date(from: DateComponents(year: 2026, month: 8, day: 11, hour: 18))!
        let buckets = HistoryArchive.buckets(jobs: [], now: now, calendar: calendar)
        let gridStart = try #require(HistoryCalendarGrid.gridStart(for: buckets, calendar: calendar), "热力图必须生成周起点")
        let aprilFirst = calendarDate(2026, 4, 1, calendar: calendar)
        let aprilFifth = calendarDate(2026, 4, 5, calendar: calendar)
        let firstPosition = HistoryCalendarGrid.position(of: aprilFirst, gridStart: gridStart, calendar: calendar)
        let sundayPosition = HistoryCalendarGrid.position(of: aprilFifth, gridStart: gridStart, calendar: calendar)
        #expect(firstPosition.column == 0 && firstPosition.row == 3, "4 月 1 日星期三应位于首列第四行")
        #expect(sundayPosition.column == 1 && sundayPosition.row == 0, "下一周星期日应换列并位于第一行")
        let markers = HistoryCalendarGrid.monthMarkers(for: buckets, calendar: calendar)
        #expect(markers.count == 5, "五个自然月必须各有一个月份标签")
        #expect(markers.map(\.column) == markers.map(\.column).sorted(), "月份标签必须按周列递增")
    }

    @Test func testHistoryIntensityIsMonotonicAndClamped() throws {
        #expect(HistoryArchive.intensity(count: 0, maxCount: 8) == 0, "空日期强度必须是 0")
        #expect(HistoryArchive.intensity(count: 1, maxCount: 8) == 1, "最小非空计数必须是 1")
        #expect(HistoryArchive.intensity(count: 8, maxCount: 8) == 4, "窗口最大计数必须是 4")
        var previous = 0
        for count in 1...8 {
            let level = HistoryArchive.intensity(count: count, maxCount: 8)
            #expect((1...4).contains(level), "非空强度必须限制在 1～4")
            #expect(level >= previous, "强度必须随数量单调增加")
            previous = level
        }
        #expect(HistoryArchive.intensity(count: 1, maxCount: 1) == 4, "只有一天有记录时应落到最深一档")
    }

    @MainActor
    @Test func testHistoryDateSelectionRefreshAndDelete() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-history-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let recentB = historyJob(id: "recent-b", daysAgo: 1, hour: 18)
        let recentA = historyJob(id: "recent-a", daysAgo: 1, hour: 10)
        let older = historyJob(id: "older", daysAgo: 5, hour: 12)
        let calendar = Calendar.autoupdatingCurrent
        let recentDay = calendar.startOfDay(for: recentB.ingestInstant!)
        let today = calendar.startOfDay(for: Date())
        let payload = historyJobsJSON([recentB, recentA, older])

        MockURLProtocol.handler = { request in
            if request.url?.path == "/api/jobs" {
                return (response(for: request), [Data(payload.utf8)])
            }
            if request.httpMethod == "DELETE" {
                return (response(for: request), [Data(#"{}"#.utf8)])
            }
            return (
                response(for: request),
                [settingsStatusJSON()]
            )
        }
        let state = isolatedAppState(root: root)
        state.health = readyHealthStatus()

        await state.switchView()
        #expect(state.view == .history, "应进入历史页")
        #expect(state.selectedHistoryDay == recentDay, "首次进入应选择最近非空日期")
        #expect(state.selectedJobID == "recent-b", "应选中该日最新记录")
        #expect(state.filteredJobs.map(\.id) == ["recent-b", "recent-a"], "左侧只能看到所选日期的记录")

        state.selectHistoryDay(today)
        #expect(state.selectedHistoryDay == recentDay, "空日期不可点击，不得改变当前日期")
        #expect(state.filteredJobs.map(\.id) == ["recent-b", "recent-a"], "空日期不得清空当前记录")
        #expect(state.selectedJobID == "recent-b", "空日期不得清除当前选中记录")

        await state.refresh()
        #expect(state.selectedHistoryDay == recentDay, "刷新后必须保持现有非空日期")
        #expect(state.filteredJobs.map(\.id) == ["recent-b", "recent-a"], "刷新后必须保持该日记录")

        state.selectedHistoryDay = calendar.date(byAdding: .day, value: -40, to: today)
        await state.refresh()
        #expect(state.selectedHistoryDay == recentDay, "日期离开窗口后应回退到最近非空日期")
        #expect(state.selectedJobID == "recent-b", "回退后应选中该日最新记录")

        await state.performConfirmation(.delete(recentB))
        #expect(state.selectedHistoryDay == recentDay, "删除后必须保留当前日期")
        #expect(state.selectedJobID == "recent-a", "删除当前记录后应选择同日下一条")
        #expect(state.filteredJobs.map(\.id) == ["recent-a"], "方格计数应随删除立即更新")
        #expect(
            state.historyBuckets.first(where: { $0.day == recentDay })?.count == 1,
            "删除后当天计数必须减少"
        )

        await state.performConfirmation(.delete(recentA))
        let olderDay = calendar.startOfDay(for: older.ingestInstant!)
        #expect(state.selectedHistoryDay == olderDay, "同日已空时应回退到最近的非空日期")
        #expect(state.filteredJobs.map(\.id) == ["older"], "回退后应显示最近非空日期的记录")
        #expect(state.selectedJobID == "older", "回退后应选中该日最新记录")

        await state.switchView()
        #expect(state.view == .current, "应回到当前进程页")
        #expect(state.selectedHistoryDay == nil, "离开历史页必须清理日期状态")
        // The mock still serves the original list, including both confirmed deletions.
        #expect(state.jobs.map(\.id) == ["older"], "旧列表不得让已删除的任务重新出现")
        #expect(state.selectedJobID == "older", "返回进程页时应自动选中首条仍然可见的任务")
    }

    @MainActor
    @Test func testCancelledJobDeleteSelectsNextVisibleJob() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-cancel-delete-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let newer = Job(
            id: "c-new",
            status: .cancelled,
            createdAt: "2026-08-10T12:00:00Z",
            updatedAt: "2026-08-10T12:00:00Z"
        )
        let older = Job(
            id: "c-old",
            status: .cancelled,
            createdAt: "2026-08-10T11:00:00Z",
            updatedAt: "2026-08-10T11:00:00Z"
        )
        let queued = Job(
            id: "q1",
            status: .queued,
            createdAt: "2026-08-10T13:00:00Z",
            updatedAt: "2026-08-10T13:00:00Z"
        )
        let delete = Confirmation.delete(newer)
        #expect(delete.title == "删除任务？", "取消任务确认框标题必须使用删除任务文案")
        #expect(
            delete.message == "将清理该任务的临时文件，并从工作台移除。不会改动 Obsidian 笔记。",
            "取消任务确认框必须说明会清理临时文件且不改笔记"
        )
        #expect(Confirmation.delete(historyJob(id: "h1", daysAgo: 1, hour: 12)).title == "删除历史记录？", "成功历史删除文案不得被取消任务文案替换")

        MockURLProtocol.handler = { request in
            if request.httpMethod == "DELETE" {
                return (response(for: request), [Data(#"{}"#.utf8)])
            }
            throw unexpectedRequest("删除取消任务时不得请求其他接口")
        }
        let state = isolatedAppState(root: root)
        state.health = readyHealthStatus()
        state.view = .current
        state.jobs = [newer, older, queued]
        state.selectedJobID = "c-new"

        #expect(state.filteredJobs.map(\.id) == ["q1", "c-new", "c-old"], "当前列表应按活动任务优先再按时间倒序")

        await state.performConfirmation(.delete(newer))
        #expect(!state.jobs.contains(where: { $0.id == "c-new" }), "取消任务删除后必须立即从当前列表消失")
        #expect(state.selectedJobID == "c-old", "删除当前选中项后应选中下一条可见任务")

        await state.performConfirmation(.delete(older))
        #expect(state.selectedJobID == "q1", "删除最后一条取消任务后应选中仍可见的排队任务")

        state.jobs = [Job(id: "only", status: .cancelled)]
        state.selectedJobID = "only"
        await state.performConfirmation(.delete(Job(id: "only", status: .cancelled)))
        #expect(state.jobs.isEmpty, "删除唯一任务后列表应为空")
        #expect(state.selectedJobID == nil, "没有剩余任务时选中项必须为空")
    }

    private func historyJobsJSON(_ jobs: [Job]) -> String {
        let items = jobs.map { job -> String in
            let completed = job.completedAt ?? ""
            return "{\"id\":\"\(job.id)\",\"status\":\"succeeded\",\"completed_at\":\"\(completed)\"}"
        }
        return "{\"jobs\":[\(items.joined(separator: ","))],\"revision\":0}"
    }

    @Test func testFailedJobsWithEmptyCompletedAtSortByUpdateTime() throws {
        // The worker sends completed_at as "" for a job that failed before finishing.
        let payload = #"""
        [{"id":"z-old","status":"failed","created_at":"2026-09-29T09:59:00+08:00","updated_at":"2026-09-29T10:00:00+08:00","completed_at":""},
         {"id":"a-new","status":"failed","created_at":"2026-09-29T11:59:00+08:00","updated_at":"2026-09-29T12:00:00+08:00","completed_at":""},
         {"id":"m-success","status":"succeeded","created_at":"2026-09-29T10:30:00+08:00","updated_at":"2026-09-29T11:00:00+08:00","completed_at":"2026-09-29T11:00:00+08:00"}]
        """#
        let jobs = try JSONDecoder().decode([Job].self, from: Data(payload.utf8))
        #expect(jobs.first?.completedAt == "", "测试须使用真实的空字符串 completed_at")
        #expect(
            jobs.sorted(by: JobOrdering.before).map(\.id) == ["a-new", "m-success", "z-old"],
            "空 completed_at 必须回退到更新时间，与后端排序一致"
        )
    }

    @Test func testInputFilteringSortingAndViews() throws {
        let urls = VideoLinkInput.urls(in: "复制 https://v.douyin.com/abc/。 重复 https://v.douyin.com/abc/ 其他 https://example.com/no")
        #expect(urls.map(\.absoluteString) == ["https://v.douyin.com/abc/"], "应只识别并去重抖音链接")
        let markdownShare = "9.74 aaa:/ 01/13 p\\@q.Rk :7pm 示例教程-进阶篇 # 示例 # 教程 # 样本 [https://v.douyin.com/SampleLink01/](https://v.douyin.com/SampleLink01/) 复制此链接，打开Dou音搜索，直接观看视频！"
        #expect(VideoLinkInput.urls(in: markdownShare).map(\.absoluteString) == ["https://v.douyin.com/SampleLink01/"], "Markdown 分享链接应只识别干净短链")
        let onboardingShare = "5.64 z@G.Vl 05/18 :9pm Rxf:/ 示例入职指南 # 示例# 求职# 样本# 新人# 入职  https://v.douyin.com/Sample-Link02/ 复制此链接，打开Dou音搜索，直接观看视频！"
        let gatewayShare = "6.97 :9pm lca:/ g@O.xs 02/01 什么是示例网关？为什么请求不直接访问后端？ 示例网关是放在后端前面的一层服务，它先接收请求，再把请求转交给对应的后端处理。调用方只看到一个统一入口，并不知道后面有多少个实例。示例网关可以隐藏内部地址、集中做权限检查，还能统一处理限流、缓存、HTTPS 配置等事务，是示例系统里常见的基础组件。# 示例 # 教程 # 样本# 网关 # 后端  https://v.douyin.com/SampleLink03/ 复制此链接，打开Dou音搜索，直接观看视频！"
        #expect(
            VideoLinkInput.urls(in: onboardingShare).map(\.absoluteString) == ["https://v.douyin.com/Sample-Link02/"],
            "抖音分享文本应识别短链，而不是把 z@G.Vl 或 Rxf:/ 当成网址"
        )
        #expect(
            VideoLinkInput.urls(in: gatewayShare).map(\.absoluteString) == ["https://v.douyin.com/SampleLink03/"],
            "正文里的 HTTPS 一词不得被当成链接"
        )
        #expect(
            VideoLinkInput.urls(in: onboardingShare + "\n" + gatewayShare).map(\.absoluteString)
                == ["https://v.douyin.com/Sample-Link02/", "https://v.douyin.com/SampleLink03/"],
            "一次粘贴两条分享文本应保序识别两条短链"
        )
        #expect(
            !VideoLinkInput.urls(in: "HTTPS://V.DOUYIN.COM/video").isEmpty,
            "大写 scheme 必须识别，与后端 URL 契约一致"
        )
        #expect(
            VideoLinkInput.urls(in: "https://www.iesdouyin.com/share/video/7000000000000000001/")
                .map(\.absoluteString)
                == ["https://www.iesdouyin.com/share/video/7000000000000000001/"],
            "官方分享域 iesdouyin.com 必须识别"
        )
        #expect(
            VideoLinkInput.urls(in: "https://iesdouyin.com.evil.com/share/video/1").isEmpty,
            "iesdouyin.com 的后缀仿冒域必须排除"
        )
        #expect(
            VideoLinkInput.urls(in: "https://v.douyin.com/abc。").map(\.absoluteString) == ["https://v.douyin.com/abc"],
            "中文句号必须剥离，与后端 SHARED_CASES 一致"
        )
        #expect(
            VideoLinkInput.urls(in: "https://v.douyin.com/abc)").map(\.absoluteString) == ["https://v.douyin.com/abc"],
            "半角右括号必须剥离"
        )
        #expect(
            VideoLinkInput.urls(in: "https://douyin.com.evil.com/x").isEmpty
                && VideoLinkInput.urls(in: "https://douyin.com.cn/x").isEmpty,
            "douyin.com 的后缀仿冒域必须排除"
        )
        #expect(
            VideoLinkInput.urls(in: "www.douyin.com/video").isEmpty,
            "没有 scheme 的主机名不得识别"
        )
        #expect(
            VideoLinkInput.urls(in: "https://v.douyin.com/abc%20def").map(\.absoluteString)
                == ["https://v.douyin.com/abc%20def"],
            "合法百分号序列必须保留"
        )
        let tooMany = (1...21).map { "https://v.douyin.com/\($0)/" }.joined(separator: "\n")
        #expect(VideoLinkInput.urls(in: tooMany).count == 21, "输入层应稳定识别超过上限的链接供 UI 拒绝")
        #expect(VideoLinkInput.urls(in: "https://user:pass@v.douyin.com/abc").isEmpty, "带用户名口令的抖音 URL 不得进入提交")
        #expect(VideoLinkInput.urls(in: "https://user@v.douyin.com/abc").isEmpty, "只有用户名的 userinfo 也不得进入提交")
        #expect(VideoLinkInput.urls(in: "https://v.douyin.com@evil.com/abc").isEmpty, "userinfo 主机混淆不得被当成抖音链接")
        #expect(
            VideoLinkInput.urls(in: "看 https://youtu.be/abc123 和 https://www.bilibili.com/video/BV1xx411c7mD/ 还有 https://b23.tv/AbC1，")
                .map(\.absoluteString)
                == ["https://youtu.be/abc123", "https://www.bilibili.com/video/BV1xx411c7mD/", "https://b23.tv/AbC1"],
            "YouTube、B站和 B站短链都必须识别"
        )
        #expect(
            VideoLinkInput.urls(in: "https://youtube.com.evil.com/watch?v=1 https://notbilibili.com/video/1 https://b23.tv.evil.com/x").isEmpty,
            "YouTube 与 B站的后缀仿冒域必须排除"
        )
        #expect(VideoLinkInput.urls(in: "https://v%2edouyin.com/abc").isEmpty, "主机名里的百分号编码不得解码成抖音域")
        #expect(VideoLinkInput.urls(in: "javascript:alert(1)").isEmpty, "javascript: 不得被识别为链接")
        #expect(VideoLinkInput.urls(in: "file:///etc/passwd").isEmpty, "file: 不得被识别为链接")
        #expect(VideoLinkInput.urls(in: "data:text/html,hi").isEmpty, "data: 不得被识别为链接")
        #expect(VideoLinkInput.urls(in: "https://v.douyin.com/abc%0d%0aX:1").isEmpty, "含 CRLF 百分号编码的抖音 URL 必须拒绝")
        #expect(
            VideoLinkInput.urls(in: "https://v.douyin.com/abc?foo=bar&x=1").map(\.absoluteString)
                == ["https://v.douyin.com/abc?foo=bar&x=1"],
            "合法 query 必须保留"
        )

        let active = Job(id: "active", status: .analyzing, updatedAt: "2026-08-23T10:00:00+08:00")
        let latest = Job(id: "latest", status: .succeeded, completedAt: "2026-08-23T12:00:00+08:00")
        let old = Job(id: "old", status: .failed, updatedAt: "2026-08-22T12:00:00+08:00")
        let ordered = [old, latest, active].sorted(by: JobOrdering.before)
        #expect(ordered.map(\.id) == ["active", "latest", "old"], "处理中任务应置顶，其余按最近时间倒序")
        #expect(JobFilter.active.matches(active, view: .current), "处理中筛选应包含活动任务")
        #expect(!JobFilter.attention.matches(latest, view: .current), "失败/需处理筛选不应包含成功任务")
        #expect(JobFilter.attention.matches(latest, view: .history), "历史视图不应用当前任务筛选")

        let snapshot = Job(id: "active", status: .succeeded, progress: 100)
        let replaced = JobCollection.upserting(snapshot, into: [active, old])
        #expect(replaced.count == 2 && replaced.first?.status == .succeeded, "SSE 补偿快照应覆盖同 ID 旧状态")
    }

    @Test func testKnowledgeFlowMapsEveryJobStatus() throws {
        let mapping: [JobStatus: KnowledgeFlowStage] = [
            .queued: .acquire,
            .downloading: .acquire,
            .transcribing: .transcribe,
            .analyzing: .understand,
            .verifying: .verify,
            .organizing: .store,
            .awaitingConfirmation: .store,
            .succeeded: .store,
            .needsAction: .store,
            .failed: .acquire,
            .cancelled: .acquire,
        ]
        #expect(Set(JobStatus.allCases) == Set(mapping.keys), "每个 JobStatus 都必须有阶段映射")
        for status in JobStatus.allCases {
            let stage = mapping[status]!
            #expect(
                KnowledgeFlow.stage(for: status) == stage,
                "\(status.rawValue) 应映射到 \(stage.label)，实际是 \(KnowledgeFlow.stage(for: status).label)"
            )
        }

        let succeeded = KnowledgeFlow.snapshot(status: .succeeded)
        #expect(succeeded.outcome == .succeeded, "成功任务应点亮全部节点")
        for stage in KnowledgeFlowStage.allCases {
            #expect(succeeded.kind(for: stage) == .complete, "成功后 \(stage.label) 应为完成态")
        }

        let failed = KnowledgeFlow.snapshot(status: .failed, stageCode: "stage.analyzing")
        #expect(failed.stage == .understand && failed.outcome == .warning, "失败应停在对应节点并转为警示")
        #expect(failed.kind(for: .acquire) == .complete, "失败节点之前应保持点亮")
        #expect(failed.kind(for: .understand) == .warning, "失败节点应为警示态")
        #expect(failed.kind(for: .verify) == .pending, "失败节点之后不得点亮")

        let qualityGate = KnowledgeFlow.snapshot(status: .needsAction, stageCode: "stage.quality_blocked")
        #expect(qualityGate.stage == .store && qualityGate.kind(for: .store) == .warning, "质量门应停在入库警示")

        let awaiting = KnowledgeFlow.snapshot(status: .awaitingConfirmation, stageCode: "stage.awaiting_confirmation")
        #expect(awaiting.stage == .store && awaiting.outcome == .running, "待确认应停在入库且不显示为失败")
        #expect(awaiting.kind(for: .store) == .current, "待确认入库节点应为当前态")
        #expect(awaiting.kind(for: .verify) == .complete, "待确认核实节点应保持完成")

        let cancelled = KnowledgeFlow.snapshot(status: .cancelled, stageCode: "stage.cancelled")
        #expect(cancelled.stage == .acquire && cancelled.outcome == .cancelled, "排队取消应停在获取")

        let inferred = KnowledgeFlow.snapshot(
            status: .failed,
            timings: ["download": 4, "transcribe": 12, "analysis": 8]
        )
        #expect(inferred.stage == .understand, "缺少 stage 文案时，应按已完成耗时推断失败节点")

        let analysisByProgress = KnowledgeFlow.snapshot(
            status: .failed,
            timings: ["search": 12, "render": 4],
            progress: 58
        )
        #expect(
            analysisByProgress.stage == .understand,
            "只有 58% 进度时应映射到理解阶段，而不是被后续计时覆盖"
        )
    }

    /// `test_cross_language_contracts.py` checks that `KnowledgeFlow.workerStages`
    /// names every stage code the worker sends.
    @Test func testKnowledgeFlowMapsEveryWorkerStageCode() throws {
        let samples: [(AppText, KnowledgeFlowStage)] = [
            (.localized("stage.fetching_video", ["platform": .localized("platform.douyin")]), .acquire),
            (.localized("stage.transcribing_local_progress", ["engine": .localized("engine.apple"), "percent": .number(40)]), .transcribe),
            (.localized("stage.vision_look", ["done": .number(4), "total": .number(8)]), .understand),
            (.localized("stage.verifying_query", ["query": .verbatim("如何生成草稿并写入笔记")]), .verify),
            (.localized("stage.draft_reverified"), .store),
        ]
        for (stage, expected) in samples {
            let actual = Job(id: "j", status: .failed, progress: 0, stage: stage).knowledgeFlow.stage
            #expect(actual == expected, "“\(stage.resolved(.chinese))”应停在\(expected.label)，实际是\(actual.label)")
        }
        for (code, expected) in KnowledgeFlow.workerStages {
            let cleaned = AppText.localized("stage.temp_cleaned", ["stage": .localized(code)])
            let actual = Job(id: "j", status: .failed, progress: 0, stage: cleaned).knowledgeFlow.stage
            #expect(actual == expected, "清理临时文件后“\(code)”仍应停在\(expected.label)，实际是\(actual.label)")
        }
    }

    @Test func testKnowledgeFlowRestartsWhenDraftIsReverified() throws {
        var displayed = KnowledgeFlow.snapshot(status: .awaitingConfirmation).stage
        var previous = JobStatus.awaitingConfirmation
        var seen: [KnowledgeFlowStage] = []
        for status: JobStatus in [.verifying, .verifying, .awaitingConfirmation] {
            displayed = KnowledgeFlow.displayed(
                incoming: KnowledgeFlow.snapshot(status: status).stage,
                previousDisplayed: displayed,
                previousStatus: previous,
                currentStatus: status
            )
            seen.append(displayed)
            previous = status
        }
        #expect(seen == [.verify, .verify, .store], "草稿重新核实必须回到“核实”节点，完成后再到“入库”，实际：\(seen.map(\.label))")
    }

    @Test func testKnowledgeFlowAdvancesMonotonicallyWithoutReplayingCompletion() throws {
        let sequence: [JobStatus] = [
            .queued, .downloading, .transcribing, .analyzing, .verifying, .organizing, .succeeded, .succeeded,
        ]
        var displayed: KnowledgeFlowStage?
        var previous: JobStatus?
        var celebrated = false
        var celebrationCount = 0
        var seen: [KnowledgeFlowStage] = []

        for status in sequence {
            let snapshot = KnowledgeFlow.snapshot(status: status)
            let next = KnowledgeFlow.displayed(
                incoming: snapshot.stage,
                previousDisplayed: displayed,
                previousStatus: previous,
                currentStatus: status
            )
            if let displayed, status.isActive {
                #expect(next >= displayed, "活跃阶段不得回退：\(displayed.label) → \(next.label)")
            }
            displayed = next
            seen.append(next)
            if KnowledgeFlow.shouldCelebrate(from: previous, to: status, alreadyPlayed: celebrated) {
                celebrationCount += 1
                celebrated = true
            }
            previous = status
        }

        #expect(seen == [.acquire, .acquire, .transcribe, .understand, .verify, .store, .store, .store],
                   "SSE 快进应按获取→转写→理解→核实→入库推进")
        #expect(celebrationCount == 1, "完成反馈只能播放一次")
        #expect(
            !KnowledgeFlow.shouldCelebrate(from: .succeeded, to: .succeeded, alreadyPlayed: true),
            "后续 succeeded 快照不得再次庆祝"
        )
        #expect(
            !KnowledgeFlow.shouldCelebrate(from: nil, to: .succeeded, alreadyPlayed: false),
            "打开已完成任务不得补播完成反馈"
        )

        let late = KnowledgeFlow.displayed(
            incoming: .transcribe,
            previousDisplayed: .verify,
            previousStatus: .analyzing,
            currentStatus: .transcribing
        )
        #expect(late == .verify, "乱序 SSE 不得把轨道拉回更早阶段")

        let failedAtVerify = KnowledgeFlow.displayed(
            incoming: .verify,
            previousDisplayed: .store,
            previousStatus: .organizing,
            currentStatus: .failed
        )
        #expect(failedAtVerify == .verify, "终态可以停在真实失败节点，即使此前显示过更后的阶段")

        let retried = KnowledgeFlow.displayed(
            incoming: .acquire,
            previousDisplayed: .verify,
            previousStatus: .failed,
            currentStatus: .queued
        )
        #expect(retried == .acquire, "失败任务重新排队时必须把轨道重置到获取")

        #expect(
            KnowledgeFlow.shouldResetProgress(from: .failed, to: .queued),
            "失败后重新排队必须复位完成反馈"
        )
        #expect(
            KnowledgeFlow.shouldResetProgress(from: .succeeded, to: .queued),
            "完成后再次排队必须复位完成反馈"
        )
        #expect(
            !KnowledgeFlow.shouldResetProgress(from: .analyzing, to: .verifying),
            "正常推进不得复位完成反馈"
        )
        #expect(
            KnowledgeFlow.shouldCelebrate(from: .queued, to: .succeeded, alreadyPlayed: false),
            "重试成功应再播放一次完成反馈"
        )
        #expect(
            !KnowledgeFlow.shouldCelebrate(from: .queued, to: .succeeded, alreadyPlayed: true),
            "同一轮完成反馈不得重播"
        )
    }

    @MainActor
    @Test func testUnknownJobStatusDoesNotFailTheList() throws {
        let payload = Data(#"{"jobs":[{"id":"a","status":"pending_review"},{"id":"b","status":"queued"}],"revision":0}"#.utf8)
        let list = try JSONDecoder().decode(JobListResponse.self, from: payload)
        #expect(list.jobs.count == 2, "一条未知状态不得让整个任务列表解码失败")
        #expect(list.jobs[0].status == .unknown("pending_review"), "未知状态应保留原文")
        #expect(list.jobs[0].status.label == "pending_review", "未知状态应显示原文")
        #expect(
            !list.jobs[0].canRetry && !list.jobs[0].canCommit && !list.jobs[0].canCancel && !list.jobs[0].canMove,
            "未知状态不得开放操作"
        )
        #expect(list.jobs[1].status == .queued, "同列表已知状态仍应正常解码")
    }

    @MainActor
    @Test func testSnapshotEventReplacesCurrentJobsAndIgnoresStaleRevision() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-sse-snapshot-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        let state = isolatedAppState(root: root)
        state.view = .current
        state.jobs = [
            Job(id: "gone", status: .queued),
            Job(id: "keep", status: .queued),
        ]
        state.selectedJobID = "gone"
        await state.applyStreamEvent(JobEventEnvelope(
            type: "snapshot",
            jobs: [Job(id: "keep", status: .queued), Job(id: "fresh", status: .queued)],
            revision: 5
        ))
        #expect(!state.jobs.contains(where: { $0.id == "gone" }), "snapshot 必须整体替换，删除的任务不得残留")
        #expect(Set(state.jobs.map(\.id)) == Set(["keep", "fresh"]), "snapshot 应只保留当前视图任务")
        #expect(state.selectedJobID == "keep" || state.selectedJobID == "fresh", "替换后必须修正选中")
        await state.applyStreamEvent(JobEventEnvelope(
            type: "job",
            job: Job(id: "stale", status: .queued),
            revision: 5
        ))
        #expect(!state.jobs.contains(where: { $0.id == "stale" }), "revision ≤ 快照的 job 必须忽略")
        await state.applyStreamEvent(JobEventEnvelope(
            type: "job",
            job: Job(id: "live", status: .queued),
            revision: 6
        ))
        #expect(state.jobs.contains(where: { $0.id == "live" }), "更高 revision 的增量必须 upsert")
    }

    @MainActor
    @Test func testLateHTTPListDoesNotRollBackStreamedJobs() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-late-http-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let client = makeClient()
        let state = isolatedAppState(root: root, client: client)
        state.view = .current
        func listHandler(
            _ payload: String,
            whileInFlight event: JobEventEnvelope? = nil
        ) -> @Sendable (URLRequest) throws -> (HTTPURLResponse, [Data]) {
            { request in
                try #require(request.url?.path == "/api/jobs", "只应请求任务列表")
                if let event { try whileInFlight { await state.applyStreamEvent(event) } }
                return (response(for: request), [Data(payload.utf8)])
            }
        }

        // The list was read at revision 4; the job's revision-5 update streamed in first.
        MockURLProtocol.handler = listHandler(
            #"{"jobs":[{"id":"a","status":"verifying"},{"id":"b","status":"queued"}],"revision":4}"#,
            whileInFlight: JobEventEnvelope(type: "job", job: Job(id: "a", status: .awaitingConfirmation), revision: 5)
        )
        await state.refresh()
        #expect(state.jobs.first { $0.id == "a" }?.status == .awaitingConfirmation, "晚到的旧 HTTP 快照不得覆盖已应用的更新 SSE 状态")
        #expect(state.jobs.contains { $0.id == "b" }, "旧快照里其他任务仍要照常刷新")

        MockURLProtocol.handler = listHandler(#"{"jobs":[{"id":"a","status":"succeeded"}],"revision":6}"#)
        await state.refresh()
        #expect(state.jobs.map(\.id) == ["a"] && state.jobs[0].status == .succeeded, "更新的 HTTP 快照必须整体生效")
        await state.applyStreamEvent(JobEventEnvelope(type: "job", job: Job(id: "a", status: .verifying), revision: 6))
        #expect(state.jobs[0].status == .succeeded, "快照已覆盖的 revision 不得再重放")

        // Updates that arrive while the history view is shown are not lost on the way back.
        MockURLProtocol.handler = listHandler(#"{"jobs":[],"revision":6}"#)
        await state.switchView()
        #expect(state.view == .history, "应切到历史视图")
        MockURLProtocol.handler = listHandler(
            #"{"jobs":[{"id":"a","status":"succeeded"}],"revision":6}"#,
            whileInFlight: JobEventEnvelope(type: "job", job: Job(id: "c", status: .queued), revision: 7)
        )
        await state.switchView()
        #expect(state.view == .current && state.jobs.contains { $0.id == "c" }, "切回当前视图时不得丢失期间到达的任务更新")
    }

    @MainActor
    @Test func testLateActionReplyDoesNotRollBackStreamedJob() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-late-action-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let state = isolatedAppState(root: root, client: makeClient())
        state.health = readyHealthStatus()
        state.view = .current
        state.jobs = [
            Job(id: "a", status: .awaitingConfirmation),
            Job(id: "b", status: .failed),
            Job(id: "c", status: .queued),
        ]
        func actionHandler(
            _ payload: String,
            whileInFlight event: JobEventEnvelope? = nil
        ) -> @Sendable (URLRequest) throws -> (HTTPURLResponse, [Data]) {
            { request in
                try #require(request.httpMethod == "POST", "只应请求任务操作")
                if let event { try whileInFlight { await state.applyStreamEvent(event) } }
                return (response(for: request, status: 202), [Data(payload.utf8)])
            }
        }

        // Re-verifying a draft: the reply was read at revision 4; the refresh already paused at 6.
        MockURLProtocol.handler = actionHandler(
            #"{"id":"a","status":"verifying","revision":4}"#,
            whileInFlight: JobEventEnvelope(type: "job", job: Job(id: "a", status: .awaitingConfirmation), revision: 6)
        )
        await state.controlResearch(state.jobs[0], action: .refresh)
        #expect(state.jobs.first { $0.id == "a" }?.status == .awaitingConfirmation, "晚到的重新核实回包不得把已暂停的草稿改回运行态")

        MockURLProtocol.handler = actionHandler(
            #"{"id":"b","status":"queued","revision":6}"#,
            whileInFlight: JobEventEnvelope(type: "job", job: Job(id: "b", status: .downloading), revision: 7)
        )
        await state.retry(state.jobs[1])
        #expect(state.jobs.first { $0.id == "b" }?.status == .downloading, "晚到的重试回包不得回滚已推进的任务")

        // A reply at least as new as the streamed state, or for a job the stream never
        // mentioned, still applies: without the stream the reply is the only update.
        MockURLProtocol.handler = actionHandler(#"{"id":"a","status":"verifying","revision":7}"#)
        await state.controlResearch(state.jobs[0], action: .refresh)
        #expect(state.jobs.first { $0.id == "a" }?.status == .verifying, "不落后于已应用状态的回包必须生效")
        MockURLProtocol.handler = actionHandler(#"{"id":"c","status":"cancelled","revision":1}"#)
        await state.cancel(state.jobs[2])
        #expect(state.jobs.first { $0.id == "c" }?.status == .cancelled, "流里没有更新的任务仍须应用操作回包")
    }

    @MainActor
    @Test func testHistorySubmitDoesNotReplaceCurrentWithPartialJobs() async throws {
        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-history-submit-\(UUID().uuidString)")
        defer {
            try? FileManager.default.removeItem(at: root)
            MockURLProtocol.handler = nil
        }
        let client = makeClient()
        let state = isolatedAppState(root: root, client: client)
        state.startupPhase = .ready
        state.health = readyHealthStatus()
        state.view = .history
        state.jobs = [Job(id: "old", status: .succeeded, completedAt: "2026-09-16T12:00:00+08:00")]
        state.input = "https://v.douyin.com/new/"
        MockURLProtocol.handler = { request in
            if request.httpMethod == "POST" {
                let payload = #"{"jobs":[{"id":"new","status":"queued"}],"skipped":[],"failed":[]}"#
                return (response(for: request, status: 202), [Data(payload.utf8)])
            }
            try #require(request.url?.query == "view=current", "历史提交后必须拉 current 全量")
            let payload = #"{"jobs":[{"id":"old","status":"succeeded","completed_at":"2026-09-16T12:00:00+08:00"},{"id":"new","status":"queued"}],"revision":0}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        await state.submit()
        #expect(state.view == .current, "历史视图提交后应回到 current")
        #expect(state.jobs.contains(where: { $0.id == "old" }), "不得先用仅含新任务的数组覆盖 current")
        #expect(state.jobs.contains(where: { $0.id == "new" }), "新任务必须出现在 current")
    }

    /// ⌘V feeds Clawd in the workbench, but a draft being edited keeps its
    /// paste, and other shortcuts and windows are left alone.
    @Test func testPasteFeedsClawdOnlyOutsideTextEditors() throws {
        func feeds(_ key: String?, _ modifiers: NSEvent.ModifierFlags, workbench: Bool = true, editor: Bool = false) -> Bool {
            ClawdFeeding.isPasteForClawd(key: key, modifiers: modifiers, isWorkbench: workbench, editorHasFocus: editor)
        }
        #expect(feeds("v", .command), "工作台里的 ⌘V 应喂给 Clawd")
        #expect(feeds("v", [.command, .capsLock]), "大写锁定不应影响 ⌘V")
        #expect(!feeds("v", .command, editor: true), "编辑草稿时 ⌘V 必须照常粘贴进编辑器")
        #expect(!feeds("v", .command, workbench: false), "设置等其他窗口的 ⌘V 不得被拦截")
        #expect(!feeds("v", [.command, .shift]), "⇧⌘V 等其他组合不得被拦截")
        #expect(!feeds("v", []), "不按 ⌘ 的 v 不得被拦截")
        #expect(!feeds("c", .command), "⌘C 不得被拦截")
    }

    @Test func testFailedRecordDeleteAndHistoryContracts() throws {
        let failed = Job(id: "failed-delete", status: .failed, createdAt: "2026-08-09T10:00:00Z", updatedAt: "2026-08-10T10:00:00Z")
        #expect(failed.canDelete && failed.canClean && failed.canRetry, "失败任务应保留重试和清理，并允许删除记录")
        #expect(!Job(id: "needs", status: .needsAction).canDelete, "需处理任务仍不可删除")
        let confirmation = Confirmation.delete(failed)
        #expect(confirmation.title == "删除记录？", "失败任务当前与历史视图均应使用删除记录标题")
        #expect(confirmation.message == "将清理该任务的临时文件，并从工作台移除。不会改动 Obsidian 笔记。", "失败删除须说明临时文件清理和笔记保留")
        #expect(failed.ingestInstant == ISOStamp.parse(failed.updatedAt), "失败记录应使用最近处理日期归档")
        let createdOnly = Job(id: "created-only", status: .failed, createdAt: "2026-08-09T10:00:00Z")
        #expect(createdOnly.ingestInstant == ISOStamp.parse(createdOnly.createdAt), "旧失败记录应回退创建日期")
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 8 * 3600)!
        let day = HistoryArchive.day(of: failed, calendar: calendar)!
        #expect(HistoryArchive.jobs(on: day, in: [failed, createdOnly], calendar: calendar).map(\.id) == [failed.id], "历史日历必须能够选择失败记录")
    }

    @Test func testSubmissionSummaryAndObsidianLink() throws {
        let failed = CreateJobsResponse(
            jobs: [],
            skipped: [JobSubmissionItem(url: "https://v.douyin.com/a/")],
            failed: [JobSubmissionItem(url: "https://v.douyin.com/b/"), JobSubmissionItem(reason: "无链接")]
        )
        #expect(failed.submissionFailures == [SubmissionFailure(url: "https://v.douyin.com/b/", reason: "提交失败")],
                   "只有带链接的失败能回填输入框，空原因必须补默认文案")
        #expect(failed.summaryBanner.message.resolved(.chinese) == "已提交 0 条，跳过 1 条重复链接，2 条提交失败；成功任务正在整理。", "失败汇总文案不得改变")
        #expect(failed.summaryBanner.kind == .error, "有失败时横幅必须是错误")
        let clean = CreateJobsResponse(jobs: [], skipped: [], failed: [])
        #expect(clean.summaryBanner.message.resolved(.chinese) == "已提交 0 条，正在整理。" && clean.summaryBanner.kind == .success, "全部成功时是成功横幅")

        let absolute = NoteLocator(vaultName: "库", relativePath: "学习/a.md", absolutePath: "/tmp/库/学习/a.md")
        #expect(absolute.obsidianURL?.absoluteString == "obsidian://open?path=/tmp/%E5%BA%93/%E5%AD%A6%E4%B9%A0/a.md", "按绝对路径打开")
    }

    @Test func testCategoryMapGroupsSubfoldersUnderTheirParents() throws {
        let map = CategoryMap(
            paths: ["AI 工具实战", "AI 工具实战/AI 写作", "Java", "生活技能/大学规划", "AI 工具实战/PPT 制作", "生活技能"],
            adding: ["软件工程/交付"]
        )
        #expect(map.roots.map(\.path) == ["AI 工具实战", "Java", "生活技能", "软件工程"], "一级目录应按首次出现的顺序成组")
        #expect(map.roots[0].children.map(\.name) == ["AI 写作", "PPT 制作"], "二级目录应挂在父目录下并只显示末级名")
        #expect(map.roots[0].children.map(\.path) == ["AI 工具实战/AI 写作", "AI 工具实战/PPT 制作"], "二级目录应保留完整路径")
        #expect(map.roots[1].children.isEmpty && map.roots[1].isPickable, "没有子目录的一级目录也可选")
        #expect(map.roots[2].exists && map.roots[2].children.count == 1, "父目录晚于子目录出现时仍应并入同一组")
        let suggested = map.roots[3]
        #expect(!suggested.isPickable && suggested.children.first?.isNew == true, "新目录的父目录不存在时只作标签，新目录本身可选")

        let known = CategoryMap(paths: ["软件工程", "软件工程/交付"], adding: ["软件工程/交付", "软件工程"])
        #expect(known.roots[0].children.map(\.isNew) == [false] && !known.roots[0].isNew, "已存在的目录不应重复出现或标成新建")
        #expect(CategoryMap(paths: []).roots.isEmpty, "没有目录时地图为空")
    }

    @Test func testCategoryMapFoldsFoldersBelowTheSecondLevel() throws {
        let map = CategoryMap(paths: ["技术", "技术/人工智能/模型", "技术/前端", "技术/人工智能", "技术/人工智能/推理/量化"])
        let tech = map.roots[0]
        #expect(tech.children.map(\.name) == ["人工智能", "前端"], "三级目录应挂在它的二级目录下，而不是带斜杠并到一级目录下")
        #expect(map.node("技术/人工智能")?.children.map(\.name) == ["模型", "推理"], "三级目录只显示末级名")
        #expect(map.node("技术/人工智能/推理")?.exists == false && map.node("技术/人工智能/推理/量化")?.exists == true, "只因更深目录存在的中间目录只作标签")
        #expect(tech.descendants.count == 5, "下级目录计数应包含所有层级")

        #expect(tech.rows(opened: []).map(\.node.name) == ["技术", "人工智能", "前端"], "默认只显示一级和二级目录")
        let open = tech.rows(opened: ["技术/人工智能"])
        #expect(open.map(\.node.name) == ["技术", "人工智能", "模型", "推理", "前端"], "展开的二级目录下显示它的三级目录")
        #expect(open.map(\.depth) == [0, 1, 2, 2, 1], "三级目录比二级目录多缩进一层")
        #expect(tech.rows(opened: ["技术/人工智能", "技术/人工智能/推理"]).count == 6, "更深的目录逐层展开")

        #expect(CategoryMap.ancestors(of: "技术/人工智能/模型") == ["技术", "技术/人工智能"], "展开当前目录所在的那一支")
        #expect(CategoryMap.ancestors(of: "Java").isEmpty && CategoryMap.ancestors(of: nil).isEmpty, "一级目录或无目录时不需要展开")
    }

    @Test func testCategoryMapTakesNewFoldersTypedIntoIt() throws {
        let map = CategoryMap(paths: ["Java"], adding: ["设计", "设计/界面", "Java/并发"])
        #expect(map.roots.map(\.path) == ["Java", "设计"], "新建一级文件夹应作为新的一组排在最后")
        #expect(map.node("设计")?.isNew == true && map.node("设计")?.isPickable == true, "新建一级文件夹应可直接选中移动")
        #expect(map.node("设计/界面")?.isNew == true, "新一级文件夹下可以再建子文件夹")
        #expect(map.node("Java/并发")?.isNew == true && map.node("Java")?.isNew == false, "在已有目录下新建子文件夹不改变父目录")
        #expect(map.node("不存在") == nil && map.node(nil) == nil, "找不到的路径应返回 nil")

        #expect(CategoryMap.folderName("  产品   设计 ") == "产品 设计", "文件夹名应去掉首尾空白并合并连续空白")
        for bad in ["", "   ", "a/b", "a\\b", ".隐藏", String(repeating: "长", count: 41)] {
            #expect(CategoryMap.folderName(bad) == nil, "不安全的文件夹名应被拒绝：\(bad)")
        }
        #expect(CategoryMap.folderName(String(repeating: "长", count: 40)) != nil, "40 字以内的文件夹名应可用")
    }
}
