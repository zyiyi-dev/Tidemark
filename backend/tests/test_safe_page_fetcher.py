import socket

import pytest

from app.page_fetcher import SafePageFetcher


def address_info(address: str):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (address, 443))]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.0.0.8",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",
        "64:ff9b::a00:1",
    ],
)
@pytest.mark.asyncio
async def test_non_global_dns_answers_are_rejected(address: str, monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: address_info(address))
    with pytest.raises(ValueError, match="非公网"):
        await SafePageFetcher()._pinned_public_https("https://example.com/page")


@pytest.mark.asyncio
async def test_mixed_dns_answers_are_rejected(monkeypatch) -> None:
    mixed = address_info("93.184.216.34") + address_info("10.0.0.8")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: mixed)
    with pytest.raises(ValueError, match="非公网"):
        await SafePageFetcher()._pinned_public_https("https://example.com/page")


@pytest.mark.asyncio
async def test_public_host_is_rewritten_to_validated_ip_without_second_dns(monkeypatch) -> None:
    fetcher = SafePageFetcher()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: address_info("93.184.216.34"),
    )

    pinned, hostname = await fetcher._pinned_public_https("https://example.com/path?q=1")

    assert pinned == "https://93.184.216.34/path?q=1"
    assert hostname == "example.com"


@pytest.mark.asyncio
async def test_fetch_transport_uses_pinned_ip_original_host_and_sni(monkeypatch) -> None:
    captured = {}

    class Response:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            yield b"<main>safe page</main>"

    class Client:
        def __init__(self, **kwargs) -> None:
            captured["client"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, method, url, **kwargs):
            captured.update({"method": method, "url": url, **kwargs})
            return Response()

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: address_info("93.184.216.34"),
    )
    monkeypatch.setattr("app.page_fetcher.httpx.AsyncClient", Client)

    page = await SafePageFetcher().fetch_page("https://example.com/path")

    assert page["text"] == "safe page"
    page = await SafePageFetcher(max_chars=4).fetch_page("https://example.com/path")
    assert page["text"] == "safe"
    assert page["truncated"] == "1"
    assert captured["url"] == "https://93.184.216.34/path"
    assert captured["headers"]["Host"] == "example.com"
    assert captured["extensions"]["sni_hostname"] == "example.com"
    assert captured["client"]["trust_env"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/page",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://169.254.169.254/",
        "https://0.0.0.0/",
        "https://localhost/",
        "https://user:pass@example.com/",
        "https://example.com:8443/",
    ],
)
async def test_fetcher_rejects_non_public_https(url: str, monkeypatch) -> None:
    # A resolved name would be loopback; literals and bad schemes fail before DNS.
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: address_info("127.0.0.1"))
    with pytest.raises(ValueError):
        await SafePageFetcher()._pinned_public_https(url)


@pytest.mark.asyncio
async def test_fetch_page_marks_truncated_text(monkeypatch) -> None:
    class Response:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            yield b"<main>" + b"safe page text " * 40 + b"</main>"

    class Client:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *_args, **_kwargs: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    monkeypatch.setattr("app.page_fetcher.httpx.AsyncClient", Client)
    page = await SafePageFetcher(max_chars=20).fetch_page("https://example.com/long")
    assert page["truncated"] == "1"
    assert len(page["text"]) == 20
