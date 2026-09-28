"""External link policy for note bodies.

Every external target is stripped unless it exactly matches an observed evidence URL
after normalization. Same-host URLs are not trusted.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse, urlunparse

from app.note_markdown import INLINE_CODE, fence_line_mask

_EXTERNAL_TARGET = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*:|//|www\.)",
    re.IGNORECASE,
)
_BARE_EXTERNAL = re.compile(
    r"(?ix)"
    r"(?:"
    r"(?<![a-z0-9_@])(?:[a-z][a-z0-9+.-]*://|(?:https?|ftp|file|mailto|tel|sms|javascript|data):)"
    r"[^\s<>\[\]{}\"'，。；：！？、）】》」』”’]+"
    r"|(?<![:\w])//(?:localhost|(?:\d{1,3}\.){3}\d{1,3}|\[[0-9a-f:]+\]|"
    r"(?:[a-z0-9-]+\.)+[a-z0-9-]+)(?::\d+)?"
    r"(?:/[^\s<>\[\]{}\"'，。；：！？、）】》」』”’]*)?"
    r"|(?<![\w@])www\.(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?"
    r"(?:/[^\s<>\[\]{}\"'，。；：！？、）】》」』”’]*)?"
    r")"
)
_BARE_DOMAIN_PATH = re.compile(
    r"(?ix)"
    r"(?<![a-z0-9_@.:/-])"
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com|org|net|edu|gov|mil|int|info|biz|name|io|ai|dev|app|"
    r"tech|online|site|cloud|xyz|top|shop|pro|me|tv|co|cn|uk|us|"
    r"de|fr|jp|kr|au|ca|ch|it|nl|se|no|es|in|sg|hk|tw)"
    r"/[^\s<>\[\]{}\"'，。；：！？、）】》」』”’]+"
)
# Lowercase TLDs only: `ASP.NET`, `Socket.IO` and `Tony.AI` are names, not domains.
_BARE_DOMAIN = re.compile(
    r"(?x)"
    r"(?<![a-zA-Z0-9_@.:/-])"
    r"(?:[a-zA-Z0-9-]+\.)+"
    r"(?:com|org|net|edu|gov|mil|int|info|biz|name|io|ai|dev|app|"
    r"tech|online|site|cloud|xyz|top|shop|pro|me|tv|co|cn|cc|uk|us|"
    r"de|fr|jp|kr|au|ca|ch|it|nl|se|no|es|in|sg|hk|tw)"
    r"(?::\d+)?"
    r"\b"
)
_ORPHAN_SCHEME = re.compile(
    r"(?<=[⺀-鿿＀-￯])(?:https?|ftp)://",
    re.IGNORECASE,
)
_EMAIL_AUTOLINK = re.compile(
    r"^[^<>\s@]+@"
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}$",
    re.IGNORECASE,
)
_CODE_PLACEHOLDER = re.compile(r"\{\x00(\d+)\x00\}")
_INLINE_LINK_OPENER = re.compile(r"!?\[([^\]\n]*)\]\(")
_REFERENCE_DEFINITION = re.compile(
    r"(?m)^[ \t]{0,3}\[(?P<id>[^\]\n]+)\]:[ \t]*"
    r"(?P<target><[^>\n]+>|[^\s\n]+)(?:[ \t]+.*)?$"
)
_HTML_URL_ATTRIBUTE = re.compile(
    r"(?is)\b(?:href|src|action|formaction|poster)\s*=\s*"
    r"(?:\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)'|(?P<bare>[^\s>]+))"
)
_URL_DEFAULT_PORTS = {"http": 80, "https": 443}
_BARE_URL_TRAILING_PUNCT = ".,;:!?，。；：！？、)]}"


def _unwrap_target(target: str) -> str:
    value = html.unescape(target).strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1].strip()
    return value


def is_external_target(target: str) -> bool:
    return bool(_EXTERNAL_TARGET.match(_unwrap_target(target)))


def normalize_allow_url(url: str) -> str:
    value = _unwrap_target(str(url or ""))
    if not value:
        return ""
    try:
        parsed = urlparse(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return re.sub(r"/+$", "", value)
    if not host:
        return re.sub(r"/+$", "", value)
    host = host.lower()
    if ":" in host:
        host = f"[{host}]"
    scheme = (parsed.scheme or "").lower()
    netloc = host
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo = f"{userinfo}:{parsed.password}"
        netloc = f"{userinfo}@{netloc}"
    default_port = _URL_DEFAULT_PORTS.get(scheme)
    if port is not None and port != default_port:
        netloc = f"{netloc}:{port}"
    rebuilt = urlunparse(
        (
            scheme or parsed.scheme,
            netloc,
            parsed.path,
            parsed.params,
            parsed.query,
            parsed.fragment,
        )
    )
    return re.sub(r"/+$", "", rebuilt)


def _normalized_allowlist(urls: Iterable[Any] | None) -> set[str]:
    return {normalize_allow_url(item) for item in (urls or set()) if str(item).strip()}


def exact_allowed_urls(urls: Iterable[Any] | None, evidence_items: Iterable[Any] = ()) -> set[str]:
    """Normalized allowlist from explicit URLs plus evidence `url` fields / URL strings."""
    allowed = _normalized_allowlist(urls)
    for item in evidence_items:
        url = ""
        if isinstance(item, dict):
            url = str(item.get("url") or "").strip()
        elif isinstance(item, str) and is_external_target(item):
            url = item.strip()
        if url:
            allowed.add(normalize_allow_url(url))
    return {item for item in allowed if item}


def _is_allowed(target: str, allowlist: set[str]) -> bool:
    value = _unwrap_target(target)
    if not value:
        return False
    normalized = normalize_allow_url(value)
    return bool(normalized and normalized in allowlist)


def _is_blocked(target: str, allowlist: set[str]) -> bool:
    return is_external_target(target) and not _is_allowed(target, allowlist)


def _decode_scheme_entities(text: str) -> str:
    decoded = re.sub(
        r"(?i)\b([a-z][a-z0-9+.-]*)"
        r"(?:&#(?:0*58|x0*3a);|&colon;)"
        r"(?=//)",
        r"\1:",
        text,
    )
    return re.sub(
        r"(?i)\b(mailto|tel|sms|javascript|data)"
        r"(?:&#(?:0*58|x0*3a);|&colon;)",
        r"\1:",
        decoded,
    )


def _markdown_destination(contents: str) -> str:
    value = contents.lstrip()
    if not value:
        return ""
    if value.startswith("<"):
        closing = value.find(">", 1)
        return value[1:closing] if closing >= 0 else value[1:]
    destination: list[str] = []
    escaped = False
    for character in value:
        if escaped:
            destination.append(character)
            escaped = False
            continue
        if character == "\\":
            escaped = True
            continue
        if character.isspace():
            break
        destination.append(character)
    return "".join(destination)


def _link_destination_end(body: str, start: int) -> int:
    """Index just past the `)` closing a link destination that starts at `start`; -1 if unclosed."""
    depth = 1
    index = start
    escaped = False
    while index < len(body) and depth:
        character = body[index]
        if escaped:
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        index += 1
    return -1 if depth else index


def _remove_external_inline_links(
    body: str,
    allowlist: set[str],
    protected_destinations: dict[str, str],
) -> str:
    """Unwrap blocked `[label](url)` links to their label.

    Allowed destinations are swapped for opaque tokens so the bare-URL passes that run
    afterwards cannot strip them; the caller restores `protected_destinations`.
    """
    cursor = 0
    while match := _INLINE_LINK_OPENER.search(body, cursor):
        index = _link_destination_end(body, match.end())
        if index < 0:
            cursor = match.end()
            continue
        contents = body[match.end() : index - 1]
        destination = _markdown_destination(contents)
        if not is_external_target(destination):
            cursor = index
            continue
        if _is_allowed(destination, allowlist):
            token = f"\x00destination-{len(protected_destinations)}\x00"
            while token in body or token in protected_destinations:
                token += "\x00"
            protected_destinations[token] = contents
            body = body[: match.end()] + token + body[index - 1 :]
            cursor = match.end() + len(token) + 1
            continue
        label = match.group(1)
        body = body[: match.start()] + label + body[index:]
        cursor = match.start() + len(label)
    return body


def _reference_id(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _remove_external_reference_links(body: str, allowlist: set[str]) -> str:
    external_ids: set[str] = set()

    def remove_definition(match: re.Match[str]) -> str:
        if not _is_blocked(match.group("target"), allowlist):
            return match.group(0)
        external_ids.add(_reference_id(match.group("id")))
        return ""

    body = _REFERENCE_DEFINITION.sub(remove_definition, body)
    if not external_ids:
        return body

    def replace_full_reference(match: re.Match[str]) -> str:
        label = match.group("label")
        reference = match.group("id") or label
        return label if _reference_id(reference) in external_ids else match.group(0)

    body = re.sub(
        r"!?\[(?P<label>[^\]\n]+)\]\[(?P<id>[^\]\n]*)\]",
        replace_full_reference,
        body,
    )

    def replace_short_reference(match: re.Match[str]) -> str:
        label = match.group("label")
        return label if _reference_id(label) in external_ids else match.group(0)

    return re.sub(
        r"(?<!!)\[(?P<label>[^\]\n]+)\](?![\[(])",
        replace_short_reference,
        body,
    )


def _html_tag_has_blocked_target(attributes: str, allowlist: set[str]) -> bool:
    for match in _HTML_URL_ATTRIBUTE.finditer(attributes):
        value = next(
            item
            for item in (match.group("double"), match.group("single"), match.group("bare"))
            if item is not None
        )
        if _is_blocked(value, allowlist):
            return True
    return False


def _remove_external_html_links(body: str, allowlist: set[str]) -> str:
    def replace_anchor(match: re.Match[str]) -> str:
        if _html_tag_has_blocked_target(match.group("attributes"), allowlist):
            return match.group("label")
        return match.group(0)

    body = re.sub(
        r"(?is)<a\b(?P<attributes>[^>]*)>(?P<label>.*?)</a\s*>",
        replace_anchor,
        body,
    )

    def replace_image(match: re.Match[str]) -> str:
        attributes = match.group("attributes")
        if not _html_tag_has_blocked_target(attributes, allowlist):
            return match.group(0)
        alt = re.search(
            r"(?is)\balt\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
            attributes,
        )
        if alt is None:
            return ""
        return html.unescape(next(value for value in alt.groups() if value is not None))

    return re.sub(
        r"(?is)<img\b(?P<attributes>[^>]*)/?>",
        replace_image,
        body,
    )


def remove_external_links(body: str, allowed_urls: Iterable[Any] | None = None) -> str:
    """Strip every external link/URL/domain not in `allowed_urls` (exact, normalized)."""
    allowlist = _normalized_allowlist(allowed_urls)
    body = _decode_scheme_entities(body)
    protected_destinations: dict[str, str] = {}
    body = _remove_external_reference_links(body, allowlist)
    body = _remove_external_inline_links(body, allowlist, protected_destinations)
    body = _remove_external_html_links(body, allowlist)

    def replace_autolink(match: re.Match[str]) -> str:
        target = match.group("target")
        if _EMAIL_AUTOLINK.fullmatch(target) or _is_blocked(target, allowlist):
            return ""
        return match.group(0)

    def keep_or_strip_bare_url(match: re.Match[str]) -> str:
        value = match.group(0)
        stripped = value.rstrip(_BARE_URL_TRAILING_PUNCT)
        if _is_allowed(stripped, allowlist):
            return value
        return value[len(stripped) :]

    body = re.sub(r"<(?P<target>[^<>\s]+)>", replace_autolink, body)
    body = _BARE_EXTERNAL.sub(keep_or_strip_bare_url, body)
    body = _BARE_DOMAIN_PATH.sub(keep_or_strip_bare_url, body)
    body = _BARE_DOMAIN.sub(keep_or_strip_bare_url, body)
    body = _ORPHAN_SCHEME.sub("", body)
    for token, contents in protected_destinations.items():
        body = body.replace(token, contents)
    return body


def remove_body_external_links(body: str, allowed_urls: Iterable[Any] | None = None) -> str:
    """`remove_external_links` for a note body; fenced and inline code stay as written."""
    code: list[str] = []

    def hold(text: str) -> str:
        code.append(text)
        # `{` ends every bare URL/domain match, so a placeholder is never swallowed.
        return f"{{\x00{len(code) - 1}\x00}}"

    lines = body.splitlines(keepends=True)
    held = "".join(
        hold(line.rstrip("\r\n")) + line[len(line.rstrip("\r\n")) :]
        if fenced
        else INLINE_CODE.sub(lambda match: hold(match.group(0)), line)
        for line, fenced in zip(lines, fence_line_mask(lines), strict=True)
    )
    cleaned = remove_external_links(held, allowed_urls)
    return _CODE_PLACEHOLDER.sub(lambda match: code[int(match.group(1))], cleaned)


def contains_external_link(text: str, allowed_urls: Iterable[Any] | None = None) -> bool:
    return remove_external_links(text, allowed_urls) != text


def body_contains_external_link(body: str, allowed_urls: Iterable[Any] | None = None) -> bool:
    return remove_body_external_links(body, allowed_urls) != body


def yaml_value_contains_external_link(value: Any, seen: set[int] | None = None) -> bool:
    """True for URLs with a scheme, `//host` or `www.` links; bare names like `Tony.AI` pass."""
    if isinstance(value, str):
        return bool(_BARE_EXTERNAL.search(_decode_scheme_entities(value)))
    if not isinstance(value, (list, dict)):
        return False
    if seen is None:
        seen = set()
    if id(value) in seen:
        return False
    seen.add(id(value))
    items = value.values() if isinstance(value, dict) else value
    return any(yaml_value_contains_external_link(item, seen) for item in items)
