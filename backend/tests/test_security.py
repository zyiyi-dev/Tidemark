import pytest

from app.runtime_credentials import RuntimeCredentialStore
from app.redaction import redact

API_KEY = "sk-test-abcdefghijklmnopqrstuvwxyz"
TOKEN = "a" * 64


def _store(**overrides) -> RuntimeCredentialStore:
    store = RuntimeCredentialStore()
    store.configure(**{"api_key": API_KEY, "session_token": TOKEN, **overrides})
    return store


def _ingestion(**fields: str) -> dict:
    return {
        "ingestion": {
            "base_url": "https://models.example/v1",
            "api_key": "custom-ingestion-key",
            "request_format": "openai_chat_completions",
            "model": "ingestion-model",
            **fields,
        }
    }


def test_runtime_credentials_stay_in_memory_and_are_redacted() -> None:
    token = "sess_" + "d" * 60
    proof = "proof_" + "e" * 59
    store = _store(session_token=token, startup_proof_secret="p" * 64)
    assert store.get() == API_KEY
    assert store.accepts(token)
    assert store.startup_proof("c" * 32) == (
        "5058a73b9049a3f0b5021e056c7e50657ecf4c91a2ea8a3728c12a8664d86f6c"
    )

    store = _store(session_token=token, startup_proof_secret=proof)
    leaked = redact(f"Authorization: Bearer {token} proof={proof} key={API_KEY}")
    assert token not in leaked
    assert proof not in leaked
    assert API_KEY not in leaked


def test_firecrawl_key_stays_in_memory_and_is_redacted_in_all_common_forms() -> None:
    firecrawl_key = "fc-test+0123456789abcdef"
    store = _store(firecrawl_api_key=firecrawl_key)

    assert store.get_firecrawl_api_key() == firecrawl_key
    encoded = firecrawl_key.replace("+", "%2B")
    leaked = redact(f"key={firecrawl_key} encoded={encoded} split=fc-test+\n0123456789abcdef")
    assert firecrawl_key not in leaked
    assert encoded not in leaked
    assert "0123456789abcdef" not in leaked


@pytest.mark.parametrize(
    "overrides",
    [{"api_key": "short"}, {"session_token": "short"}, {"startup_proof_secret": "short"}],
)
def test_runtime_credentials_reject_invalid_bootstrap(overrides: dict) -> None:
    with pytest.raises(ValueError):
        _store(**overrides)


@pytest.mark.parametrize("candidate", ["", "wrong", "A" * 64, "å" * 64, "token with spaces", "a" * 63, "a" * 32])
def test_session_token_rejects_nonmatching_candidates(candidate: str) -> None:
    assert not _store().accepts(candidate)


def test_runtime_credentials_keep_only_the_ingestion_model_config() -> None:
    configs = {**_ingestion(base_url="https://example.invalid/v1/"), "review": {}}
    store = _store(model_configs=configs)

    config = store.get_model_configs()["ingestion"]
    assert config.base_url == "https://example.invalid/v1"
    assert config.api_key == "custom-ingestion-key"
    assert (config.request_format, config.model) == ("openai_chat_completions", "ingestion-model")
    assert "review" not in store.get_model_configs()
    assert "custom-ingestion-key" not in redact("custom-ingestion-key")

    # An unknown role is ignored rather than becoming a call route.
    assert _store(model_configs={"unused_role": _ingestion()["ingestion"]}).get_model_configs() == {}
    # Plain HTTP is fine on loopback.
    local = _store(model_configs=_ingestion(base_url="http://127.0.0.1:8080/v1"))
    assert local.get_model_configs()["ingestion"].base_url == "http://127.0.0.1:8080/v1"


@pytest.mark.parametrize(
    "model_configs,message",
    [
        ({"ingestion": {"base_url": "https://example.invalid/v1"}}, "格式无效"),
        (_ingestion(request_format="openai_compatible"), "不支持的自定义模型请求格式"),
        (_ingestion(base_url="http://models.example/v1"), "HTTPS"),
        (_ingestion(base_url="http://127.evil.example/v1"), "HTTPS"),
        (_ingestion(api_key="short"), "API Key"),
    ],
)
def test_runtime_credentials_reject_invalid_custom_model_configs(model_configs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _store(model_configs=model_configs)
