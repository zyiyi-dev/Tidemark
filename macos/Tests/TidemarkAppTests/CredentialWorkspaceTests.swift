import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI

func testStoredCredentialCanCompleteOnboardingWithoutReentry() throws {
    try expect(
        CredentialInput.canSubmit(apiKey: "", storedCredentialAvailable: true),
        "已有本地凭证时，首次设置应允许留空保持"
    )
    try expect(
        !CredentialInput.canSubmit(apiKey: "", storedCredentialAvailable: false),
        "没有已存凭证时，不得接受空 API Key"
    )
    try expect(
        !CredentialInput.canSubmit(apiKey: "1234567890123456789 invalid", storedCredentialAvailable: false),
        "新 API Key 含空白时不得启用提交"
    )
}

func testFileCredentialStoreSurvivesRebuildsAndStaysPrivate() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-credentials-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }

    let store = FileCredentialStore(manager: manager, root: root)
    let empty = try store.load()
    try expect(empty == nil, "没有凭证文件时应返回 nil 而不是报错")
    try store.save(StoredCredentials(apiKey: "sk-test-0123456789abcdef0123"))

    // A different instance stands in for the next build of the App: the local
    // credential file remains readable after a code-signature change.
    let reopened = try FileCredentialStore(manager: manager, root: root).load()
    try expect(reopened?.apiKey == "sk-test-0123456789abcdef0123", "重建后应仍能读回 API Key")

    let file = root.appending(path: "credentials.json")
    let mode = try manager.attributesOfItem(atPath: file.path)[.posixPermissions] as? NSNumber
    try expect(mode?.intValue == 0o600, "凭证文件必须只对当前用户可读写")
    let directoryMode = try manager.attributesOfItem(atPath: root.path)[.posixPermissions] as? NSNumber
    try expect(directoryMode?.intValue == 0o700, "凭证目录必须只对当前用户可访问")

    try manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: file.path)
    _ = try store.load()
    let repaired = try manager.attributesOfItem(atPath: file.path)[.posixPermissions] as? NSNumber
    try expect(repaired?.intValue == 0o600, "读取时必须把过宽的凭证文件权限收回 0600")

    do {
        try store.save(StoredCredentials(apiKey: "too-short"))
        throw ContractFailure.failed("格式无效的 API Key 必须被拒绝")
    } catch CredentialError.invalidAPIKey {}

    try Data("not json".utf8).write(to: file)
    do {
        _ = try store.load()
        throw ContractFailure.failed("损坏的凭证文件必须报错而不是静默当成未配置")
    } catch CredentialError.corruptRecord {}
}

