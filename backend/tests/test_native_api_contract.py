import asyncio

import httpx

from app import main
from app.main import API_VERSION, APP_ID, _probe_runtime_tools
from tests.fakes import clear_runtime_probe_cache


def test_health_exposes_stable_native_client_identity(monkeypatch) -> None:
    monkeypatch.setattr(main.runtime_credentials, "get", lambda: None)
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    clear_runtime_probe_cache()

    response = asyncio.run(main.settings_status())

    assert response["app_id"] == APP_ID
    assert response["api_version"] == API_VERSION


def test_health_reads_only_parent_supplied_memory_credentials(monkeypatch) -> None:
    monkeypatch.setattr(main.runtime_credentials, "get", lambda: None)
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    clear_runtime_probe_cache()

    response = asyncio.run(main.settings_status())

    assert response["credential_configured"] is False


def test_health_returns_startup_proof_only_for_a_bounded_challenge(monkeypatch) -> None:
    monkeypatch.setattr(main.runtime_credentials, "get", lambda: None)
    monkeypatch.setattr(main.runtime_credentials, "startup_proof", lambda challenge: f"proof:{challenge}")
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    clear_runtime_probe_cache()

    response = asyncio.run(main.settings_status(challenge="a" * 32))

    assert response["startup_proof"] == f"proof:{'a' * 32}"


def test_only_startup_probe_bypasses_bearer_authentication(monkeypatch) -> None:
    monkeypatch.setattr(main.runtime_credentials, "_snapshot", main.runtime_credentials._snapshot)
    main.runtime_credentials.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="t" * 64,
        startup_proof_secret="p" * 64,
    )
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    clear_runtime_probe_cache()

    async def verify() -> None:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            assert (await client.get("/api/jobs")).status_code == 401
            response = await client.get("/api/settings/status", params={"challenge": "a" * 32})
            assert response.status_code == 200
            assert response.json()["startup_proof"] == main.runtime_credentials.startup_proof("a" * 32)

    asyncio.run(verify())


def test_runtime_probe_cache_reuses_lookups_within_ttl(monkeypatch) -> None:
    calls = {"count": 0}

    def find(_name: str) -> str:
        calls["count"] += 1
        return "/bin/true"

    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", find)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    clear_runtime_probe_cache()

    async def twice() -> None:
        first = await _probe_runtime_tools()
        second = await _probe_runtime_tools()
        assert first == second == (True, True, False)

    asyncio.run(twice())
    assert calls["count"] == 2
    clear_runtime_probe_cache()


def test_workspace_reconcile_route_is_registered() -> None:
    paths = {getattr(route, "path", None) for route in main.app.routes}
    assert "/api/workspace/reconcile" in paths
