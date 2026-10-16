"""Values independently defined by the Python worker and Swift client."""

import ast
from pathlib import Path
import hashlib
import json
import os
import re
import subprocess
import tempfile
from urllib.parse import unquote_to_bytes

from app.config import APP_IDENTIFIER, EXCLUDED_VAULT_COMPONENTS, RESERVED_CATEGORY_NAMES
from app.database import HISTORY_WINDOW_MONTHS
from app.main import API_VERSION
from app.pipeline import STOPPABLE_STATUSES
from app.runtime_credentials import (
    CredentialFormatError,
    _ingestion_model_config,
    _require_firecrawl_api_key,
)
from app.search_tools import _PROBE_ERROR_MESSAGES
from app.security import PLATFORM_DOMAINS, TRAILING_PUNCTUATION, URL_RE, extract_video_urls
from app.workspace import discover_workspace_categories


ROOT = Path(__file__).resolve().parents[2]
SWIFT = ROOT / "macos/Sources/TidemarkApp"
SWIFT_PROBE_COMPILE_TIMEOUT_SECONDS = 300


def _swift(name: str) -> str:
    return (SWIFT / name).read_text(encoding="utf-8")


def _value(pattern: str, source: str, description: str) -> str:
    match = re.search(pattern, source, re.M)
    assert match is not None, f"缺少跨语言契约：{description}"
    return match.group(1)


def test_bundle_identity_matches_worker_and_packaging() -> None:
    identity = _swift("AppIdentity.swift")
    bundle_id = _value(r'static let bundleID = "([^"]+)"', identity, "Swift Bundle ID")
    assert bundle_id == APP_IDENTIFIER

    packaged_id = _value(
        r'plutil -insert CFBundleIdentifier -string "([^"]+)"',
        (ROOT / "scripts/build_app.zsh").read_text(encoding="utf-8"),
        "打包 Bundle ID",
    )
    installer_id = _value(
        r'^readonly app_id="([^"]+)"',
        (SWIFT / "Resources/InstallDependencies.command").read_text(encoding="utf-8"),
        "依赖安装器 Bundle ID",
    )
    assert packaged_id == installer_id == bundle_id
    for relative in ("scripts/verify_app_bundle.zsh", "scripts/test_backend_lifecycle.py"):
        assert bundle_id in (ROOT / relative).read_text(encoding="utf-8"), relative

    # Both client paths must consume the identity constant rather than duplicate it.
    assert "appID == AppIdentity.bundleID" in _swift("SettingsStatus.swift")
    assert "appIdentifier = AppIdentity.bundleID" in _swift("Workspace.swift")


def test_api_version_matches_worker() -> None:
    swift_version = int(_value(
        r"static let expectedAPIVersion = (\d+)",
        _swift("SettingsStatus.swift"),
        "Swift 期望的 API 版本",
    ))
    assert swift_version == API_VERSION


def test_history_window_matches_worker() -> None:
    swift_months = int(_value(
        r"static let windowMonths = (\d+)",
        _swift("HistoryArchive.swift"),
        "Swift 历史窗口月数",
    ))
    assert swift_months == HISTORY_WINDOW_MONTHS


def test_stoppable_statuses_match_worker() -> None:
    models = _swift("Models.swift")
    raw_value_switch = models.partition("var rawValue: String {")[2].partition("\n    }")[0]
    raw_values = dict(re.findall(r'case \.(\w+): "([^"]+)"', raw_value_switch))
    cases = re.findall(
        r"\.(\w+)",
        _value(r"var canStop: Bool \{ \[([^]]+)\]\.contains\(status\) \}", models, "Swift 可停止状态"),
    )
    assert {raw_values[case] for case in cases} == STOPPABLE_STATUSES


def test_vault_exclusions_match_worker() -> None:
    swift_names = set(re.findall(
        r'"([^"]+)"',
        _value(r"private static let excluded = Set\(\[([^]]+)\]\)", _swift("Workspace.swift"), "Swift Vault 排除目录"),
    ))
    assert swift_names == EXCLUDED_VAULT_COMPONENTS
    assert RESERVED_CATEGORY_NAMES <= swift_names


def test_public_video_hosts_match_worker() -> None:
    table = _swift("VideoLinkInput.swift").partition("static let platformDomains")[2].partition("]\n")[0]
    swift = {
        platform: tuple(re.findall(r'"([^"]+)"', domains))
        for platform, domains in re.findall(r"\(\.(\w+), \[([^\]]+)\]\)", table)
    }
    assert swift == {platform.value: domains for platform, domains in PLATFORM_DOMAINS.items()}


