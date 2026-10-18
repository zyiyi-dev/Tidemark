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

import pytest

from app.config import APP_IDENTIFIER, EXCLUDED_VAULT_COMPONENTS, RESERVED_CATEGORY_NAMES
from app.database import HISTORY_WINDOW_MONTHS
from app.main import API_VERSION
from app.messages import CODES, msg
from app.pipeline import STOPPABLE_STATUSES
from app.runtime_credentials import (
    CredentialFormatError,
    _ingestion_model_config,
    _require_firecrawl_api_key,
)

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


def _strings(language: str) -> dict[str, str]:
    path = SWIFT / f"Resources/{language}.lproj/Localizable.strings"
    pairs = re.findall(r'^"((?:\\.|[^"\\])*)" = "((?:\\.|[^"\\])*)";$', path.read_text(encoding="utf-8"), re.M)
    return dict(pairs)


def _worker_section(language: str) -> dict[str, str]:
    """The worker codes' wording: the strings file from its worker section on."""
    text = (SWIFT / f"Resources/{language}.lproj/Localizable.strings").read_text(encoding="utf-8")
    marker = "/* Worker messages:"
    assert text.count(marker) == 1, f"{language} 缺少 worker 消息段"
    section = text[text.index(marker):]
    return dict(re.findall(r'^"((?:\\.|[^"\\])*)" = "((?:\\.|[^"\\])*)";$', section, re.M))


def _placeholders(text: str) -> set[str]:
    """Parameter names in `{name}` and `{name|one|other}`, nested forms included."""
    return set(re.findall(r"\{(\w+)(?:\||\})", text))


