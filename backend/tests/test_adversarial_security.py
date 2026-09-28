from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path
import socket
import sys
import traceback
from types import SimpleNamespace
from urllib.parse import urljoin

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app import main
from app.config import Settings
from app.page_fetcher import SafePageFetcher
from app.redaction import redact
from app.runtime_credentials import RuntimeCredentialStore, runtime_credentials
from app.security import extract_douyin_urls
from app.service_instance_lock import ServiceInstanceLock
from app.test_guard import require_isolated_path
from tests.fakes import bootstrap_payload as _bootstrap_payload, clear_runtime_probe_cache, seed_job


_BOOTSTRAP_ENV_KEYS = (
    "TIDEMARK_PORT",
    "TIDEMARK_DATA_DIR",
    "TIDEMARK_VAULT_PATH",
    "TIDEMARK_CATEGORY_MANIFEST",
    "TIDEMARK_FALLBACK_PATH",
    "TIDEMARK_VAULT_INDEX_ENABLED",
    "TIDEMARK_VAULT_METADATA_CONTEXT_ENABLED",
    "TIDEMARK_VAULT_CONTEXT_ENABLED",
    "TIDEMARK_DOWNLOAD_METHOD",
    "TIDEMARK_NOTE_EVIDENCE_ENABLED",
)