def test_request_length_limits_match_worker() -> None:
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    draft_limit = _field_max_length(main, "DraftCommitRequest", "body")
    pipeline = (ROOT / "backend/app/pipeline.py").read_text(encoding="utf-8")
    pipeline_limit = int(_value(
        r"len\(body\) > ([0-9_]+)",
        pipeline,
        "整理阶段的草稿正文上限",
    ).replace("_", ""))
    client = _swift("APIClient.swift")
    swift_draft = int(_value(
        r"static let draftBodyMaxCharacters = ([0-9_]+)",
        client,
        "Swift 草稿正文上限",
    ).replace("_", ""))
    assert swift_draft == draft_limit == pipeline_limit


def _field_max_length(source: str, class_name: str, field: str) -> int:
    body = re.search(rf"^class {class_name}\b.*?(?=^class |\Z)", source, re.M | re.S)
    assert body is not None, class_name
    match = re.search(rf"^\s*{field}:.*max_length=([0-9_]+)", body.group(0), re.M)
    assert match is not None, f"{class_name}.{field} 缺少 max_length"
    return int(match.group(1).replace("_", ""))


def test_video_url_tokenization_matches_worker() -> None:
    source = _swift("VideoLinkInput.swift")
    swift_pattern = _value(r'pattern: "([^"]*(?:\\"[^"]*)*)",', source, "Swift URL 正则")
    assert swift_pattern.replace("\\\\", "\\").replace('\\"', '"') == URL_RE.pattern
    swift_trailing = _value(r'CharacterSet\(charactersIn: "([^"]+)"\)', source, "Swift URL 尾随标点")
    assert swift_trailing == TRAILING_PUNCTUATION


# The worker is the final gate, so its result is the expected one. Swift's URL
# percent-encodes what the worker keeps raw; both sides compare as bytes.
_VIDEO_URL_SAMPLES = (
    # Trailing punctuation: Chinese and ASCII marks are stripped, the fullwidth ")" is not.
    ("https://v.douyin.com/abc。", ["https://v.douyin.com/abc"]),
    ("https://v.douyin.com/abc，", ["https://v.douyin.com/abc"]),
    ("https://v.douyin.com/abc)", ["https://v.douyin.com/abc"]),
    (
        "https://v.douyin.com/a。 https://v.douyin.com/b https://v.douyin.com/a",
        ["https://v.douyin.com/a", "https://v.douyin.com/b"],
    ),
    # Hosts: Douyin and its share domain, any case or subdomain; never a lookalike.
    ("https://example.com/x 和 https://v.douyin.com/y", ["https://v.douyin.com/y"]),
    ("http://www.douyin.com/video/1", ["http://www.douyin.com/video/1"]),
    ("https://douyin.com/video/1", ["https://douyin.com/video/1"]),
    ("HTTPS://V.DOUYIN.COM/video", ["HTTPS://V.DOUYIN.COM/video"]),
    (
        "https://www.iesdouyin.com/share/video/7000000000000000001/",
        ["https://www.iesdouyin.com/share/video/7000000000000000001/"],
    ),
    ("https://douyin.com.evil.com/x", []),
    ("https://douyin.com.cn/x", []),
    ("https://iesdouyin.com.evil.com/share/video/1", []),
    ("https://v%2edouyin.com/abc", []),
    ("www.douyin.com/video", []),
    # Credentials, other schemes and encoded line breaks never reach a job.
    ("https://user:pass@v.douyin.com/abc", []),
    ("https://v.douyin.com@evil.com/abc", []),
    ("javascript:alert(1) file:///etc/passwd data:text/html,hi", []),
    ("https://v.douyin.com/abc%0d%0aX:1", []),
    ("https://v.douyin.com/abc?foo=bar&x=1", ["https://v.douyin.com/abc?foo=bar&x=1"]),
    ("https://v.douyin.com/abc%20def", ["https://v.douyin.com/abc%20def"]),
    ("https://v.douyin.com:bad/a", []),
    ("https://v.douyin.com:65536/a", []),
    ("https://v.douyin.com:-1/a", []),
    ("https://v.douyin.com:/a", ["https://v.douyin.com:/a"]),
    ("https://v.douyin.com:00080/a", ["https://v.douyin.com:00080/a"]),
    # YouTube and Bilibili, with their share domains, follow the same rules.
    ("https://youtu.be/abc?si=x。", ["https://youtu.be/abc?si=x"]),
    ("https://m.youtube.com/watch?v=abc", ["https://m.youtube.com/watch?v=abc"]),
    ("https://b23.tv/AbC1，", ["https://b23.tv/AbC1"]),
    ("https://m.bilibili.com/video/BV1xx411c7mD", ["https://m.bilibili.com/video/BV1xx411c7mD"]),
    ("https://youtube.com.evil.com/x", []),
    ("https://evilbilibili.com/video/1", []),
    ("https://b23.tv.evil.com/x", []),
    ("https://v.douyin.com/abc\uff09", ["https://v.douyin.com/abc\uff09"]),
    ("https://v.douyin.com/\u4e2d\u6587", ["https://v.douyin.com/\u4e2d\u6587"]),
    ("https://v.douyin.com/a%xx", ["https://v.douyin.com/a%xx"]),
    ("https://v.douyin.com/a\\b", ["https://v.douyin.com/a\\b"]),
    ("https://v.douyin.com/a|b", ["https://v.douyin.com/a|b"]),
    ("https://v.douyin.com/a{b}", ["https://v.douyin.com/a{b"]),
    ("https://v.douyin.com/a[b]", ["https://v.douyin.com/a[b"]),
    ("https://v.douyin.com/a%FF", ["https://v.douyin.com/a%FF"]),
    ("https://v.douyin.com/a\x1cfoo", ["https://v.douyin.com/a"]),
    ("https://v.douyin.com/a\x85foo", ["https://v.douyin.com/a"]),
    ("https://v.douyin.com/a\u200bfoo", ["https://v.douyin.com/a\u200bfoo"]),
    ("https://v.douyin.com/a\x7ffoo", ["https://v.douyin.com/a\x7ffoo"]),
    ("https://\uff56\uff0e\uff44\uff4f\uff55\uff59\uff49\uff4e\uff0e\uff43\uff4f\uff4d/a", []),
    ("https://v.douyin.com\u2100x/a", []),
    ("https://v.douyin.com\uff0fevil/a", []),
    ("https://v.douyin.com\\@evil.com/a", []),
    ("https://[douyin.com/a", []),
    ("https://@v.douyin.com/a", ["https://@v.douyin.com/a"]),
    ("https://:pass@v.douyin.com/a", []),
    (
        "https://v.douyin.com/a\uff09 https://v.douyin.com/a%EF%BC%89",
        ["https://v.douyin.com/a\uff09", "https://v.douyin.com/a%EF%BC%89"],
    ),
)