func testCustomModelConfigurationsPersistAndRequireCompleteFields() throws {
    try expect(
        ModelRequestFormat.allCases.map(\.rawValue) == [
            "dashscope_native",
            "anthropic_messages",
            "openai_chat_completions",
            "openai_responses",
            "gemini_generate_content",
        ],
        "请求格式必须完整覆盖五种规范化线协议"
    )
    try expect(ModelRequestFormat.dashscope.label.contains("阿里云百炼"), "原生协议必须明确标注阿里云百炼")
    try expect(ModelRequestFormat.anthropic.baseURLPlaceholder.contains("anthropic.com/v1"), "Anthropic URL 提示错误")
    try expect(ModelRequestFormat.openAIChat.baseURLPlaceholder.contains("openai.com/v1"), "OpenAI URL 提示错误")
    try expect(ModelRequestFormat.gemini.baseURLPlaceholder.contains("googleapis.com/v1beta"), "Gemini URL 提示错误")

    let configuration = try ModelConfigurationInput.resolve(
        baseURL: "https://models.example.com/v1",
        apiKey: "provider-key-123",
        requestFormat: .openAIChat,
        model: "custom-ingestion"
    )
    try expect(configuration?.requestFormat == .openAIChat, "自定义模型应保存所选请求格式")

    let stored = StoredCredentials(
        apiKey: "sk-test-existing-000000000000",
        ingestionModel: configuration,
        firecrawlAPIKey: "fc-test-0123456789abcdef"
    )
    let encoded = try JSONEncoder().encode(stored)
    let decoded = try JSONDecoder().decode(StoredCredentials.self, from: encoded)
    try expect(decoded == stored, "自定义模型配置必须随本地凭证完整持久化")
    let encodedText = String(decoding: encoded, as: UTF8.self)
    try expect(encodedText.contains("firecrawl_api_key"), "Firecrawl Key 字段必须进入本地凭证协议")
    try expect(decoded.firecrawlAPIKey == "fc-test-0123456789abcdef", "Firecrawl Key 读写必须保持原值")
    let unsupportedFormat = Data(#"{"api_key":"sk-test-existing-000000000000","model_configs":{"ingestion":{"base_url":"https://models.example.com/v1","api_key":"provider-key-123","request_format":"openai_compatible","model":"sample-model"}},"firecrawl_api_key":""}"#.utf8)
    try expect(
        (try? JSONDecoder().decode(StoredCredentials.self, from: unsupportedFormat)) == nil,
        "不支持的请求格式必须拒绝，不得静默改写"
    )

    do {
        _ = try ModelConfigurationInput.resolve(
            baseURL: "https://models.example.com/v1",
            apiKey: "",
            requestFormat: .dashscope,
            model: "custom-review"
        )
        throw ContractFailure.failed("自定义模型部分填写时必须阻止保存")
    } catch CredentialError.incompleteModelConfiguration {}

    do {
        _ = try ModelConfigurationInput.resolve(
            baseURL: "https://models.example.com/v1?token=unexpected",
            apiKey: "provider-key-123",
            requestFormat: .openAIChat,
            model: "custom-review"
        )
        throw ContractFailure.failed("自定义模型 URL 不得包含查询参数")
    } catch CredentialError.invalidModelURL {}

    do {
        _ = try ModelConfigurationInput.resolve(
            baseURL: "http://models.example.com/v1",
            apiKey: "provider-key-123",
            requestFormat: .openAIChat,
            model: "custom-review"
        )
        throw ContractFailure.failed("远程自定义模型 URL 不得使用明文 HTTP")
    } catch CredentialError.insecureModelURL {}

    let loopback = try ModelConfigurationInput.resolve(
        baseURL: "http://127.0.0.1:8080/v1",
        apiKey: "provider-key-123",
        requestFormat: .openAIChat,
        model: "custom-review"
    )
    try expect(loopback != nil, "本机回环模型应允许使用 HTTP")

    do {
        _ = try ModelConfigurationInput.resolve(
            baseURL: "https://models.example.com/v1",
            apiKey: "short",
            requestFormat: .openAIChat,
            model: "custom-review"
        )
        throw ContractFailure.failed("过短的自定义模型 API Key 必须被拒绝")
    } catch CredentialError.invalidModelAPIKey {}

    let defaultConfiguration = try ModelConfigurationInput.resolve(
        baseURL: "", apiKey: "", requestFormat: .openAIChat, model: ""
    )
    try expect(defaultConfiguration == nil, "自定义模型全部留空时应回退到阿里云百炼默认模型")
}

func testFirecrawlKeyMatchesWorkerLengthRule() throws {
    let apiKey = "sk-test-existing-000000000000"
    do {
        _ = try CredentialUpdate.resolve(apiKey: apiKey, firecrawlAPIKey: "1234567", current: nil)
        throw ContractFailure.failed("7 个字符的 Firecrawl Key 必须被拒绝")
    } catch let error as CredentialError {
        guard case .invalidFirecrawlAPIKey = error else { throw error }
        try expect(
            error.localizedDescription.contains("8"),
            "过短 Firecrawl Key 的提示应说明至少 8 个字符：\(error.localizedDescription)"
        )
    }
    let accepted = try CredentialUpdate.resolve(apiKey: apiKey, firecrawlAPIKey: "12345678", current: nil)
    try expect(accepted.firecrawlAPIKey == "12345678", "8 个字符的 Firecrawl Key 应允许保存")
    do {
        _ = try CredentialUpdate.resolve(apiKey: apiKey, firecrawlAPIKey: "1234 6789", current: nil)
        throw ContractFailure.failed("含空白的 Firecrawl Key 必须被拒绝")
    } catch CredentialError.invalidFirecrawlAPIKey {}
    let stored = StoredCredentials(apiKey: apiKey, firecrawlAPIKey: "1234567")
    let cleared = try CredentialUpdate.resolve(
        apiKey: "",
        firecrawlAPIKey: "1234567",
        clearFirecrawlAPIKey: true,
        current: stored
    )
    try expect(cleared.firecrawlAPIKey.isEmpty, "清空 Firecrawl Key 必须仍然允许")
    do {
        _ = try CredentialUpdate.resolve(apiKey: "", current: stored)
        throw ContractFailure.failed("引导页沿用过短的 Firecrawl Key 必须被拒绝")
    } catch CredentialError.invalidFirecrawlAPIKey {}

    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-firecrawl-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let store = FileCredentialStore(manager: manager, root: root)
    do {
        try store.save(StoredCredentials(apiKey: apiKey, firecrawlAPIKey: "1234567"))
        throw ContractFailure.failed("直接保存 7 个字符的 Firecrawl Key 必须被拒绝")
    } catch CredentialError.invalidFirecrawlAPIKey {}
    try store.save(StoredCredentials(apiKey: apiKey, firecrawlAPIKey: "12345678"))
}

func testCorruptProfilesAreNotOverwrittenOrTreatedAsUnconfigured() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-corrupt-profiles-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    try manager.createDirectory(at: root, withIntermediateDirectories: true)
    let profiles = root.appending(path: "profiles.json")
    let original = Data("{\"broken\":true}".utf8)
    try original.write(to: profiles)
    let store = WorkspaceStore(root: root)
    let profile = sampleProfile(vaultPath: root.appending(path: "vault").path)

    do {
        try store.saveProfileState(profile)
    } catch {
        let after = try Data(contentsOf: profiles)
        try expect(after == original, "拒绝保存后 profiles.json 字节必须保持不变")
        try expect(
            error.localizedDescription.contains("不是尚未设置"),
            "损坏配置的提示不得把工作区说成从未设置：\(error.localizedDescription)"
        )
        try expect(
            error.localizedDescription.contains("不会覆盖"),
            "提示应说明不会覆盖原文件：\(error.localizedDescription)"
        )
        return
    }
    let after = try Data(contentsOf: profiles)
    try expect(after == original, "损坏的 profiles.json 被保存覆盖，原工作区会丢失，界面也会把它当成从未设置")
}

func testUnreadableProfilesAreNotOverwritten() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-unreadable-profiles-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer {
        try? manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: root.appending(path: "profiles.json").path)
        try? manager.removeItem(at: root)
    }
    try manager.createDirectory(at: root, withIntermediateDirectories: true)
    let profiles = root.appending(path: "profiles.json")
    let original = Data("[]]".utf8)
    try original.write(to: profiles)
    try manager.setAttributes([.posixPermissions: 0o000], ofItemAtPath: profiles.path)
    let store = WorkspaceStore(root: root)
    do {
        try store.saveProfileState(sampleProfile(vaultPath: root.appending(path: "vault").path))
    } catch {
        try manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: profiles.path)
        let after = try Data(contentsOf: profiles)
        try expect(after == original, "不可读的 profiles.json 必须原样保留")
        try expect(
            error.localizedDescription.contains("无法读取"),
            "应提示检查权限：\(error.localizedDescription)"
        )
        return
    }
    try manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: profiles.path)
    let after = try Data(contentsOf: profiles)
    try expect(after == original, "不可读的 profiles.json 被保存覆盖")
}

private final class DenyingPermissionFileManager: FileManager, @unchecked Sendable {
    override func setAttributes(_ attributes: [FileAttributeKey: Any], ofItemAtPath path: String) throws {
        if path.hasSuffix("credentials.json") {
            throw CocoaError(.fileWriteNoPermission)
        }
        try super.setAttributes(attributes, ofItemAtPath: path)
    }
}

func testUnreadableCredentialFileIsNotTreatedAsMissing() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-unreadable-credentials-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    let file = root.appending(path: "credentials.json")
    defer {
        try? manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        try? manager.removeItem(at: root)
    }
    let store = FileCredentialStore(manager: manager, root: root)
    try store.save(StoredCredentials(apiKey: "sk-test-0123456789abcdef0123"))
    try manager.setAttributes([.posixPermissions: 0o000], ofItemAtPath: file.path)
    let message = "无法读取本地凭证文件。请检查文件权限；修好之前不会要求重新填写 API Key。"
    do {
        let value = try store.load()
        try expect(value != nil, "不可读的凭证文件不能被当成尚未配置")
    } catch let failure as ContractFailure {
        throw failure
    } catch {
        try expect(error.localizedDescription == message, "应提示修复权限而不是重填：\(error.localizedDescription)")
    }
}

