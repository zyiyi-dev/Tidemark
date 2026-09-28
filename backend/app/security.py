from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


# \x1c-\x1f are already in Python's \s; listing them makes ICU stop there too.
URL_RE = re.compile(r"https?://[^\s\x1c-\x1f<>\"']+", re.IGNORECASE)
TRAILING_PUNCTUATION = "。；，、！？!?,.;:)]}〉》」』"
# Official Douyin public pages: short links live on v.douyin.com, and the
# share hop is www.iesdouyin.com/share/video/<id> before www.douyin.com.
DOUYIN_PUBLIC_DOMAINS = ("douyin.com", "iesdouyin.com")


def host_is(host: str, domain: str) -> bool:
    """True when host is exactly domain or one of its subdomains."""
    return host == domain or host.endswith("." + domain)


def is_douyin_public_host(host: str | None) -> bool:
    name = (host or "").lower()
    return any(host_is(name, domain) for domain in DOUYIN_PUBLIC_DOMAINS)


_UNSAFE_URL_MARKERS = ("%0d", "%0a", "%00")


def _fetch_address_candidates(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
    if not isinstance(ip, ipaddress.IPv6Address):
        return (ip,)
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    mapped = ip.ipv4_mapped
    if mapped is not None:
        candidates.append(mapped)
    if ip in _NAT64_PREFIX:
        candidates.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return tuple(candidates)


def forbidden_fetch_address_reason(address: str) -> str | None:
    """Return a rejection reason if a resolved address must not be fetched."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "非公网"
    if any(item.is_multicast or not item.is_global for item in _fetch_address_candidates(ip)):
        return "非公网"
    return None


def _accepted_douyin_url(match: str) -> str | None:
    candidate = match.split("](", 1)[0].rstrip(TRAILING_PUNCTUATION)
    try:
        parsed = urlparse(candidate)
        parsed.port  # A non-numeric or out-of-range port raises ValueError.
    except ValueError:
        return None
    if parsed.username or parsed.password:
        return None
    host = parsed.hostname or ""
    if not host or "%" in host:
        return None
    if any(marker in candidate.lower() for marker in _UNSAFE_URL_MARKERS):
        return None
    if not is_douyin_public_host(host):
        return None
    return candidate


def extract_douyin_urls(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for match in URL_RE.findall(text):
        candidate = _accepted_douyin_url(match)
        if candidate is None or candidate in seen:
            continue
        seen.add(candidate)
        urls.append(candidate)
    return urls
