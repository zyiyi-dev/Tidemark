from __future__ import annotations

import asyncio
import ipaddress
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

from app.models import SearchSource
from app.search_tools import unique_by_url
from app.security import forbidden_fetch_address_reason


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "svg"}:
            self._ignored += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg"} and self._ignored:
            self._ignored -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored and data.strip():
            self.parts.append(data.strip())

    def text(self) -> str:
        return "\n".join(self.parts)


class SafePageFetcher:
    """Read public HTTPS pages, pinning each hop to a resolved global address."""

    def __init__(self, max_bytes: int = 250_000, max_chars: int = 6_000) -> None:
        self.max_bytes = max_bytes
        self.max_chars = max_chars

    async def fetch_many(self, sources: list[SearchSource], limit: int) -> list[dict[str, str]]:
        selected = unique_by_url(sources, lambda source: source.url)[:limit]

        async def fetch_one(source: SearchSource) -> dict[str, str] | None:
            try:
                page = await self.fetch_page(source.url)
            except (ValueError, httpx.HTTPError, OSError):
                return None
            text = str(page.get("text") or "")
            if not text:
                return None
            result = {"title": source.title, "url": source.url, "text": text}
            if page.get("truncated"):
                result["truncated"] = "1"
            return result

        results = await asyncio.gather(*(fetch_one(source) for source in selected))
        return [result for result in results if result is not None]

    async def fetch_page(self, url: str, *, max_chars: int | None = None) -> dict[str, str]:
        limit = self.max_chars if max_chars is None else max_chars
        current = url
        for _ in range(4):
            pinned_url, hostname = await self._pinned_public_https(current)
            async with httpx.AsyncClient(
                timeout=15,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream(
                    "GET",
                    pinned_url,
                    headers={
                        "Host": hostname,
                        "User-Agent": "Tidemark/1.0",
                        "Connection": "close",
                    },
                    extensions={"sni_hostname": hostname},
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            return {"url": url, "title": "", "text": ""}
                        current = urljoin(current, location)
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "")
                    if "text/" not in content_type and "application/xhtml" not in content_type:
                        return {"url": url, "title": "", "text": ""}
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > self.max_bytes:
                            break
                    html = bytes(chunks[: self.max_bytes]).decode(response.encoding or "utf-8", "ignore")
                    parser = _TextExtractor()
                    parser.feed(html)
                    full = parser.text()
                    payload = {"url": url, "title": "", "text": full[:limit]}
                    if len(full) > limit or len(chunks) > self.max_bytes:
                        payload["truncated"] = "1"
                    return payload
        return {"url": url, "title": "", "text": ""}

    async def _pinned_public_https(self, url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("只允许 HTTPS 公网页面")
        try:
            port = parsed.port or 443
        except ValueError as exc:
            raise ValueError("HTTPS 页面端口无效") from exc
        if port != 443:
            raise ValueError("只允许 HTTPS 标准端口")
        hostname = parsed.hostname.encode("idna").decode("ascii")
        infos = await asyncio.to_thread(socket.getaddrinfo, hostname, 443, type=socket.SOCK_STREAM)
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for info in infos:
            address = ipaddress.ip_address(info[4][0])
            if forbidden_fetch_address_reason(str(address)):
                raise ValueError("禁止访问非公网地址")
            if address not in addresses:
                addresses.append(address)
        if not addresses:
            raise ValueError("公网页面域名未解析到地址")
        selected = addresses[0]
        netloc = f"[{selected}]" if selected.version == 6 else str(selected)
        return parsed._replace(netloc=netloc).geturl(), hostname