func testCredentialPermissionTightenFailureIsNotIgnored() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-credential-mode-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    try FileCredentialStore(manager: manager, root: root).save(
        StoredCredentials(apiKey: "sk-test-0123456789abcdef0123")
    )
    let message = "无法将凭证文件权限收紧为仅当前用户可读写。请修复权限后再继续使用。"
    do {
        let value = try FileCredentialStore(manager: DenyingPermissionFileManager(), root: root).load()
        try expect(value == nil, "权限收紧失败不得继续返回凭证")
    } catch let failure as ContractFailure {
        throw failure
    } catch {
        try expect(error.localizedDescription == message, "应提示修复权限：\(error.localizedDescription)")
    }
}

@MainActor
func testUnreadableCredentialIsNotPresentedAsMissingKey() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-credential-banner-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    let file = root.appending(path: "credentials/credentials.json")
    defer {
        try? manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        try? manager.removeItem(at: root)
    }
    let state = isolatedAppState(root: root)
    let vault = root.appending(path: "vault")
    try manager.createDirectory(at: vault.appending(path: "待归类"), withIntermediateDirectories: true)
    let profile = sampleProfile(vaultPath: vault.path)
    try state.workspaceStore.save(profile)
    state.activeWorkspace = profile
    state.dependencies = readyDependencies()
    state.startupPhase = .ready
    try FileCredentialStore(root: root.appending(path: "credentials")).save(
        StoredCredentials(apiKey: "sk-test-0123456789abcdef0123")
    )
    try manager.setAttributes([.posixPermissions: 0o000], ofItemAtPath: file.path)
    let message = "无法读取本地凭证文件。请检查文件权限；修好之前不会要求重新填写 API Key。"
    state.reloadCredentialState()
    await state.retryStartup()
    try expect(state.banner?.message == message, "应显示读取失败原因：\(state.banner?.message ?? "无")")
    try expect(
        state.setupIssue != .credentialMissing,
        "不得引导重新填写 API Key，实际：\(String(describing: state.setupIssue))"
    )
}

func testCredentialUpdateKeepsStoredValuesWhenFieldsAreBlank() throws {
    let current = StoredCredentials(apiKey: "sk-test-existing-000000000000", firecrawlAPIKey: "fc-old-ok")
    let kept = try CredentialUpdate.resolve(apiKey: "", current: current)
    try expect(kept == current, "两个字段都留空时应完整保持既有凭证")
    let cleared = try CredentialUpdate.resolve(
        apiKey: "", clearFirecrawlAPIKey: true, current: current
    )
    try expect(cleared.apiKey == current.apiKey && cleared.firecrawlAPIKey.isEmpty,
               "勾选清除时只应清空 Firecrawl API Key")
    do {
        _ = try CredentialUpdate.resolve(apiKey: "  ", current: nil)
        throw ContractFailure.failed("没有既有凭证时留空必须失败")
    } catch CredentialError.invalidAPIKey {}
}

func testVaultSelectionHasNoImplicitWrites() throws {
    let manager = FileManager.default
    let testRoot = manager.temporaryDirectory.appending(path: "tidemark-swift-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: testRoot) }
    let vault = testRoot.appending(path: "vault")
    try manager.createDirectory(at: vault.appending(path: ".obsidian"), withIntermediateDirectories: true)
    let before = try manager.contentsOfDirectory(atPath: vault.path).sorted()
    let inspection = VaultInspector.inspect(vault, manager: manager)
    try expect(inspection.canUse && !inspection.fallbackExists, "真实 .obsidian 应被识别为可复用 Vault")
    let afterInspection = try manager.contentsOfDirectory(atPath: vault.path).sorted()
    try expect(afterInspection == before, "选择 Vault 不得创建待归类")
    try VaultInspector.createFallback(in: vault, manager: manager)
    try expect(manager.fileExists(atPath: vault.appending(path: "待归类").path), "显式确认后才创建待归类")
}

func testVaultInspectionDiscoversDeepDirectoriesAndSafeMarkdown() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-deep-vault-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    try manager.createDirectory(
        at: root.appending(path: ".obsidian"),
        withIntermediateDirectories: true
    )
    let deep = root.appending(path: "技术/人工智能/模型/推理")
    try manager.createDirectory(at: deep, withIntermediateDirectories: true)
    try Data("# 推理".utf8).write(to: deep.appending(path: "笔记.md"))
    let excluded = root.appending(path: "Clippings")
    try manager.createDirectory(at: excluded, withIntermediateDirectories: true)
    try Data("# 排除".utf8).write(to: excluded.appending(path: "排除.md"))

    let inspection = VaultInspector.inspect(root, manager: manager)
    try expect(
        inspection.candidateCategories.contains { $0.path == "技术/人工智能/模型/推理" },
        "已有 Vault 的安全深层目录应可复用"
    )
    let snapshot = VaultInspector.markdownSnapshot(in: root, manager: manager)
    try expect(
        snapshot["技术/人工智能/模型/推理/笔记.md"] != nil,
        "安全 Markdown 应进入轻量快照：\(snapshot.keys.sorted())"
    )
    try expect(snapshot["Clippings/排除.md"] == nil, "保留目录中的 Markdown 不得进入快照")
}

func testWorkspaceSavePreservesBackendAuthorMappings() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-author-map-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let vault = root.appending(path: "vault")
    try manager.createDirectory(at: vault.appending(path: "待归类"), withIntermediateDirectories: true)
    let store = WorkspaceStore(root: root.appending(path: "support"))
    var profile = WorkspaceProfile(
        id: UUID(),
        name: "测试工作区",
        vaultPath: vault.path,
        layoutMode: "progressive",
        fallbackPath: "待归类",
        categories: [WorkspaceCategory(path: "待归类", parentPath: "", description: "低置信度")],
        vaultIndexEnabled: false,
        cloudContextEnabled: false
    )
    try store.save(profile)
    let manifestURL = store.manifestURL(for: profile)
    var payload = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL)) as! [String: Any]
    payload["author_categories"] = ["示例作者": "待归类"]
    try JSONSerialization.data(withJSONObject: payload).write(to: manifestURL)

    profile.lastSyncAt = "2026-09-02T00:00:00Z"
    try store.save(profile)
    let saved = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL)) as! [String: Any]
    let mapping = saved["author_categories"] as? [String: String]
    try expect(mapping == ["示例作者": "待归类"], "保存工作区不得清除后端维护的作者目录偏好")

    // The worker never reads the Markdown snapshot; a large Vault's would push
    // workspace.json past the worker's size limit.
    profile.markdownSnapshot = ["笔记.md": WorkspaceFileSnapshot(size: 1, modifiedAt: 1)]
    try store.save(profile)
    let slim = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL)) as! [String: Any]
    try expect(slim["markdown_snapshot"] == nil, "worker 清单不得携带 Markdown 快照")
    let reloaded = try store.activeProfile()
    try expect(reloaded?.markdownSnapshot == profile.markdownSnapshot, "客户端的 Markdown 快照必须留在 profiles.json")
}

