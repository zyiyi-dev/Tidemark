import AppKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import Testing
@testable import TidemarkApp

extension AppTests { @Suite struct CredentialWorkspaceTests {} }

extension AppTests.CredentialWorkspaceTests {
    @Test func testOnboardingAcceptsAnEmptyOrWellFormedBailianKey() throws {
        #expect(CredentialInput.isAcceptableBailianKey(""), "百炼 Key 可以留空：不用百炼的设置不需要它")
        #expect(CredentialInput.isAcceptableBailianKey("  sk-test-0123456789abcdef0123 "), "格式正确的 Key 应允许提交")
        #expect(
            !CredentialInput.isAcceptableBailianKey("1234567890123456789 invalid"),
            "新 API Key 含空白时不得启用提交"
        )
        #expect(!CredentialInput.isAcceptableBailianKey("too-short"), "过短的 API Key 不得启用提交")
    }

    @Test func testBailianRequirementsMatchTheSharedFixture() throws {
        struct Case: Decodable {
            let asrEngine: String
            let videoUnderstanding: Bool
            let customModel: Bool
            let firecrawl: Bool
            let features: [String]

            enum CodingKeys: String, CodingKey {
                case asrEngine = "asr_engine", videoUnderstanding = "video_understanding"
                case customModel = "custom_model", firecrawl, features
            }
        }
        // The worker's tests read the same file; together they hold both sides to one answer.
        let fixture = URL(filePath: #filePath).deletingLastPathComponent()
            .appending(path: "../../../backend/tests/fixtures/bailian_key_requirements.json").standardizedFileURL
        let cases = try JSONDecoder().decode([Case].self, from: Data(contentsOf: fixture))
        #expect(cases.count == TranscriptionEngine.allCases.count * 8, "契约样例必须覆盖每一种设置组合")
        for item in cases {
            let engine = try #require(
                TranscriptionEngine(rawValue: item.asrEngine), "契约样例里的转写方式 App 不认识：\(item.asrEngine)"
            )
            let features = CredentialRequirements.bailianFeatures(
                transcriptionEngine: engine,
                videoUnderstandingEnabled: item.videoUnderstanding,
                customModelConfigured: item.customModel,
                firecrawlConfigured: item.firecrawl
            )
            #expect(features.map(\.rawValue) == item.features, "需要百炼 Key 的功能与 worker 不一致：\(item)")
            let withKey = CredentialRequirements.bailianKeyMissingFor(
                hasBailianKey: true,
                transcriptionEngine: engine,
                videoUnderstandingEnabled: item.videoUnderstanding,
                customModelConfigured: item.customModel,
                firecrawlConfigured: item.firecrawl
            )
            #expect(withKey.isEmpty, "已有百炼 Key 时不应缺任何项：\(item)")
        }
    }

    @MainActor
    @Test func testFormsReadUnsavedChoicesAndFallBackToSavedOnes() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-bailian-forms-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let defaults = InMemoryPreferences()
        defaults.set(TranscriptionEngine.apple.rawValue, forKey: TranscriptionEngine.storageKey)
        defaults.set(true, forKey: VideoUnderstandingPreference.storageKey)
        let state = isolatedAppState(root: root, defaults: defaults)

        #expect(
            state.bailianKeyMissingFor() == [.builtInModel, .bailianSearch, .videoUnderstanding],
            "什么都没保存时，内置模型、百炼搜索和开启的视频理解都要用百炼 Key"
        )
        state.recordSavedCredentials(StoredCredentials(
            ingestionModel: CustomModelConfiguration(
                baseURL: "https://models.example.com/v1", apiKey: "test-model-key", requestFormat: .openAIChat, model: "m"
            ),
            firecrawlAPIKey: "fc-test-00000000"
        ))
        #expect(state.bailianKeyMissingFor() == [.videoUnderstanding], "已保存自定义模型和 Firecrawl 后只剩视频理解")
        #expect(
            state.bailianKeyMissingFor(firecrawlConfigured: false) == [.bailianSearch, .videoUnderstanding],
            "表单里切回百炼搜索时应按未保存的选择提示"
        )
        #expect(state.bailianKeyMissingFor(hasBailianKey: true).isEmpty, "表单里填了百炼 Key 就不缺")
    }

    @Test func testFileCredentialStoreSurvivesRebuildsAndStaysPrivate() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-credentials-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }

        let store = FileCredentialStore(manager: manager, root: root)
        let empty = try store.load()
        #expect(empty == nil, "没有凭证文件时应返回 nil 而不是报错")
        try store.save(StoredCredentials(apiKey: "sk-test-0123456789abcdef0123"))

        // A different instance stands in for the next build of the App: the local
        // credential file remains readable after a code-signature change.
        let reopened = try FileCredentialStore(manager: manager, root: root).load()
        #expect(reopened?.apiKey == "sk-test-0123456789abcdef0123", "重建后应仍能读回 API Key")

        let file = root.appending(path: "credentials.json")
        let mode = try manager.attributesOfItem(atPath: file.path)[.posixPermissions] as? NSNumber
        #expect(mode?.intValue == 0o600, "凭证文件必须只对当前用户可读写")
        let directoryMode = try manager.attributesOfItem(atPath: root.path)[.posixPermissions] as? NSNumber
        #expect(directoryMode?.intValue == 0o700, "凭证目录必须只对当前用户可访问")

        try manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: file.path)
        _ = try store.load()
        let repaired = try manager.attributesOfItem(atPath: file.path)[.posixPermissions] as? NSNumber
        #expect(repaired?.intValue == 0o600, "读取时必须把过宽的凭证文件权限收回 0600")

        let invalidKey = #expect(throws: CredentialError.self, "格式无效的 API Key 必须被拒绝") {
            try store.save(StoredCredentials(apiKey: "too-short"))
        }
        #expect(invalidKey?.text == CredentialError.invalidAPIKey.text)

        // Without a Bailian key the file leaves `api_key` out and reads back as none.
        try store.save(StoredCredentials(firecrawlAPIKey: "fc-test-0123456789"))
        let saved = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any]
        #expect(saved?["api_key"] == nil, "没有百炼 Key 时不得写入空的 api_key")
        let withoutKey = try store.load()
        #expect(withoutKey == StoredCredentials(firecrawlAPIKey: "fc-test-0123456789"), "没有百炼 Key 的凭证文件应照常读回")

        // A file written before the key became optional reads unchanged.
        try Data(#"{"api_key":"sk-test-0123456789abcdef0123","model_configs":{},"firecrawl_api_key":""}"#.utf8).write(to: file)
        let earlier = try store.load()
        #expect(earlier == StoredCredentials(apiKey: "sk-test-0123456789abcdef0123"), "旧版凭证文件必须照常读取")
        try Data(#"{"api_key":"","model_configs":{},"firecrawl_api_key":""}"#.utf8).write(to: file)
        let emptyKey = #expect(throws: CredentialError.self, "写出来的 api_key 不会是空串；遇到时必须当作损坏，而不是静默当成没有 Key") {
            _ = try store.load()
        }
        #expect(emptyKey?.text == CredentialError.corruptRecord.text)

        try Data("not json".utf8).write(to: file)
        let corrupt = #expect(throws: CredentialError.self, "损坏的凭证文件必须报错而不是静默当成未配置") {
            _ = try store.load()
        }
        #expect(corrupt?.text == CredentialError.corruptRecord.text)
    }

    @Test func testCustomModelConfigurationsPersistAndRequireCompleteFields() throws {
        #expect(
            ModelRequestFormat.allCases.map(\.rawValue) == [
                "dashscope_native",
                "anthropic_messages",
                "openai_chat_completions",
                "openai_responses",
                "gemini_generate_content",
            ],
            "请求格式必须完整覆盖五种规范化线协议"
        )

        let configuration = try ModelConfigurationInput.resolve(
            baseURL: "https://models.example.com/v1",
            apiKey: "provider-key-123",
            requestFormat: .openAIChat,
            model: "custom-ingestion"
        )
        #expect(configuration?.requestFormat == .openAIChat, "自定义模型应保存所选请求格式")

        let stored = StoredCredentials(
            apiKey: "sk-test-existing-000000000000",
            ingestionModel: configuration,
            firecrawlAPIKey: "fc-test-0123456789abcdef"
        )
        let encoded = try JSONEncoder().encode(stored)
        let decoded = try JSONDecoder().decode(StoredCredentials.self, from: encoded)
        #expect(decoded == stored, "自定义模型配置与 Firecrawl Key 必须随本地凭证完整持久化")
        let unsupportedFormat = Data(#"{"api_key":"sk-test-existing-000000000000","model_configs":{"ingestion":{"base_url":"https://models.example.com/v1","api_key":"provider-key-123","request_format":"openai_compatible","model":"sample-model"}},"firecrawl_api_key":""}"#.utf8)
        #expect(
            (try? JSONDecoder().decode(StoredCredentials.self, from: unsupportedFormat)) == nil,
            "不支持的请求格式必须拒绝，不得静默改写"
        )

        // URL acceptance itself is compared with the worker in test_cross_language_contracts.
        func rejection(baseURL: String = "https://models.example.com/v1", apiKey: String = "provider-key-123") -> String? {
            do {
                _ = try ModelConfigurationInput.resolve(
                    baseURL: baseURL, apiKey: apiKey, requestFormat: .openAIChat, model: "custom-review"
                )
                return nil
            } catch {
                return error.localizedDescription
            }
        }
        let cases: [(String?, CredentialError, String)] = [
            (rejection(apiKey: ""), .incompleteModelConfiguration, "自定义模型部分填写时必须阻止保存"),
            (rejection(baseURL: "https://models.example.com/v1?token=unexpected"), .invalidModelURL, "自定义模型 URL 不得包含查询参数"),
            (rejection(baseURL: "http://models.example.com/v1"), .insecureModelURL, "远程自定义模型 URL 不得使用明文 HTTP"),
            (rejection(apiKey: "short"), .invalidModelAPIKey, "过短的自定义模型 API Key 必须被拒绝"),
        ]
        for (actual, expected, message) in cases {
            #expect(actual == expected.localizedDescription, Comment(rawValue: message))
        }
        #expect(rejection(baseURL: "http://127.0.0.1:8080/v1") == nil, "本机回环模型应允许使用 HTTP")

        let defaultConfiguration = try ModelConfigurationInput.resolve(
            baseURL: "", apiKey: "", requestFormat: .openAIChat, model: ""
        )
        #expect(defaultConfiguration == nil, "自定义模型全部留空时应回退到阿里云百炼默认模型")
    }

    /// Which keys pass is compared with the worker in test_cross_language_contracts;
    /// this covers the message, clearing, a stored short key and the file store.
    @Test func testFirecrawlKeyMatchesWorkerLengthRule() throws {
        let apiKey = "sk-test-existing-000000000000"
        let shortKey = #expect(throws: CredentialError.self, "7 个字符的 Firecrawl Key 必须被拒绝") {
            _ = try CredentialUpdate.resolve(apiKey: apiKey, firecrawlAPIKey: "1234567", current: nil)
        }
        #expect(shortKey?.text == CredentialError.invalidFirecrawlAPIKey.text)
        let shortKeyMessage = shortKey?.localizedDescription ?? ""
        #expect(shortKeyMessage.contains("8"), "过短 Firecrawl Key 的提示应说明至少 8 个字符：\(shortKeyMessage)")
        let stored = StoredCredentials(apiKey: apiKey, firecrawlAPIKey: "1234567")
        let cleared = try CredentialUpdate.resolve(
            apiKey: "",
            firecrawlAPIKey: "1234567",
            clearFirecrawlAPIKey: true,
            current: stored
        )
        #expect(cleared.firecrawlAPIKey.isEmpty, "清空 Firecrawl Key 必须仍然允许")
        let reusedShortKey = #expect(throws: CredentialError.self, "引导页沿用过短的 Firecrawl Key 必须被拒绝") {
            _ = try CredentialUpdate.resolve(apiKey: "", current: stored)
        }
        #expect(reusedShortKey?.text == CredentialError.invalidFirecrawlAPIKey.text)

        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-firecrawl-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let store = FileCredentialStore(manager: manager, root: root)
        let savedShortKey = #expect(throws: CredentialError.self, "直接保存 7 个字符的 Firecrawl Key 必须被拒绝") {
            try store.save(StoredCredentials(apiKey: apiKey, firecrawlAPIKey: "1234567"))
        }
        #expect(savedShortKey?.text == CredentialError.invalidFirecrawlAPIKey.text)
        try store.save(StoredCredentials(apiKey: apiKey, firecrawlAPIKey: "12345678"))
    }

    @Test func testBrokenProfilesAreNotOverwrittenOrTreatedAsUnconfigured() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory
            .appending(path: "tidemark-broken-profiles-\(UUID().uuidString)")
            .resolvingSymlinksInPath()
        let profiles = root.appending(path: "profiles.json")
        defer {
            try? manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: profiles.path)
            try? manager.removeItem(at: root)
        }
        try manager.createDirectory(at: root, withIntermediateDirectories: true)
        let original = Data("{\"broken\":true}".utf8)
        let store = WorkspaceStore(root: root)
        for (mode, reason) in [(0o644, "已损坏"), (0o000, "无法读取")] {
            try original.write(to: profiles)
            try manager.setAttributes([.posixPermissions: mode], ofItemAtPath: profiles.path)
            let error = #expect(throws: (any Error).self, "profiles.json \(reason)时保存必须报错") {
                try store.saveProfileState(sampleProfile(vaultPath: root.appending(path: "vault").path))
            }
            let message = error?.localizedDescription ?? ""
            #expect(
                message.contains(reason) && message.contains("不是尚未设置") && message.contains("不会覆盖"),
                "提示应说明原因、不是从未设置、不会覆盖原文件：\(message)"
            )
            try manager.setAttributes([.posixPermissions: 0o644], ofItemAtPath: profiles.path)
            let after = try Data(contentsOf: profiles)
            #expect(after == original, "profiles.json \(reason)时原文件必须保持不变")
        }
    }

    private final class DenyingPermissionFileManager: FileManager, @unchecked Sendable {
        override func setAttributes(_ attributes: [FileAttributeKey: Any], ofItemAtPath path: String) throws {
            if path.hasSuffix("credentials.json") {
                throw CocoaError(.fileWriteNoPermission)
            }
            try super.setAttributes(attributes, ofItemAtPath: path)
        }
    }

    @Test func testUnreadableCredentialFileIsNotTreatedAsMissing() throws {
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
        let unreadable = #expect(throws: CredentialError.self, "不可读的凭证文件不能被当成尚未配置") {
            _ = try store.load()
        }
        #expect(unreadable?.text == CredentialError.unreadableCredential.text)
    }

    @Test func testCredentialPermissionTightenFailureIsNotIgnored() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory
            .appending(path: "tidemark-credential-mode-\(UUID().uuidString)")
            .resolvingSymlinksInPath()
        defer { try? manager.removeItem(at: root) }
        try FileCredentialStore(manager: manager, root: root).save(
            StoredCredentials(apiKey: "sk-test-0123456789abcdef0123")
        )
        let widePermissions = #expect(throws: CredentialError.self, "权限收紧失败不得继续返回凭证") {
            _ = try FileCredentialStore(manager: DenyingPermissionFileManager(), root: root).load()
        }
        #expect(widePermissions?.text == CredentialError.permissionsNotPrivate.text)
    }

    @MainActor
    @Test func testUnreadableCredentialIsNotPresentedAsMissingKey() async throws {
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
        let message: AppText = "无法读取本地凭证文件。请检查文件权限；修好之前不会要求重新填写 API Key。"
        state.reloadCredentialState()
        await state.retryStartup()
        #expect(state.banner?.message == message, "应显示读取失败原因：\(state.banner?.message.resolved(.chinese) ?? "无")")
        #expect(
            state.setupIssue == .credentialBlocked(message),
            "不得引导重新填写 API Key，实际：\(String(describing: state.setupIssue))"
        )
    }

    @Test func testCredentialUpdateKeepsStoredValuesWhenFieldsAreBlank() throws {
        let current = StoredCredentials(apiKey: "sk-test-existing-000000000000", firecrawlAPIKey: "fc-old-ok")
        let kept = try CredentialUpdate.resolve(apiKey: "", current: current)
        #expect(kept == current, "两个字段都留空时应完整保持既有凭证")
        let cleared = try CredentialUpdate.resolve(
            apiKey: "", clearFirecrawlAPIKey: true, current: current
        )
        #expect(cleared.apiKey == current.apiKey && cleared.firecrawlAPIKey.isEmpty,
                   "勾选清除时只应清空 Firecrawl API Key")
        let none = try CredentialUpdate.resolve(apiKey: "  ", current: nil)
        #expect(none.apiKey.isEmpty, "没有既有凭证时留空就是不配百炼 Key")
    }

    @Test func testVaultSelectionHasNoImplicitWrites() throws {
        let manager = FileManager.default
        let testRoot = manager.temporaryDirectory.appending(path: "tidemark-swift-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: testRoot) }
        let vault = testRoot.appending(path: "vault")
        try manager.createDirectory(at: vault.appending(path: ".obsidian"), withIntermediateDirectories: true)
        let before = try manager.contentsOfDirectory(atPath: vault.path).sorted()
        let inspection = VaultInspector.inspect(vault, manager: manager)
        #expect(inspection.canUse && !inspection.fallbackExists, "真实 .obsidian 应被识别为可复用 Vault")
        let afterInspection = try manager.contentsOfDirectory(atPath: vault.path).sorted()
        #expect(afterInspection == before, "选择 Vault 不得创建待归类")
        try VaultInspector.createFallback(in: vault, manager: manager)
        #expect(manager.fileExists(atPath: vault.appending(path: "待归类").path), "显式确认后才创建待归类")
    }

    @Test func testVaultInspectionDiscoversDeepDirectoriesAndSafeMarkdown() throws {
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
        #expect(
            inspection.candidateCategories.contains { $0.path == "技术/人工智能/模型/推理" },
            "已有 Vault 的安全深层目录应可复用"
        )
        let snapshot = VaultInspector.markdownSnapshot(in: root, manager: manager)
        #expect(
            snapshot["技术/人工智能/模型/推理/笔记.md"] != nil,
            "安全 Markdown 应进入轻量快照：\(snapshot.keys.sorted())"
        )
        #expect(snapshot["Clippings/排除.md"] == nil, "保留目录中的 Markdown 不得进入快照")
    }

    @Test func testWorkspaceSavePreservesBackendAuthorMappings() throws {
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
        #expect(mapping == ["示例作者": "待归类"], "保存工作区不得清除后端维护的作者目录偏好")

        // The worker never reads the Markdown snapshot; a large Vault's would push
        // workspace.json past the worker's size limit.
        profile.markdownSnapshot = ["笔记.md": WorkspaceFileSnapshot(size: 1, modifiedAt: 1)]
        try store.save(profile)
        let slim = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL)) as! [String: Any]
        #expect(slim["markdown_snapshot"] == nil, "worker 清单不得携带 Markdown 快照")
        let reloaded = try store.activeProfile()
        #expect(reloaded?.markdownSnapshot == profile.markdownSnapshot, "客户端的 Markdown 快照必须留在 profiles.json")
    }

    @Test func testWorkspaceSaveRefusesUnreadableOrUnsupportedManifest() throws {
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
            #expect(throws: (any Error).self, "workspace.json \(name)时保存必须报错") {
                try store.save(profile)
            }
            try manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: manifestURL.path)
            let manifestAfter = try Data(contentsOf: manifestURL)
            let profilesAfter = try Data(contentsOf: profilesURL)
            let activeAfter = try Data(contentsOf: activeURL)
            #expect(manifestAfter == bytes, "workspace.json \(name)时原文件必须保持不变")
            #expect(profilesAfter == profilesBefore, "workspace.json \(name)时不得改写 profiles.json")
            #expect(activeAfter == activeBefore, "workspace.json \(name)时不得切换活动工作区")
        }

        let fresh = sampleProfile(name: "丙", vaultPath: root.appending(path: "vault-c").path)
        try store.save(fresh)
        #expect(manager.fileExists(atPath: store.manifestURL(for: fresh).path), "没有 workspace.json 时应照常创建")
    }

    @MainActor
    @Test func testWorkbenchSubtitleKeepsWorkspaceNameUntranslated() throws {
        // "设置" has an English entry, so it proves no translation is applied.
        #expect(AppLocalization.text("设置", language: .english) != "设置", "样例须恰好是界面文案")
        for name in ["搜索 2", "设置", "通用"] {
            #expect(WorkbenchView.subtitle(workspaceName: name, language: .english) == name, "英文界面不得翻译用户起的工作区名：\(name)")
            #expect(WorkbenchView.subtitle(workspaceName: name, language: .chinese) == name, "中文界面原样显示工作区名：\(name)")
        }
        #expect(
            WorkbenchView.subtitle(workspaceName: nil, language: .english)
                == AppLocalization.text("未选择工作区", language: .english),
            "未选择工作区时走本地化"
        )
        #expect(WorkbenchView.subtitle(workspaceName: nil, language: .chinese) == "未选择工作区", "中文界面显示原文")
    }

    @MainActor
    @Test func testUpdateVaultContextPersistsActiveWorkspaceFlagsWithoutWorker() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-vault-context-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let vault = root.appending(path: "vault")
        try manager.createDirectory(at: vault.appending(path: ".obsidian"), withIntermediateDirectories: true)
        try Data("# 笔记".utf8).write(to: vault.appending(path: "笔记.md"))

        let state = isolatedAppState(root: root)
        var profile = sampleProfile(vaultPath: vault.path)
        profile.vaultIndexEnabled = true
        profile.cloudContextEnabled = true
        profile.metadataContextEnabled = true
        try state.workspaceStore.save(profile)
        state.activeWorkspace = profile
        state.startupPhase = .ready

        let enabled = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: true)
        #expect(enabled, "未启动 worker 时应允许保存 Vault 上下文")
        #expect(state.activeWorkspace?.metadataContextEnabled == true, "元数据开关必须打开")
        #expect(state.activeWorkspace?.cloudContextEnabled == true, "正文开关必须打开")
        #expect(state.activeWorkspace?.vaultIndexEnabled == true, "打开上下文必须维护索引")

        let disabled = await state.updateVaultContext(metadataEnabled: false, cloudEnabled: true)
        #expect(disabled, "关闭元数据应成功")
        #expect(state.activeWorkspace?.metadataContextEnabled == false, "元数据必须关闭")
        #expect(state.activeWorkspace?.cloudContextEnabled == false, "正文授权必须随元数据关闭")
        #expect(state.activeWorkspace?.vaultIndexEnabled == false, "关闭关联笔记必须一并停止维护索引")
        #expect(state.activeWorkspace?.markdownSnapshot.isEmpty == true, "停止索引后不得留下 Markdown 快照")

        let stored = try state.workspaceStore.activeProfile()
        #expect(stored?.metadataContextEnabled == false, "Vault 上下文必须写回 profiles")
        #expect(stored?.cloudContextEnabled == false, "正文授权必须写回 profiles")
        #expect(stored?.vaultIndexEnabled == false, "索引维护标志必须写回 profiles")

        let reenabled = await state.updateVaultContext(metadataEnabled: true, cloudEnabled: false)
        #expect(reenabled, "重新打开关联笔记应成功")
        #expect(state.activeWorkspace?.vaultIndexEnabled == true, "重新打开必须恢复维护索引")
        #expect(state.activeWorkspace?.markdownSnapshot.keys.sorted() == ["笔记.md"], "重新打开必须重新扫描 Markdown")
    }

    @Test func testRuntimeManifestResolvesVersionDirectoryByPath() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory
            .appending(path: "tidemark-runtime-\(UUID().uuidString)")
            .appending(path: "Application Support")
        defer { try? manager.removeItem(at: root.deletingLastPathComponent()) }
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
        #expect(selected.path == runtime.path, "运行时 manifest 的直属版本目录应按规范化路径匹配")
    }

    @Test func testLaunchRemovesOnlyRuntimeVersionsTheManifestLeft() throws {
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
        #expect(manager.fileExists(atPath: stale.path), "没有 manifest 时不得删除任何运行时版本")

        let manifest = Data("{\"schema_version\":1,\"runtime_path\":\"\(current.path)\"}".utf8)
        try manifest.write(to: root.appending(path: "Runtime/manifest.json"))
        store.removeUnusedRuntimeVersions()
        #expect(!manager.fileExists(atPath: stale.path), "manifest 不再指向的旧版本必须删除")
        #expect(store.runtimeDirectory().path == current.path, "当前版本必须保留且仍可用")
        #expect(manager.fileExists(atPath: installing.path), "安装器仍在运行的版本可能即将成为当前版本，不得删除")
        #expect(manager.fileExists(atPath: staging.path), "临时安装目录不属于版本命名规则，不得删除")
        #expect(manager.fileExists(atPath: unrelated.path), "不符合版本命名规则的目录不得删除")
        #expect(
            (try? manager.destinationOfSymbolicLink(atPath: link.path)) != nil
                && manager.fileExists(atPath: outside.appending(path: "file").path),
            "符号链接既不得跟随，也不得删除"
        )
        #expect(WorkspaceStore.runtimeInstallerPID("\(digest)-12") == 12, "版本名的 pid 必须能解析")
        for name in ["\(digest.uppercased())-12", "\(digest)-", "\(digest)-1-2", "\(digest.dropLast())-12", "\(digest)-١٢"] {
            #expect(WorkspaceStore.runtimeInstallerPID(name) == nil, "非版本命名不得当作可删目录：\(name)")
        }
    }

    @Test func testActiveProfileFallsBackWhenPointerIsStale() throws {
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
        #expect(active?.id == profile.id, "active-workspace 指向不存在的工作区时应回退到仍在的配置，而不是当成从未配置")
    }

    @Test func testVaultInspectorRejectsMissingOrForgedObsidianMarker() throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory
            .appending(path: "tidemark-not-vault-\(UUID().uuidString)")
            .resolvingSymlinksInPath()
        defer { try? manager.removeItem(at: root) }
        try manager.createDirectory(at: root, withIntermediateDirectories: true)
        let before = try manager.contentsOfDirectory(atPath: root.path).sorted()
        let inspection = VaultInspector.inspect(root, manager: manager)
        #expect(!inspection.canUse && inspection.status == .notVault, "没有 .obsidian 的目录不得当成 Vault")
        let after = try manager.contentsOfDirectory(atPath: root.path).sorted()
        #expect(after == before, "检查不得伪造 .obsidian")

        let fileRoot = root.appending(path: "file-marker")
        try manager.createDirectory(at: fileRoot, withIntermediateDirectories: true)
        try Data("not a directory".utf8).write(to: fileRoot.appending(path: ".obsidian"))
        #expect(!VaultInspector.inspect(fileRoot, manager: manager).canUse, ".obsidian 是文件时不得当成 Vault")

        #expect(throws: MessageError.self, "没有真实 .obsidian 时不得创建待归类") {
            try VaultInspector.createFallback(in: root, manager: manager)
        }
        #expect(
            !manager.fileExists(atPath: root.appending(path: ".obsidian").path),
            "失败的待归类创建不得补造 .obsidian"
        )

        let real = root.appending(path: "real")
        try manager.createDirectory(at: real.appending(path: ".obsidian"), withIntermediateDirectories: true)
        let marker = VaultInspector.inspect(real.appending(path: ".obsidian"), manager: manager)
        #expect(marker.status == .unsafe && !marker.canUse, "不得把 .obsidian 自己选成 Vault 根")
    }

    @Test func testWorkspaceIdentifiersComeFromAppIdentity() throws {
        #expect(
            WorkspaceStore.appIdentifier == AppIdentity.bundleID,
            "Application Support 与 Logs 目录名必须引用 AppIdentity"
        )
        let matching = try JSONDecoder().decode(
            SettingsStatus.self,
            from: settingsStatusJSON()
        )
        #expect(matching.identityMatches, "当前 Bundle ID 必须匹配")
        let foreign = try JSONDecoder().decode(
            SettingsStatus.self,
            from: settingsStatusJSON(appID: "io.github.example.other")
        )
        #expect(!foreign.identityMatches, "其他 Bundle ID 不得被当成当前服务身份")
    }

    @MainActor
    @Test func testInspectVaultOnAppStateDoesNotCreateMarker() async throws {
        let manager = FileManager.default
        let root = manager.temporaryDirectory.appending(path: "tidemark-inspect-state-\(UUID().uuidString)")
        defer { try? manager.removeItem(at: root) }
        let folder = root.appending(path: "plain")
        try manager.createDirectory(at: folder, withIntermediateDirectories: true)
        let state = isolatedAppState(root: root)
        state.dependencies = readyDependencies()
        await state.inspectVault(folder)
        #expect(state.vaultInspection?.canUse != true, "空目录不得通过 Vault 检查")
        #expect(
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
        #expect(!completed, "未识别 Vault 时完成设置必须失败")
        #expect(state.banner?.message == "请先选择有效的 Obsidian Vault。", "必须明确要求真实 Vault")
        #expect(
            !manager.fileExists(atPath: folder.appending(path: ".obsidian").path),
            "被拒绝的完成设置不得补写 .obsidian"
        )
    }

    @Test func testWorkspaceSyncReconcilesProfilesWithoutLosingDescriptions() throws {
        let snapshot = ["a.md": WorkspaceFileSnapshot(size: 1, modifiedAt: 1)]
        var original = sampleProfile(vaultPath: "/tmp/vault")
        original.categories.append(WorkspaceCategory(path: "学习", parentPath: "", description: "我的说明"))
        let discovered = [
            WorkspaceCategory(path: "学习", parentPath: "", description: "用户确认的现有目录：学习"),
            WorkspaceCategory(path: "待归类", parentPath: "", description: "用户确认的现有目录：待归类"),
        ]

        let first = WorkspaceSync.reconciled(original, discovered: discovered, markdown: snapshot, syncedAt: "t1")
        #expect(first.changed, "从未同步过的工作区必须写回")
        #expect(first.profile.categories.map(\.description) == ["我的说明", "低置信度"], "扫描不得覆盖已有分类说明")
        #expect(first.profile.directorySnapshot == ["学习", "待归类"].sorted(), "目录快照必须按路径排序")
        #expect(first.profile.markdownSnapshot == snapshot && first.profile.lastSyncAt == "t1", "必须记录扫描结果和同步时间")

        let again = WorkspaceSync.reconciled(first.profile, discovered: discovered, markdown: snapshot, syncedAt: "t2")
        #expect(!again.changed, "Vault 没变时不得重复写盘")
        var failed = first.profile
        failed.lastSyncError = "boom"
        let recovered = WorkspaceSync.reconciled(failed, discovered: discovered, markdown: snapshot, syncedAt: "t3")
        #expect(recovered.changed && recovered.profile.lastSyncError == nil, "上次同步失败后必须写回并清掉错误")

        var current = first.profile
        current.markdownSnapshot = ["b.md": WorkspaceFileSnapshot(size: 2, modifiedAt: 2)]
        let remerged = WorkspaceSync.remerged(current, discovered: Array(discovered.prefix(1)), syncedAt: "t4")
        #expect(remerged.markdownSnapshot == current.markdownSnapshot, "并发写入后必须保留较新的 Markdown 快照")
        #expect(remerged.categories.map(\.path) == ["学习"] && remerged.lastSyncAt == "t4", "并发写入后仍要刷新分类和同步时间")
    }

    @Test func testWorkspaceSyncRecordsConfirmedCategoriesAndVaultPaths() throws {
        var profile = sampleProfile(vaultPath: "/tmp/vault")
        WorkspaceSync.addConfirmedCategory(" 学习/编程/ ", to: &profile)
        #expect(profile.categories.map(\.path) == ["待归类", "学习", "学习/编程"].sorted {
            $0.localizedStandardCompare($1) == .orderedAscending
        }, "新分类必须连同缺失的上级目录一起记录")
        #expect(profile.categories.first { $0.path == "学习/编程" }?.parentPath == "学习", "子分类必须指向上级")
        #expect(profile.directorySnapshot == profile.categories.map(\.path).sorted(), "目录快照必须同步更新")
        let unchanged = profile
        WorkspaceSync.addConfirmedCategory(" / ", to: &profile)
        WorkspaceSync.addConfirmedCategory(nil, to: &profile)
        #expect(profile.categories == unchanged.categories, "空分类不得改动档案")

        let vault = URL(filePath: "/tmp/vault")
        #expect(WorkspaceSync.relativeVaultPath(absolutePath: "/tmp/vault/学习/a.md", vault: vault) == "学习/a.md", "Vault 内路径应转成相对路径")
        #expect(WorkspaceSync.relativeVaultPath(absolutePath: "/tmp/vault-other/a.md", vault: vault) == nil, "同名前缀的兄弟目录不属于 Vault")
        #expect(WorkspaceSync.relativeVaultPath(absolutePath: "/tmp/vault/../a.md", vault: vault) == nil, "逃出 Vault 的路径必须拒绝")
    }

    @Test func testOnboardedProfileKeepsConsentScopedToTheIndex() throws {
        let vault = URL(filePath: "/tmp/我的库")
        let candidates = [WorkspaceCategory(path: "学习", parentPath: "", description: "现有目录")]
        var snapshots = 0
        let added = WorkspaceSync.onboardedProfile(
            replacing: nil, name: "  ", vault: vault, candidates: candidates, selectedPaths: [],
            fallbackPath: "待归类", vaultIndexEnabled: false, cloudContextEnabled: true
        ) { snapshots += 1; return [:] }
        #expect(added.name == "我的库" && added.layoutMode == "progressive", "空名称用 Vault 名，未选分类用渐进布局")
        #expect(added.categories.map(\.path) == ["待归类"], "低置信度目录必须排在第一位")
        #expect(!added.cloudContextEnabled && !added.vaultIndexEnabled, "未授权索引时不得开启云端上下文")
        #expect(snapshots == 0, "不维护索引时不得扫描 Markdown")

        var indexed = sampleProfile(vaultPath: vault.path)
        indexed.vaultIndexEnabled = true
        indexed.metadataContextEnabled = true
        let repaired = WorkspaceSync.onboardedProfile(
            replacing: indexed, name: "工作区", vault: vault, candidates: candidates, selectedPaths: ["学习"],
            fallbackPath: "学习", vaultIndexEnabled: true, cloudContextEnabled: false
        ) { snapshots += 1; return ["a.md": WorkspaceFileSnapshot(size: 1, modifiedAt: 1)] }
        #expect(repaired.id == indexed.id && repaired.layoutMode == "existing_layout", "修复工作区必须沿用原 id")
        #expect(repaired.categories == candidates, "已选的低置信度目录不得重复插入")
        #expect(repaired.vaultIndexEnabled && repaired.metadataContextEnabled && !repaired.cloudContextEnabled, "索引跟随关联笔记授权，正文摘录另行授权")
        #expect(snapshots == 1 && repaired.markdownSnapshot.count == 1, "维护索引时必须记录 Markdown 快照")

        let unindexed = WorkspaceSync.onboardedProfile(
            replacing: indexed, name: "工作区", vault: vault, candidates: candidates, selectedPaths: ["学习"],
            fallbackPath: "学习", vaultIndexEnabled: false, cloudContextEnabled: false
        ) { snapshots += 1; return [:] }
        #expect(!unindexed.vaultIndexEnabled && snapshots == 1, "未授权关联笔记时，修复不得沿用旧索引")
    }

    @Test func testUntickedSetupDirectoriesStayExcludedAfterReconcile() throws {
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
        #expect(profile.excludedCategoryPaths == ["私人资料"], "首次设置取消勾选的目录必须记为排除")
        let added = WorkspaceSync.onboardedProfile(
            replacing: nil, name: "工作区", vault: vault, candidates: candidates, selectedPaths: nil,
            fallbackPath: "待归类", vaultIndexEnabled: false, cloudContextEnabled: false
        ) { [:] }
        #expect(added.excludedCategoryPaths == [], "没展示目录勾选的添加流程不得排除任何目录")

        let discovered = candidates + [WorkspaceCategory(path: "新目录", parentPath: "", description: "现有目录：新目录")]
        let reconciled = WorkspaceSync.reconciled(profile, discovered: discovered, markdown: [:], syncedAt: "t1").profile
        #expect(
            Set(reconciled.categories.map(\.path)) == ["待归类", "学习", "新目录"],
            "对账不得把用户排除的目录登记回来，其他目录照常自动发现"
        )
        let remerged = WorkspaceSync.remerged(profile, discovered: discovered, syncedAt: "t2")
        #expect(!remerged.categories.contains(where: { $0.path == "私人资料" }), "并发写入后的对账同样要尊重排除")

        var confirmed = reconciled
        WorkspaceSync.addConfirmedCategory("私人资料", to: &confirmed)
        #expect(confirmed.excludedCategoryPaths == [], "用户明确确认的分类必须解除排除")

        let store = WorkspaceStore(root: root.appending(path: "support"))
        try store.save(profile)
        let manifest = try JSONSerialization.jsonObject(
            with: Data(contentsOf: store.manifestURL(for: profile))
        ) as? [String: Any]
        #expect(manifest?["excluded_category_paths"] as? [String] == ["私人资料"], "排除列表必须写进工作区 manifest 供 worker 对账")

        // Same identity as the worker's _category_identity: per-component NFKC, trimmed, casefolded.
        var variant = profile
        variant.excludedCategoryPaths = ["Private/ Ｎｏｔｅｓ "]
        let spelled = [WorkspaceCategory(path: "private/notes", parentPath: "private", description: "现有目录")]
        #expect(
            WorkspaceSync.admitted(spelled, by: variant).isEmpty,
            "排除比较必须与 worker 同口径，大小写和全角变体不得绕过排除"
        )
        WorkspaceSync.addConfirmedCategory("PRIVATE/notes", to: &variant)
        #expect(variant.excludedCategoryPaths == [], "确认同一目录的其他写法也必须解除排除")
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
        #expect(optional.isSubset(of: names), "\(file) 样本必须写出全部可选字段，缺：\(optional.subtracting(names).sorted())")
        for path in paths {
            let name = path.joined(separator: ".")
            let stripped = try JSONSerialization.data(withJSONObject: removingJSONKey(path[...], from: json))
            let decodes = (try? JSONDecoder().decode(type, from: stripped)) != nil
            if optional.contains(name) {
                #expect(decodes, "\(file) 的 \(name) 按设计可以缺省，缺少时仍须可读")
            } else {
                #expect(!decodes, "\(file) 缺少必填字段 \(name) 时必须读取失败，不得用默认值兼容旧文件")
            }
        }
    }

    @Test func testStoredFilesRejectAnyMissingRequiredField() throws {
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
            // Absent means no Bailian key, or no custom ingestion model.
            optional: ["api_key", "model_configs.ingestion"]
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
}
