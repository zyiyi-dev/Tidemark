import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI

func testFragmentedSSE() throws {
    var parser = SSEParser()
    let chunks = [
        Data("event: rea".utf8),
        Data("dy\r\ndata: {}\r\n\r\n: keepalive\n\nevent: job\ndata: {\"type\":\"job\",\"job\":{\"id\":\"一".utf8),
        Data("\",\"status\":\"queued\"}}\n\n".utf8),
    ]
    let events = chunks.flatMap { parser.feed($0) }
    try expect(events.count == 2, "SSE 应忽略 keepalive 并产生两条事件")
    try expect(events[0] == SSEEvent(name: "ready", data: "{}"), "ready 事件解析错误")
    try expect(events[1].data.contains("\"id\":\"一\""), "跨分片 UTF-8 job 事件解析错误")
}

func testMultipleDataLines() throws {
    var parser = SSEParser()
    let events = parser.feed(Data("event: job\ndata: first\ndata: second\n\n".utf8))
    try expect(events == [SSEEvent(name: "job", data: "first\nsecond")], "多 data 行没有按 SSE 规范合并")
}

func testResearchStateModelsAndDefaults() throws {
    let job = try JSONDecoder().decode(
        Job.self,
        from: Data(#"{"id":"research","status":"needs_action","details":{"research_state":{"provider":"firecrawl","status":"paused","search_count":7,"read_count":3,"elapsed_seconds":12.5,"current_query":"官方定义","stop_reason":"stall","actions":["换检索方向"]},"research_findings":[{"query":"官方定义","status":"verified","summary":"正文支持","sources":[{"title":"官方文档","url":"https://official.example/doc"}]}]}}"#.utf8)
    )
    try expect(job.researchState.provider == "firecrawl", "任务应解码研究服务")
    try expect(job.researchState.status == "paused", "暂停状态应从 details.research_state 解码")
    try expect(job.researchState.searchCount == 7 && job.researchState.readCount == 3, "研究调用计数解码错误")
    try expect(job.researchFindings.count == 1, "任务应解码 research_findings")
    try expect(job.researchFindings[0].status == "verified" && job.researchFindings[0].sources[0].url == "https://official.example/doc", "研究 finding 字段解码错误")
    try expect(job.isResearchPaused && job.canControlPausedResearch, "暂停任务应允许继续控制")
    try expect(!job.canStopResearch && !job.canRefreshResearch, "暂停任务不得显示停止或刷新入口")

    let withoutResearch = try JSONDecoder().decode(
        Job.self,
        from: Data(#"{"id":"no-research","status":"awaiting_confirmation","details":{}}"#.utf8)
    )
    try expect(withoutResearch.researchState == .empty, "没有 research_state 的任务（未进入核实）必须使用空默认值")

    let draft = try JSONDecoder().decode(
        JobDraft.self,
        from: Data(##"{"title":"草稿","category":"学习","unresolved":[],"markdown":"# 草稿","target_path":"","research_state":{"provider":"bailian","status":"completed","search_count":8},"research_findings":[{"query":"草稿查询","status":"unresolved","summary":"待人工核对","sources":[]}]}"##.utf8)
    )
    try expect(draft.researchState?.provider == "bailian", "草稿应携带研究摘要")
    try expect(draft.researchState?.searchCount == 8, "草稿研究计数解码错误")
    try expect(draft.researchFindings?.first?.summary == "待人工核对", "草稿应携带研究 findings")
}

func testStopResearchFollowsBackendFinishWindow() throws {
    func job(_ status: JobStatus, research: String?) -> Job {
        guard let research else { return Job(id: "research", status: status) }
        var state = ResearchState()
        state.status = research
        var details = JobDetails()
        details.researchState = state
        return Job(id: "research", status: status, details: details)
    }

    try expect(!job(.verifying, research: "completed").canStopResearch, "检索已完成时不得显示停止按钮")
    try expect(!job(.verifying, research: "stopped").canStopResearch, "检索已停止时不得显示停止按钮")
    try expect(job(.verifying, research: "searching").canStopResearch, "检索中必须显示停止按钮")
    try expect(job(.verifying, research: "reading").canStopResearch, "读页中必须显示停止按钮")
    try expect(job(.verifying, research: "idle").canStopResearch, "检索初始的 idle 阶段必须显示停止按钮")
    try expect(job(.verifying, research: nil).canStopResearch, "核实阶段尚未写入检索状态时必须显示停止按钮")
    try expect(!job(.analyzing, research: nil).canStopResearch, "字幕分析阶段不得显示停止按钮")
    try expect(!job(.analyzing, research: "idle").canStopResearch, "分析阶段即使后端接受 finish 也不显示停止按钮")
    try expect(!job(.analyzing, research: "searching").canStopResearch, "分析阶段即使后端接受 finish 也不显示停止按钮")
    try expect(!job(.organizing, research: "searching").canStopResearch, "整理阶段后端不再接受 finish")
    try expect(!job(.needsAction, research: "paused").canStopResearch, "暂停检索不得走停止按钮")
}

func testStructuredValidationErrorIsReadableChinese() async throws {
    let client = makeClient()
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:50016")!,
        sessionToken: String(repeating: "t", count: 64)
    )
    let cases = [
        (
            #"{"detail":[{"type":"string_too_long","loc":["body","body"],"msg":"String should have at most 200000 characters","ctx":{"max_length":200000}}]}"#,
            RequestLimits.draftBodyTooLongMessage
        ),
    ]
    for (payload, expected) in cases {
        MockURLProtocol.handler = { request in
            (response(for: request, status: 422), [Data(payload.utf8)])
        }
        do {
            _ = try await client.commit("draft", draftBody: "x")
            throw ContractFailure.failed("结构化 422 必须失败")
        } catch let error as APIClientError {
            guard case .server(_, let detail) = error else {
                throw ContractFailure.failed("结构化 422 应保留为服务端错误")
            }
            try expect(detail == expected, "422 应显示可读中文，实际：\(detail)")
            try expect(!detail.contains("string_too_long") && !detail.contains("\"loc\""), "不得把原始 JSON 显示给用户")
        }
    }
    MockURLProtocol.handler = nil
}

func testResearchControlAndSearchTestAPIContracts() async throws {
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
        try expect(request.url?.path == "/api/search/test", "搜索测试必须使用固定 API 路径")
        captured.append(body, to: "search")
        let payload = #"{"ok":true,"provider":"firecrawl","message":"连接成功"}"#
        return (response(for: request), [Data(payload.utf8)])
    }
    defer { MockURLProtocol.handler = nil }

    let finishedReply = try await client.controlResearch("research", action: .finish)
    let finished = finishedReply.job
    try expect(finishedReply.revision == 3, "任务操作回包必须带回事件 revision")
    _ = try await client.controlResearch("research", action: .resume, provider: .firecrawl)
    _ = try await client.controlResearch("research", action: .refresh, provider: .bailian)
    let result = try await client.testSearch(provider: .firecrawl)

    let researchBodies = captured.items(named: "research")
    let searchBody = captured.items(named: "search").last ?? [:]
    try expect(researchBodies.count == 3, "停止、恢复和刷新必须各发送一次研究控制请求")
    try expect(researchBodies[0]["action"] as? String == "finish", "停止动作编码错误")
    try expect(researchBodies[0]["provider"] == nil, "未指定服务时不得伪造 provider")
    try expect(researchBodies[1]["action"] as? String == "resume" && researchBodies[1]["provider"] as? String == "firecrawl", "恢复动作或服务编码错误")
    try expect(researchBodies[2]["action"] as? String == "refresh" && researchBodies[2]["provider"] as? String == "bailian", "刷新动作或服务编码错误")
    try expect(finished.researchState.status == "paused" && finished.researchFindings.first?.query == "官方定义", "研究控制响应必须匹配 state/findings API 契约")
    try expect(Set(searchBody.keys) == ["provider"], "搜索测试只携带选中的服务；Key 只经 stdin 进 worker，实际：\(searchBody.keys)")
    try expect(searchBody["provider"] as? String == "firecrawl", "搜索测试必须携带选中的服务")
    try expect(result.ok && result.provider == "firecrawl", "搜索测试结果解码错误")
}

func testServiceIdentity() throws {
    let good = try JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON())
    try expect(good.identityMatches, "稳定服务身份应匹配")
    let foreign = try JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(appID: "io.github.example.other"))
    try expect(!foreign.identityMatches, "其他服务身份不得复用")
    for field in ["app_id", "api_version"] {
        try expect(
            (try? JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(removing: [field]))) == nil,
            "缺少身份字段 \(field) 的回包必须解码失败"
        )
    }
}