func testWorkspaceSaveRefusesUnreadableOrUnsupportedManifest() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-manifest-guard-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let store = WorkspaceStore(root: root.appending(path: "support"))
    let first = sampleProfile(name: "甲", vaultPath: root.appending(path: "vault-a").path)
    var profile = sampleProfile(name: "乙", vaultPath: root.appending(path: "vault-b").path)
    try store.save(profile)
    try store.save(first)
    let manifestURL = store.manifestURL(for: profile)
    let profilesURL = root.appending(path: "support/profiles.json")
    let activeURL = root.appending(path: "support/active-workspace")
    let current = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL)) as! [String: Any]

    var unsupported = current
    unsupported["schema_version"] = 999
    unsupported["author_categories"] = ["示例作者": "待归类"]
    var missingField = current
    missingField.removeValue(forKey: "categories")
    let cases: [(String, Data)] = [
        ("版本不符", try JSONSerialization.data(withJSONObject: unsupported)),
        ("缺少字段", try JSONSerialization.data(withJSONObject: missingField)),
        ("已损坏", Data("{not json".utf8)),
    ]
    profile.name = "乙（改名）"
    for (name, bytes) in cases + [("不可读", Data(#"{"schema_version":1}"#.utf8))] {
        try bytes.write(to: manifestURL)
        if name == "不可读" { try manager.setAttributes([.posixPermissions: 0o000], ofItemAtPath: manifestURL.path) }
        defer { try? manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: manifestURL.path) }
        let profilesBefore = try Data(contentsOf: profilesURL)
        let activeBefore = try Data(contentsOf: activeURL)
        do {
            try store.save(profile)
            throw ContractFailure.failed("workspace.json \(name)时保存必须报错")
        } catch let failure as ContractFailure {
            throw failure
        } catch {}
        try manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: manifestURL.path)
        let manifestAfter = try Data(contentsOf: manifestURL)
        let profilesAfter = try Data(contentsOf: profilesURL)
        let activeAfter = try Data(contentsOf: activeURL)
        try expect(manifestAfter == bytes, "workspace.json \(name)时原文件必须保持不变")
        try expect(profilesAfter == profilesBefore, "workspace.json \(name)时不得改写 profiles.json")
        try expect(activeAfter == activeBefore, "workspace.json \(name)时不得切换活动工作区")
    }

    let fresh = sampleProfile(name: "丙", vaultPath: root.appending(path: "vault-c").path)
    try store.save(fresh)
    try expect(manager.fileExists(atPath: store.manifestURL(for: fresh).path), "没有 workspace.json 时应照常创建")
}

func testWorkbenchSubtitleKeepsWorkspaceNameUntranslated() throws {
    // The contract tests run without the resource bundle, so "搜索 2" (an App
    // message template) is the sample that proves no translation is applied.
    try expect(AppLocalization.text("搜索 2", language: .english) != "搜索 2", "样例须恰好匹配界面文案")
    for name in ["搜索 2", "设置", "通用"] {
        try expect(WorkbenchView.subtitle(workspaceName: name, language: .english) == name, "英文界面不得翻译用户起的工作区名：\(name)")
        try expect(WorkbenchView.subtitle(workspaceName: name, language: .chinese) == name, "中文界面原样显示工作区名：\(name)")
    }
    try expect(
        WorkbenchView.subtitle(workspaceName: nil, language: .english)
            == AppLocalization.text("未选择工作区", language: .english),
        "未选择工作区时走本地化"
    )
    try expect(WorkbenchView.subtitle(workspaceName: nil, language: .chinese) == "未选择工作区", "中文界面显示原文")
}

@MainActor
func testUpdateVaultContextPersistsActiveWorkspaceFlagsWithoutWorker() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-vault-context-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let vault = root.appending(path: "vault")
    try manager.createDirectory(at: vault.appending(path: ".obsidian"), withIntermediateDirectories: true)

    let state = isolatedAppState(root: root)
    var profile = sampleProfile(vaultPath: vault.path)
    profile.vaultIndexEnabled = true
    profile.cloudContextEnabled = true
    profile.metadataContextEnabled = true
    try state.workspaceStore.save(profile)
    state.activeWorkspace = profile
    state.startupPhase = .ready

    let enabled = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: true)
    try expect(enabled, "未启动 worker 时应允许保存 Vault 上下文")
    try expect(state.activeWorkspace?.metadataContextEnabled == true, "元数据开关必须打开")
    try expect(state.activeWorkspace?.cloudContextEnabled == true, "正文开关必须打开")
    try expect(state.activeWorkspace?.vaultIndexEnabled == true, "打开上下文必须维护索引")

    let disabled = await state.updateVaultContext(metadataEnabled: false, cloudEnabled: true)
    try expect(disabled, "关闭元数据应成功")
    try expect(state.activeWorkspace?.metadataContextEnabled == false, "元数据必须关闭")
    try expect(state.activeWorkspace?.cloudContextEnabled == false, "正文授权必须随元数据关闭")
    try expect(state.activeWorkspace?.vaultIndexEnabled == true, "关闭授权不得拆除已有索引")

    let stored = try state.workspaceStore.activeProfile()
    try expect(stored?.metadataContextEnabled == false, "Vault 上下文必须写回 profiles")
    try expect(stored?.cloudContextEnabled == false, "正文授权必须写回 profiles")
    try expect(stored?.vaultIndexEnabled == true, "索引维护标志必须写回 profiles")
}

