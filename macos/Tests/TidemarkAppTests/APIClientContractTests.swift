import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct APIClientContractTests {} }

extension AppTests.APIClientContractTests {
    /// Worker replies hold job lists and drafts; none of them may land in
    /// ~/Library/Caches or a cookie store that outlives the App.
    @Test func testDefaultSessionKeepsRepliesOffDisk() throws {
        let configuration = APIClient.uncachedSession().configuration
        #expect(configuration.urlCache == nil, "接口回复不得写入 URL 缓存")
        #expect(configuration.httpCookieStorage !== HTTPCookieStorage.shared, "接口会话不得使用持久的共享 cookie 存储")
    }

    @Test func testFragmentedSSE() throws {
        var parser = SSEParser()
        let chunks = [
            Data("event: rea".utf8),
            Data("dy\r\ndata: {}\r\n\r\n: keepalive\n\nevent: job\ndata: {\"type\":\"job\",\"job\":{\"id\":\"一".utf8),
            Data("\",\"status\":\"queued\"}}\n\n".utf8),
        ]
        let events = chunks.flatMap { parser.feed($0) }
        #expect(events.count == 2, "SSE 应忽略 keepalive 并产生两条事件")
        #expect(events[0] == SSEEvent(name: "ready", data: "{}"), "ready 事件解析错误")
        #expect(events[1].data.contains("\"id\":\"一\""), "跨分片 UTF-8 job 事件解析错误")
    }

    @Test func testMultipleDataLines() throws {
        var parser = SSEParser()
        let events = parser.feed(Data("event: job\ndata: first\ndata: second\n\n".utf8))
        #expect(events == [SSEEvent(name: "job", data: "first\nsecond")], "多 data 行没有按 SSE 规范合并")
    }

