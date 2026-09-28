from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import ipaddress
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Awaitable, Callable, Iterable, TypeVar
from urllib.parse import urlparse, urlunparse

import httpx

from app.models import Evidence, SearchSource
from app.redaction import register_runtime_secrets


FIRECRAWL_API_ROOT = "https://api.firecrawl.dev/v2"
PUBLIC_PROBE_QUERY = "OpenStreetMap"
MIN_HASH_CHARS = 40
MIN_CORE_CHARS = 80
EXCERPT_LIMIT = 8_000
STALL_LIMIT = 2
TEMP_FAIL_LIMIT = 3
IDENTICAL_PAUSE_LIMIT = 2

T = TypeVar("T")


class FinishRequested(Exception):
    """User asked to stop the active retrieval loop and keep current evidence."""

    def __init__(self, *args: object, in_flight: bool = False) -> None:
        super().__init__(*args or ("finish requested",))
        self.in_flight = in_flight


class FirecrawlError(RuntimeError):
    def __init__(
        self, message: str, *, status_code: int = 0, kind: str = "other", code: str = ""
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind
        self.code = code


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str = ""


def get_firecrawl_api_key() -> str:
    from app.runtime_credentials import runtime_credentials

    return str(runtime_credentials.get_firecrawl_api_key() or "").strip()


def normalize_query(query: str) -> str:
    return re.sub(r"\s+", " ", query).strip().casefold()


def is_public_https_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        parsed.port  # Reject malformed ports along with malformed IPv6 authorities.
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return True
    return bool(address.is_global)


def normalize_url(url: str) -> str:
    """Resource identity: only host case, default HTTPS port and fragment are equivalent."""
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return ""
        host = parsed.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        if parsed.port not in {None, 443}:
            host += f":{parsed.port}"
    except ValueError:
        return ""
    return urlunparse(("https", host, parsed.path or "/", parsed.params, parsed.query, ""))


def url_identity(url: str) -> str:
    """Cache and dedupe key: the normalized HTTPS identity, else the stripped URL."""
    url = url.strip()
    return normalize_url(url) or url


def unique_by_url(items: Iterable[T], url_of: Callable[[T], str] = str) -> list[T]:
    """Keep the first item per URL identity, dropping items without a URL."""
    result: list[T] = []
    seen: set[str] = set()
    for item in items:
        identity = url_identity(url_of(item))
        if identity and identity not in seen:
            seen.add(identity)
            result.append(item)
    return result


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def content_hash(text: str) -> str:
    normalized = normalize_text(text)
    if len(normalized) < MIN_HASH_CHARS:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def core_hash(text: str) -> str:
    compact = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", text).casefold()
    if len(compact) < MIN_CORE_CHARS:
        return ""
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()


def action_key(action: str, query: str = "", url: str = "") -> str:
    if url:
        return f"{action}:{normalize_url(url) or url.strip().casefold()}"
    return f"{action}:{normalize_query(query)}"


_AUTH_MARKERS = (
    "unauthorized", "forbidden", "invalid api", "api key", "额度", "quota", "credit",
    "payment required", "401", "402", "403",
)
_TEMP_MARKERS = (
    "timeout", "timed out", "temporarily", "transport", "网络", "连接", "429", "502", "503", "504",
)


def classify_exception(exc: Exception) -> str:
    """Tool failure kind: auth, temp, invalid or other."""
    if isinstance(exc, FirecrawlError):
        return exc.kind
    if isinstance(exc, ValueError):
        return "invalid"
    # Output truncation is an incomplete model response, same class as a malformed
    # model body ("other" → pause「检索服务失败」). The kind is authoritative so a
    # message that still says「额度」cannot be filed as auth.
    if getattr(exc, "kind", None) == "length":
        return "other"
    message = str(exc).casefold()
    status = getattr(exc, "status_code", None)
    if any(marker in message for marker in _AUTH_MARKERS) or status in {401, 402, 403}:
        return "auth"
    if any(marker in message for marker in _TEMP_MARKERS) or status == 429:
        return "temp"
    if status and int(status) >= 500:
        return "temp"
    return "other"


def excerpt_payload(
    url: str,
    title: str,
    text: str,
    *,
    limit: int = EXCERPT_LIMIT,
) -> dict[str, str]:
    stripped = text.strip()
    clipped = stripped[:limit]
    payload = {"url": url, "title": title, "text": clipped}
    digest = content_hash(clipped)
    if digest:
        payload["hash"] = digest
    if len(stripped) > limit:
        payload["truncated"] = "1"
    return payload


class ResearchLedger:
    def __init__(self, state: dict[str, Any] | None = None) -> None:
        data = state if isinstance(state, dict) else {}
        self.query_cache: dict[str, dict[str, Any]] = _dict_map(data.get("query_cache"))
        self.page_cache: dict[str, dict[str, Any]] = _dict_map(data.get("page_cache"))
        self.seen_hashes: set[str] = set(_string_list(data.get("seen_hashes")))
        self.seen_core_hashes: set[str] = set(_string_list(data.get("seen_core_hashes")))
        self.stall_no_increment = _count(data, "stall_no_increment")
        phase = str(data.get("stall_phase") or "initial")
        self.stall_phase = phase if phase in {"initial", "redirected"} else "initial"
        self.identical_streak = _count(data, "identical_streak")
        self.last_action_key = str(data.get("last_action_key") or "")
        self.temp_fail_streak = _count(data, "temp_fail_streak")
        self.parse_fail_streak = _count(data, "parse_fail_streak")
        self.redirect_asked = bool(data.get("redirect_asked"))
        self.gap = str(data.get("gap") or "")
        self.page_rereads = _count(data, "page_rereads")
        self.page_reread_transient = _count(data, "page_reread_transient")
        passages = data.get("unit_passages")
        self.unit_passages: dict[str, list[str]] = (
            {key: _string_list(value) for key, value in passages.items()}
            if isinstance(passages, dict) else {}
        )
        # Every URL the restored caches actually recorded stays readable.
        self.allowed_urls: set[str] = set()
        for url in [
            *_string_list(data.get("allowed_urls")),
            *(
                str(item.get("url") or "")
                for cached in self.query_cache.values()
                for item in cached.get("items") or []
                if isinstance(item, dict)
            ),
            *(str(page.get("url") or "") for page in self.page_cache.values()),
        ]:
            self.allow_url(url)

    def to_state(self) -> dict[str, Any]:
        return {
            "query_cache": self.query_cache,
            "page_cache": self.page_cache,
            "seen_hashes": sorted(self.seen_hashes),
            "seen_core_hashes": sorted(self.seen_core_hashes),
            "stall_no_increment": self.stall_no_increment,
            "stall_phase": self.stall_phase,
            "identical_streak": self.identical_streak,
            "last_action_key": self.last_action_key,
            "temp_fail_streak": self.temp_fail_streak,
            "parse_fail_streak": self.parse_fail_streak,
            "redirect_asked": self.redirect_asked,
            "gap": self.gap,
            "allowed_urls": sorted(self.allowed_urls),
            "page_rereads": self.page_rereads,
            "page_reread_transient": self.page_reread_transient,
            "unit_passages": self.unit_passages,
        }

    def seed_from_excerpts(self, excerpts: list[dict[str, Any]]) -> None:
        for excerpt in excerpts:
            if not isinstance(excerpt, dict):
                continue
            text = str(excerpt.get("text") or "")
            url = str(excerpt.get("url") or "")
            title = str(excerpt.get("title") or "")
            if text:
                self.register_text(text)
            if url and text:
                self.allow_url(url)
                self.page_cache.setdefault(
                    url_identity(url),
                    {"url": url, "title": title, "text": text[:EXCERPT_LIMIT], "hash": content_hash(text)},
                )

    def seed_from_evidence(self, evidence: Iterable[Evidence]) -> None:
        """Re-admit the pages and source URLs that restored evidence already fetched."""
        for item in evidence:
            self.seed_from_excerpts(list(item.fetched_excerpts or []))
            for source in item.sources:
                self.allow_url(source.url)

    def register_text(self, text: str) -> tuple[str, str]:
        digest = content_hash(text)
        core = core_hash(text)
        if digest:
            self.seen_hashes.add(digest)
        if core:
            self.seen_core_hashes.add(core)
        return digest, core

    def is_reprint(self, text: str) -> bool:
        digest = content_hash(text)
        core = core_hash(text)
        if digest and digest in self.seen_hashes:
            return True
        if core and core in self.seen_core_hashes:
            return True
        return False

    def cached_query(self, query: str) -> dict[str, Any] | None:
        return self.query_cache.get(normalize_query(query))

    def store_query(self, query: str, items: list[dict[str, str]]) -> dict[str, Any]:
        payload = {"query": query, "items": items}
        self.query_cache[normalize_query(query)] = payload
        for item in items:
            self.allow_url(str(item.get("url") or ""))
            snippet = str(item.get("snippet") or "")
            if snippet:
                self.register_text(snippet)
        return payload

    def cached_page(self, url: str) -> dict[str, Any] | None:
        return self.page_cache.get(url_identity(url))

    def store_page(
        self,
        url: str,
        title: str,
        text: str,
        *,
        limit: int = EXCERPT_LIMIT,
    ) -> dict[str, str]:
        payload = excerpt_payload(url, title, text, limit=limit)
        self.page_cache[url_identity(url)] = payload
        self.allow_url(url)
        self.register_text(text)
        return payload

    def allow_url(self, url: str) -> None:
        identity = normalize_url(url)
        if identity:
            self.allowed_urls.add(identity)

    def is_allowed(self, url: str) -> bool:
        identity = normalize_url(url)
        return bool(identity and identity in self.allowed_urls)

    def ground_units(self, unit_ids: list[str], text: str, *, status: str = "read") -> bool:
        """Deduplicate claim-linked passages, independent of URL, status and page templates."""
        # Reading and first locating a citation are separate useful actions. Subsequent
        # status flips share the same citation history, regardless of their label.
        phase = "read" if status == "read" else "citation"
        progressed = False
        for unit_id in unit_ids:
            key = f"{phase}:{unit_id}"
            previous = self.unit_passages.setdefault(key, [])
            for passage in evidence_passages(text):
                if not any(same_evidence_passage(passage, old) for old in previous):
                    previous.append(passage)
                    progressed = True
        return progressed

    def note_action(self, key: str) -> str:
        if key and key == self.last_action_key:
            self.identical_streak += 1
            if self.identical_streak >= IDENTICAL_PAUSE_LIMIT:
                return "pause"
            return "repeat"
        self.last_action_key = key
        self.identical_streak = 0
        return "fresh"

    def forget_action(self) -> None:
        """A failed tool call returned nothing, so retrying it is not a repeat."""
        self.last_action_key = ""
        self.identical_streak = 0

    def note_progress(self, progressed: bool) -> str:
        if progressed:
            self.stall_no_increment = 0
            self.redirect_asked = False
            self.stall_phase = "initial"
            self.gap = ""
            return "ok"
        self.stall_no_increment += 1
        if self.stall_no_increment < STALL_LIMIT:
            return "ok"
        if self.stall_phase == "initial":
            self.redirect_asked = True
            self.stall_phase = "redirected"
            self.stall_no_increment = 0
            return "redirect"
        return "stop"

    def note_temp_fail(self) -> bool:
        self.temp_fail_streak += 1
        return self.temp_fail_streak >= TEMP_FAIL_LIMIT

    def clear_temp_fail(self) -> None:
        self.temp_fail_streak = 0

    def note_parse_fail(self) -> bool:
        self.parse_fail_streak += 1
        return self.parse_fail_streak >= 2

    def clear_parse_fail(self) -> None:
        self.parse_fail_streak = 0

    def reset_pause_streaks(self) -> None:
        self.identical_streak = 0
        self.last_action_key = ""
        self.temp_fail_streak = 0
        self.parse_fail_streak = 0
        self.stall_no_increment = 0
        self.stall_phase = "initial"
        self.redirect_asked = False
        self.gap = ""


_LATIN_KEYWORD = re.compile(r"[A-Za-z][A-Za-z0-9+.#_-]{2,}")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "are",
        "was",
        "were",
        "have",
        "has",
        "not",
        "but",
        "you",
        "your",
        "its",
        "his",
        "her",
        "their",
        "than",
        "then",
        "into",
        "over",
        "about",
        "after",
        "before",
        "because",
        "which",
        "would",
        "could",
        "should",
        "been",
        "being",
        "will",
        "can",
        "may",
        "also",
        "such",
        "only",
        "more",
        "most",
        "other",
        "some",
        "any",
        "all",
    }
)