def _swift_video_urls(texts: list[str]) -> list[list[str]]:
    driver = r'''
import Foundation

@main
struct VideoLinkProbe {
    static func main() {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        let texts = try! JSONSerialization.jsonObject(with: data) as! [String]
        let urls = texts.map { VideoLinkInput.urls(in: $0).map(\.absoluteString) }
        FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: urls))
    }
}
'''
    binary = _compiled_swift_probe([SWIFT / "VideoLinkInput.swift"], driver)
    completed = subprocess.run(
        [str(binary)],
        input=json.dumps(texts),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _same_urls(urls: list[str]) -> list[bytes]:
    return list(dict.fromkeys(unquote_to_bytes(url) for url in urls))


def test_video_url_extraction_matches_between_swift_and_worker() -> None:
    texts = [text for text, _expected in _VIDEO_URL_SAMPLES]
    swift = _swift_video_urls(texts)
    assert len(swift) == len(_VIDEO_URL_SAMPLES)
    mismatches = [
        (text, python, swift_urls, expected)
        for (text, expected), swift_urls in zip(_VIDEO_URL_SAMPLES, swift, strict=True)
        if (python := extract_video_urls(text)) != expected
        or _same_urls(swift_urls) != _same_urls(expected)
    ]
    assert mismatches == []


_CLEANUP_SUFFIX = "（临时文件已清理）"


def _worker_stage_labels() -> tuple[set[str], set[str]]:
    """Every stage label the worker can emit: literals, and f-string prefixes."""
    literals: set[str] = set()
    prefixes: set[str] = set()

    def collect(node: ast.AST | None, constants: dict[str, str]) -> None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literals.add(node.value)
        elif isinstance(node, ast.JoinedStr):
            head = node.values[0] if node.values else None
            assert isinstance(head, ast.Constant), ast.unparse(node)
            prefixes.add(head.value)
        elif isinstance(node, ast.IfExp):
            collect(node.body, constants)
            collect(node.orelse, constants)
        elif isinstance(node, ast.Name) and node.id in constants:
            literals.add(constants[node.id])

    sources = {path: path.read_text(encoding="utf-8") for path in sorted((ROOT / "backend/app").glob("*.py"))}
    trees = {path: ast.parse(source) for path, source in sources.items()}
    # A *_STAGE constant may be imported by the module that sends it.
    constants = {
        target.id: node.value.value
        for tree in trees.values()
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name) and target.id.endswith("_STAGE")
    }
    for path, tree in trees.items():
        source = sources[path]
        literals.update(constants.values())
        literals.update(re.findall(r"stage='([^']+)'", source))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg in {"stage", "waiting_stage"}:
                collect(node.value, constants)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "stage":
                        collect(value, constants)
            elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name)):
                # ProgressCallback(stage, value, extra), _ResearchSession.report(stage, value),
                # _ResearchSession.finish(status, stop_reason, stage) and a stage's own
                # progress(stage) callback.
                name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                index = {"progress": 0, "report": 0, "finish": 2}.get(name)
                if index is not None and len(node.args) > index:
                    collect(node.args[index], constants)
    return literals, prefixes