func testRuntimeManifestResolvesVersionDirectoryByPath() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-runtime-\(UUID().uuidString)")
        .appending(path: "Application Support")
    defer { try? manager.removeItem(at: root) }
    let runtime = root.appending(path: "Runtime/versions/release-1")
    try manager.createDirectory(at: runtime.appending(path: "bin"), withIntermediateDirectories: true)
    try manager.createSymbolicLink(
        at: runtime.appending(path: "bin/python"),
        withDestinationURL: URL(filePath: "/usr/bin/true")
    )
    let manifest = Data("{\"schema_version\":1,\"runtime_path\":\"\(runtime.path)\"}".utf8)
    try manifest.write(to: root.appending(path: "Runtime/manifest.json"))

    let storeRoot = URL(fileURLWithPath: root.path, isDirectory: false)
    let selected = WorkspaceStore(root: storeRoot).runtimeDirectory()
    try expect(selected.path == runtime.path, "运行时 manifest 的直属版本目录应按规范化路径匹配")
}

func testLaunchRemovesOnlyRuntimeVersionsTheManifestLeft() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-runtime-prune-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let versions = root.appending(path: "Runtime/versions")
    let digest = String(repeating: "ab", count: 32)
    func makeVersion(_ name: String) throws -> URL {
        let version = versions.appending(path: name)
        try manager.createDirectory(at: version.appending(path: "bin"), withIntermediateDirectories: true)
        try manager.createSymbolicLink(
            at: version.appending(path: "bin/python"),
            withDestinationURL: URL(filePath: "/usr/bin/true")
        )
        return version
    }
    let current = try makeVersion("\(digest)-200")
    // pid_t.max is never a live process; getpid() always is.
    let stale = try makeVersion("\(digest)-\(pid_t.max)")
    let installing = try makeVersion("\(digest)-\(getpid())")
    let staging = try makeVersion(".staging-\(pid_t.max)")
    let unrelated = try makeVersion("notes")
    let outside = root.appending(path: "outside")
    try manager.createDirectory(at: outside, withIntermediateDirectories: true)
    try Data("keep".utf8).write(to: outside.appending(path: "file"))
    let link = versions.appending(path: "\(String(repeating: "cd", count: 32))-\(pid_t.max)")
    try manager.createSymbolicLink(at: link, withDestinationURL: outside)
    let store = WorkspaceStore(root: root)

    store.removeUnusedRuntimeVersions()
    try expect(manager.fileExists(atPath: stale.path), "没有 manifest 时不得删除任何运行时版本")

    let manifest = Data("{\"schema_version\":1,\"runtime_path\":\"\(current.path)\"}".utf8)
    try manifest.write(to: root.appending(path: "Runtime/manifest.json"))
    store.removeUnusedRuntimeVersions()
    try expect(!manager.fileExists(atPath: stale.path), "manifest 不再指向的旧版本必须删除")
    try expect(store.runtimeDirectory().path == current.path, "当前版本必须保留且仍可用")
    try expect(manager.fileExists(atPath: installing.path), "安装器仍在运行的版本可能即将成为当前版本，不得删除")
    try expect(manager.fileExists(atPath: staging.path), "临时安装目录不属于版本命名规则，不得删除")
    try expect(manager.fileExists(atPath: unrelated.path), "不符合版本命名规则的目录不得删除")
    try expect(
        (try? manager.destinationOfSymbolicLink(atPath: link.path)) != nil
            && manager.fileExists(atPath: outside.appending(path: "file").path),
        "符号链接既不得跟随，也不得删除"
    )
    try expect(WorkspaceStore.runtimeInstallerPID("\(digest)-12") == 12, "版本名的 pid 必须能解析")
    for name in ["\(digest.uppercased())-12", "\(digest)-", "\(digest)-1-2", "\(digest.dropLast())-12", "\(digest)-١٢"] {
        try expect(WorkspaceStore.runtimeInstallerPID(name) == nil, "非版本命名不得当作可删目录：\(name)")
    }
}

/// An installer that publishes its manifest and exits while the cleanup is
/// busy deleting an older version: the version it published must survive.
@MainActor
func testRuntimeCleanupKeepsAVersionPublishedWhileItRuns() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-runtime-race-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let versions = root.appending(path: "Runtime/versions")
    func makeVersion(_ name: String) throws -> URL {
        let version = versions.appending(path: name)
        try manager.createDirectory(at: version.appending(path: "bin"), withIntermediateDirectories: true)
        try manager.createSymbolicLink(
            at: version.appending(path: "bin/python"),
            withDestinationURL: URL(filePath: "/usr/bin/true")
        )
        return version
    }
    let old = try makeVersion("\(String(repeating: "a", count: 64))-\(pid_t.max)")
    let manifest = root.appending(path: "Runtime/manifest.json")
    try Data("{\"schema_version\":1,\"runtime_path\":\"\(old.path)\"}".utf8).write(to: manifest)
    // The fake installer waits for a signal file, publishes its manifest, and exits.
    let go = root.appending(path: "go")
    let published = root.appending(path: "published-manifest")
    let installer = Process()
    installer.executableURL = URL(filePath: "/bin/sh")
    installer.arguments = [
        "-c", "while [ ! -f \"$1\" ]; do /bin/sleep 0.01; done; /bin/mv \"$2\" \"$3\"",
        "fake-installer", go.path, published.path, manifest.path,
    ]
    try installer.run()
    defer {
        if installer.isRunning {
            _ = Darwin.kill(installer.processIdentifier, SIGKILL)
            installer.waitUntilExit()
        }
    }
    for value in 1...10 {
        _ = try makeVersion(String(format: "%064x", value) + "-\(pid_t.max)")
    }
    // The cleanup walks the directory in listing order, which the file system
    // decides: give the new version names until a stale one is listed first.
    var placed: (next: URL, slow: URL)?
    for digit in "fedcb9876" where placed == nil {
        let next = try makeVersion("\(String(repeating: digit, count: 64))-\(installer.processIdentifier)")
        let entries = try manager.contentsOfDirectory(at: versions, includingPropertiesForKeys: nil)
        if let slow = entries.prefix(while: { $0.lastPathComponent != next.lastPathComponent }).first(where: { $0 != old }) {
            placed = (next, slow)
        } else {
            try manager.removeItem(at: next)
        }
    }
    guard let (next, slow) = placed else { throw ContractFailure.failed("找不到排在旧版本之后的新版本名") }
    try Data("{\"schema_version\":1,\"runtime_path\":\"\(next.path)\"}".utf8).write(to: published)
    // A large stale version listed before the new one keeps the cleanup busy.
    let bulk = slow.appending(path: "bulk")
    try manager.createDirectory(at: bulk, withIntermediateDirectories: false)
    for n in 0..<20_000 { try Data().write(to: bulk.appending(path: "file-\(n)")) }
    let store = WorkspaceStore(root: root)
    let cleanup = Task.detached { store.removeUnusedRuntimeVersions() }
    let deadline = ContinuousClock.now.advanced(by: .seconds(20))
    while ((try? manager.contentsOfDirectory(atPath: bulk.path).count) ?? 0) == 20_000 {
        if ContinuousClock.now >= deadline { throw ContractFailure.failed("清理未开始删除旧版本") }
        try await Task.sleep(for: .milliseconds(1))
    }
    try Data().write(to: go)
    while installer.isRunning {
        if ContinuousClock.now >= deadline { throw ContractFailure.failed("假安装器未退出") }
        try await Task.sleep(for: .milliseconds(1))
    }
    await cleanup.value
    try expect(manager.fileExists(atPath: next.path), "清理进行中发布的新版本不得被删除")
    try expect(store.runtimeDirectory().path == next.path, "清单指向的新版本必须仍可用")
    try expect(!manager.fileExists(atPath: slow.path), "旧版本仍应删除")
}