def _track_bootstrap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore every env key `_bootstrap_from_parent` may write."""
    for key in _BOOTSTRAP_ENV_KEYS:
        monkeypatch.setenv(key, os.environ.get(key, ""))


def test_loopback_bind_rejects_non_loopback() -> None:
    import run as launcher

    with pytest.raises(SystemExit, match="只能绑定"):
        launcher._require_loopback_bind("0.0.0.0")
    with pytest.raises(SystemExit, match="只能绑定"):
        launcher._require_loopback_bind("::")
    assert launcher._require_loopback_bind("127.0.0.1") == "127.0.0.1"


def test_bootstrap_rejects_empty_and_invalid_stdin(monkeypatch) -> None:
    import run as launcher

    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit, match="安全启动配置"):
        launcher._bootstrap_from_parent()

    monkeypatch.setattr(sys, "stdin", io.StringIO("{not-json\n"))
    with pytest.raises(SystemExit, match="启动配置无效"):
        launcher._bootstrap_from_parent()


def test_bootstrap_rejects_oversized_line(monkeypatch) -> None:
    import run as launcher

    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO("x" * (launcher.BOOTSTRAP_LINE_LIMIT + 8)))
    with pytest.raises(SystemExit, match="启动配置无效"):
        launcher._bootstrap_from_parent()


def test_bootstrap_keeps_api_key_out_of_environment(monkeypatch, tmp_path: Path) -> None:
    import run as launcher

    store = RuntimeCredentialStore()
    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", store)
    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(_bootstrap_payload(tmp_path)))
    launcher._bootstrap_from_parent()
    assert store.get() == "sk-test-abcdefghijklmnopqrstuvwxyz"
    dumped = json.dumps(dict(os.environ))
    assert "sk-test-abcdefghijklmnopqrstuvwxyz" not in dumped
    assert os.environ.get("TIDEMARK_PORT") == "54321"


@pytest.mark.parametrize("inherited,requested", [("1", False), ("0", True)])
def test_bootstrap_vault_authorizations_override_inherited_environment(
    monkeypatch, tmp_path: Path, inherited: str, requested: bool
) -> None:
    import run as launcher

    names = (
        "TIDEMARK_VAULT_INDEX_ENABLED",
        "TIDEMARK_VAULT_METADATA_CONTEXT_ENABLED",
        "TIDEMARK_VAULT_CONTEXT_ENABLED",
    )
    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", RuntimeCredentialStore())
    _track_bootstrap_env(monkeypatch)
    for name in names:
        monkeypatch.setenv(name, inherited)
    payload = _bootstrap_payload(
        tmp_path,
        vault_index_enabled=requested,
        vault_metadata_context_enabled=requested,
        vault_context_enabled=requested,
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    launcher._bootstrap_from_parent()
    assert [os.environ[name] for name in names] == ["1" if requested else "0"] * 3


def test_log_filter_keeps_percent_and_redacts_keys() -> None:
    import run as launcher

    record = logging.LogRecord(
        "n",
        logging.INFO,
        __file__,
        1,
        "progress 100% complete sk-abcdefghijklmnop",
        (),
        None,
    )
    assert launcher._RedactingLogFilter().filter(record) is True
    assert record.getMessage() == "progress 100% complete sk-***"


def test_instance_lock_survives_unlink_of_lock_file(tmp_path: Path) -> None:
    lock_path = tmp_path / "service.lock"
    first = ServiceInstanceLock(lock_path)
    first.acquire()
    try:
        lock_path.unlink()
        with pytest.raises(RuntimeError, match="另一个 Tidemark 服务实例"):
            ServiceInstanceLock(lock_path).acquire()
    finally:
        first.release()


@pytest.mark.asyncio
async def test_non_ascii_bearer_and_docs_are_closed(monkeypatch) -> None:
    from app import main
    from fastapi.responses import JSONResponse
    from starlette.requests import Request

    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="t" * 64,
        startup_proof_secret="p" * 64,
    )
    monkeypatch.setattr(main, "runtime_credentials", store)
    monkeypatch.setattr(main.db, "list_jobs", lambda **_kwargs: [])

    async def call_next(_request):
        return JSONResponse({"ok": True})

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/jobs",
            "headers": [(b"authorization", "Bearer ".encode() + "å".encode() * 64)],
        }
    )
    non_ascii = await main.reject_cross_origin_mutations(request, call_next)
    assert non_ascii.status_code == 401

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        short = await client.get("/api/jobs", headers={"Authorization": "Bearer short-token"})
        assert short.status_code == 401
        allowed = await client.get("/api/jobs", headers={"Authorization": "Bearer " + "t" * 64})
        assert allowed.status_code == 200
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404
        assert (await client.get("/redoc")).status_code == 404
        query = await client.get(
            "/api/jobs",
            params={"token": "t" * 64, "authorization": "t" * 64},
        )
        assert query.status_code == 401
        assert "t" * 64 not in query.text


def test_settings_ignores_host_environment(monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_HOST", "0.0.0.0")
    loaded = Settings()
    assert loaded.host == "127.0.0.1"
    with pytest.raises(ValueError, match="127.0.0.1"):
        Settings(host="0.0.0.0")


def test_extract_rejects_schemes_userinfo_and_control_sequences() -> None:
    payload = "\n".join(
        [
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,hi",
            "ftp://v.douyin.com/a",
            "https://user:pass@v.douyin.com/abc",
            "https://v.douyin.com@evil.com/abc",
            "https://v.douyin.com/abc%0d%0aX:1",
            "https://v.douyin.com/ok",
        ]
    )
    assert extract_douyin_urls(payload) == ["https://v.douyin.com/ok"]


def test_accepts_rejects_replayed_and_wrong_length_tokens() -> None:
    store = RuntimeCredentialStore()
    first = "firsttok_" + "j" * 55
    second = "secondtok" + "k" * 55
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token=first,
        startup_proof_secret="p" * 64,
    )
    assert store.accepts(first)
    assert not store.accepts("")
    assert not store.accepts("short")
    assert not store.accepts(first[:-1])
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token=second,
        startup_proof_secret="p" * 64,
    )
    assert not store.accepts(first)
    assert store.accepts(second)


@pytest.mark.asyncio
async def test_startup_probe_is_get_only_and_does_not_leak_secrets(
    monkeypatch, tmp_path: Path
) -> None:
    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-" + "adversarial-test-key-aaaaaaa",
        session_token="advtok_" + "h" * 57,
        startup_proof_secret="advprf_" + "i" * 57,
    )
    monkeypatch.setattr(main, "runtime_credentials", store)
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    clear_runtime_probe_cache()
    vault = tmp_path / "vault"
    vault.mkdir()
    skill = tmp_path / "skill.md"
    skill.write_text("# skill\n", encoding="utf-8")
    monkeypatch.setattr(
        main,
        "settings",
        SimpleNamespace(
            vault_path=vault,
            skill_path=skill,
            dashscope_api_root="https://example.invalid",
            port=0,
        ),
    )
    monkeypatch.setattr(
        main,
        "manager",
        SimpleNamespace(
            downloader=SimpleNamespace(
                preferred_method="yt_dlp", fallback_enabled=True
            )
        ),
    )
    challenge = "c" * 32
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        probe = await client.get("/api/settings/status", params={"challenge": challenge})
        assert probe.status_code == 200
        blob = probe.text
        assert "sk-" + "adversarial-test-key-aaaaaaa" not in blob
        assert "advtok_" not in blob
        assert "advprf_" not in blob
        posted = await client.post(
            "/api/settings/status", params={"challenge": challenge}, json={}
        )
        assert posted.status_code == 401
        jobs = await client.get("/api/jobs", params={"challenge": challenge})
        assert jobs.status_code == 401


@pytest.mark.asyncio
async def test_header_injection_origin_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(main, "settings", SimpleNamespace(port=12400))

    async def call_next(_request: Request):
        return JSONResponse({"ok": True})

    def make(origin: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/jobs",
                "headers": [(b"origin", origin.encode("latin-1"))],
            }
        )

    injected = await main.reject_cross_origin_mutations(
        make("http://127.0.0.1:12400\r\nX-Injected: 1"),
        call_next,
    )
    foreign = await main.reject_cross_origin_mutations(
        make("https://evil.example"),
        call_next,
    )
    local = await main.reject_cross_origin_mutations(
        make("http://127.0.0.1:12400"),
        call_next,
    )
    assert injected.status_code == 403
    assert foreign.status_code == 403
    assert local.status_code == 200


@pytest.mark.asyncio
async def test_reveal_rejects_traversal_and_symlink_escape(
    tmp_path: Path, monkeypatch
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# secret\n", encoding="utf-8")
    linked = vault / "note.md"
    linked.symlink_to(outside)
    monkeypatch.setattr(main, "settings", SimpleNamespace(vault_path=vault))
    jobs = {
        "dotdot": {
            "status": "succeeded",
            "final_path": str(vault / ".." / "outside.md"),
        },
        "symlink": {"status": "succeeded", "final_path": str(linked)},
    }
    monkeypatch.setattr(main.db, "get_job", lambda job_id: jobs[job_id])
    for job_id in jobs:
        with pytest.raises(HTTPException) as blocked:
            await main.reveal_job_note(job_id)
        assert blocked.value.status_code == 409


@pytest.mark.asyncio
async def test_sse_encodes_malformed_event_type_without_injection(
    tmp_path: Path, monkeypatch
) -> None:
    from app.database import Database
    from app.pipeline import EventBroker

    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    seed_job(database, "active", "https://v.douyin.com/active", str(tmp_path / "active"))
    database.update_job("active", status="queued")
    broker = EventBroker()
    monkeypatch.setattr(main, "manager", SimpleNamespace(broker=broker))
    monkeypatch.setattr(main, "db", database)
    request = Request({"type": "http", "method": "GET", "path": "/api/events"})

    async def connected() -> bool:
        return False

    request.is_disconnected = connected
    response = await main.events(request)
    iterator = response.body_iterator.__aiter__()
    assert await iterator.__anext__() == 'event: ready\ndata: {"revision": 0}\n\n'
    snapshot = await iterator.__anext__()
    assert snapshot.startswith("event: snapshot\n")
    snapshot_payload = json.loads(snapshot.split("data: ", 1)[1])
    assert snapshot_payload["type"] == "snapshot"
    assert snapshot_payload["jobs"][0]["id"] == "active"
    await broker.publish(
        {
            "type": "job\r\n\r\nevent: stolen\ndata: leaked",
            "job": {"id": "x", "status": "queued"},
        }
    )
    chunk = await iterator.__anext__()
    assert chunk.startswith("event: job\ndata: ")
    assert "\nevent: stolen" not in chunk
    assert chunk.count("\n\n") == 1
    payload = json.loads(chunk.split("data: ", 1)[1])
    assert payload["type"].startswith("job")
    await iterator.aclose()


def test_redaction_covers_crash_traces() -> None:
    store = RuntimeCredentialStore()
    key = "sk-" + "crash-trace-secret-key-aaa"
    token = "crash_token_" + "f" * 52
    proof = "crash_proof_" + "g" * 52
    store.configure(api_key=key, session_token=token, startup_proof_secret=proof)
    try:
        raise RuntimeError(f"upstream failed for {key} token={token} proof={proof}")
    except RuntimeError:
        text = redact("".join(traceback.format_exc()))
    assert key not in text
    assert token not in text
    assert proof not in text


def test_guard_rejects_shared_tmp_as_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_TEST_MODE", "1")
    monkeypatch.setenv("TIDEMARK_TEST_ROOT", "/tmp")
    with pytest.raises(RuntimeError, match="共享临时目录|文件系统根|用户主目录"):
        require_isolated_path(tmp_path)


def _address_info(address: str, port: int = 443):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (address, port))]


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "http://example.com/",
        "https://127.0.0.1/",
        "https://localhost/",
        "https://0.0.0.0/",
        "https://169.254.169.254/",
        "https://[::1]/",
        "https://user:pass@example.com/",
        "https://example.com:8443/",
    ],
)
@pytest.mark.asyncio
async def test_page_fetcher_rejects_unexpected_schemes_and_local_literals(
    url: str, monkeypatch
) -> None:
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *_args, **_kwargs: _address_info("127.0.0.1")
    )
    with pytest.raises(ValueError):
        await SafePageFetcher()._pinned_public_https(url)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.0.0.8",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
    ],
)
@pytest.mark.asyncio
async def test_page_fetcher_rejects_non_global_dns_answers(
    address: str, monkeypatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: _address_info(address))
    with pytest.raises(ValueError, match="非公网"):
        await SafePageFetcher()._pinned_public_https("https://example.com/page")


@pytest.mark.parametrize("address", ["224.0.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:1"])
def test_fetch_address_policy_rejects_multicast_and_nat64_private_mapping(address: str) -> None:
    from app.security import forbidden_fetch_address_reason

    assert forbidden_fetch_address_reason(address) == "非公网"


@pytest.mark.asyncio
async def test_page_fetcher_does_not_follow_redirect_to_loopback(monkeypatch) -> None:
    hops: list[str] = []

    class Response:
        status_code = 302
        headers = {"location": "https://127.0.0.1/secret"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            if False:
                yield b""

    class Client:
        def __init__(self, **_kwargs) -> None:
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, _method, url, **_kwargs):
            hops.append(url)
            return Response()

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *_args, **_kwargs: _address_info(
            "127.0.0.1" if str(host) in {"127.0.0.1", "localhost"} else "93.184.216.34"
        ),
    )
    monkeypatch.setattr("app.page_fetcher.httpx.AsyncClient", Client)
    with pytest.raises(ValueError, match="非公网"):
        await SafePageFetcher().fetch_page("https://example.com/start")
    assert hops == ["https://93.184.216.34/start"]
    current = urljoin("https://example.com/start", "file:///etc/passwd")
    with pytest.raises(ValueError):
        await SafePageFetcher()._pinned_public_https(current)


def test_bootstrap_closed_stdin_exits_cleanly(monkeypatch) -> None:
    import run as launcher

    class Closed:
        def readline(self, size: int = -1):
            raise OSError("closed")

        def isatty(self) -> bool:
            return False

    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", Closed())
    monkeypatch.delenv("TIDEMARK_TEST_MODE", raising=False)
    with pytest.raises(SystemExit, match="缺少来自 macOS App 的安全启动配置"):
        launcher._bootstrap_from_parent()


def test_bootstrap_partial_json_does_not_echo_secret(monkeypatch) -> None:
    import run as launcher

    secret = "sk-" + "partial-json-secret-key-zzzz"
    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"api_key": "' + secret + '",'))
    monkeypatch.delenv("TIDEMARK_TEST_MODE", raising=False)
    with pytest.raises(SystemExit) as exc:
        launcher._bootstrap_from_parent()
    assert secret not in str(exc.value)


def test_bootstrap_closes_stdin_after_success(monkeypatch, tmp_path: Path) -> None:
    import run as launcher

    store = RuntimeCredentialStore()
    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", store)
    _track_bootstrap_env(monkeypatch)
    stdin = io.StringIO(_bootstrap_payload(tmp_path))
    monkeypatch.setattr(sys, "stdin", stdin)
    launcher._bootstrap_from_parent()
    assert stdin.closed


def test_http_detail_redacts_registered_secrets() -> None:
    store = RuntimeCredentialStore()
    key = "sk-" + "http-detail-secret-key-aaa"
    store.configure(
        api_key=key,
        session_token="httpdet_" + "n" * 56,
        startup_proof_secret="p" * 64,
    )
    assert key not in main._http_detail(RuntimeError(f"failed {key}"))