def extract_keywords(text: str) -> list[str]:
    keywords: list[str] = []
    for match in _LATIN_KEYWORD.findall(text or ""):
        token = match.casefold()
        if token in _STOPWORDS:
            continue
        keywords.append(token)
    for run in _CJK_RUN.findall(text or ""):
        keywords.append(run)
        if len(run) > 2:
            keywords.extend(run[index : index + 2] for index in range(len(run) - 1))
    return list(dict.fromkeys(keywords))


def evidence_passages(text: str) -> list[str]:
    # Compare factual sentences, so a footer/date/template change cannot make a page new.
    return [
        part.strip() for part in re.split(r"[\n。！？!?;；]+|(?<=[a-z])\.\s+", text)
        if len(part.strip()) >= 8
    ]


def same_evidence_passage(left: str, right: str) -> bool:
    def comparable(value: str) -> str:
        value = re.sub(r"(?i)(?:last updated|updated at|published at|更新时间|发布时间)[:：\s].*$", "", value)
        return normalize_text(value)
    a, b = comparable(left), comparable(right)
    # Preserve factual dates/counts and polarity before applying similarity heuristics.
    # Only explicitly labelled page metadata is discarded above.
    numbers = r"[+-]?\d+(?:[.,]\d+)*"
    negation = r"\b(?:not|no|never|without|neither|cannot)\b|n't\b|不|未|无|没有|并非"
    if re.findall(numbers, a) != re.findall(numbers, b):
        return False
    if bool(re.search(negation, a)) != bool(re.search(negation, b)):
        return False
    compact_a, compact_b = re.sub(r"\W+", "", a), re.sub(r"\W+", "", b)
    if compact_a in compact_b or compact_b in compact_a:
        return True
    if SequenceMatcher(None, compact_a, compact_b, autojunk=False).ratio() >= 0.72:
        return True
    def terms(value: str) -> set[str]:
        return {
            token for token in extract_keywords(value)
            if re.search(r"[A-Za-z]", token) or len(token) == 2
        }
    x, y = terms(a), terms(b)
    # Reordered/paraphrased summaries usually retain their substantive terms.
    return bool(x and y and len(x & y) / min(len(x), len(y)) >= 0.65)