def test_every_worker_stage_label_has_a_client_flow_node() -> None:
    swift_tests = (ROOT / "macos/Tests/TidemarkAppTests/JobListHistoryTests.swift").read_text(encoding="utf-8")
    match = re.search(r"^let backendStageLabels: \[\(String, KnowledgeFlowStage\)\] = \[\n(.*?)^\]", swift_tests, re.M | re.S)
    assert match is not None, "缺少跨语言契约：阶段对照表"
    table = match.group(1)
    labels = re.findall(r'^\s*\("([^"]+)", \.\w+\),$', table, re.M)
    assert len(labels) == len(table.strip().splitlines())
    literals, prefixes = _worker_stage_labels()
    assert "分析字幕与核实需求" in literals and "联网核实 " in prefixes

    missing = sorted(
        [label for label in literals if label not in labels]
        + [prefix for prefix in prefixes if not any(label.startswith(prefix) for label in labels)]
    )
    assert not missing, f"后端阶段文案缺少客户端节点对照：{missing}"
    stale = [
        label
        for label in labels
        if label not in literals
        and not any(label.startswith(prefix) for prefix in prefixes)
        and label.removesuffix(_CLEANUP_SUFFIX) not in literals
    ]
    assert not stale, f"对照表含后端不再发送的文案：{stale}"


# Both sides apply the same rules: empty "?"/"#" are query/fragment delimiters;
# a non-numeric or out-of-range port is not an endpoint; IPv4 loopback is only a
# canonical 127/8 address, so "127.000.000.001" is not loopback.
_MODEL_URL_SAMPLES = (
    ("https://Example.COM/V1", True),
    ("https://example.com/v1/", True),
    ("http://[::1]:8080/v1", True),
    ("http://localhost./v1", False),
    ("https://ｅｘａｍｐｌｅ．ｃｏｍ/v1", True),
    ("https://example.com／v1", False),
    ("https://example.com/v1?", False),
    ("https://example.com/v1#", False),
    ("https://example.com:bad/v1", False),
    ("https://example.com:65536/v1", False),
    ("http://127.000.000.001/v1", False),
    ("https://127.000.000.001/v1", True),
)

# Fullwidth reserved names are reserved after NFKC, same as the ASCII spelling.
_CATEGORY_COMPONENT_SAMPLES = (
    ("Ａ", True),
    ("技术", True),
    ("Clippings", False),
    ("Ｃｌｉｐｐｉｎｇｓ", False),
    (".git", False),
    ("．git", False),
)


# Both sides trim Unicode White_Space at the ends, count Unicode scalars (Python
# code points), and reject any Python str.isspace() character left inside.
# str.isspace() is White_Space plus U+001C-U+001F; Swift does not trim those, so
# both sides reject them anywhere. U+200B is not whitespace on either side.
_FIRECRAWL_KEY_SAMPLES = (
    ("", True),
    ("1234567", False),
    ("12345678", True),
    ("abcdefg\u0301", True),
    ("abcdef\u0301", False),
    ("abcd \u0301efgh", False),
    ("abcd\u3000efgh", False),
    ("\u3000abcdefgh\u3000", True),
    ("abcd\u00a0efgh", False),
    ("\u00a0abcdefgh", True),
    ("abcd\u200befgh", True),
    ("abcd\u001cefgh", False),
    ("abcdefgh\u001f", False),
    ("abcd\u2028efgh", False),
)


