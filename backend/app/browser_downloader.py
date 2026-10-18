from __future__ import annotations

import base64
import json
import re
import socket
import subprocess
import tempfile
import time
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse
from urllib.request import Request, urlopen

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from app.config import settings
from app.messages import Message, MessageRuntimeError, msg
from app.models import VideoMetadata
from app.security import host_is, is_douyin_public_host


CHROME_PATHS = (
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
)
BLOCKED_PAGE_MARKERS = ("登录后查看", "作品已删除", "视频已删除", "私密作品", "暂无权限", "朋友可见")
CHALLENGE_MARKERS = ("安全验证", "完成验证", "滑块验证", "验证码")
VIDEO_HOST_SUFFIXES = (
    "douyinvod.com",
    "bytevcloud.com",
    "douyin.com",
    "douyinstatic.com",
    "zjcdn.com",
)
VIDEO_ID_RE = re.compile(r"(?:/video/|[?&]modal_id=)(\d+)")
DEFAULT_MAX_MEDIA_BYTES = settings.max_media_bytes
TOO_LARGE = msg("download.too_large", megabytes=DEFAULT_MAX_MEDIA_BYTES // (1024 * 1024))
_GENERIC_TITLES = frozenset({"抖音", "抖音视频", "抖音 - 记录美好生活"})
_GENERIC_TITLE_RE = re.compile(r"在抖音记录美好生活(?:\d{8})?[-–—]抖音")
_PLAY_URL_KEYS = ("play_addr", "play_addr_h264", "download_addr")
_FORWARDED_HEADER_BLOCKLIST = frozenset({"host", "content-length", "range"})
_MEDIA_REQUEST_HEADERS = frozenset({"user-agent", "referer", "accept"})
_PLAYER_ASSET_PREFIX = "/obj/douyin-pc-web/"
_CDP_CONNECTION_ERRORS = (OSError, WebSocketException)


def usable_video_title(value: object) -> str:
    title = _stripped(value)
    compact = re.sub(r"\s+", "", title)
    if title in _GENERIC_TITLES or _GENERIC_TITLE_RE.fullmatch(compact):
        return ""
    return title


def _stripped(value: object) -> str:
    return str(value or "").strip()


class BrowserDownloadError(MessageRuntimeError):
    pass


class _Cdp:
    def __init__(self, websocket_url: str) -> None:
        try:
            self.websocket = connect(websocket_url, open_timeout=5, max_size=2**24)
        except _CDP_CONNECTION_ERRORS as exc:
            raise BrowserDownloadError(msg("browser.chrome_start_failed")) from exc
        self.next_id = 1
        self.events: deque[dict] = deque()

    def close(self) -> None:
        self.websocket.close()

    def command(self, method: str, params: dict | None = None, timeout: float = 8) -> dict:
        command_id = self.next_id
        self.next_id += 1
        try:
            self.websocket.send(
                json.dumps({"id": command_id, "method": method, "params": params or {}})
            )
        except _CDP_CONNECTION_ERRORS as exc:
            raise BrowserDownloadError(msg("browser.failed")) from exc
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                message = json.loads(self.websocket.recv(timeout=max(0.1, deadline - time.monotonic())))
            except TimeoutError as exc:
                raise BrowserDownloadError(msg("browser.command_timeout", method=method)) from exc
            except _CDP_CONNECTION_ERRORS as exc:
                raise BrowserDownloadError(msg("browser.failed")) from exc
            if message.get("id") == command_id:
                if "error" in message:
                    raise BrowserDownloadError(msg("browser.failed"))
                return message.get("result", {})
            if "method" in message:
                self.events.append(message)
        raise BrowserDownloadError(msg("browser.reply_timeout"))

    def receive(self, timeout: float) -> dict | None:
        if self.events:
            return self.events.popleft()
        try:
            return json.loads(self.websocket.recv(timeout=timeout))
        except TimeoutError:
            return None
        except _CDP_CONNECTION_ERRORS as exc:
            raise BrowserDownloadError(msg("browser.failed")) from exc


class _Capture:
    def __init__(self) -> None:
        self.requests: dict[str, dict] = {}
        self.candidate: tuple[str, dict[str, str]] | None = None
        self.api_candidate: tuple[str, dict[str, str]] | None = None
        self.api_metadata: dict[str, str] = {}
        self.json_api_requests: dict[str, str] = {}
        self.response_count = 0
        self.media_count = 0
        self.video_mime_count = 0
        self.trusted_media_count = 0
        self.observed_media_hosts: set[str] = set()
        self.video_element_found = False
        self.candidate_seen_at: float | None = None


class AnonymousChromeDownloader:
    """Resolve Douyin's browser challenge in a new, logged-out Chrome profile."""

    def __init__(self, timeout_seconds: int = 30, max_media_bytes: int = DEFAULT_MAX_MEDIA_BYTES) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_media_bytes = max_media_bytes

    def download(self, url: str, work_dir: Path) -> tuple[VideoMetadata, Path]:
        chrome = next((path for path in CHROME_PATHS if path.exists()), None)
        if not chrome:
            raise BrowserDownloadError(msg("browser.chrome_missing"))

        work_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="tidemark-chrome-") as profile:
            port = self._free_port()
            process = subprocess.Popen(
                [
                    str(chrome),
                    "--headless=new",
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                    "--disable-extensions",
                    "--mute-audio",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                websocket_url = self._new_page(port)
                media_url, request_headers, metadata, source_kind = self._capture(websocket_url, url)
                output = work_dir / f"source.browser.{source_kind}"
                self._save_media(media_url, request_headers, output, self.max_media_bytes)
                return metadata, output
            finally:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)

    def _new_page(self, port: int) -> str:
        endpoint = f"http://127.0.0.1:{port}/json/new?about:blank"
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            websocket_url = self._debugger_websocket_url(endpoint)
            if websocket_url:
                return websocket_url
            time.sleep(0.15)
        raise BrowserDownloadError(msg("browser.chrome_start_failed"))

    @staticmethod
    def _debugger_websocket_url(endpoint: str) -> str | None:
        try:
            request = Request(endpoint, method="PUT")
            with urlopen(request, timeout=1) as response:
                return json.load(response)["webSocketDebuggerUrl"]
        except Exception:
            return None

    def _capture(self, websocket_url: str, url: str) -> tuple[str, dict[str, str], VideoMetadata, str]:
        cdp = _Cdp(websocket_url)
        state = _Capture()
        try:
            self._open_capture_page(cdp, url)
            self._collect_media(cdp, state)
            return self._captured_download(cdp, url, state)
        finally:
            cdp.close()

    @staticmethod
    def _open_capture_page(cdp: _Cdp, url: str) -> None:
        cdp.command("Network.enable")
        cdp.command("Page.enable")
        cdp.command("Runtime.enable")
        cdp.command("Page.navigate", {"url": url}, timeout=20)

    def _collect_media(self, cdp: _Cdp, state: _Capture) -> None:
        deadline = time.monotonic() + self.timeout_seconds
        next_play_attempt = time.monotonic()
        while time.monotonic() < deadline:
            if time.monotonic() >= next_play_attempt:
                state.video_element_found = self._play_video(cdp) or state.video_element_found
                next_play_attempt = time.monotonic() + 0.75
                self._capture_visible_caption(cdp, state)
            event = cdp.receive(timeout=0.25)
            if not event:
                if self._candidate_settled(state):
                    break
                continue
            if self._handle_network_event(cdp, state, event):
                break

    def _capture_visible_caption(self, cdp: _Cdp, state: _Capture) -> None:
        if usable_video_title(state.api_metadata.get("title")):
            return
        try:
            page_now = self._page_metadata(cdp)
        except Exception:
            return
        caption = usable_video_title(page_now.get("caption") or page_now.get("title"))
        if caption:
            state.api_metadata = self._merge_api_metadata(state.api_metadata, {"title": caption})

    def _candidate_settled(self, state: _Capture) -> bool:
        if state.candidate is None or not state.video_element_found or state.candidate_seen_at is None:
            return False
        waited = time.monotonic() - state.candidate_seen_at
        has_title = bool(usable_video_title(state.api_metadata.get("title")))
        return (waited >= 2 and has_title) or waited >= 6

    def _handle_network_event(self, cdp: _Cdp, state: _Capture, event: dict) -> bool:
        method = event.get("method")
        params = event.get("params", {})
        if method == "Network.requestWillBeSent":
            state.requests[params.get("requestId", "")] = params.get("request", {})
            return False
        if method == "Network.responseReceived":
            self._note_response(state, params)
            return False
        if method == "Network.loadingFinished":
            return self._note_body_finished(cdp, state, params)
        return False

    def _note_response(self, state: _Capture, params: dict) -> None:
        state.response_count += 1
        response = params.get("response", {})
        media_url = str(response.get("url") or "")
        mime = str(response.get("mimeType") or "")
        resource_type = str(params.get("type") or "")
        self._remember_aweme_request(state, media_url, mime, params)
        self._record_media_observation(state, media_url, mime, resource_type)
        if self._is_video_response(
            media_url,
            mime,
            int(response.get("status") or 0),
            resource_type,
        ):
            self._remember_video_candidate(state, media_url, params)

    def _remember_aweme_request(
        self, state: _Capture, media_url: str, mime: str, params: dict
    ) -> None:
        request_id = str(params.get("requestId") or "")
        expected_video_id = self._aweme_json_video_id(media_url, mime)
        if expected_video_id:
            state.json_api_requests[request_id] = expected_video_id

    def _record_media_observation(
        self, state: _Capture, media_url: str, mime: str, resource_type: str
    ) -> None:
        state.media_count += int(resource_type == "Media")
        state.video_mime_count += int(mime.startswith("video/"))
        if resource_type == "Media" or mime.startswith("video/"):
            state.observed_media_hosts.add((urlparse(media_url).hostname or "").lower())
        state.trusted_media_count += int(
            self._is_trusted_media_host(media_url)
            and (resource_type == "Media" or mime.startswith("video/"))
        )

    def _remember_video_candidate(self, state: _Capture, media_url: str, params: dict) -> None:
        if state.candidate is not None:
            return
        request_data = state.requests.get(params.get("requestId", ""), {})
        state.candidate = (media_url, self._forwarded_headers(request_data.get("headers", {})))
        state.candidate_seen_at = time.monotonic()

    def _note_body_finished(self, cdp: _Cdp, state: _Capture, params: dict) -> bool:
        request_id = str(params.get("requestId") or "")
        if request_id not in state.json_api_requests:
            return False
        api_url, extracted_metadata = self._extract_api_details(
            cdp, request_id, state.json_api_requests[request_id]
        )
        state.api_metadata = self._merge_api_metadata(state.api_metadata, extracted_metadata)
        if not api_url:
            return False
        request_headers = state.requests.get(request_id, {}).get("headers", {})
        state.api_candidate = (api_url, self._forwarded_headers(request_headers))
        return bool(usable_video_title(state.api_metadata.get("title")))

    def _captured_download(
        self, cdp: _Cdp, url: str, state: _Capture
    ) -> tuple[str, dict[str, str], VideoMetadata, str]:
        page = self._page_metadata(cdp)
        body_text = page.pop("body_text", "")
        self._reject_blocked_page(body_text)
        selected = state.api_candidate or state.candidate
        if not selected:
            raise BrowserDownloadError(self._missing_media_reason(body_text, state))
        return self._download_from_page(url, page, state, selected)

    @staticmethod
    def _reject_blocked_page(body_text: str) -> None:
        if any(marker in body_text for marker in BLOCKED_PAGE_MARKERS):
            raise BrowserDownloadError(msg("douyin.blocked"))

    def _download_from_page(
        self,
        url: str,
        page: dict,
        state: _Capture,
        selected: tuple[str, dict[str, str]],
    ) -> tuple[str, dict[str, str], VideoMetadata, str]:
        canonical_url = str(page.get("url") or url)
        if not self._is_douyin_page(canonical_url):
            raise BrowserDownloadError(msg("douyin.short_link_elsewhere"))
        metadata = self._metadata_from_page(url, canonical_url, page, state)
        return selected[0], selected[1], metadata, "mp4"

    def _metadata_from_page(
        self, url: str, canonical_url: str, page: dict, state: _Capture
    ) -> VideoMetadata:
        video_match = VIDEO_ID_RE.search(canonical_url)
        return VideoMetadata(
            source_url=url,
            canonical_url=canonical_url,
            title=self._capture_title(page, state),
            description=str(page.get("description") or "") or state.api_metadata.get("description", ""),
            author=str(page.get("author") or "") or state.api_metadata.get("author", ""),
            published_at="",
            video_id=video_match.group(1) if video_match else "",
        )

    def _capture_title(self, page: dict, state: _Capture) -> str:
        return (
            self._select_title(
                page.get("caption") or page.get("title"),
                state.api_metadata.get("title"),
            )
            or usable_video_title(page.get("description"))
            or usable_video_title(state.api_metadata.get("description"))
        )

    @staticmethod
    def _missing_media_reason(body_text: str, state: _Capture) -> Message:
        challenge = any(marker in body_text for marker in CHALLENGE_MARKERS)
        hosts = ",".join(sorted(state.observed_media_hosts)) or "-"
        # Capture counters for bug reports; they read the same in either language.
        diagnostics = (
            f"responses={state.response_count} media={state.media_count} "
            f"video_mime={state.video_mime_count} trusted_media={state.trusted_media_count} "
            f"video_element={int(state.video_element_found)} challenge={int(challenge)} hosts={hosts}"
        )
        code = "douyin.media_not_returned" if state.video_element_found else "douyin.no_video_element"
        return msg(code, diagnostics=diagnostics)

    @staticmethod
    def _forwarded_headers(headers: dict) -> dict[str, str]:
        return {
            str(key): str(value)
            for key, value in headers.items()
            if str(key).lower() not in _FORWARDED_HEADER_BLOCKLIST
        }

    @staticmethod
    def _play_video(cdp: _Cdp) -> bool:
        try:
            result = cdp.command(
                "Runtime.evaluate",
                {
                    "expression": "(() => { const v=document.querySelector('video'); if(!v)return false; v.muted=true; v.play().catch(()=>{}); return true; })()",
                    "returnByValue": True,
                },
                timeout=2,
            )
            return bool(result.get("result", {}).get("value"))
        except Exception:
            return False

    @staticmethod
    def _page_metadata(cdp: _Cdp) -> dict:
        expression = """JSON.stringify((() => {
          const text = (el) => (el && (el.content || el.innerText || el.textContent) || '').trim();
          const caption = text(document.querySelector('[data-e2e="video-desc"]'))
            || text(document.querySelector('[data-e2e="browse-video-desc"]'))
            || text(document.querySelector('[data-e2e="aweme-title"]'));
          return {
            url: location.href,
            title: caption || text(document.querySelector('meta[property="og:title"]')) || text(document.querySelector('meta[name="twitter:title"]')) || document.title,
            caption: caption,
            description: text(document.querySelector('meta[property="og:description"]')) || text(document.querySelector('meta[name="twitter:description"]')) || caption,
            author: text(document.querySelector('meta[name="author"]')),
            body_text: (document.body && document.body.innerText || '').slice(0, 5000)
          };
        })())"""
        result = cdp.command(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            timeout=4,
        )
        value = result.get("result", {}).get("value", "{}")
        return json.loads(value)

    @staticmethod
    def _aweme_json_video_id(url: str, mime: str) -> str | None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not is_douyin_public_host(host):
            return None
        if "/aweme/" not in parsed.path or "json" not in mime:
            return None
        video_id = (parse_qs(parsed.query).get("aweme_id") or [""])[0]
        return video_id if video_id.isdigit() else None

    @classmethod
    def _extract_api_details(
        cls, cdp: _Cdp, request_id: str, expected_video_id: str
    ) -> tuple[str | None, dict[str, str]]:
        try:
            result = cdp.command("Network.getResponseBody", {"requestId": request_id}, timeout=4)
            payload = json.loads(cls._response_body_text(result) or "{}")
            aweme = cls._find_target_aweme(payload, expected_video_id)
            if not aweme:
                return None, {}
            return cls._find_play_url(aweme), cls._aweme_fields(aweme)
        except Exception:
            return None, {}

    @staticmethod
    def _response_body_text(result: dict) -> str:
        raw_body = result.get("body") or ""
        if result.get("base64Encoded"):
            raw_body = base64.b64decode(raw_body).decode("utf-8", errors="replace")
        return raw_body

    @staticmethod
    def _aweme_fields(aweme: dict) -> dict[str, str]:
        description = _stripped(aweme.get("desc"))
        share_title = AnonymousChromeDownloader._share_title(aweme)
        preview = _stripped(aweme.get("preview_title"))
        title = description or share_title or preview
        return {
            "title": title,
            "description": description or title,
            "author": AnonymousChromeDownloader._aweme_author(aweme),
        }

    @staticmethod
    def _share_title(aweme: dict) -> str:
        share = aweme.get("share_info")
        if not isinstance(share, dict):
            return ""
        return _stripped(share.get("share_title") or share.get("share_desc"))

    @staticmethod
    def _aweme_author(aweme: dict) -> str:
        author = aweme.get("author")
        if not isinstance(author, dict):
            return ""
        return _stripped(author.get("nickname"))

    @staticmethod
    def _merge_api_metadata(
        current: dict[str, str], extracted: dict[str, str]
    ) -> dict[str, str]:
        merged = dict(current)
        for key, value in extracted.items():
            cleaned = str(value or "").strip()
            if not cleaned:
                continue
            if key == "title":
                usable = usable_video_title(cleaned)
                existing = usable_video_title(merged.get("title", ""))
                if usable and (not existing or len(usable) > len(existing)):
                    merged[key] = usable
                continue
            if not str(merged.get(key) or "").strip():
                merged[key] = cleaned
        return merged

    @staticmethod
    def _select_title(page_title: object, api_title: object) -> str:
        return usable_video_title(api_title) or usable_video_title(page_title)

    @classmethod
    def _find_target_aweme(cls, value: object, expected_video_id: str) -> dict | None:
        if isinstance(value, dict):
            if str(value.get("aweme_id") or "") == expected_video_id:
                return value
            for nested in value.values():
                found = cls._find_target_aweme(nested, expected_video_id)
                if found:
                    return found
        elif isinstance(value, list):
            for nested in value:
                found = cls._find_target_aweme(nested, expected_video_id)
                if found:
                    return found
        return None

    @classmethod
    def _find_play_url(cls, value: object) -> str | None:
        if isinstance(value, dict):
            found = cls._first_trusted_play_url(value)
            if found:
                return found
            for nested in value.values():
                found = cls._find_play_url(nested)
                if found:
                    return found
        elif isinstance(value, list):
            for nested in value:
                found = cls._find_play_url(nested)
                if found:
                    return found
        return None

    @classmethod
    def _first_trusted_play_url(cls, value: dict) -> str | None:
        for key in _PLAY_URL_KEYS:
            address = value.get(key)
            if not isinstance(address, dict):
                continue
            urls = address.get("url_list")
            if not isinstance(urls, list):
                continue
            for item in urls:
                if isinstance(item, str) and cls._is_trusted_https_media(item):
                    return item
        return None

    @staticmethod
    def _save_media(
        media_url: str,
        headers: dict[str, str],
        output: Path,
        max_media_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> None:
        AnonymousChromeDownloader._replace_output_file(output)
        safe_headers = AnonymousChromeDownloader._media_request_headers(headers)
        try:
            with httpx.Client(follow_redirects=False, timeout=45) as client:
                AnonymousChromeDownloader._stream_trusted_media(
                    client, media_url, safe_headers, output, max_media_bytes
                )
        except httpx.HTTPError as exc:
            # A BrowserDownloadError carries a message the downloader can show as is.
            output.unlink(missing_ok=True)
            raise BrowserDownloadError(msg("douyin.media_network_error", error=type(exc).__name__)) from exc
        AnonymousChromeDownloader._require_saved_media(output, max_media_bytes)

    @staticmethod
    def _replace_output_file(output: Path) -> None:
        if output.is_symlink() or output.is_file():
            output.unlink(missing_ok=True)
            return
        if output.exists():
            raise BrowserDownloadError(msg("douyin.media_unwritable"))

    @staticmethod
    def _media_request_headers(headers: dict[str, str]) -> dict[str, str]:
        safe_headers = {
            key: value
            for key, value in headers.items()
            if key.lower() in _MEDIA_REQUEST_HEADERS
        }
        safe_headers["Accept-Encoding"] = "identity"
        return safe_headers

    @staticmethod
    def _stream_trusted_media(
        client: httpx.Client,
        media_url: str,
        headers: dict[str, str],
        output: Path,
        max_media_bytes: int,
    ) -> None:
        current_url = media_url
        for redirect_count in range(4):
            if not AnonymousChromeDownloader._is_trusted_https_media(current_url):
                raise BrowserDownloadError(msg("douyin.media_untrusted_redirect"))
            response = client.send(
                client.build_request("GET", current_url, headers=headers),
                stream=True,
            )
            if response.is_redirect:
                location = response.headers.get("location")
                response.close()
                if not location or redirect_count == 3:
                    raise BrowserDownloadError(msg("douyin.media_redirect_hops"))
                current_url = urljoin(current_url, location)
                continue
            AnonymousChromeDownloader._write_media_body(response, output, max_media_bytes)
            return

    @staticmethod
    def _write_media_body(response: httpx.Response, output: Path, max_media_bytes: int) -> None:
        try:
            if response.status_code >= 400:
                raise BrowserDownloadError(msg("douyin.media_http_error", status=response.status_code))
            content_length = response.headers.get("content-length")
            if content_length and int(content_length) > max_media_bytes:
                raise BrowserDownloadError(TOO_LARGE)
            downloaded_bytes = 0
            try:
                with output.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        downloaded_bytes += len(chunk)
                        if downloaded_bytes > max_media_bytes:
                            raise BrowserDownloadError(TOO_LARGE)
                        handle.write(chunk)
            except BrowserDownloadError:
                output.unlink(missing_ok=True)
                raise
        finally:
            response.close()

    @staticmethod
    def _require_saved_media(output: Path, max_media_bytes: int) -> None:
        if output.is_symlink():
            output.unlink(missing_ok=True)
            raise BrowserDownloadError(msg("douyin.media_invalid"))
        if output.exists() and output.stat().st_size > max_media_bytes:
            output.unlink()
            raise BrowserDownloadError(TOO_LARGE)
        if not output.is_file() or output.stat().st_size < 1024:
            if output.is_file():
                output.unlink(missing_ok=True)
            raise BrowserDownloadError(msg("douyin.media_invalid"))

    @staticmethod
    def _is_video_response(url: str, mime: str, status: int, resource_type: str = "") -> bool:
        looks_like_media = mime.startswith("video/") or resource_type == "Media"
        return (
            urlparse(url).scheme == "https"
            and AnonymousChromeDownloader._is_trusted_media_host(url)
            and not AnonymousChromeDownloader._is_player_asset(url)
            and status in {200, 206}
            and looks_like_media
        )

    @staticmethod
    def _is_player_asset(url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return host_is(host, "douyinstatic.com") and parsed.path.startswith(_PLAYER_ASSET_PREFIX)

    @staticmethod
    def _is_trusted_media_host(url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        return any(host_is(host, suffix) for suffix in VIDEO_HOST_SUFFIXES)

    @staticmethod
    def _is_trusted_https_media(url: str) -> bool:
        return urlparse(url).scheme == "https" and AnonymousChromeDownloader._is_trusted_media_host(url)

    @staticmethod
    def _is_douyin_page(url: str) -> bool:
        return is_douyin_public_host(urlparse(url).hostname)

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])