def relevant_text(text: str, needles: list[str]) -> bool:
    """Require claim-level overlap within a passage, never one word across a page."""
    for passage in evidence_passages(text):
        blob = normalize_text(passage)
        if len(blob) < 8:
            continue
        compact = re.sub(r"\W+", "", blob)
        for needle in needles:
            original = re.sub(r"\W+", "", normalize_text(needle))
            if len(original) >= 8 and original in compact:
                return True
            tokens = set(extract_keywords(needle))
            latin = {t for t in tokens if re.search(r"[A-Za-z]", t)}
            cjk = {t for t in tokens if re.fullmatch(r"[\u4e00-\u9fff]{2}", t)}
            words = set(_LATIN_KEYWORD.findall(blob))
            if len(latin) >= 2 and len(latin & words) >= max(2, (len(latin) * 2 + 2) // 3):
                return True
            if len(cjk) >= 3 and sum(t in compact for t in cjk) >= max(3, (len(cjk) * 2 + 2) // 3):
                return True
    return False


def finish_requested(control: Any | None) -> bool:
    """`control` is an organizer_research.ResearchControl or None."""
    return control is not None and (control.force_finish or control.finish_requested.is_set())


async def _discard_task(task: asyncio.Future[Any]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def close_or_cancel(awaitable: Awaitable[Any]) -> None:
    if inspect.iscoroutine(awaitable):
        awaitable.close()
        return
    await _discard_task(asyncio.ensure_future(awaitable))


async def await_interruptible(coro: Awaitable[T], control: Any | None) -> T:
    if finish_requested(control):
        in_flight = not inspect.iscoroutine(coro)
        await close_or_cancel(coro)
        raise FinishRequested(in_flight=in_flight)
    task = asyncio.ensure_future(coro)
    if control is None:
        try:
            return await task
        except BaseException:
            await _discard_task(task)
            raise
    watcher = asyncio.create_task(control.finish_requested.wait())
    try:
        done, _pending = await asyncio.wait(
            {task, watcher},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if watcher in done:
            await _discard_task(task)
            raise FinishRequested(in_flight=True)
        return task.result()
    except asyncio.CancelledError:
        watcher.cancel()
        await _discard_task(task)
        raise
    finally:
        if not watcher.done():
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher


async def firecrawl_search(api_key: str, query: str, *, limit: int = 4) -> list[SearchHit]:
    payload = {
        "query": query,
        "limit": max(1, min(int(limit), 100)),
        "sources": ["web"],
    }
    data = await _firecrawl_post("/search", api_key, payload, timeout=60.0)
    rows = _firecrawl_web_results(data)
    results: list[SearchHit] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not is_public_https_url(url):
            continue
        results.append(
            SearchHit(
                title=str(item.get("title") or url).strip(),
                url=url,
                snippet=str(item.get("description") or "").strip()[:2_000],
            )
        )
    return unique_by_url(results, lambda hit: hit.url)


async def firecrawl_scrape(api_key: str, url: str, *, limit: int = EXCERPT_LIMIT) -> dict[str, str]:
    if not is_public_https_url(url):
        raise ValueError("只允许 HTTPS 公网页面")
    data = await _firecrawl_post(
        "/scrape",
        api_key,
        {"url": url, "formats": ["markdown"]},
        timeout=45.0,
    )
    body = data.get("data")
    if not isinstance(body, dict):
        raise FirecrawlError("Firecrawl 页面结果无效", kind="temp")
    markdown = str(body.get("markdown") or "").strip()
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    title = str(metadata.get("title") or "").strip()
    return excerpt_payload(url, title, markdown, limit=limit)


def _page_from_fetcher_result(
    page: dict[str, Any],
    url: str,
    *,
    limit: int = EXCERPT_LIMIT,
) -> dict[str, str]:
    payload = excerpt_payload(
        str(page.get("url") or url),
        str(page.get("title") or ""),
        str(page.get("text") or ""),
        limit=limit,
    )
    if page.get("truncated"):
        payload["truncated"] = "1"
    return payload


async def fetch_local_pages(
    fetcher: Any,
    urls: list[str],
) -> tuple[dict[str, dict[str, str]], dict[str, Exception]]:
    """Read public HTTPS pages with page_fetcher.SafePageFetcher.

    Returns pages and per-page failures, both keyed by URL identity. A site that
    refuses, times out or serves nothing readable fails only its own page.
    """
    unique = unique_by_url(url for url in urls if is_public_https_url(url))
    if not unique:
        return {}, {}
    # fetch_many only returns pages that produced text; retry the rest once each.
    excerpts = await fetcher.fetch_many([SearchSource(title=url, url=url) for url in unique], len(unique))
    pages = {url_identity(excerpt["url"]): _page_from_fetcher_result(excerpt, excerpt["url"]) for excerpt in excerpts}
    failures: dict[str, Exception] = {}
    for url in unique:
        if url_identity(url) in pages:
            continue
        try:
            pages[url_identity(url)] = _page_from_fetcher_result(await fetcher.fetch_page(url), url)
        except (ValueError, httpx.HTTPError, OSError) as exc:
            failures[url_identity(url)] = exc
    return pages, failures


async def refetch_local_page(fetcher: Any, url: str, max_chars: int) -> dict[str, str]:
    """Re-read one page with a larger text budget. Network and HTTP errors propagate."""
    if not is_public_https_url(url):
        return {}
    page = await fetcher.fetch_page(url, max_chars=max_chars)
    if not isinstance(page, dict) or not page.get("text"):
        return {}
    return _page_from_fetcher_result(page, url, limit=max(max_chars, EXCERPT_LIMIT))


def search_hit_item(hit: SearchHit) -> dict[str, str]:
    return {"title": hit.title or hit.url, "url": hit.url, "snippet": hit.snippet}


async def test_search_connection(provider: str) -> dict[str, str | bool]:
    name = str(provider or "").strip().lower()
    if name not in {"bailian", "firecrawl"}:
        return _connection_result(False, str(provider or "").strip(), "不支持的搜索服务")
    if name == "firecrawl":
        return await _probe_firecrawl()
    return await _probe_bailian()


async def _probe_firecrawl() -> dict[str, str | bool]:
    # Only the saved Key, injected over stdin and already registered for redaction.
    key = get_firecrawl_api_key()
    if not key:
        return _connection_result(False, "firecrawl", "未配置 Firecrawl API Key")
    try:
        await firecrawl_search(key, PUBLIC_PROBE_QUERY, limit=1)
    except Exception as exc:
        return _connection_result(False, "firecrawl", _probe_error_message(exc))
    return _connection_result(True, "firecrawl", "Firecrawl 搜索可用")


async def _probe_bailian() -> dict[str, str | bool]:
    from app.dashscope_client import client_from_credentials
    from app.runtime_credentials import runtime_credentials

    dash_key = str(runtime_credentials.get() or "").strip()
    if not dash_key:
        return _connection_result(False, "bailian", "未配置百炼 API Key")
    register_runtime_secrets(dash_key)
    client = client_from_credentials(runtime_credentials)
    try:
        await client.generate(
            [
                {
                    "role": "system",
                    "content": "只确认能否联网搜索给定公开查询。返回短 JSON：{\"ok\":true}。",
                },
                {"role": "user", "content": f"精确查询：{PUBLIC_PROBE_QUERY}"},
            ],
            enable_search=True,
            enable_thinking=False,
            max_tokens=64,
        )
    except Exception as exc:
        return _connection_result(False, "bailian", _probe_error_message(exc))
    return _connection_result(True, "bailian", "百炼联网搜索可用")


_PROBE_ERROR_MESSAGES = {"auth": "认证或额度失败", "temp": "服务暂时不可用", "invalid": "搜索请求无效"}


def _probe_error_message(exc: Exception) -> str:
    return _PROBE_ERROR_MESSAGES.get(classify_exception(exc), "搜索服务调用失败")


def _connection_result(ok: bool, provider: str, message: str) -> dict[str, str | bool]:
    # Messages are fixed Chinese strings; provider errors and keys never reach them.
    return {"ok": ok, "provider": provider, "message": message}


def _firecrawl_web_results(data: dict[str, Any]) -> list[Any]:
    body = data.get("data")
    if not isinstance(body, dict):
        raise FirecrawlError("Firecrawl 搜索结果格式无效", kind="temp")
    rows = body.get("web")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise FirecrawlError("Firecrawl 搜索结果格式无效", kind="temp")
    return rows


async def _firecrawl_post(
    path: str,
    api_key: str,
    payload: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    url = f"{FIRECRAWL_API_ROOT}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.TimeoutException as exc:
        raise FirecrawlError("Firecrawl 请求超时", kind="temp") from exc
    except httpx.TransportError as exc:
        raise FirecrawlError("Firecrawl 网络中断", kind="temp") from exc
    status = response.status_code
    if status in {401, 402, 403}:
        raise FirecrawlError("Firecrawl 认证或额度失败", status_code=status, kind="auth")
    if status == 429 or status >= 500:
        raise FirecrawlError("Firecrawl 暂时不可用", status_code=status, kind="temp")
    if status >= 400:
        raise FirecrawlError("Firecrawl 请求失败", status_code=status, kind="invalid")
    try:
        data = response.json()
    except ValueError as exc:
        raise FirecrawlError("Firecrawl 响应无效", kind="temp") from exc
    if not isinstance(data, dict):
        raise FirecrawlError("Firecrawl 响应无效", kind="temp")
    if data.get("success") is False:
        raise _firecrawl_business_error(data)
    return data


# Codes from Firecrawl's documented HTTP classes and apps/api ErrorCodes.
# Auth matches 401/402/403, temp matches 408/429/5xx, invalid matches 400.
# Auth only holds codes about the key, team or plan, which fail every later
# call too: UNAUTHORIZED/INVALID_API_KEY/INVALID_TOKEN (bad key),
# FORBIDDEN (key or team not allowed), PAYMENT_REQUIRED/INSUFFICIENT_CREDITS
# (quota), SCRAPE_ZDR_VIOLATION_ERROR (the team's zero-data-retention setting
# forbids the requested scrape; we never ask for ZDR, so it comes from the
# account and repeats on every page). SCRAPE_PROMPT_INJECTION_DETECTED judges
# one page's content, not the account, so it is invalid: that action fails.
_FIRECRAWL_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_FIRECRAWL_AUTH_CODES = frozenset({
    "UNAUTHORIZED",
    "INVALID_API_KEY",
    "INVALID_TOKEN",
    "FORBIDDEN",
    "PAYMENT_REQUIRED",
    "INSUFFICIENT_CREDITS",
    "SCRAPE_ZDR_VIOLATION_ERROR",
})
_FIRECRAWL_TEMP_CODES = frozenset({
    "SCRAPE_TIMEOUT",
    "MAP_TIMEOUT",
    "SCRAPE_ALL_ENGINES_FAILED",
    "SCRAPE_SSL_ERROR",
    "SCRAPE_SITE_ERROR",
    "SCRAPE_PROXY_SELECTION_ERROR",
    "SCRAPE_PDF_PREFETCH_FAILED",
    "SCRAPE_DOCUMENT_PREFETCH_FAILED",
    "SCRAPE_DNS_RESOLUTION_ERROR",
    "SCRAPE_PDF_INSUFFICIENT_TIME_ERROR",
    "UNKNOWN_ERROR",
    "RATE_LIMIT",
    "RATE_LIMIT_EXCEEDED",
    "CONCURRENCY_LIMIT",
    "TOO_MANY_REQUESTS",
})
_FIRECRAWL_INVALID_CODES = frozenset({
    "BAD_REQUEST",
    "BAD_REQUEST_INVALID_JSON",
    "SCRAPE_UNSUPPORTED_FILE_ERROR",
    "SCRAPE_ACTION_ERROR",
    "SCRAPE_RACED_REDIRECT_ERROR",
    "SCRAPE_NO_CACHED_DATA",
    "SCRAPE_SITEMAP_ERROR",
    "SCRAPE_PDF_ANTIBOT_ERROR",
    "SCRAPE_DOCUMENT_ANTIBOT_ERROR",
    "CRAWL_DENIAL",
    "SCRAPE_PROMPT_INJECTION_DETECTED",
})


def _firecrawl_error_code(data: dict[str, Any]) -> str:
    for key in ("code", "error"):
        raw = data.get(key)
        if isinstance(raw, str) and _FIRECRAWL_CODE.fullmatch(raw.strip()):
            return raw.strip()
    return ""


def _firecrawl_business_error(data: dict[str, Any]) -> FirecrawlError:
    code = _firecrawl_error_code(data)
    if code in _FIRECRAWL_AUTH_CODES:
        return FirecrawlError("Firecrawl 认证或额度失败", kind="auth", code=code)
    if code in _FIRECRAWL_TEMP_CODES:
        return FirecrawlError("Firecrawl 暂时不可用", kind="temp", code=code)
    if code in _FIRECRAWL_INVALID_CODES:
        return FirecrawlError("Firecrawl 请求失败", kind="invalid", code=code)
    suffix = f"（{code}）" if code else ""
    return FirecrawlError(f"Firecrawl 调用失败{suffix}", kind="other", code=code)


def is_page_scrape_error(exc: BaseException) -> bool:
    """A SCRAPE_* failure about one site; key, plan and service errors are not."""
    return isinstance(exc, FirecrawlError) and exc.code.startswith("SCRAPE_") and exc.kind != "auth"


def _count(data: dict[str, Any], key: str) -> int:
    return max(int(data.get(key) or 0), 0)


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _dict_map(value: object) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for key, item in value.items():
        if isinstance(item, dict):
            result[str(key)] = item
    return result