def _python_accepts_firecrawl_key(value: str) -> bool:
    try:
        _require_firecrawl_api_key(value)
    except CredentialFormatError:
        return False
    return True


def _python_accepts_model_url(base_url: str) -> bool:
    try:
        _ingestion_model_config(
            {
                "base_url": base_url,
                "api_key": "12345678",
                "request_format": "openai_chat_completions",
                "model": "m",
            }
        )
    except ValueError:  # CredentialFormatError, or urlparse's own rejection
        return False
    return True


def _python_accepts_component(name: str) -> bool:
    with tempfile.TemporaryDirectory() as raw:
        vault = Path(raw) / "vault"
        (vault / name).mkdir(parents=True)
        try:
            found = {item.path for item in discover_workspace_categories(vault)}
        except ValueError:
            return False
    return name in found


def _swift_contract_probe(requests: list[dict[str, str]]) -> list[str]:
    sources = [
        SWIFT / "AppIdentity.swift",
        SWIFT / "MessageError.swift",
        SWIFT / "CredentialStore.swift",
        SWIFT / "Workspace.swift",
    ]
    driver = r'''
import Foundation

extension KeyedDecodingContainer {
    func decode<T: Decodable>(_ key: Key, default fallback: T) throws -> T {
        try decodeIfPresent(T.self, forKey: key) ?? fallback
    }
}

@main
struct ContractProbe {
    static func main() {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        let items = try! JSONSerialization.jsonObject(with: data) as! [[String: String]]
        for item in items {
            let value = item["value"] ?? ""
            if item["kind"] == "url" {
                print(acceptsURL(value) ? "accept" : "reject")
            } else if item["kind"] == "firecrawl" {
                print(acceptsFirecrawlKey(value) ? "accept" : "reject")
            } else {
                print(acceptsComponent(value) ? "accept" : "reject")
            }
        }
    }

    static func acceptsURL(_ value: String) -> Bool {
        do {
            return try ModelConfigurationInput.resolve(
                baseURL: value,
                apiKey: "12345678",
                requestFormat: .openAIChat,
                model: "m"
            ) != nil
        } catch {
            return false
        }
    }

    static func acceptsFirecrawlKey(_ value: String) -> Bool {
        (try? CredentialUpdate.resolve(
            apiKey: "sk-test-existing-000000000000",
            firecrawlAPIKey: value,
            current: nil
        )) != nil
    }

    static func acceptsComponent(_ name: String) -> Bool {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("tidemark-component-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        do {
            try FileManager.default.createDirectory(
                at: root.appendingPathComponent(name),
                withIntermediateDirectories: true
            )
        } catch {
            fputs("mkdir failed\n", stderr)
            exit(2)
        }
        return VaultInspector.categoryCandidates(in: root).contains { $0.path == name }
    }
}
'''
    binary = _compiled_swift_probe(sources, driver)
    completed = subprocess.run(
        [str(binary)],
        input=json.dumps(requests),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    return [line for line in completed.stdout.splitlines() if line]


def _compiled_swift_probe(sources: list[Path], driver: str) -> Path:
    digest = hashlib.sha256()
    for path in sources:
        digest.update(path.read_bytes())
    digest.update(driver.encode())
    # Reused within this run only: a shared temp dir would hand one run's
    # binary, built with another toolchain or SDK, to the next.
    probes = Path(os.environ["TIDEMARK_TEST_ROOT"]) / "swift-probes"
    probes.mkdir(exist_ok=True)
    binary = probes / f"tidemark-contract-probe-{digest.hexdigest()[:16]}"
    if not binary.is_file():
        driver_path = probes / f"tidemark-contract-probe-{digest.hexdigest()[:16]}.swift"
        driver_path.write_text(driver, encoding="utf-8")
        command = [
            "swiftc",
            "-parse-as-library",
            "-Xfrontend",
            "-interface-compiler-version",
            "-Xfrontend",
            "6.3.2",
            *[str(path) for path in sources],
            str(driver_path),
            "-o",
            str(binary),
        ]
        if os.environ.get("SDKROOT"):
            command[1:1] = ["-sdk", os.environ["SDKROOT"]]
        compiled = subprocess.run(command, capture_output=True, text=True, timeout=SWIFT_PROBE_COMPILE_TIMEOUT_SECONDS)
        assert compiled.returncode == 0, compiled.stderr
    return binary


def test_swift_probe_builds_inside_this_test_root() -> None:
    binary = _compiled_swift_probe([], "@main\nstruct EmptyProbe {\n    static func main() {}\n}\n")
    assert binary.is_relative_to(Path(os.environ["TIDEMARK_TEST_ROOT"]))
    assert subprocess.run([str(binary)], timeout=30).returncode == 0


def test_model_url_rules_match_between_swift_and_worker() -> None:
    requests = [{"kind": "url", "value": url} for url, _expected in _MODEL_URL_SAMPLES]
    swift = _swift_contract_probe(requests)
    assert len(swift) == len(_MODEL_URL_SAMPLES)
    for (url, expected), decision in zip(_MODEL_URL_SAMPLES, swift, strict=True):
        python_accepts = _python_accepts_model_url(url)
        swift_accepts = decision == "accept"
        assert python_accepts == swift_accepts == expected, (url, python_accepts, swift_accepts, expected)


def test_category_component_rules_match_between_swift_and_worker() -> None:
    requests = [{"kind": "component", "value": name} for name, _expected in _CATEGORY_COMPONENT_SAMPLES]
    swift = _swift_contract_probe(requests)
    assert len(swift) == len(_CATEGORY_COMPONENT_SAMPLES)
    for (name, expected), decision in zip(_CATEGORY_COMPONENT_SAMPLES, swift, strict=True):
        python_accepts = _python_accepts_component(name)
        swift_accepts = decision == "accept"
        assert python_accepts == swift_accepts == expected, (name, python_accepts, swift_accepts, expected)


def test_firecrawl_key_rules_match_between_swift_and_worker() -> None:
    requests = [{"kind": "firecrawl", "value": key} for key, _expected in _FIRECRAWL_KEY_SAMPLES]
    swift = _swift_contract_probe(requests)
    assert len(swift) == len(_FIRECRAWL_KEY_SAMPLES)
    mismatches = [
        (key, python_accepts, swift_accepts, expected)
        for (key, expected), decision in zip(_FIRECRAWL_KEY_SAMPLES, swift, strict=True)
        if not (
            (python_accepts := _python_accepts_firecrawl_key(key))
            == (swift_accepts := decision == "accept")
            == expected
        )
    ]
    assert not mismatches, ascii(mismatches)


# Exceptions whose message can reach the App: a job error, an HTTP 409 detail
# (`main._http_detail`), the research panel or a settings test result.
_USER_FACING_ERRORS = {
    "AnalysisParseError",
    "BrowserDownloadError",
    "CategoryError",
    "CheckpointPathError",
    "CredentialFormatError",
    "DashScopeError",
    "DownloadError",
    "FileCollisionError",
    "FirecrawlError",
    "JsonObjectError",
    "LocalAsrError",
    "MediaToolMissing",
    "OrganizerError",
    "QualityGateError",
    "ResearchPaused",
    "RuntimeError",
    "ValueError",
    "VaultWriteError",
    "VideoUnderstandingError",
}
# Called name -> index of the positional argument that carries user-facing text.
_USER_FACING_ARGUMENTS = {
    "progress": 0,  # stage
    "report": 0,  # stage
    "_connection_result": 2,  # search connection test result
    "_ensure_success": 1,  # DashScope HTTP failure prefix
    "finish": 1,  # research stop reason; its stage is argument 2
    "inbox_decision": 1,  # classification basis shown with the draft
    "pause": 0,  # research pause reason
}
_USER_FACING_KEYWORDS = {"detail", "reason", "stage", "stop_reason", "waiting_stage"}
# Where the worker raises text that never reaches the App, and why. Text that
# embeds user or model content needs no exemption: the value is rendered as
# `_SAMPLE_VALUE`, so only the fixed part has to translate.
_UNSHOWN_SOURCES = {
    "config.py": "environment parsing before the worker serves; the App shows only its own startup message",
    "service_instance_lock.py": "instance lock failure before the worker serves",
    "test_guard.py": "test-mode isolation guard, never active in the App",
    ("organizer_research.py", "JsonObjectError"): "planner feedback sent back to the model, never to the App",
}
# Fixed client strings; they reach the screen only through `localizedDisplay`,
# so they need the same English coverage as worker text.
_CLIENT_TEXTS = (
    "草稿正文过长，最多 200000 个字符。",
    "标题过长，最多 12 个字符。",
    "提交内容过短，至少 12 个字符。",
    "目录过长。",
    "分类过短。",
    "搜索服务不能为空。",
    "检索操作不符合要求。",
    "转写方式不符合要求。",
    "视频理解不符合要求。",
    "笔记证据不符合要求。",
    "确认建议分类不符合要求。",
    "请求参数不符合要求。",
    "草稿正文过长，最多 200000 个字符。；标题不能为空。",
    "unknown_field 过长，最多 12 个字符。",
    "已移动，索引稍后同步",
    "无法删除「12」：任务正在处理，无法删除",
    "Firecrawl API Key 至少需要 8 个字符，且不能包含空白字符",
    "无法读取本地凭证文件。请检查文件权限；修好之前不会要求重新填写 API Key。",
    "无法将凭证文件权限收紧为仅当前用户可读写。请修复权限后再继续使用。",
    "无法读取工作区配置 profiles.json。请检查文件权限；这不是尚未设置，修好之前不会覆盖原文件。",
    "工作区配置 profiles.json 已损坏，无法解析。请先修复该文件；这不是尚未设置，修好之前不会覆盖原文件。",
    "工作区配置无法读取",
    "重新读取凭证",
    "工作区「12」的低置信度目录“12”已被删除。",
    "原因：服务退出，草稿与已取得的证据已保留",
    "原因：搜索服务失败",
)
_SAMPLE_VALUE = "12"
# The Inbox folder keeps its Chinese name in English, like the setup screens.
_LITERAL_FOLDER = "待归类"
# The note's summary heading is literal Markdown the Chinese note must contain.
_LITERAL_HEADING = "## 总结"
_HAN = re.compile(r"[\u3400-\u9fff]")


def _text_samples(node: ast.AST | None, constants: dict[str, list[str]]) -> list[str]:
    """Render a message expression with every unknown interpolated value as `_SAMPLE_VALUE`."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else [_SAMPLE_VALUE]
    if isinstance(node, ast.Name):
        return constants.get(node.id, [_SAMPLE_VALUE])
    if isinstance(node, ast.FormattedValue):
        return _text_samples(node.value, constants)
    if isinstance(node, ast.JoinedStr):
        samples = [""]
        for part in node.values:
            samples = [head + tail for head in samples for tail in _text_samples(part, constants)]
        return samples
    if isinstance(node, ast.IfExp):
        return _text_samples(node.body, constants) + _text_samples(node.orelse, constants)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [
            left + right
            for left in _text_samples(node.left, constants)
            for right in _text_samples(node.right, constants)
        ]
    return [_SAMPLE_VALUE]


def _called_name(node: ast.Call) -> str:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _string_names(tree: ast.Module) -> dict[str, list[str]]:
    """Names bound to fixed text anywhere in a module, so `raise X(message)` is still read."""
    names: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, (ast.Constant, ast.IfExp, ast.JoinedStr))):
            continue
        samples = _text_samples(node.value, {})
        # A conditional suffix such as `f"（{code}）" if code else ""` counts even without Chinese.
        if not isinstance(node.value, ast.IfExp):
            samples = [sample for sample in samples if _HAN.search(sample)]
        for target in node.targets:
            if isinstance(target, ast.Name) and samples:
                names.setdefault(target.id, []).extend(samples)
    return names


def _message_tables(tree: ast.Module) -> list[tuple[str, int]]:
    """Fixed messages looked up at run time from a module table such as `_YTDLP_MESSAGES`."""
    texts = []
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id.endswith(("_MESSAGES", "_ERRORS")) for target in node.targets
        )):
            continue
        for constant in ast.walk(node.value):
            if isinstance(constant, ast.Constant) and isinstance(constant.value, str) and _HAN.search(constant.value):
                texts.append((re.sub(r"\{\w+\}", _SAMPLE_VALUE, constant.value), constant.lineno))
    return texts


def _worker_user_texts() -> dict[str, str]:
    """Every fixed text the worker can show in the App, mapped to one source location."""
    texts = {label: "stage" for label in _worker_stage_labels()[0]}
    for path in sorted((ROOT / "backend/app").glob("*.py")):
        if path.name in _UNSHOWN_SOURCES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = _string_names(tree)
        for text, line in _message_tables(tree):
            texts.setdefault(text, f"{path.name}:{line}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _called_name(node)
            messages: list[ast.AST] = []
            if name in _USER_FACING_ERRORS and (path.name, name) not in _UNSHOWN_SOURCES:
                messages += node.args[:1]
            index = _USER_FACING_ARGUMENTS.get(name)
            if index is not None and len(node.args) > index:
                messages.append(node.args[index])
            if name == "append" and ast.unparse(node.func) == "errors.append":
                messages += node.args[:1]  # note validation errors joined into a QualityGateError
            messages += [keyword.value for keyword in node.keywords if keyword.arg in _USER_FACING_KEYWORDS]
            for message in messages:
                for sample in _text_samples(message, constants):
                    if _HAN.search(sample):
                        texts.setdefault(sample, f"{path.name}:{node.lineno}")
    return texts


def _english_display(texts: list[str]) -> list[str]:
    """Run the App's own `AppLocalization.text` against the shipped English resources."""
    driver = r'''
import Foundation

enum AppLanguage: String {
    case chinese = "zh-Hans"
    case english = "en"
}

enum AppResources {
    static let bundle: Bundle? = Bundle(path: CommandLine.arguments[1])!
}

@main
struct LocalizationProbe {
    static func main() {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        let texts = try! JSONSerialization.jsonObject(with: data) as! [String]
        let english = texts.map { AppLocalization.text($0, language: .english) }
        FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: english))
    }
}
'''
    binary = _compiled_swift_probe([SWIFT / "AppLocalization.swift"], driver)
    completed = subprocess.run(
        [str(binary), str(SWIFT / "Resources")],
        input=json.dumps(texts),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    english = json.loads(completed.stdout)
    assert len(english) == len(texts)
    return english


def test_every_fixed_user_text_has_an_english_translation() -> None:
    worker = _worker_user_texts()
    assert "任务状态已变化，请刷新后重试" in worker and "联网核实 12" in worker
    texts = sorted(worker) + list(_CLIENT_TEXTS)
    english = _english_display(texts)
    missing = [
        f"{worker.get(text, 'client')}: {text} -> {shown}"
        for text, shown in zip(texts, english, strict=True)
        if _HAN.search(shown.replace(_LITERAL_FOLDER, "").replace(_LITERAL_HEADING, ""))
    ]
    assert not missing, "英文界面缺少译文：\n" + "\n".join(missing)


def test_explicit_swift_ui_text_has_an_english_translation() -> None:
    texts: dict[str, str] = {}
    pattern = re.compile(r'"([^"\n]*[\u3400-\u9fff][^"\n]*)"\.localizedDisplay\(for: appLanguage\)')
    for path in sorted(SWIFT.glob("*.swift")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            for match in pattern.finditer(line):
                source = match.group(1)
                if "\\(" in source:
                    continue  # Interpolated forms are checked with explicit samples below.
                texts.setdefault(source, f"{path.name}:{number}")
    samples = list(texts) + [
        "计划目录：待归类",
        "相关元数据 2 篇 · 正文摘录 3 篇 / 400 字",
        "建议新分类：Sample",
        "已索引 2 篇 · 上次变化 3 项",
        "目录同步 2026-09-24",
        "索引同步 2026-09-24",
        "最近同步 2026-09-24",
        "工作区扫描失败：permission denied",
        "低置信度目录“Archive”已被删除；请恢复目录或重新配置工作区。",
        "本地工作区状态更新失败：permission denied",
        "工作台启动失败\n\nService exited\n\n完整日志：\n/tmp/worker.log",
        "没有找到 Python 环境：\n/tmp/python\n请先按 README 安装依赖。",
        "没有找到后端启动文件：\n/tmp/run.py",
        # The search test summary joins a provider, a status and a fixed message.
        "百炼搜索 可用：百炼联网搜索可用",
        "Firecrawl 失败：请先填写 Firecrawl API Key",
        *(f"百炼搜索 失败：{message}" for message in (*_PROBE_ERROR_MESSAGES.values(), "搜索服务调用失败")),
    ]
    english = _english_display(samples)
    missing = [
        f"{texts.get(source, 'dynamic sample')}: {source} -> {shown}"
        for source, shown in zip(samples, english, strict=True)
        if _HAN.search(shown.replace(_LITERAL_FOLDER, ""))
    ]
    assert not missing, "Swift 界面英文译文缺失：\n" + "\n".join(missing)


def test_english_display_keeps_user_content_inside_fixed_text() -> None:
    # "取消" and "标题" are keys; as a query or a job title they stay as written.
    samples = {
        "当前：取消": "Current: 取消",
        "联网核实 取消": "Web verification: 取消",
        "无法删除「标题」：任务正在处理，无法删除": "Unable to delete “标题”: The job is processing and cannot be deleted",
        "原因：用户自己的说明": "Reason: 用户自己的说明",
        "原因：服务退出，草稿与已取得的证据已保留": (
            "Reason: The service exited; the draft and the evidence gathered so far are kept"
        ),
    }
    assert _english_display(list(samples)) == list(samples.values())
