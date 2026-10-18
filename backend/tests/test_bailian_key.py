"""The Bailian key is needed only by the settings that call Bailian; without it
those calls stop with one clear error before anything is sent."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
import re

import pytest

from app.config import ASR_ENGINES
from app.dashscope_client import BAILIAN_KEY_MISSING, DashScopeClient, DashScopeError
from app.runtime_credentials import (
    BAILIAN_FEATURES,
    ModelConfig,
    RuntimeCredentialStore,
    bailian_features,
)
from tests.fakes import TEST_BOOTSTRAP_API_KEY

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((Path(__file__).parent / "fixtures/bailian_key_requirements.json").read_text(encoding="utf-8"))
CUSTOM_MODEL = {
    "base_url": "https://models.example.invalid/v1",
    "api_key": "custom-key-123456",
    "request_format": "openai_chat_completions",
    "model": "custom",
}


def test_fixture_covers_every_combination_of_settings_once() -> None:
    combinations = {
        (case["asr_engine"], case["video_understanding"], case["custom_model"], case["firecrawl"]) for case in CASES
    }
    assert len(combinations) == len(CASES)
    assert combinations == set(itertools.product(sorted(ASR_ENGINES), (False, True), (False, True), (False, True)))


@pytest.mark.parametrize("case", CASES, ids=lambda case: json.dumps(case, ensure_ascii=False))
def test_worker_requirements_match_the_shared_fixture(case: dict) -> None:
    assert bailian_features(
        asr_engine=case["asr_engine"],
        video_understanding=case["video_understanding"],
        custom_model=case["custom_model"],
        firecrawl=case["firecrawl"],
    ) == case["features"]


def test_app_names_the_same_features_in_the_same_order() -> None:
    swift = (ROOT / "macos/Sources/TidemarkApp/StartupPlanner.swift").read_text(encoding="utf-8")
    table = swift.partition("enum BailianFeature")[2].partition("\n}\n")[0]
    assert tuple(re.findall(r'^\s*case \w+ = "(\w+)"', table, re.M)) == BAILIAN_FEATURES


def test_bootstrap_without_a_bailian_key_is_accepted_and_still_requires_a_session() -> None:
    store = RuntimeCredentialStore()
    store.configure(
        api_key="", session_token="s" * 64, model_configs={"ingestion": CUSTOM_MODEL}, firecrawl_api_key="fc-test-123456"
    )

    assert store.get() is None and store.configured
    assert store.bailian_key_missing_for(asr_engine="apple", video_understanding=False) == []
    assert store.bailian_key_missing_for(asr_engine="cloud", video_understanding=True) == [
        "cloud_asr", "video_understanding",
    ]


def test_a_present_bailian_key_leaves_nothing_missing() -> None:
    store = RuntimeCredentialStore()
    store.configure(api_key=TEST_BOOTSTRAP_API_KEY, session_token="s" * 64)

    assert store.bailian_key_missing_for(asr_engine="cloud", video_understanding=True) == []


@pytest.mark.asyncio
async def test_every_bailian_request_stops_before_sending_without_a_key(monkeypatch, tmp_path: Path) -> None:
    def no_network(*_args, **_kwargs):
        raise AssertionError("没有百炼 Key 时不得发出请求")

    monkeypatch.setattr("app.dashscope_client._generation_http_client", no_network)
    monkeypatch.setattr("app.dashscope_client.httpx.AsyncClient", no_network)
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio")
    client = DashScopeClient("")
    calls = (
        client.transcribe(audio),
        client.generate([{"role": "user", "content": "整理"}]),
        client.generate([{"role": "user", "content": "查询"}], enable_search=True),
        client.look([{"role": "user", "content": [{"text": "看"}]}], max_tokens=16),
    )
    for call in calls:
        with pytest.raises(DashScopeError) as missing:
            await call
        assert (missing.value.message, missing.value.kind, missing.value.status_code) == (
            BAILIAN_KEY_MISSING, "credential_missing", None,
        )


@pytest.mark.asyncio
async def test_a_custom_model_writes_without_a_bailian_key(monkeypatch) -> None:
    sent: list[dict] = []

    async def custom(_self, config, messages, **_kwargs):
        sent.append({"model": config.model, "messages": messages})
        return "完成", [], None

    monkeypatch.setattr(DashScopeClient, "_generate_custom", custom)
    client = DashScopeClient("", model_configs={"ingestion": ModelConfig(**CUSTOM_MODEL)})

    assert (await client.generate([{"role": "user", "content": "整理"}]))[0] == "完成"
    assert sent[0]["model"] == "custom"
    # Search still runs on Bailian only.
    with pytest.raises(DashScopeError, match=r"model\.bailian_key_missing"):
        await client.generate([{"role": "user", "content": "查询"}], enable_search=True)


@pytest.mark.asyncio
async def test_bailian_search_check_names_the_missing_key(monkeypatch) -> None:
    from app import search_tools

    store = RuntimeCredentialStore()
    store.configure(api_key="", session_token="s" * 64)
    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", store)

    assert await search_tools.test_search_connection("bailian") == {
        "ok": False, "provider": "bailian", "message": BAILIAN_KEY_MISSING.to_dict(),
    }