func testActiveProfileFallsBackWhenPointerIsStale() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-stale-active-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    let vault = root.appending(path: "vault")
    try manager.createDirectory(at: vault.appending(path: "待归类"), withIntermediateDirectories: true)
    let store = WorkspaceStore(root: root.appending(path: "support"))
    let profile = sampleProfile(vaultPath: vault.path)
    try store.save(profile)
    try Data(UUID().uuidString.utf8).write(to: root.appending(path: "support/active-workspace"))
    let active = try store.activeProfile()
    try expect(active?.id == profile.id, "active-workspace 指向不存在的工作区时应回退到仍在的配置，而不是当成从未配置")
}

func testVaultInspectorRejectsMissingOrForgedObsidianMarker() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-not-vault-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }
    try manager.createDirectory(at: root, withIntermediateDirectories: true)
    let before = try manager.contentsOfDirectory(atPath: root.path).sorted()
    let inspection = VaultInspector.inspect(root, manager: manager)
    try expect(!inspection.canUse && inspection.status == .notVault, "没有 .obsidian 的目录不得当成 Vault")
    let after = try manager.contentsOfDirectory(atPath: root.path).sorted()
    try expect(after == before, "检查不得伪造 .obsidian")

    let fileRoot = root.appending(path: "file-marker")
    try manager.createDirectory(at: fileRoot, withIntermediateDirectories: true)
    try Data("not a directory".utf8).write(to: fileRoot.appending(path: ".obsidian"))
    try expect(!VaultInspector.inspect(fileRoot, manager: manager).canUse, ".obsidian 是文件时不得当成 Vault")

    do {
        try VaultInspector.createFallback(in: root, manager: manager)
        throw ContractFailure.failed("没有真实 .obsidian 时不得创建待归类")
    } catch is MessageError {}
    try expect(
        !manager.fileExists(atPath: root.appending(path: ".obsidian").path),
        "失败的待归类创建不得补造 .obsidian"
    )

    let real = root.appending(path: "real")
    try manager.createDirectory(at: real.appending(path: ".obsidian"), withIntermediateDirectories: true)
    let marker = VaultInspector.inspect(real.appending(path: ".obsidian"), manager: manager)
    try expect(marker.status == .unsafe && !marker.canUse, "不得把 .obsidian 自己选成 Vault 根")
}

func testWorkspaceIdentifiersComeFromAppIdentity() throws {
    try expect(
        WorkspaceStore.appIdentifier == AppIdentity.bundleID,
        "Application Support 与 Logs 目录名必须引用 AppIdentity"
    )
    let matching = try JSONDecoder().decode(
        SettingsStatus.self,
        from: settingsStatusJSON()
    )
    try expect(matching.identityMatches, "当前 Bundle ID 必须匹配")
    let foreign = try JSONDecoder().decode(
        SettingsStatus.self,
        from: settingsStatusJSON(appID: "io.github.example.other")
    )
    try expect(!foreign.identityMatches, "其他 Bundle ID 不得被当成当前服务身份")
}

@MainActor
func testInspectVaultOnAppStateDoesNotCreateMarker() async throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-inspect-state-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let folder = root.appending(path: "plain")
    try manager.createDirectory(at: folder, withIntermediateDirectories: true)
    let state = isolatedAppState(root: root)
    state.dependencies = readyDependencies()
    await state.inspectVault(folder)
    try expect(state.vaultInspection?.canUse != true, "空目录不得通过 Vault 检查")
    try expect(
        !manager.fileExists(atPath: folder.appending(path: ".obsidian").path),
        "AppState.inspectVault 不得伪造 .obsidian"
    )
    let completed = await state.completeOnboarding(
        name: "x",
        apiKey: "sk-test-0123456789abcdef0123",
        selectedCategoryPaths: [],
        fallbackPath: "待归类",
        vaultIndexEnabled: false,
        cloudContextEnabled: false
    )
    try expect(!completed, "未识别 Vault 时完成设置必须失败")
    try expect(state.banner?.message == "请先选择有效的 Obsidian Vault。", "必须明确要求真实 Vault")
    try expect(
        !manager.fileExists(atPath: folder.appending(path: ".obsidian").path),
        "被拒绝的完成设置不得补写 .obsidian"
    )
}