func testAPIResponses() async throws {
    let client = makeClient()
    let secret = String(repeating: "h", count: 64)
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:50010")!,
        sessionToken: String(repeating: "t", count: 64),
        startupProofSecret: secret
    )
    MockURLProtocol.handler = { request in
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value else {
            throw ContractFailure.failed("health 必须携带 challenge")
        }
        let payload = settingsStatusJSON(
            startupProof: startupProof(challenge: challenge, secret: secret),
            fields: ["credential_configured": false]
        )
        return (response(for: request), [payload])
    }
    let health = try await client.health()
    try expect(health.identityMatches, "API 客户端应接受匹配身份")

    MockURLProtocol.handler = { request in
        let body = try JSONSerialization.jsonObject(with: requestBodyData(request)) as! [String: Any]
        try expect(request.url?.path == "/api/categories/confirm" && request.httpMethod == "POST", "移动必须使用分类确认 API")
        try expect(body["job_id"] as? String == "moved" && body["path"] as? String == "技术/笔记", "移动请求必须携带任务与目录")
        try expect(body["create_new"] as? Bool == false, "已有目录不得隐式创建")
        return (response(for: request), [Data(#"{"job":{"id":"moved","status":"succeeded","final_path":"/tmp/vault/技术/笔记/note.md"}}"#.utf8)])
    }
    let moved = try await client.move("moved", category: "技术/笔记", createNew: false)
    try expect(moved.job.canMove && moved.job.finalPath?.contains("技术/笔记") == true, "移动结果应包含新路径")
    try expect(!moved.indexSyncNeeded, "响应没有 index_sync_needed 时视为索引已跟上")

    MockURLProtocol.handler = { request in
        let payload = #"{"jobs":[{"id":"new","status":"queued"}],"skipped":[{"url":"duplicate","reason":"该链接已在处理中，已跳过"}],"failed":[{"url":"bad","reason":"temporary error"}]}"#
        return (response(for: request, status: 202), [Data(payload.utf8)])
    }
    let created = try await client.createJobs(text: "https://v.douyin.com/new/")
    try expect(created.jobs.first?.id == "new" && created.skipped.count == 1 && created.failed.count == 1,
               "部分成功的 202 响应应同时解码 jobs/skipped/failed")
    try expect(created.skipped.first?.url == "duplicate" && created.failed.first?.reason == "temporary error",
               "skipped/failed 必须解码为结构体而不是 JSONValue")

    MockURLProtocol.handler = { request in
        (response(for: request, status: 422), [Data(#"{"detail":"没有找到有效的抖音公开链接"}"#.utf8)])
    }
    do {
        _ = try await client.createJobs(text: "invalid")
        throw ContractFailure.failed("非 2xx 响应必须失败")
    } catch let error as APIClientError {
        try expect(error == .server(status: 422, detail: "没有找到有效的抖音公开链接"), "应保留中文 detail")
    }

    MockURLProtocol.handler = { request in
        (response(for: request, status: 500), [Data("plain upstream error".utf8)])
    }
    do {
        _ = try await client.jobs(view: .current)
        throw ContractFailure.failed("非 JSON 错误响应必须失败")
    } catch let error as APIClientError {
        try expect(error == .server(status: 500, detail: "plain upstream error"), "应保留非 JSON 错误正文")
    }

    MockURLProtocol.handler = { request in
        (response(for: request), [Data("not-json".utf8)])
    }
    do {
        _ = try await client.jobs(view: .current)
        throw ContractFailure.failed("成功状态的非法 JSON 必须失败")
    } catch let error as APIClientError {
        try expect(error == .invalidResponse, "非法 JSON 应报告无法识别的响应")
    }

    let reconcile = CapturedHTTPRequest()
    MockURLProtocol.handler = { request in
        reconcile.store(request)
        let payload = #"{"ok":true,"categories":[{"path":"待归类","parent_path":"","description":"低置信度"}],"state":"idle","note_count":2,"last_sync_at":"now","last_error":"","changes":1}"#
        return (response(for: request), [Data(payload.utf8)])
    }
    let synchronized = try await client.reconcileWorkspace()
    try expect(reconcile.urlPath == "/api/workspace/reconcile", "工作区同步路径错误")
    try expect(synchronized.categories.first?.path == "待归类", "工作区同步应返回后端确认的活动目录")

    let acknowledge = CapturedHTTPRequest()
    MockURLProtocol.handler = { request in
        acknowledge.store(request)
        return (response(for: request), [Data(#"{"id":"job-1","status":"succeeded","details":{"unresolved":[]}}"#.utf8)])
    }
    let acknowledged = try await client.acknowledgeWarnings("job-1")
    try expect(acknowledge.urlPath == "/api/jobs/job-1/acknowledge-warnings", "去掉警告路径错误")
    try expect(acknowledge.httpMethod == "POST", "去掉警告方法错误")
    try expect(acknowledged.id == "job-1" && acknowledged.unresolvedCount == 0, "去掉警告后应解码更新后的任务")

    let downloadMethodOnly = CapturedHTTPRequest()
    MockURLProtocol.handler = { request in
        downloadMethodOnly.store(request)
        return (response(for: request), [Data(#"{"download_method":"yt_dlp","download_fallback_enabled":true}"#.utf8)])
    }
    try await client.updateDownloadSettings(method: .ytDlp)
    try expect(downloadMethodOnly.urlPath == "/api/settings/download-method", "下载方式设置路径错误")
    try expect(downloadMethodOnly.httpMethod == "POST", "下载方式设置必须使用 POST")
    try expect(downloadMethodOnly.jsonFields["download_method"] as? String == "yt_dlp", "下载方式设置必须传后端约定值")
    try expect(downloadMethodOnly.jsonFields.keys.contains("download_method"), "只改下载方式必须发送 download_method")
    try expect(!downloadMethodOnly.jsonFields.keys.contains("download_fallback_enabled"), "只改下载方式不得发送后备开关")

    let downloadFallbackOnly = CapturedHTTPRequest()
    MockURLProtocol.handler = { request in
        downloadFallbackOnly.store(request)
        return (response(for: request), [Data(#"{"download_method":"yt_dlp","download_fallback_enabled":false}"#.utf8)])
    }
    try await client.updateDownloadSettings(fallbackEnabled: false)
    try expect(downloadFallbackOnly.urlPath == "/api/settings/download-method", "下载后备设置路径错误")
    try expect(downloadFallbackOnly.httpMethod == "POST", "下载后备设置必须使用 POST")
    try expect(downloadFallbackOnly.jsonFields["download_fallback_enabled"] as? Bool == false, "下载后备设置必须传布尔开关")
    try expect(downloadFallbackOnly.jsonFields.keys.contains("download_fallback_enabled"), "只改后备开关必须发送 download_fallback_enabled")
    try expect(!downloadFallbackOnly.jsonFields.keys.contains("download_method"), "只改后备开关不得发送下载方式")

    let downloadSettings = CapturedHTTPRequest()
    MockURLProtocol.handler = { request in
        downloadSettings.store(request)
        return (response(for: request), [Data(#"{"download_method":"yt_dlp","download_fallback_enabled":false}"#.utf8)])
    }
    try await client.updateDownloadSettings(method: .ytDlp, fallbackEnabled: false)
    try expect(downloadSettings.urlPath == "/api/settings/download-method", "启动后对账下载设置路径错误")
    try expect(downloadSettings.jsonFields.keys.contains("download_method") && downloadSettings.jsonFields.keys.contains("download_fallback_enabled"), "启动后对账可以同时发送当前下载方式与后备开关")
    try expect(downloadSettings.jsonFields["download_method"] as? String == "yt_dlp", "对账必须传后端约定下载方式")
    try expect(downloadSettings.jsonFields["download_fallback_enabled"] as? Bool == false, "对账必须传当前后备开关")

    let evidenceRequest = CapturedHTTPRequest()
    MockURLProtocol.handler = { request in
        evidenceRequest.store(request)
        return (response(for: request), [Data(#"{"note_evidence_enabled":false}"#.utf8)])
    }
    try await client.updateNoteEvidenceEnabled(false)
    try expect(evidenceRequest.urlPath == "/api/settings/note-evidence", "evidence 设置路径错误")
    try expect(evidenceRequest.httpMethod == "POST", "evidence 设置必须使用 POST")
    try expect(evidenceRequest.jsonFields["note_evidence_enabled"] as? Bool == false, "evidence 设置必须传布尔开关")
}

private func startupProof(challenge: String, secret: String) -> String {
    let key = SymmetricKey(data: Data(secret.utf8))
    let code = HMAC<SHA256>.authenticationCode(for: Data(challenge.utf8), using: key)
    return code.map { String(format: "%02x", $0) }.joined()
}

func testTrustedReadyProof() async throws {
    let client = makeClient()
    let secret = String(repeating: "p", count: 64)
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:50000")!,
        sessionToken: String(repeating: "t", count: 64),
        startupProofSecret: secret
    )
    MockURLProtocol.handler = { request in
        try expect(request.value(forHTTPHeaderField: "Authorization") == nil, "已存储启动证明密钥后，ready 探测仍不得发送 Bearer")
        try expect(request.timeoutInterval == 1.5, "ready 探测必须使用短超时")
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value else {
            throw ContractFailure.failed("ready 探测必须携带 challenge")
        }
        let payload = settingsStatusJSON(startupProof: startupProof(challenge: challenge, secret: secret))
        return (response(for: request), [payload])
    }
    _ = try await client.ready(startupProofSecret: secret)

    MockURLProtocol.handler = { request in
        (response(for: request), [settingsStatusJSON()])
    }
    do {
        _ = try await client.ready(startupProofSecret: secret)
        throw ContractFailure.failed("只有静态身份的响应不得被标记为自有服务")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "缺少启动证明应拒绝连接")
    }

    MockURLProtocol.handler = { request in
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value else {
            throw ContractFailure.failed("ready 探测必须携带 challenge")
        }
        let payload = settingsStatusJSON(startupProof: startupProof(challenge: challenge, secret: String(repeating: "q", count: 64)))
        return (response(for: request), [payload])
    }
    do {
        _ = try await client.ready(startupProofSecret: secret)
        throw ContractFailure.failed("错误 HMAC 不得被当成自有服务")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "错误启动证明应拒绝连接")
    }

    MockURLProtocol.handler = { request in
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value else {
            throw ContractFailure.failed("ready 探测必须携带 challenge")
        }
        let payload = settingsStatusJSON(appID: "io.github.other.app", startupProof: startupProof(challenge: challenge, secret: secret))
        return (response(for: request), [payload])
    }
    do {
        _ = try await client.ready(startupProofSecret: secret)
        throw ContractFailure.failed("身份不匹配的服务即使 HMAC 正确也不得采用")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "错误 app_id 应拒绝连接")
    }

    MockURLProtocol.handler = { request in
        (response(for: request, status: 503), [Data(#"{"detail":"starting"}"#.utf8)])
    }
    do {
        _ = try await client.ready(startupProofSecret: secret)
        throw ContractFailure.failed("非 2xx 的 ready 探测不得被当成自有服务")
    } catch let error as APIClientError {
        try expect(error == .invalidResponse, "未就绪的外来端口必须立刻拒绝，而不是继续轮询")
    }
}

func testHealthReprovesStartupHMAC() async throws {
    let client = makeClient()
    let secret = String(repeating: "p", count: 64)
    let token = String(repeating: "t", count: 64)
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:50003")!,
        sessionToken: token,
        startupProofSecret: secret
    )

    MockURLProtocol.handler = { request in
        try expect(
            request.value(forHTTPHeaderField: "Authorization") == "Bearer \(token)",
            "已接管后的 health 必须带上本次启动的 Bearer"
        )
        try expect(request.value(forHTTPHeaderField: "Authorization") != nil, "health 不得退化成无认证探测")
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value,
              challenge.count >= 32 else {
            throw ContractFailure.failed("health 必须携带启动证明 challenge")
        }
        let payload = settingsStatusJSON(startupProof: startupProof(challenge: challenge, secret: secret))
        return (response(for: request), [payload])
    }
    let status = try await client.health()
    try expect(status.identityMatches, "正确 HMAC 的 health 应被接受")

    MockURLProtocol.handler = { request in
        (response(for: request), [settingsStatusJSON()])
    }
    do {
        _ = try await client.health()
        throw ContractFailure.failed("缺少启动证明的 health 不得当成健康")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "缺少启动证明应拒绝连接")
    }

    MockURLProtocol.handler = { request in
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value else {
            throw ContractFailure.failed("health 必须携带 challenge")
        }
        let payload = settingsStatusJSON(startupProof: startupProof(challenge: challenge, secret: String(repeating: "q", count: 64)))
        return (response(for: request), [payload])
    }
    do {
        _ = try await client.health()
        throw ContractFailure.failed("错误 HMAC 不得把外来监听当成自有服务")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "错误启动证明应拒绝连接")
    }

    MockURLProtocol.handler = { request in
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value else {
            throw ContractFailure.failed("health 必须携带 challenge")
        }
        let payload = settingsStatusJSON(appID: "io.github.other.app", startupProof: startupProof(challenge: challenge, secret: secret))
        return (response(for: request), [payload])
    }
    do {
        _ = try await client.health()
        throw ContractFailure.failed("身份不匹配即使 HMAC 正确也不得采用")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "错误 app_id 应拒绝连接")
    }

    let unconfigured = makeClient()
    MockURLProtocol.handler = { _ in
        throw ContractFailure.failed("没有启动证明密钥时不得向端口发送 Bearer")
    }
    do {
        _ = try await unconfigured.health()
        throw ContractFailure.failed("未配置启动证明密钥时 health 必须失败")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "没有启动证明密钥不得把端口当成健康")
    }

    MockURLProtocol.handler = { request in
        try expect(request.value(forHTTPHeaderField: "Authorization") == nil, "已存储启动证明密钥后，ready 探测仍不得发送 Bearer")
        guard let challenge = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "challenge" })?.value else {
            throw ContractFailure.failed("ready 探测必须携带 challenge")
        }
        let payload = settingsStatusJSON(startupProof: startupProof(challenge: challenge, secret: secret))
        return (response(for: request), [payload])
    }
    _ = try await client.ready(startupProofSecret: secret)
}

func testAPIEventStream() async throws {
    let client = makeClient()
    MockURLProtocol.handler = { request in
        let response = HTTPURLResponse(
            url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "text/event-stream"]
        )!
        try expect(
            abs(request.timeoutInterval - APIClient.eventStreamIdleTimeout) < 0.01,
            "SSE 空闲超时必须是有限值，不能用 infinity 挂住半开连接"
        )
        try expect(APIClient.eventStreamIdleTimeout == 60, "SSE 空闲超时应对齐 15 秒 keepalive 的 60 秒窗口")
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
    try expect(received.contains(where: { $0.type == "ready" && $0.revision == 2 }), "API SSE 流应产出 ready")
    try expect(
        received.contains(where: { $0.type == "snapshot" && $0.jobs?.first?.id == "keep" && $0.revision == 2 }),
        "补偿必须是一条 snapshot 而不是逐条 job"
    )
    try expect(
        received.contains(where: { $0.job?.id == "snapshot" && $0.job?.status == .succeeded && $0.revision == 4 }),
        "API SSE 流应忽略 keepalive 并解析跨分片 job"
    )
    try expect(received.contains(where: \.malformed), "解码失败必须产出 malformed 而不是静默丢弃")
}

@MainActor
func testOversizedSnapshotTriggersHTTPRefresh() async throws {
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
    try expect(received.first?.type == "reset", "超过内存上限的合法快照必须报出，交给客户端重新取快照")
    try expect(received.last?.job?.id == "after", "丢弃超大事件后仍要继续解析后续事件")

    let root = FileManager.default.temporaryDirectory.appending(path: "tidemark-dropped-snapshot-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: root) }
    MockURLProtocol.handler = { request in
        guard request.url?.path == "/api/jobs" else { return (response(for: request, status: 503), [Data("{}".utf8)]) }
        return (response(for: request), [Data(#"{"jobs":[{"id":"big","status":"queued"}],"revision":3}"#.utf8)])
    }
    let state = isolatedAppState(root: root, client: client)
    await state.applyStreamEvent(JobEventEnvelope.droppedEvent)
    try expect(state.jobs.map(\.id) == ["big"], "丢弃快照后必须走 HTTP 刷新补回列表")
}

func testSSEParserDropsUnboundedLineWithoutNewline() throws {
    var parser = SSEParser()
    let huge = Data(repeating: 0x61, count: SSEParser.maxBufferSize + 16)
    try expect(parser.feed(huge) == [.droppedMarker], "超长无换行分片必须丢弃并报出，不得无限堆积或静默吞掉")
    let events = parser.feed(Data("\n\nevent: job\ndata: {\"type\":\"job\"}\n\n".utf8))
    try expect(events == [SSEEvent(name: "job", data: "{\"type\":\"job\"}")], "丢弃后仍应能解析后续完整事件")
}

func testBundleIdentityMatchesPythonWorker() throws {
    let testsDir = URL(filePath: #filePath).deletingLastPathComponent()
    let repo = testsDir.deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    let config = repo.appending(path: "backend/app/config.py")
    let text = try String(contentsOf: config, encoding: .utf8)
    try expect(
        text.contains("APP_IDENTIFIER = \"\(AppIdentity.bundleID)\""),
        "AppIdentity.bundleID 必须与 backend/app/config.py 的 APP_IDENTIFIER 一致"
    )
}

func testJobEventEnvelopeDecodesWorkspaceSync() throws {
    let payload = Data(#"{"type":"workspace_sync","vault_sync":{"state":"idle","note_count":2,"last_sync_at":"now","last_error":"","changes":1}}"#.utf8)
    let envelope = try JSONDecoder().decode(JobEventEnvelope.self, from: payload)
    try expect(envelope.type == "workspace_sync", "workspace_sync 事件类型应可解码")
    try expect(envelope.vaultSync?.state == "idle" && envelope.vaultSync?.noteCount == 2, "vault_sync 不得因为默认值被合成解码丢掉")
}

func testSettingsStatusDecodesVaultSync() throws {
    let payload = Data(#"{"app_id":"io.github.zyiyidev.tidemark","api_version":1,"credential_configured":true,"vault_available":true,"vault_writable":true,"skill_available":true,"runtime_available":true,"vault_sync":{"state":"idle","note_count":4,"last_sync_at":"now","last_error":"","changes":2,"directory_sync_at":"dir","index_sync_at":"idx"},"startup_proof":null}"#.utf8)
    let status = try JSONDecoder().decode(SettingsStatus.self, from: payload)
    try expect(status.identityMatches && status.ready, "健康检查身份与就绪条件应仍成立")
    try expect(status.vaultSync.state == "idle", "health 的 vault_sync 不得因为属性默认值被丢掉")
    try expect(status.vaultSync.noteCount == 4 && status.vaultSync.changes == 2, "vault_sync 计数必须完整解码")
    try expect(status.vaultSync.directorySyncAt == "dir" && status.vaultSync.indexSyncAt == "idx", "vault_sync 可选时间戳必须解码")
    try expect(status.startupProof == nil, "没有 challenge 的请求里 startup_proof 为 null")

    for field in [
        "credential_configured", "vault_available", "vault_writable", "skill_available",
        "runtime_available", "vault_sync",
    ] {
        try expect(
            (try? JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(removing: [field]))) == nil,
            "缺少 \(field) 的健康检查必须解码失败"
        )
    }
    try expect(
        (try? JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(fields: ["vault_writable": "yes"]))) == nil,
        "类型错误的健康检查字段必须解码失败"
    )
    for field in ["credential_configured", "vault_available", "vault_writable", "skill_available", "runtime_available"] {
        let partial = try JSONDecoder().decode(SettingsStatus.self, from: settingsStatusJSON(fields: [field: false]))
        try expect(!partial.ready, "\(field)=false 时不得就绪")
    }
}

func testJobRepliesRequireRevision() throws {
    let decoder = JSONDecoder()
    try expect((try? decoder.decode(JobListResponse.self, from: Data(#"{"jobs":[]}"#.utf8))) == nil, "缺少 revision 的任务列表必须解码失败")
    try expect((try? decoder.decode(JobActionResponse.self, from: Data(#"{"id":"a","status":"queued"}"#.utf8))) == nil, "缺少 revision 的任务操作回包必须解码失败")
    let list = try decoder.decode(JobListResponse.self, from: Data(#"{"jobs":[],"revision":4}"#.utf8))
    let action = try decoder.decode(JobActionResponse.self, from: Data(#"{"id":"a","status":"queued","revision":5}"#.utf8))
    try expect(list.revision == 4 && action.revision == 5, "revision 必须原样解码")
    let allFailed = try decoder.decode(CreateJobsResponse.self, from: Data(#"{"jobs":[],"skipped":[],"failed":[{"url":"x","reason":"y"}],"detail":"全部失败"}"#.utf8))
    try expect(allFailed.revision == nil, "全部创建失败时后端不返回 revision，仍须可读")
}

func testSearchTestResultRequiresEveryField() throws {
    let decoder = JSONDecoder()
    let failed = try decoder.decode(SearchTestResult.self, from: Data(#"{"ok":false,"provider":"firecrawl","message":"未配置 Firecrawl API Key"}"#.utf8))
    try expect(failed == SearchTestResult(ok: false, provider: "firecrawl", message: "未配置 Firecrawl API Key"), "完整的失败结果必须正常解码")
    for payload in [#"{"provider":"bailian","message":""}"#, #"{"ok":true,"message":""}"#, #"{"ok":true,"provider":"bailian"}"#] {
        try expect((try? decoder.decode(SearchTestResult.self, from: Data(payload.utf8))) == nil, "缺字段的搜索测试结果必须解码失败：\(payload)")
    }
    try expect(
        (try? decoder.decode(SearchTestResult.self, from: Data(#"{"ok":"yes","provider":"bailian","message":""}"#.utf8))) == nil,
        "类型错误的搜索测试结果必须解码失败"
    )
}

func testNoteLocatorDecodesAbsolutePath() throws {
    let withPath = try JSONDecoder().decode(
        NoteLocator.self,
        from: Data(#"{"vault_name":"知识库","relative_path":"a.md","absolute_path":"/tmp/vault/a.md"}"#.utf8)
    )
    try expect(withPath.absolutePath == "/tmp/vault/a.md", "揭示接口的绝对路径必须解码")
    let withoutPath = try? JSONDecoder().decode(
        NoteLocator.self,
        from: Data(#"{"vault_name":"知识库","relative_path":"a.md"}"#.utf8)
    )
    try expect(withoutPath == nil, "缺少 absolute_path 的揭示回包必须解码失败")
}

func testHealthRejectsMismatchedServiceIdentity() async throws {
    let client = makeClient()
    let token = String(repeating: "t", count: 64)
    let secret = String(repeating: "p", count: 64)
    await client.configure(
        baseURL: URL(string: "http://127.0.0.1:50002")!,
        sessionToken: token,
        startupProofSecret: secret
    )

    MockURLProtocol.handler = { request in
        try expect(
            request.value(forHTTPHeaderField: "Authorization") == "Bearer \(token)",
            "已配置的业务请求必须带上本次启动的 session token"
        )
        try expect(
            URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
                .queryItems?.contains(where: { $0.name == "challenge" }) == true,
            "health 必须携带 challenge 以便再次 HMAC 证明"
        )
        return (response(for: request), [settingsStatusJSON(appID: "io.github.example.other")])
    }
    do {
        _ = try await client.health()
        throw ContractFailure.failed("其他 Bundle ID 的 worker 不得被当成自有服务")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "身份字段必须与 AppIdentity.bundleID 一致")
    }

    MockURLProtocol.handler = { request in
        let payload = settingsStatusJSON(apiVersion: SettingsStatus.expectedAPIVersion + 1)
        return (response(for: request), [payload])
    }
    do {
        _ = try await client.health()
        throw ContractFailure.failed("错误的 api_version 不得被接受")
    } catch let error as APIClientError {
        try expect(error == .identityMismatch, "api_version 必须等于 expectedAPIVersion")
    }
}

func testSSEByteFeedMatchesChunkFeedForLongUnicode() throws {
    let payload = "event: job\ndata: " + String(repeating: "中文🙂", count: 10000) + "\n\n"
    var bytes = SSEParser()
    var chunks = SSEParser()
    let byteEvents = payload.utf8.compactMap { bytes.feed($0) }
    let chunkEvents = chunks.feed(Data(payload.utf8))
    try expect(byteEvents == chunkEvents && byteEvents.count == 1, "长行、UTF-8 和分片边界不得改变事件")
}
