import pytest

from app.runtime_credentials import CredentialFormatError, RuntimeCredentialStore
from app.redaction import redact
from app.security import extract_douyin_urls


def test_extract_douyin_urls_deduplicates_and_strips_punctuation() -> None:
    text = "看看 https://v.douyin.com/abc/。\n再次 https://v.douyin.com/abc/\nhttps://example.com/no"
    assert extract_douyin_urls(text) == ["https://v.douyin.com/abc/"]
    assert extract_douyin_urls("https://user:pass@v.douyin.com/abc/") == []


def test_runtime_credentials_remain_in_memory_and_use_session_token() -> None:
    store = RuntimeCredentialStore()
    secret = "sk-test-abcdefghijklmnopqrstuvwxyz"
    token = "a" * 64
    proof_secret = "p" * 64
    store.configure(
        api_key=secret,
        session_token=token,
        startup_proof_secret=proof_secret,
    )
    assert store.get() == secret
    assert store.accepts(token)
    assert not store.accepts("b" * 64)
    assert store.startup_proof("c" * 32) == (
        "5058a73b9049a3f0b5021e056c7e50657ecf4c91a2ea8a3728c12a8664d86f6c"
    )
    assert token not in redact(f"Authorization: Bearer {token}")
    assert proof_secret not in redact(proof_secret)
    assert not store.accepts("å" * 64)
    assert not store.accepts("a" * 32)


def test_firecrawl_key_stays_in_memory_and_is_redacted_in_all_common_forms() -> None:
    store = RuntimeCredentialStore()
    firecrawl_key = "fc-test+0123456789abcdef"
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="a" * 64,
        firecrawl_api_key=firecrawl_key,
    )

    assert store.get_firecrawl_api_key() == firecrawl_key
    encoded = firecrawl_key.replace("+", "%2B")
    leaked = redact(f"key={firecrawl_key} encoded={encoded} split=fc-test+\n0123456789abcdef")
    assert firecrawl_key not in leaked
    assert encoded not in leaked
    assert "0123456789abcdef" not in leaked


@pytest.mark.parametrize("api_key,token", [("short", "a" * 64), ("sk-test-abcdefghijklmnopqrstuvwxyz", "short")])
def test_runtime_credentials_reject_invalid_bootstrap(api_key: str, token: str) -> None:
    with pytest.raises(ValueError):
        RuntimeCredentialStore().configure(api_key=api_key, session_token=token)


def test_runtime_credentials_reject_short_startup_proof_secret() -> None:
    with pytest.raises(ValueError):
        RuntimeCredentialStore().configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token="a" * 64,
            startup_proof_secret="short",
        )


def test_runtime_credentials_keep_custom_model_configs_in_memory() -> None:
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="a" * 64,
        model_configs={
            "ingestion": {
                "base_url": "https://example.invalid/v1/",
                "api_key": "custom-ingestion-secret",
                "request_format": "openai_chat_completions",
                "model": "custom-flash",
            },
            "review": {},
        },
    )

    config = store.get_model_configs()["ingestion"]
    assert config.base_url == "https://example.invalid/v1"
    assert config.api_key == "custom-ingestion-secret"
    assert config.request_format == "openai_chat_completions"
    assert config.model == "custom-flash"
    assert "review" not in store.get_model_configs()
    assert "custom-ingestion-secret" not in redact("custom-ingestion-secret")


def test_runtime_credentials_reject_unknown_request_format() -> None:
    with pytest.raises(CredentialFormatError, match="不支持的自定义模型请求格式"):
        RuntimeCredentialStore().configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token="a" * 64,
            model_configs={
                "ingestion": {
                    "base_url": "https://example.invalid/v1",
                    "api_key": "custom-ingestion-secret",
                    "request_format": "openai_compatible",
                    "model": "custom-flash",
                }
            },
        )


def test_unknown_model_config_role_is_ignored_without_becoming_a_call_route() -> None:
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="a" * 64,
        model_configs={
            "unused_role": {
                "base_url": "https://models.example.invalid/v1",
                "api_key": "unused-role-secret",
                "request_format": "openai_chat_completions",
                "model": "unused-role-model",
            }
        },
    )

    assert store.get_model_configs() == {}


def test_runtime_credentials_register_session_material_for_redaction() -> None:
    store = RuntimeCredentialStore()
    token = "sess_" + "d" * 60
    proof = "proof_" + "e" * 59
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token=token,
        startup_proof_secret=proof,
    )
    leaked = redact(f"Authorization: Bearer {token} proof={proof}")
    assert token not in leaked
    assert proof not in leaked
    assert "sk-test-abcdefghijklmnopqrstuvwxyz" not in leaked


@pytest.mark.parametrize(
    "model_configs",
    [
        {"ingestion": {"base_url": "https://example.invalid/v1"}},
        {
            "ingestion": {
                "base_url": "https://example.invalid/v1",
                "api_key": "key",
                "request_format": "unknown",
                "model": "reviewer",
            }
        },
    ],
)
def test_runtime_credentials_reject_incomplete_or_unknown_custom_model_configs(model_configs) -> None:
    with pytest.raises(ValueError):
        RuntimeCredentialStore().configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token="a" * 64,
            model_configs=model_configs,
        )


@pytest.mark.parametrize(
    "base_url",
    ["http://models.example/v1", "http://127.evil.example/v1"],
)
def test_runtime_credentials_reject_remote_plaintext_model_urls(base_url: str) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        RuntimeCredentialStore().configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token="a" * 64,
            model_configs={
                "ingestion": {
                    "base_url": base_url,
                    "api_key": "custom-ingestion-key",
                    "request_format": "openai_chat_completions",
                    "model": "ingestion-model",
                }
            },
        )


def test_runtime_credentials_allow_loopback_http_model_url() -> None:
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="a" * 64,
        model_configs={
            "ingestion": {
                "base_url": "http://127.0.0.1:8080/v1",
                "api_key": "local-ingestion-key",
                "request_format": "openai_chat_completions",
                "model": "ingestion-model",
            }
        },
    )
    assert store.get_model_configs()["ingestion"].base_url.startswith("http://127.0.0.1")


def test_runtime_credentials_reject_short_custom_api_key() -> None:
    with pytest.raises(ValueError, match="API Key"):
        RuntimeCredentialStore().configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token="a" * 64,
            model_configs={
                "ingestion": {
                    "base_url": "https://models.example/v1",
                    "api_key": "short",
                    "request_format": "openai_chat_completions",
                    "model": "ingestion-model",
                }
            },
        )


@pytest.mark.parametrize("candidate", ["", "wrong", "A" * 64, "token with spaces", "a" * 63])
def test_session_token_rejects_nonmatching_candidates(candidate: str) -> None:
    store = RuntimeCredentialStore()
    store.configure(api_key="sk-test-abcdefghijklmnopqrstuvwxyz", session_token="a" * 64)
    assert not store.accepts(candidate)