func testWorkspaceSyncReconcilesProfilesWithoutLosingDescriptions() throws {
    let snapshot = ["a.md": WorkspaceFileSnapshot(size: 1, modifiedAt: 1)]
    var original = sampleProfile(vaultPath: "/tmp/vault")
    original.categories.append(WorkspaceCategory(path: "学习", parentPath: "", description: "我的说明"))
    let discovered = [
        WorkspaceCategory(path: "学习", parentPath: "", description: "用户确认的现有目录：学习"),
        WorkspaceCategory(path: "待归类", parentPath: "", description: "用户确认的现有目录：待归类"),
    ]

    let first = WorkspaceSync.reconciled(original, discovered: discovered, markdown: snapshot, syncedAt: "t1")
    try expect(first.changed, "从未同步过的工作区必须写回")
    try expect(first.profile.categories.map(\.description) == ["我的说明", "低置信度"], "扫描不得覆盖已有分类说明")
    try expect(first.profile.directorySnapshot == ["学习", "待归类"].sorted(), "目录快照必须按路径排序")
    try expect(first.profile.markdownSnapshot == snapshot && first.profile.lastSyncAt == "t1", "必须记录扫描结果和同步时间")

    let again = WorkspaceSync.reconciled(first.profile, discovered: discovered, markdown: snapshot, syncedAt: "t2")
    try expect(!again.changed, "Vault 没变时不得重复写盘")
    var failed = first.profile
    failed.lastSyncError = "boom"
    let recovered = WorkspaceSync.reconciled(failed, discovered: discovered, markdown: snapshot, syncedAt: "t3")
    try expect(recovered.changed && recovered.profile.lastSyncError == nil, "上次同步失败后必须写回并清掉错误")

    var current = first.profile
    current.markdownSnapshot = ["b.md": WorkspaceFileSnapshot(size: 2, modifiedAt: 2)]
    let remerged = WorkspaceSync.remerged(current, discovered: Array(discovered.prefix(1)), syncedAt: "t4")
    try expect(remerged.markdownSnapshot == current.markdownSnapshot, "并发写入后必须保留较新的 Markdown 快照")
    try expect(remerged.categories.map(\.path) == ["学习"] && remerged.lastSyncAt == "t4", "并发写入后仍要刷新分类和同步时间")
}

func testWorkspaceSyncRecordsConfirmedCategoriesAndVaultPaths() throws {
    var profile = sampleProfile(vaultPath: "/tmp/vault")
    WorkspaceSync.addConfirmedCategory(" 学习/编程/ ", to: &profile)
    try expect(profile.categories.map(\.path) == ["待归类", "学习", "学习/编程"].sorted {
        $0.localizedStandardCompare($1) == .orderedAscending
    }, "新分类必须连同缺失的上级目录一起记录")
    try expect(profile.categories.first { $0.path == "学习/编程" }?.parentPath == "学习", "子分类必须指向上级")
    try expect(profile.directorySnapshot == profile.categories.map(\.path).sorted(), "目录快照必须同步更新")
    let unchanged = profile
    WorkspaceSync.addConfirmedCategory(" / ", to: &profile)
    WorkspaceSync.addConfirmedCategory(nil, to: &profile)
    try expect(profile.categories == unchanged.categories, "空分类不得改动档案")

    let vault = URL(filePath: "/tmp/vault")
    try expect(WorkspaceSync.relativeVaultPath(absolutePath: "/tmp/vault/学习/a.md", vault: vault) == "学习/a.md", "Vault 内路径应转成相对路径")
    try expect(WorkspaceSync.relativeVaultPath(absolutePath: "/tmp/vault-other/a.md", vault: vault) == nil, "同名前缀的兄弟目录不属于 Vault")
    try expect(WorkspaceSync.relativeVaultPath(absolutePath: "/tmp/vault/../a.md", vault: vault) == nil, "逃出 Vault 的路径必须拒绝")
}

func testOnboardedProfileKeepsConsentScopedToTheIndex() throws {
    let vault = URL(filePath: "/tmp/我的库")
    let candidates = [WorkspaceCategory(path: "学习", parentPath: "", description: "现有目录")]
    var snapshots = 0
    let added = WorkspaceSync.onboardedProfile(
        replacing: nil, name: "  ", vault: vault, candidates: candidates, selectedPaths: [],
        fallbackPath: "待归类", vaultIndexEnabled: false, cloudContextEnabled: true
    ) { snapshots += 1; return [:] }
    try expect(added.name == "我的库" && added.layoutMode == "progressive", "空名称用 Vault 名，未选分类用渐进布局")
    try expect(added.categories.map(\.path) == ["待归类"], "低置信度目录必须排在第一位")
    try expect(!added.cloudContextEnabled && !added.vaultIndexEnabled, "未授权索引时不得开启云端上下文")
    try expect(snapshots == 0, "不维护索引时不得扫描 Markdown")

    var revoked = sampleProfile(vaultPath: vault.path)
    revoked.vaultIndexEnabled = true
    revoked.metadataContextEnabled = false
    let repaired = WorkspaceSync.onboardedProfile(
        replacing: revoked, name: "工作区", vault: vault, candidates: candidates, selectedPaths: ["学习"],
        fallbackPath: "学习", vaultIndexEnabled: false, cloudContextEnabled: false
    ) { snapshots += 1; return ["a.md": WorkspaceFileSnapshot(size: 1, modifiedAt: 1)] }
    try expect(repaired.id == revoked.id && repaired.layoutMode == "existing_layout", "修复工作区必须沿用原 id")
    try expect(repaired.categories == candidates, "已选的低置信度目录不得重复插入")
    try expect(repaired.vaultIndexEnabled && !repaired.metadataContextEnabled, "撤销元数据授权后保留的本地索引必须保留，但不扩大授权")
    try expect(snapshots == 1 && repaired.markdownSnapshot.count == 1, "维护索引时必须记录 Markdown 快照")
}

func testUntickedSetupDirectoriesStayExcludedAfterReconcile() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory.appending(path: "tidemark-excluded-\(UUID().uuidString)")
    defer { try? manager.removeItem(at: root) }
    let vault = root.appending(path: "vault")
    let candidates = ["待归类", "学习", "私人资料"].map {
        WorkspaceCategory(path: $0, parentPath: "", description: "现有目录：\($0)")
    }
    let profile = WorkspaceSync.onboardedProfile(
        replacing: nil, name: "工作区", vault: vault, candidates: candidates, selectedPaths: ["待归类", "学习"],
        fallbackPath: "待归类", vaultIndexEnabled: false, cloudContextEnabled: false
    ) { [:] }
    try expect(profile.excludedCategoryPaths == ["私人资料"], "首次设置取消勾选的目录必须记为排除")
    let added = WorkspaceSync.onboardedProfile(
        replacing: nil, name: "工作区", vault: vault, candidates: candidates, selectedPaths: nil,
        fallbackPath: "待归类", vaultIndexEnabled: false, cloudContextEnabled: false
    ) { [:] }
    try expect(added.excludedCategoryPaths == [], "没展示目录勾选的添加流程不得排除任何目录")

    let discovered = candidates + [WorkspaceCategory(path: "新目录", parentPath: "", description: "现有目录：新目录")]
    let reconciled = WorkspaceSync.reconciled(profile, discovered: discovered, markdown: [:], syncedAt: "t1").profile
    try expect(
        Set(reconciled.categories.map(\.path)) == ["待归类", "学习", "新目录"],
        "对账不得把用户排除的目录登记回来，其他目录照常自动发现"
    )
    let remerged = WorkspaceSync.remerged(profile, discovered: discovered, syncedAt: "t2")
    try expect(!remerged.categories.contains(where: { $0.path == "私人资料" }), "并发写入后的对账同样要尊重排除")

    var confirmed = reconciled
    WorkspaceSync.addConfirmedCategory("私人资料", to: &confirmed)
    try expect(confirmed.excludedCategoryPaths == [], "用户明确确认的分类必须解除排除")

    let store = WorkspaceStore(root: root.appending(path: "support"))
    try store.save(profile)
    let manifest = try JSONSerialization.jsonObject(
        with: Data(contentsOf: store.manifestURL(for: profile))
    ) as? [String: Any]
    try expect(manifest?["excluded_category_paths"] as? [String] == ["私人资料"], "排除列表必须写进工作区 manifest 供 worker 对账")

    // Same identity as the worker's _category_identity: per-component NFKC, trimmed, casefolded.
    var variant = profile
    variant.excludedCategoryPaths = ["Private/ Ｎｏｔｅｓ "]
    let spelled = [WorkspaceCategory(path: "private/notes", parentPath: "private", description: "现有目录")]
    try expect(
        WorkspaceSync.admitted(spelled, by: variant).isEmpty,
        "排除比较必须与 worker 同口径，大小写和全角变体不得绕过排除"
    )
    WorkspaceSync.addConfirmedCategory("PRIVATE/notes", to: &variant)
    try expect(variant.excludedCategoryPaths == [], "确认同一目录的其他写法也必须解除排除")
}