    @Test func testResearchStateModelsAndDefaults() throws {
        let job = try JSONDecoder().decode(
            Job.self,
            from: Data(#"{"id":"research","status":"needs_action","details":{"research_state":{"provider":"firecrawl","status":"paused","search_count":7,"read_count":3,"elapsed_seconds":12.5,"current_query":"官方定义","stop_reason":{"code":"research.no_progress","params":{}},"actions":["换检索方向"]},"research_findings":[{"query":"官方定义","status":"verified","summary":"正文支持","sources":[{"title":"官方文档","url":"https://official.example/doc"}]}]}}"#.utf8)
        )
        #expect(job.researchState.provider == "firecrawl", "任务应解码研究服务")
        #expect(job.researchState.status == "paused", "暂停状态应从 details.research_state 解码")
        #expect(job.researchState.searchCount == 7 && job.researchState.readCount == 3, "研究调用计数解码错误")
        #expect(job.researchFindings.count == 1, "任务应解码 research_findings")
        #expect(job.researchFindings[0].status == "verified" && job.researchFindings[0].sources[0].url == "https://official.example/doc", "研究 finding 字段解码错误")
        #expect(job.researchState.stopReason == .localized("research.no_progress"), "停止原因应解码为消息代码")
        #expect(job.isResearchPaused && job.canControlPausedResearch, "暂停任务应允许继续控制")
        #expect(!job.canStopResearch && !job.canRefreshResearch, "暂停任务不得显示停止或刷新入口")

        let withoutResearch = try JSONDecoder().decode(
            Job.self,
            from: Data(#"{"id":"no-research","status":"awaiting_confirmation","details":{}}"#.utf8)
        )
        #expect(withoutResearch.researchState == .empty, "没有 research_state 的任务（未进入核实）必须使用空默认值")

        let draft = try JSONDecoder().decode(
            JobDraft.self,
            from: Data(##"{"title":"草稿","category":"学习","unresolved":[],"markdown":"# 草稿","target_path":"","research_state":{"provider":"bailian","status":"completed","search_count":8},"research_findings":[{"query":"草稿查询","status":"unresolved","summary":"待人工核对","sources":[]}]}"##.utf8)
        )
        #expect(draft.researchState?.provider == "bailian", "草稿应携带研究摘要")
        #expect(draft.researchState?.searchCount == 8, "草稿研究计数解码错误")
        #expect(draft.researchFindings?.first?.summary == "待人工核对", "草稿应携带研究 findings")
    }

    @Test func testStopResearchFollowsBackendFinishWindow() throws {
        func job(_ status: JobStatus, research: String?) -> Job {
            guard let research else { return Job(id: "research", status: status) }
            var state = ResearchState()
            state.status = research
            var details = JobDetails()
            details.researchState = state
            return Job(id: "research", status: status, details: details)
        }

        #expect(!job(.verifying, research: "completed").canStopResearch, "检索已完成时不得显示停止按钮")
        #expect(!job(.verifying, research: "stopped").canStopResearch, "检索已停止时不得显示停止按钮")
        #expect(job(.verifying, research: "searching").canStopResearch, "检索中必须显示停止按钮")
        #expect(job(.verifying, research: "reading").canStopResearch, "读页中必须显示停止按钮")
        #expect(job(.verifying, research: "idle").canStopResearch, "检索初始的 idle 阶段必须显示停止按钮")
        #expect(job(.verifying, research: nil).canStopResearch, "核实阶段尚未写入检索状态时必须显示停止按钮")
        #expect(!job(.analyzing, research: nil).canStopResearch, "字幕分析阶段不得显示停止按钮")
        #expect(!job(.analyzing, research: "idle").canStopResearch, "分析阶段即使后端接受 finish 也不显示停止按钮")
        #expect(!job(.analyzing, research: "searching").canStopResearch, "分析阶段即使后端接受 finish 也不显示停止按钮")
        #expect(!job(.organizing, research: "searching").canStopResearch, "整理阶段后端不再接受 finish")
        #expect(!job(.needsAction, research: "paused").canStopResearch, "暂停检索不得走停止按钮")
    }

    @Test func testStopFollowsBackendStoppableStatuses() throws {
        let stoppable = JobStatus.allCases.filter { Job(id: "stop", status: $0).canStop }
        #expect(
            stoppable == [.downloading, .transcribing, .analyzing, .organizing],
            "停止按钮只给 stop_job 接受的处理中状态；排队用取消排队，核实用停止检索"
        )
    }

    @Test func testStructuredValidationErrorIsReadableChinese() async throws {
        let client = makeClient()
        await client.configure(
            baseURL: URL(string: "http://127.0.0.1:50016")!,
            sessionToken: String(repeating: "t", count: 64)
        )
        let payload = #"{"detail":[{"type":"string_too_long","loc":["body","body"],"msg":"String should have at most 200000 characters","ctx":{"max_length":200000}}]}"#
        MockURLProtocol.handler = { request in
            (response(for: request, status: 422), [Data(payload.utf8)])
        }
        defer { MockURLProtocol.handler = nil }
        let error = await #expect(throws: APIClientError.self, "结构化 422 必须失败") {
            _ = try await client.commit("draft", draftBody: "x")
        }
        guard case .server(_, let detail) = error else {
            Issue.record("结构化 422 应保留为服务端错误")
            return
        }
        #expect(detail == RequestLimits.draftBodyTooLongMessage, "422 应显示可读中文，实际：\(detail)")
    }

    @Test func testResearchControlAndSearchTestAPIContracts() async throws {
        let client = makeClient()
        await client.configure(
            baseURL: URL(string: "http://127.0.0.1:50013")!,
            sessionToken: String(repeating: "t", count: 64),
            startupProofSecret: String(repeating: "p", count: 64)
        )
        let captured = CapturedJSONObjects()
        MockURLProtocol.handler = { request in
            let body = (try? JSONSerialization.jsonObject(with: requestBodyData(request))) as? [String: Any] ?? [:]
            if request.url?.path.hasSuffix("/research") == true {
                captured.append(body, to: "research")
                let payload = #"{"id":"research","status":"awaiting_confirmation","details":{"research_state":{"provider":"firecrawl","status":"paused"},"research_findings":[{"query":"官方定义","status":"unresolved","summary":"待人工核对","sources":[]}]},"revision":3}"#
                return (response(for: request, status: 202), [Data(payload.utf8)])
            }
            try #require(request.url?.path == "/api/search/test", "搜索测试必须使用固定 API 路径")
            captured.append(body, to: "search")
            let payload = #"{"ok":true,"provider":"firecrawl","message":{"code":"search_test.firecrawl_ok","params":{}}}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        defer { MockURLProtocol.handler = nil }

        let finishedReply = try await client.controlResearch("research", action: .finish)
        let finished = finishedReply.job
        #expect(finishedReply.revision == 3, "任务操作回包必须带回事件 revision")
        _ = try await client.controlResearch("research", action: .resume, provider: .firecrawl)
        _ = try await client.controlResearch("research", action: .refresh, provider: .bailian)
        let result = try await client.testSearch(provider: .firecrawl)

        let researchBodies = captured.items(named: "research")
        let searchBody = captured.items(named: "search").last ?? [:]
        #expect(researchBodies.count == 3, "停止、恢复和刷新必须各发送一次研究控制请求")
        #expect(researchBodies[0]["action"] as? String == "finish", "停止动作编码错误")
        #expect(researchBodies[0]["provider"] == nil, "未指定服务时不得伪造 provider")
        #expect(researchBodies[1]["action"] as? String == "resume" && researchBodies[1]["provider"] as? String == "firecrawl", "恢复动作或服务编码错误")
        #expect(researchBodies[2]["action"] as? String == "refresh" && researchBodies[2]["provider"] as? String == "bailian", "刷新动作或服务编码错误")
        #expect(finished.researchState.status == "paused" && finished.researchFindings.first?.query == "官方定义", "研究控制响应必须匹配 state/findings API 契约")
        #expect(Set(searchBody.keys) == ["provider"], "搜索测试只携带选中的服务；Key 只经 stdin 进 worker，实际：\(searchBody.keys)")
        #expect(searchBody["provider"] as? String == "firecrawl", "搜索测试必须携带选中的服务")
        #expect(result.ok && result.provider == "firecrawl", "搜索测试结果解码错误")
    }

    @Test func testAPIResponses() async throws {
        let client = makeClient()
        await client.configure(
            baseURL: URL(string: "http://127.0.0.1:50010")!,
            sessionToken: String(repeating: "t", count: 64)
        )
        MockURLProtocol.handler = { request in
            let body = try JSONSerialization.jsonObject(with: requestBodyData(request)) as! [String: Any]
            try #require(request.url?.path == "/api/categories/confirm" && request.httpMethod == "POST", "移动必须使用分类确认 API")
            try #require(body["job_id"] as? String == "moved" && body["path"] as? String == "技术/笔记", "移动请求必须携带任务与目录")
            try #require(body["create_new"] as? Bool == false, "已有目录不得隐式创建")
            return (response(for: request), [Data(#"{"job":{"id":"moved","status":"succeeded","final_path":"/tmp/vault/技术/笔记/note.md"}}"#.utf8)])
        }
        let moved = try await client.move("moved", category: "技术/笔记", createNew: false)
        #expect(moved.job.canMove && moved.job.finalPath?.contains("技术/笔记") == true, "移动结果应包含新路径")
        #expect(!moved.indexSyncNeeded, "响应没有 index_sync_needed 时视为索引已跟上")

        MockURLProtocol.handler = { request in
            let payload = #"{"jobs":[{"id":"new","status":"queued"}],"skipped":[{"url":"duplicate","reason":{"code":"submission.duplicate_processing","params":{}}}],"failed":[{"url":"bad","reason":{"code":"error.unexpected","params":{"detail":"temporary error"}}}]}"#
            return (response(for: request, status: 202), [Data(payload.utf8)])
        }
        let created = try await client.createJobs(text: "https://v.douyin.com/new/")
        #expect(created.jobs.first?.id == "new" && created.skipped.count == 1 && created.failed.count == 1,
                   "部分成功的 202 响应应同时解码 jobs/skipped/failed")
        #expect(created.skipped.first?.url == "duplicate" && created.failed.first?.reason == .localized("error.unexpected", ["detail": .verbatim("temporary error")]),
                   "skipped/failed 必须解码为结构体而不是 JSONValue")

        MockURLProtocol.handler = { request in
            (response(for: request, status: 422), [Data(#"{"detail":{"code":"submission.no_links","params":{}}}"#.utf8)])
        }
        let rejected = await #expect(throws: APIClientError.self, "非 2xx 响应必须失败") {
            _ = try await client.createJobs(text: "invalid")
        }
        #expect(rejected == .server(status: 422, detail: .localized("submission.no_links")), "应解码 worker 的消息代码")

        MockURLProtocol.handler = { request in
            (response(for: request, status: 500), [Data("plain upstream error".utf8)])
        }
        let plain = await #expect(throws: APIClientError.self, "非 JSON 错误响应必须失败") {
            _ = try await client.jobs(view: .current)
        }
        #expect(plain == .server(status: 500, detail: .verbatim("plain upstream error")), "应保留非 JSON 错误正文")

        MockURLProtocol.handler = { request in
            (response(for: request), [Data("not-json".utf8)])
        }
        let malformed = await #expect(throws: APIClientError.self, "成功状态的非法 JSON 必须失败") {
            _ = try await client.jobs(view: .current)
        }
        #expect(malformed == .invalidResponse, "非法 JSON 应报告无法识别的响应")

        let reconcile = CapturedHTTPRequest()
        MockURLProtocol.handler = { request in
            reconcile.store(request)
            let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":2,"last_sync_at":"now","last_error":null,"changes":1}"#
            return (response(for: request), [Data(payload.utf8)])
        }
        let synchronized = try await client.reconcileWorkspace()
        #expect(reconcile.urlPath == "/api/workspace/reconcile", "工作区同步路径错误")
        #expect(synchronized.categories.first?.path == "待归类", "工作区同步应返回后端确认的活动目录")
        #expect(synchronized.sync.noteCount == 2 && synchronized.sync.changes == 1, "工作区同步应带回同一份同步状态")

        let acknowledge = CapturedHTTPRequest()
        MockURLProtocol.handler = { request in
            acknowledge.store(request)
            return (response(for: request), [Data(#"{"id":"job-1","status":"succeeded","details":{"unresolved":[]}}"#.utf8)])
        }
        let acknowledged = try await client.acknowledgeWarnings("job-1")
        #expect(acknowledge.urlPath == "/api/jobs/job-1/acknowledge-warnings", "去掉警告路径错误")
        #expect(acknowledge.httpMethod == "POST", "去掉警告方法错误")
        #expect(acknowledged.id == "job-1" && acknowledged.unresolvedCount == 0, "去掉警告后应解码更新后的任务")

        let engineRequest = CapturedHTTPRequest()
        MockURLProtocol.handler = { request in
            engineRequest.store(request)
            return (response(for: request), [Data(#"{"asr_engine":"qwen3"}"#.utf8)])
        }
        try await client.updateTranscriptionEngine(.qwen3)
        #expect(engineRequest.urlPath == "/api/settings/asr-engine", "转写方式设置路径错误")
        #expect(engineRequest.httpMethod == "POST", "转写方式设置必须使用 POST")
        #expect(engineRequest.jsonFields["asr_engine"] as? String == "qwen3", "转写方式设置必须传后端约定值")

        let visionRequest = CapturedHTTPRequest()
        MockURLProtocol.handler = { request in
            visionRequest.store(request)
            return (response(for: request), [Data(#"{"video_understanding_enabled":true}"#.utf8)])
        }
        try await client.updateVideoUnderstandingEnabled(true)
        #expect(visionRequest.urlPath == "/api/settings/video-understanding", "视频理解设置路径错误")
        #expect(visionRequest.httpMethod == "POST", "视频理解设置必须使用 POST")
        #expect(visionRequest.jsonFields["video_understanding_enabled"] as? Bool == true, "视频理解设置必须传布尔开关")

        let evidenceRequest = CapturedHTTPRequest()
        MockURLProtocol.handler = { request in
            evidenceRequest.store(request)
            return (response(for: request), [Data(#"{"note_evidence_enabled":false}"#.utf8)])
        }
        try await client.updateNoteEvidenceEnabled(false)
        #expect(evidenceRequest.urlPath == "/api/settings/note-evidence", "evidence 设置路径错误")
        #expect(evidenceRequest.httpMethod == "POST", "evidence 设置必须使用 POST")
        #expect(evidenceRequest.jsonFields["note_evidence_enabled"] as? Bool == false, "evidence 设置必须传布尔开关")

        let languageRequest = CapturedHTTPRequest()
        MockURLProtocol.handler = { request in
            languageRequest.store(request)
            return (response(for: request), [Data(#"{"note_language":"en"}"#.utf8)])
        }
        try await client.updateNoteLanguage("en")
        #expect(languageRequest.urlPath == "/api/settings/note-language", "笔记语言设置路径错误")
        #expect(languageRequest.httpMethod == "POST", "笔记语言设置必须使用 POST")
        #expect(languageRequest.jsonFields["note_language"] as? String == "en", "笔记语言设置必须传 zh 或 en")
    }

    /// Replies to a status probe, proving the challenge with `proofSecret` (no
    /// proof when nil). `check` inspects the request first.
    private func statusReply(
        proofSecret: String?,
        appID: String = AppIdentity.bundleID,
        apiVersion: Int = SettingsStatus.expectedAPIVersion,
        check: @escaping @Sendable (URLRequest) throws -> Void = { _ in }
    ) -> @Sendable (URLRequest) throws -> (HTTPURLResponse, [Data]) {
        { request in
            try check(request)
            let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "challenge" })?.value
            try #require((challenge?.count ?? 0) >= 32, "状态探测必须携带启动证明 challenge")
            let proof = proofSecret.map { startupProof(answering: request, secret: $0) }
            return (response(for: request), [settingsStatusJSON(appID: appID, apiVersion: apiVersion, startupProof: proof)])
        }
    }

    @Test func testReadyAndHealthRequireTheStartupProof() async throws {
        let client = makeClient()
        let secret = String(repeating: "p", count: 64)
        let token = String(repeating: "t", count: 64)
        await client.configure(
            baseURL: URL(string: "http://127.0.0.1:50000")!,
            sessionToken: token,
            startupProofSecret: secret
        )
        MockURLProtocol.handler = statusReply(proofSecret: secret) { request in
            try #require(request.value(forHTTPHeaderField: "Authorization") == nil, "ready 探测不得发送 Bearer")
            try #require(request.timeoutInterval == 1.5, "ready 探测必须使用短超时")
        }
        _ = try await client.ready(startupProofSecret: secret)
        MockURLProtocol.handler = statusReply(proofSecret: secret) { request in
            try #require(
                request.value(forHTTPHeaderField: "Authorization") == "Bearer \(token)",
                "已接管后的 health 必须带上本次启动的 Bearer"
            )
        }
        let status = try await client.health()
        #expect(status.identityMatches, "正确 HMAC 的 health 应被接受")

        let probes: [(String, () async throws -> SettingsStatus)] = [
            ("ready", { try await client.ready(startupProofSecret: secret) }),
            ("health", { try await client.health() }),
        ]
        let foreign: [(String, @Sendable (URLRequest) throws -> (HTTPURLResponse, [Data]))] = [
            ("缺少启动证明", statusReply(proofSecret: nil)),
            ("错误 HMAC", statusReply(proofSecret: String(repeating: "q", count: 64))),
            ("错误 app_id", statusReply(proofSecret: secret, appID: "io.github.other.app")),
            ("错误 api_version", statusReply(proofSecret: secret, apiVersion: SettingsStatus.expectedAPIVersion + 1)),
        ]
        for (reason, handler) in foreign {
            MockURLProtocol.handler = handler
            for (name, probe) in probes {
                let error = await #expect(throws: APIClientError.self, "\(reason)的 \(name) 回包不得被当成自有服务") {
                    _ = try await probe()
                }
                #expect(error == .identityMismatch, "\(reason)的 \(name) 回包应以身份不匹配拒绝")
            }
        }

        MockURLProtocol.handler = { request in
            (response(for: request, status: 503), [Data(#"{"detail":"starting"}"#.utf8)])
        }
        let starting = await #expect(throws: APIClientError.self, "非 2xx 的 ready 探测不得被当成自有服务") {
            _ = try await client.ready(startupProofSecret: secret)
        }
        #expect(starting == .invalidResponse, "未就绪的外来端口必须立刻拒绝，而不是继续轮询")

        MockURLProtocol.handler = { _ in
            throw unexpectedRequest("没有启动证明密钥时不得向端口发送 Bearer")
        }
        let unproven = await #expect(throws: APIClientError.self, "未配置启动证明密钥时 health 必须失败") {
            _ = try await makeClient().health()
        }
        #expect(unproven == .identityMismatch, "没有启动证明密钥不得把端口当成健康")
    }

    @Test func testAPIEventStream() async throws {
        let client = makeClient()
        MockURLProtocol.handler = { request in
            let response = HTTPURLResponse(
                url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1",
                headerFields: ["Content-Type": "text/event-stream"]
            )!
            try #require(
                abs(request.timeoutInterval - APIClient.eventStreamIdleTimeout) < 0.01,
                "SSE 空闲超时必须是有限值，不能用 infinity 挂住半开连接"
            )
            try #require(APIClient.eventStreamIdleTimeout == 60, "SSE 空闲超时应对齐 15 秒 keepalive 的 60 秒窗口")
            return (
                response,
                [
                    Data("event: ready\ndata: {\"revision\":2}\n\n: keepalive\n\nevent: snapshot\ndata: {\"type\":\"snapshot\",\"revision\":2,\"jobs\":[{\"id\":\"keep\",\"status\":\"queued\"}]}\n\n".utf8),
                    Data("event: job\ndata: {\"type\":\"job\",\"revision\":2,\"job\":{\"id\":\"stale".utf8),
                    Data("\",\"status\":\"queued\"}}\n\nevent: job\ndata: {\"type\":\"job\",\"job\":{\"id\":\"snap".utf8),
                    Data("shot\",\"status\":\"succeeded\",\"progress\":100},\"revision\":4}\n\nevent: job\ndata: {\"type\":\"job\",\"job\":not-json}\n\n".utf8),
                ]
            )
        }
        let stream = await client.events()
        var received: [JobEventEnvelope] = []
        for try await envelope in stream { received.append(envelope) }
        #expect(received.contains { (event: JobEventEnvelope) in event.type == "ready" && event.revision == 2 }, "API SSE 流应产出 ready")
        #expect(
            received.contains { (event: JobEventEnvelope) in
                event.type == "snapshot" && event.jobs?.first?.id == "keep" && event.revision == 2
            },
            "补偿必须是一条 snapshot 而不是逐条 job"
        )
        #expect(
            received.contains { (event: JobEventEnvelope) in
                event.job?.id == "snapshot" && event.job?.status == .succeeded && event.revision == 4
            },
            "API SSE 流应忽略 keepalive 并解析跨分片 job"
        )
        #expect(received.contains { (event: JobEventEnvelope) in event.malformed }, "解码失败必须产出 malformed 而不是静默丢弃")
    }

    @MainActor
    @Test func testOversizedSnapshotTriggersHTTPRefresh() async throws {
        defer { MockURLProtocol.handler = nil }
        let client = makeClient()
        let bigTitle = String(repeating: "长", count: SSEParser.maxBufferSize / 3 + 16)
        MockURLProtocol.handler = { request in
            let response = HTTPURLResponse(
                url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1",
                headerFields: ["Content-Type": "text/event-stream"]
            )!
            return (response, [
                Data("event: snapshot\ndata: {\"type\":\"snapshot\",\"revision\":3,\"jobs\":[{\"id\":\"big\",\"status\":\"queued\",\"title\":\"\(bigTitle)\"}]}\n\n".utf8),
                Data("event: job\ndata: {\"type\":\"job\",\"revision\":4,\"job\":{\"id\":\"after\",\"status\":\"queued\"}}\n\n".utf8),
            ])
        }
        var received: [JobEventEnvelope] = []
        for try await envelope in await client.events() { received.append(envelope) }
        #expect(received.first?.type == "reset", "超过内存上限的合法快照必须报出，交给客户端重新取快照")
        #expect(received.last?.job?.id == "after", "丢弃超大事件后仍要继续解析后续事件")

        let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-dropped-snapshot-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        MockURLProtocol.handler = { request in
            guard request.url?.path == "/api/jobs" else { return (response(for: request, status: 503), [Data("{}".utf8)]) }
            return (response(for: request), [Data(#"{"jobs":[{"id":"big","status":"queued"}],"revision":3}"#.utf8)])
        }
        let state = isolatedAppState(root: root, client: client)
        await state.applyStreamEvent(JobEventEnvelope.droppedEvent)
        #expect(state.jobs.map(\.id) == ["big"], "丢弃快照后必须走 HTTP 刷新补回列表")
    }

    @Test func testSSEParserDropsUnboundedLineWithoutNewline() throws {
        var parser = SSEParser()
        let huge = Data(repeating: 0x61, count: SSEParser.maxBufferSize + 16)
        #expect(parser.feed(huge) == [.droppedMarker], "超长无换行分片必须丢弃并报出，不得无限堆积或静默吞掉")
        let events = parser.feed(Data("\n\nevent: job\ndata: {\"type\":\"job\"}\n\n".utf8))
        #expect(events == [SSEEvent(name: "job", data: "{\"type\":\"job\"}")], "丢弃后仍应能解析后续完整事件")
    }

    @Test func testJobEventEnvelopeDecodesWorkspaceSync() throws {
        let payload = Data(#"{"type":"workspace_sync","vault_sync":{"state":"idle","note_count":2,"last_sync_at":"now","last_error":null,"changes":1}}"#.utf8)
        let envelope = try JSONDecoder().decode(JobEventEnvelope.self, from: payload)
        #expect(envelope.type == "workspace_sync", "workspace_sync 事件类型应可解码")
        #expect(envelope.vaultSync?.state == "idle" && envelope.vaultSync?.noteCount == 2, "vault_sync 不得因为默认值被合成解码丢掉")
    }

    @Test func testSettingsStatusDecodesVaultSync() throws {
        let vaultSync: [String: Any] = [
            "state": "idle", "note_count": 4, "last_sync_at": "now", "last_error": NSNull(), "changes": 2,
            "directory_sync_at": "dir", "index_sync_at": "idx",
        ]
        let status = try JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(fields: ["vault_sync": vaultSync]))
        #expect(status.identityMatches && status.ready, "健康检查身份与就绪条件应仍成立")
        #expect(status.vaultSync.state == "idle", "health 的 vault_sync 不得因为属性默认值被丢掉")
        #expect(status.vaultSync.noteCount == 4 && status.vaultSync.changes == 2, "vault_sync 计数必须完整解码")
        #expect(status.vaultSync.directorySyncAt == "dir" && status.vaultSync.indexSyncAt == "idx", "vault_sync 可选时间戳必须解码")
        #expect(status.startupProof == nil, "没有 challenge 的请求里 startup_proof 为 null")

        for field in [
            "app_id", "api_version", "bailian_key_missing_for", "vault_available", "vault_writable",
            "note_policy_available", "runtime_available", "vault_sync",
        ] {
            #expect(
                (try? JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(removing: [field]))) == nil,
                "缺少 \(field) 的健康检查必须解码失败"
            )
        }
        #expect(
            (try? JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(fields: ["vault_writable": "yes"]))) == nil,
            "类型错误的健康检查字段必须解码失败"
        )
        for field in ["vault_available", "vault_writable", "note_policy_available", "runtime_available"] {
            let partial = try JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(fields: [field: false]))
            #expect(!partial.ready, "\(field)=false 时不得就绪")
        }
        // A missing Bailian key leaves the worker usable; it only blocks new submissions.
        let missingKey = try JSONDecoder().decode(
            SettingsStatus.self,
            from: settingsStatusJSON(fields: ["bailian_key_missing_for": ["cloud_asr", "video_understanding"]])
        )
        #expect(missingKey.ready, "缺百炼 Key 不应让 worker 视为未就绪")
        #expect(missingKey.bailianKeyMissingFor == [.cloudTranscription, .videoUnderstanding], "缺 Key 的功能须按 worker 给的顺序解码")
        #expect(
            (try? JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(fields: ["bailian_key_missing_for": ["unknown"]]))) == nil,
            "未知的功能名必须解码失败，不得静默忽略"
        )
    }

    @Test func testJobRepliesRequireRevision() throws {
        let decoder = JSONDecoder()
        #expect((try? decoder.decode(JobListResponse.self, from: Data(#"{"jobs":[]}"#.utf8))) == nil, "缺少 revision 的任务列表必须解码失败")
        #expect((try? decoder.decode(JobActionResponse.self, from: Data(#"{"id":"a","status":"queued"}"#.utf8))) == nil, "缺少 revision 的任务操作回包必须解码失败")
        let list = try decoder.decode(JobListResponse.self, from: Data(#"{"jobs":[],"revision":4}"#.utf8))
        let action = try decoder.decode(JobActionResponse.self, from: Data(#"{"id":"a","status":"queued","revision":5}"#.utf8))
        #expect(list.revision == 4 && action.revision == 5, "revision 必须原样解码")
        let allFailed = try decoder.decode(CreateJobsResponse.self, from: Data(#"{"jobs":[],"skipped":[],"failed":[{"url":"x","reason":{"code":"error.unexpected","params":{"detail":"y"}}}],"detail":{"code":"submission.all_failed","params":{"failed":1,"first":{"code":"error.unexpected","params":{"detail":"y"}}}}}"#.utf8))
        #expect(allFailed.revision == nil, "全部创建失败时后端不返回 revision，仍须可读")
    }

    @Test func testSearchTestResultRequiresEveryField() throws {
        let decoder = JSONDecoder()
        let failed = try decoder.decode(SearchTestResult.self, from: Data(#"{"ok":false,"provider":"firecrawl","message":{"code":"search_test.firecrawl_key_missing","params":{}}}"#.utf8))
        #expect(failed == SearchTestResult(ok: false, provider: "firecrawl", message: .localized("search_test.firecrawl_key_missing")), "完整的失败结果必须正常解码")
        for payload in [#"{"provider":"bailian","message":{"code":"search_test.bailian_ok","params":{}}}"#, #"{"ok":true,"message":{"code":"search_test.bailian_ok","params":{}}}"#, #"{"ok":true,"provider":"bailian"}"#, #"{"ok":true,"provider":"bailian","message":"可用"}"#] {
            #expect((try? decoder.decode(SearchTestResult.self, from: Data(payload.utf8))) == nil, "缺字段的搜索测试结果必须解码失败：\(payload)")
        }
        #expect(
            (try? decoder.decode(SearchTestResult.self, from: Data(#"{"ok":"yes","provider":"bailian","message":{"code":"search_test.bailian_ok","params":{}}}"#.utf8))) == nil,
            "类型错误的搜索测试结果必须解码失败"
        )
    }

    @Test func testNoteLocatorDecodesAbsolutePath() throws {
        let withPath = try JSONDecoder().decode(
            NoteLocator.self,
            from: Data(#"{"vault_name":"知识库","relative_path":"a.md","absolute_path":"/tmp/vault/a.md"}"#.utf8)
        )
        #expect(withPath.absolutePath == "/tmp/vault/a.md", "揭示接口的绝对路径必须解码")
        let withoutPath = try? JSONDecoder().decode(
            NoteLocator.self,
            from: Data(#"{"vault_name":"知识库","relative_path":"a.md"}"#.utf8)
        )
        #expect(withoutPath == nil, "缺少 absolute_path 的揭示回包必须解码失败")
    }

    @Test func testSSEByteFeedMatchesChunkFeedForLongUnicode() throws {
        let payload = "event: job\ndata: " + String(repeating: "中文🙂", count: 10000) + "\n\n"
        var bytes = SSEParser()
        var chunks = SSEParser()
        let byteEvents = payload.utf8.compactMap { bytes.feed($0) }
        let chunkEvents = chunks.feed(Data(payload.utf8))
        #expect(byteEvents == chunkEvents && byteEvents.count == 1, "长行、UTF-8 和分片边界不得改变事件")
    }
}
