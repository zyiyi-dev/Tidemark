from __future__ import annotations

import ipaddress
import re
from enum import StrEnum
from urllib.parse import urlparse

_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


# \x1c-\x1f are already in Python's \s; listing them makes ICU stop there too.
URL_RE = re.compile(r"https?://[^\s\x1c-\x1f<>\"']+", re.IGNORECASE)
TRAILING_PUNCTUATION = "。；，、！？!?,.;:)]}〉》」』"


class VideoPlatform(StrEnum):
    douyin = "douyin"
    youtube = "youtube"
    bilibili = "bilibili"


# Each platform's public pages, with their subdomains. Douyin short links live
# on v.douyin.com and share through www.iesdouyin.com/share/video/<id>; YouTube
# shortens to youtu.be and Bilibili to b23.tv.
PLATFORM_DOMAINS: dict[VideoPlatform, tuple[str, ...]] = {
    VideoPlatform.douyin: ("douyin.com", "iesdouyin.com"),
    VideoPlatform.youtube: ("youtube.com", "youtu.be"),
    VideoPlatform.bilibili: ("bilibili.com", "b23.tv"),
}


def host_is(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def video_platform_of_host(host: str | None) -> VideoPlatform | None:
    name = (host or "").lower()
    for platform, domains in PLATFORM_DOMAINS.items():
        if any(host_is(name, domain) for domain in domains):
            return platform
    return None


def video_platform_of(url: str) -> VideoPlatform | None:
    try:
        return video_platform_of_host(urlparse(url).hostname)
    except ValueError:
        return None


def is_douyin_public_host(host: str | None) -> bool:
    return video_platform_of_host(host) is VideoPlatform.douyin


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
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "非公网"
    if any(item.is_multicast or not item.is_global for item in _fetch_address_candidates(ip)):
        return "非公网"
    return None


def _accepted_video_url(match: str) -> str | None:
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
    if video_platform_of_host(host) is None:
        return None
    return candidate


def extract_video_urls(text: str) -> list[str]:
    """Public Douyin, YouTube and Bilibili links in ``text``, in order, without repeats."""
    urls: list[str] = []
    seen: set[str] = set()
    for match in URL_RE.findall(text):
        candidate = _accepted_video_url(match)
        if candidate is None or candidate in seen:
            continue
        seen.add(candidate)
        urls.append(candidate)
    return urls