/// Every key path in a JSON value. `[]` stands for each array element and
/// `{}` for each value of a map whose keys are data (the paths in `maps`).
private func jsonKeyPaths(in value: Any, under path: [String] = [], maps: Set<String>) -> [[String]] {
    if let array = value as? [Any] {
        return array.first.map { jsonKeyPaths(in: $0, under: path + ["[]"], maps: maps) } ?? []
    }
    guard let object = value as? [String: Any] else { return [] }
    if maps.contains(path.joined(separator: ".")) {
        return object.values.first.map { jsonKeyPaths(in: $0, under: path + ["{}"], maps: maps) } ?? []
    }
    return object.keys.sorted().flatMap { key in
        [path + [key]] + jsonKeyPaths(in: object[key]!, under: path + [key], maps: maps)
    }
}

private func removingJSONKey(_ path: ArraySlice<String>, from value: Any) -> Any {
    guard let head = path.first else { return value }
    let rest = path.dropFirst()
    if head == "[]", let array = value as? [Any] { return array.map { removingJSONKey(rest, from: $0) } }
    guard var object = value as? [String: Any] else { return value }
    if head == "{}" { return object.mapValues { removingJSONKey(rest, from: $0) } }
    if rest.isEmpty {
        object.removeValue(forKey: head)
    } else if let child = object[head] {
        object[head] = removingJSONKey(rest, from: child)
    }
    return object
}

/// Drops each key of a file the App wrote, one at a time and at every depth.
/// Only the keys in `optional` may be missing; any other missing key must
/// fail to decode, so no decoder can quietly default a field for old files.
private func expectStrictDecoding<T: Decodable>(
    _ file: String,
    _ data: Data,
    as type: T.Type,
    maps: Set<String> = [],
    optional: Set<String>
) throws {
    let json = try JSONSerialization.jsonObject(with: data)
    _ = try JSONDecoder().decode(type, from: data)
    let paths = jsonKeyPaths(in: json, maps: maps)
    let names = Set(paths.map { $0.joined(separator: ".") })
    try expect(optional.isSubset(of: names), "\(file) 样本必须写出全部可选字段，缺：\(optional.subtracting(names).sorted())")
    for path in paths {
        let name = path.joined(separator: ".")
        let stripped = try JSONSerialization.data(withJSONObject: removingJSONKey(path[...], from: json))
        let decodes = (try? JSONDecoder().decode(type, from: stripped)) != nil
        if optional.contains(name) {
            try expect(decodes, "\(file) 的 \(name) 按设计可以缺省，缺少时仍须可读")
        } else {
            try expect(!decodes, "\(file) 缺少必填字段 \(name) 时必须读取失败，不得用默认值兼容旧文件")
        }
    }
}

func testStoredFilesRejectAnyMissingRequiredField() throws {
    let manager = FileManager.default
    let root = manager.temporaryDirectory
        .appending(path: "tidemark-strict-files-\(UUID().uuidString)")
        .resolvingSymlinksInPath()
    defer { try? manager.removeItem(at: root) }

    try FileCredentialStore(manager: manager, root: root).save(StoredCredentials(
        apiKey: "sk-test-0123456789abcdef0123",
        ingestionModel: CustomModelConfiguration(
            baseURL: "https://example.invalid/v1",
            apiKey: "sk-test-custom-0123456789",
            requestFormat: .openAIChat,
            model: "model"
        ),
        firecrawlAPIKey: "fc-test-0123456789"
    ))
    try expectStrictDecoding(
        "credentials.json",
        try Data(contentsOf: root.appending(path: "credentials.json")),
        as: StoredCredentials.self,
        // Absent means no custom ingestion model.
        optional: ["model_configs.ingestion"]
    )

    let store = WorkspaceStore(root: root.appending(path: "support"))
    var profile = sampleProfile(vaultPath: root.appending(path: "vault").path)
    profile.metadataContextEnabled = true
    profile.directorySnapshot = ["待归类"]
    profile.markdownSnapshot = ["待归类/a.md": WorkspaceFileSnapshot(size: 1, modifiedAt: 2)]
    profile.lastSyncAt = "2026-10-02T00:00:00Z"
    profile.lastSyncError = "上次同步失败"
    profile.excludedCategoryPaths = ["旧目录"]
    try store.save(profile)
    // Never synced, or the last sync succeeded.
    let syncState: Set<String> = ["[].last_sync_at", "[].last_sync_error"]
    try expectStrictDecoding(
        "profiles.json",
        try Data(contentsOf: root.appending(path: "support/profiles.json")),
        as: [WorkspaceProfile].self,
        maps: ["[].markdown_snapshot"],
        optional: syncState
    )
    try expectStrictDecoding(
        "workspace.json",
        try Data(contentsOf: store.manifestURL(for: profile)),
        as: WorkspaceManifest.self,
        maps: ["author_categories"],
        optional: Set(syncState.map { String($0.dropFirst(3)) })
    )
}