def _plural_names(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\|", text))


def test_worker_message_codes_have_both_languages() -> None:
    for language in ("zh-Hans", "en"):
        section = _worker_section(language)
        assert set(section) == set(CODES), (
            f"{language} 缺少代码：{sorted(set(CODES) - set(section))}；多余代码：{sorted(set(section) - set(CODES))}"
        )
        wrong = {
            code: sorted(_placeholders(text))
            for code, text in section.items()
            if _placeholders(text) != set(CODES[code])
        }
        assert not wrong, f"{language} 的占位符与 CODES 参数不一致：{wrong}"
    # Only English wording picks singular or plural forms.
    assert not any(_plural_names(text) for text in _worker_section("zh-Hans").values())


def _sent_codes() -> list[tuple[str, set[str] | None, str]]:
    """Every `msg(code, ...)`/`Message(code, ...)`/`MessageError`-style construction
    in the worker: the code, its keyword names (None for `**params`), and where."""
    sent = []
    for path in sorted((ROOT / "backend/app").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and _called_name(node) in {"msg", "Message"} and node.args):
                continue
            code = node.args[0]
            if not (isinstance(code, ast.Constant) and isinstance(code.value, str)):
                continue
            names = None if any(keyword.arg is None for keyword in node.keywords) else {
                keyword.arg for keyword in node.keywords if keyword.arg is not None
            }
            if _called_name(node) == "Message" and len(node.args) > 1:
                names = None
            sent.append((code.value, names, f"{path.name}:{node.lineno}"))
    return sent


def _called_name(node: ast.Call) -> str:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def test_worker_sends_only_registered_codes_with_their_parameters() -> None:
    sent = _sent_codes()
    assert len(sent) > 200, "应能从 worker 源码中读出消息构造"
    unknown = [f"{where}: {code}" for code, _, where in sent if code not in CODES]
    assert not unknown, f"worker 发送了未登记的代码：{unknown}"
    wrong = [
        f"{where}: {code} {sorted(names)} != {sorted(CODES[code])}"
        for code, names, where in sent
        if names is not None and code in CODES and names != set(CODES[code])
    ]
    assert not wrong, f"消息参数与 CODES 不一致：{wrong}"
    with pytest.raises(ValueError):
        msg("stage.never_registered")


def test_every_worker_stage_code_has_a_client_flow_node() -> None:
    source = _swift("KnowledgeFlow.swift")
    match = re.search(r"static let workerStages: \[String: KnowledgeFlowStage\] = \[\n(.*?)^    \]", source, re.M | re.S)
    assert match is not None, "缺少跨语言契约：阶段代码对照表"
    swift_codes = re.findall(r'^\s*"(stage\.\w+)": \.\w+,$', match.group(1), re.M)
    assert len(swift_codes) == len(match.group(1).strip().splitlines())
    # stage.temp_cleaned wraps the stage the job stopped at; the client unwraps it.
    stage_codes = {code for code in CODES if code.startswith("stage.")} - {"stage.temp_cleaned"}
    assert set(swift_codes) == stage_codes, (
        f"缺少节点：{sorted(stage_codes - set(swift_codes))}；多余：{sorted(set(swift_codes) - stage_codes)}"
    )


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
        SWIFT / "AppLocalization.swift",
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

// The rules under test never show text; error messages only need to compile.
enum AppLanguage: String, CaseIterable {
    case chinese = "zh-Hans"
    case english = "en"
    static let storageKey = "appLanguage"
    var locale: Locale { Locale(identifier: rawValue) }
    static func resolved(_ rawValue: String?) -> AppLanguage { .chinese }
}

enum AppResources {
    static let bundle: Bundle? = nil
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


# Exceptions whose message could reach the App, if one were raised with text:
# a job error, an HTTP detail (`main._http_detail` wraps it in
# `error.unexpected`), the research panel or a settings test result.
_USER_FACING_ERRORS = {
    "AnalysisParseError",
    "BrowserDownloadError",
    "CategoryError",
    "CheckpointPathError",
    "DashScopeError",
    "DownloadError",
    "FileCollisionError",
    "FirecrawlError",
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
_USER_FACING_KEYWORDS = {"detail", "reason", "stage", "stop_reason", "waiting_stage"}
# Where the worker raises Chinese text that never reaches the App, and why.
_UNSHOWN_SOURCES = {
    "config.py": "environment parsing before the worker serves; the App shows only its own startup message",
    "runtime_credentials.py": "credential format errors stop the worker at startup; the App reads its own log",
    "service_instance_lock.py": "instance lock failure before the worker serves",
    "test_guard.py": "test-mode isolation guard, never active in the App",
    "page_fetcher.py": "page fetch refusals go to the research planner as tool results, never to the App",
    "database.py": "schema version refusals stop the worker at startup",
    ("organizer_research.py", "JsonObjectError"): "planner feedback sent back to the model, never to the App",
    ("search_tools.py", "ValueError"): "Firecrawl page reads fail into the research planner's tool results",
    ("organizer.py", "CategoryDecision"): "a category reason is a classification note shown as written, like the model's own",
}
_SAMPLE_VALUE = "12"
_HAN = re.compile(r"[\u3400-\u9fff]")


def _text_samples(node: ast.AST | None, constants: dict[str, list[str]]) -> list[str]:
    """Render a text expression with every unknown interpolated value as `_SAMPLE_VALUE`."""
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


def _string_names(tree: ast.Module) -> dict[str, list[str]]:
    """Names bound to Chinese text anywhere in a module, so `raise X(message)` is still read."""
    names: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, (ast.Constant, ast.JoinedStr))):
            continue
        samples = [sample for sample in _text_samples(node.value, {}) if _HAN.search(sample)]
        for target in node.targets:
            if isinstance(target, ast.Name) and samples:
                names.setdefault(target.id, []).extend(samples)
    return names


def test_worker_shows_no_fixed_chinese_text() -> None:
    """The App's wording lives in Localizable.strings; the worker sends codes."""
    shown = []
    for path in sorted((ROOT / "backend/app").glob("*.py")):
        if path.name in _UNSHOWN_SOURCES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = _string_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _called_name(node)
            texts: list[ast.AST] = []
            if name in _USER_FACING_ERRORS and (path.name, name) not in _UNSHOWN_SOURCES:
                texts += node.args[:1]
            if (path.name, name) not in _UNSHOWN_SOURCES:
                texts += [keyword.value for keyword in node.keywords if keyword.arg in _USER_FACING_KEYWORDS]
            for text in texts:
                shown += [
                    f"{path.name}:{node.lineno}: {sample}"
                    for sample in _text_samples(text, constants)
                    if _HAN.search(sample)
                ]
    assert not shown, "worker 仍向界面发送中文文案，应改为消息代码：\n" + "\n".join(shown)


def test_app_text_keys_have_english_with_the_same_parameters() -> None:
    """Fixed App text with parameters is keyed by its Chinese wording."""
    english = _strings("en")
    keys: dict[str, str] = {}
    pattern = re.compile(
        r'\.localized\(\s*"([^"\n]*[\u3400-\u9fff][^"\n]*)"'
        r'|"([^"\n]*[\u3400-\u9fff][^"\n]*)"\.localizedDisplay\(\s*for: \w+, '
    )
    for path in sorted(SWIFT.glob("*.swift")):
        source = path.read_text(encoding="utf-8")
        for match in pattern.finditer(source):
            number = source.count("\n", 0, match.start()) + 1
            keys.setdefault(match.group(1) or match.group(2), f"{path.name}:{number}")
    assert "{count} 个视频排队中" in keys and "无法删除「{title}」：{reason}" in keys
    missing = [f"{where}: {key}" for key, where in keys.items() if key not in english]
    assert not missing, "缺少英文译文：\n" + "\n".join(missing)
    wrong = [
        f"{where}: {key} -> {english[key]}"
        for key, where in keys.items()
        if _placeholders(english[key]) != _placeholders(key) or _plural_names(key)
    ]
    assert not wrong, "英文占位符与中文键不一致：\n" + "\n".join(wrong)
