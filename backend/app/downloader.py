from __future__ import annotations

import copy
import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import urljoin, urlparse

import httpx

from app import media_tools
from app.async_utils import to_thread_cancellation_safe
from app.browser_downloader import (
    AnonymousChromeDownloader,
    BrowserDownloadError,
    usable_video_title,
)
from app.config import settings
from app.messages import Message, MessageRuntimeError, msg
from app.models import TranscriptionResult, VideoMetadata
from app.security import VideoPlatform, host_is, video_platform_of, video_platform_of_host
from app.subtitles import (
    MAX_SUBTITLE_BYTES,
    SubtitleTrack,
    covers_speech,
    creator_subtitle_track,
    parse_subtitles,
    spoken_language,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


class DownloadError(MessageRuntimeError):
    pass


MAX_MEDIA_BYTES = settings.max_media_bytes
MAX_DURATION_SECONDS = settings.max_video_seconds
TOO_LARGE = msg("download.too_large", megabytes=MAX_MEDIA_BYTES // (1024 * 1024))
TOO_LONG = msg("download.too_long", minutes=MAX_DURATION_SECONDS // 60)
FFPROBE_TIMEOUT_SECONDS = 60
FFMPEG_EXTRACT_TIMEOUT_SECONDS = 1800
# The picture kept for video understanding; the checkpoint store accepts only these.
VIDEO_EXTS = ("mp4", "mkv", "webm", "mov")
# 720p keeps slide and code text legible in a frame. Past 30 minutes 480p keeps
# the file under the media cap.
_VIDEO_HEIGHT = 720
_LONG_VIDEO_HEIGHT = 480
_LONG_VIDEO_SECONDS = 30 * 60
# Matched in full against yt-dlp extractor names, so a channel, a playlist or
# another site's page has no extractor and is refused.
_YTDLP_EXTRACTORS = {
    VideoPlatform.youtube: "youtube",
    VideoPlatform.bilibili: "bilibili",
}
_UNFINISHED_LIVE = frozenset({"is_live", "is_upcoming", "post_live"})
_SHORT_LINK_HOPS = 4
YTDLP_NETWORK_ATTEMPTS = 3
YTDLP_RETRY_BUDGET_SECONDS = 30
_YTDLP_TRANSIENT_MARKERS = (
    "timed out",
    "timeout",
    "temporarily unavailable",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "network is unreachable",
    "name or service not known",
    "temporary failure in name resolution",
    "eof occurred",
    "reset by peer",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "http error 509",
    "http error 520",
    "http error 521",
    "http error 522",
    "http error 523",
    "http error 524",
    "ssl",
)
_YTDLP_TRANSIENT_ERRNOS = frozenset({32, 35, 51, 54, 60, 61})
_YTDLP_UNRECOVERABLE_MARKERS = (
    "sign in",
    "login required",
    "need login",
    "private video",
    "video unavailable",
    "video not found",
    "has been removed",
    "is not available",
    "http error 401",
    "http error 403",
    "http error 404",
    "http error 429",
    "unable to extract",
    "unsupported url",
)
# yt-dlp's English errors, said once in the user's terms. Anything else is
# passed on, trimmed.
# The first match wins: YouTube's age gate also starts "Sign in to confirm".
_YTDLP_MESSAGES = (
    (("confirm your age", "age-restricted", "age restricted"), "download.age_restricted"),
    (("not a bot", "sign in to confirm"), "download.sign_in_required"),
    (("members-only", "join this channel", "premium"), "download.members_only"),
    (("private video",), "download.private"),
    (("unsupported url",), "download.not_single_video"),
    (
        ("video unavailable", "has been removed", "is not available", "video not found", "http error 404"),
        "download.unavailable",
    ),
    (("premieres in", "live event will begin"), "download.live_not_started"),
)
_YTDLP_PREFIX = re.compile(r"^(?:ERROR:\s*)?(?:\[[^\]]+\]\s*[^:\s]+:\s*)?")


class _YtDlpLogger:
    # yt-dlp bypasses quiet/no_warnings when a logger is set; keep their output silent.
    # Only errors reach the redacted application log.
    def debug(self, _message: str) -> None:
        pass

    def warning(self, _message: str) -> None:
        pass

    def error(self, message: str) -> None:
        logger.error(message)


_YTDLP_LOGGER = _YtDlpLogger()


@dataclass(frozen=True)
class DownloadRequest:
    """What the later stages still need from the source."""

    # Audio to recognize, or the creator's subtitles in its place.
    transcript: bool = True
    # The picture, kept for video understanding.
    video: bool = False


@dataclass
class DownloadResult:
    metadata: VideoMetadata
    audio_path: Path | None = None
    video_path: Path | None = None
    # Creator subtitles that replace speech recognition.
    subtitles: TranscriptionResult | None = None
    # The language spoken in the video as a BCP 47 tag, or "" when unknown.
    language: str = ""


@dataclass
class _Fetched:
    info: dict[str, Any]
    media: Path | None
    subtitles: TranscriptionResult | None


@dataclass(frozen=True)
class _MediaProbe:
    duration: float
    has_audio: bool
    has_video: bool


class VideoDownloader:
    """Douyin through an anonymous Chrome, YouTube and Bilibili through yt-dlp."""

    async def download(
        self, url: str, work_dir: Path, request: DownloadRequest = DownloadRequest()
    ) -> DownloadResult:
        return await to_thread_cancellation_safe(self._download_sync, url, work_dir, request)

    def _download_sync(self, url: str, work_dir: Path, request: DownloadRequest) -> DownloadResult:
        platform = video_platform_of(url)
        if platform is None:
            raise DownloadError(msg("download.unsupported_link"))
        work_dir.mkdir(parents=True, exist_ok=True)
        # A missing local tool should fail before the network download.
        tools = self._require_media_tools()
        self._remove_source_files(work_dir)
        try:
            if platform is VideoPlatform.douyin:
                fetched = self._download_with_browser(url, work_dir)
            else:
                fetched = self._download_with_ytdlp(url, platform, work_dir, request, tools[0])
            return self._finish(url, platform, work_dir, request, fetched, tools)
        finally:
            self._remove_source_files(work_dir)

    @staticmethod
    def _require_media_tools() -> tuple[str, str]:
        try:
            return media_tools.require_media_tool("ffmpeg"), media_tools.require_media_tool("ffprobe")
        except media_tools.MediaToolMissing as exc:
            raise DownloadError(exc.message) from exc

    @staticmethod
    def _download_with_browser(url: str, work_dir: Path) -> _Fetched:
        try:
            metadata, downloaded = AnonymousChromeDownloader(
                max_media_bytes=MAX_MEDIA_BYTES
            ).download(url, work_dir)
        except BrowserDownloadError as exc:
            raise DownloadError(
                msg("download.platform_failed", platform=msg("platform.douyin"), reason=exc.message)
            ) from exc
        info = {
            "webpage_url": metadata.canonical_url,
            "title": metadata.title,
            "description": metadata.description,
            "uploader": metadata.author,
            "upload_date": metadata.published_at,
            "id": metadata.video_id,
        }
        return _Fetched(info, downloaded, None)

    def _download_with_ytdlp(
        self,
        url: str,
        platform: VideoPlatform,
        work_dir: Path,
        request: DownloadRequest,
        ffmpeg: str,
    ) -> _Fetched:
        try:
            import yt_dlp
        except ImportError as exc:
            raise DownloadError(msg("download.ytdlp_missing")) from exc
        base = {
            "quiet": True,
            "no_warnings": True,
            "logger": _YTDLP_LOGGER,
            "noplaylist": True,
            "allowed_extractors": [_YTDLP_EXTRACTORS[platform]],
            "retries": 0,
            "socket_timeout": 15,
            "ffmpeg_location": ffmpeg,
            # The default ~/.cache/yt-dlp keeps a player copy per YouTube player
            # version and is never pruned; without it each job fetches the player again.
            "cachedir": False,
        }
        try:
            target = self._ytdlp_target(url, platform)
            info = self._with_network_retries(lambda: self._probe_ytdlp(yt_dlp, base, target))
            self._require_finished_single_video(info)
            rejection = self._media_limit(info)
            if rejection is not None:
                raise DownloadError(rejection)
            duration = self._duration_of(info)
            subtitles = (
                self._creator_subtitles(yt_dlp, base, info, duration) if request.transcript else None
            )
            need_audio = request.transcript and subtitles is None
            media = None
            if need_audio or request.video:
                media = self._with_network_retries(
                    lambda: self._fetch_media(
                        yt_dlp, base, info, work_dir, audio=need_audio, video=request.video, duration=duration
                    )
                )
        except DownloadError:
            raise
        except Exception as exc:
            raise DownloadError(
                msg(
                    "download.platform_failed",
                    platform=msg(f"platform.{platform.value}"),
                    reason=self._ytdlp_message(exc),
                )
            ) from exc
        return _Fetched(info, media, subtitles)

    @staticmethod
    def _probe_ytdlp(yt_dlp: Any, options: dict[str, Any], url: str) -> dict[str, Any]:
        # process=False reads formats and subtitle tracks without choosing any,
        # so the subtitles can decide what to download.
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
        if not isinstance(info, dict):
            raise DownloadError(msg("download.info_unreadable"))
        return info

    @staticmethod
    def _require_finished_single_video(info: dict[str, Any]) -> None:
        if info.get("_type", "video") != "video":
            raise DownloadError(msg("download.not_single_video"))
        if info.get("is_live") or info.get("live_status") in _UNFINISHED_LIVE:
            raise DownloadError(msg("download.live"))

    def _creator_subtitles(
        self, yt_dlp: Any, options: dict[str, Any], info: dict[str, Any], duration: float | None
    ) -> TranscriptionResult | None:
        track = creator_subtitle_track(info)
        if track is None:
            return None
        try:
            text = track.data or self._with_network_retries(
                lambda: self._fetch_subtitle_text(yt_dlp, options, track)
            )
            result = parse_subtitles(text, track.language)
        except Exception as exc:
            # Recognizing the audio still works without the track.
            logger.warning("Creator subtitles unreadable: %s", type(exc).__name__)
            return None
        return result if covers_speech(result, duration) else None

    @staticmethod
    def _fetch_subtitle_text(yt_dlp: Any, options: dict[str, Any], track: SubtitleTrack) -> str:
        with yt_dlp.YoutubeDL(options) as ydl:
            response = ydl.urlopen(track.url)
            try:
                body = response.read(MAX_SUBTITLE_BYTES + 1)
            finally:
                response.close()
        if len(body) > MAX_SUBTITLE_BYTES:
            raise ValueError("subtitle track too large")
        return body.decode("utf-8-sig", errors="replace")

    def _fetch_media(
        self,
        yt_dlp: Any,
        base: dict[str, Any],
        info: dict[str, Any],
        work_dir: Path,
        *,
        audio: bool,
        video: bool,
        duration: float | None,
    ) -> Path:
        self._remove_source_files(work_dir)
        options: dict[str, Any] = {
            **base,
            "format": ("bv+ba/b" if audio else "bv/b") if video else "bestaudio/best",
            "outtmpl": str(work_dir / "source.%(ext)s"),
            "max_filesize": MAX_MEDIA_BYTES,
            "match_filter": self._media_match_filter,
            # Matroska holds any pair of codecs the sites send.
            "merge_output_format": "mkv",
        }
        if video:
            long_video = duration is not None and duration > _LONG_VIDEO_SECONDS
            options["format_sort"] = [f"res:{_LONG_VIDEO_HEIGHT if long_video else _VIDEO_HEIGHT}"]
        with yt_dlp.YoutubeDL(options) as ydl:
            processed = ydl.process_ie_result(copy.deepcopy(info), download=True)
            # A match_filter rejection only skips the download; report the limit instead.
            rejection = self._media_limit(processed or {})
            if rejection is not None:
                raise DownloadError(rejection)
            return Path(ydl.prepare_filename(processed))

    @staticmethod
    def _ytdlp_target(url: str, platform: VideoPlatform) -> str:
        """The page yt-dlp reads. Bilibili's extractor knows only www.bilibili.com."""
        if platform is not VideoPlatform.bilibili:
            return url
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host_is(host, "b23.tv"):
            return VideoDownloader._resolve_bilibili_short_link(url)
        if host == "m.bilibili.com":
            return parsed._replace(scheme="https", netloc="www.bilibili.com").geturl()
        return url

    @staticmethod
    def _resolve_bilibili_short_link(url: str) -> str:
        current = url
        with httpx.Client(follow_redirects=False, timeout=15) as client:
            for _hop in range(_SHORT_LINK_HOPS):
                host = (urlparse(current).hostname or "").lower()
                if not host_is(host, "b23.tv"):
                    if video_platform_of_host(host) is not VideoPlatform.bilibili:
                        raise DownloadError(msg("download.bilibili_short_link_elsewhere"))
                    return VideoDownloader._ytdlp_target(current, VideoPlatform.bilibili)
                response = client.get(current)
                location = response.headers.get("location")
                response.close()
                if not response.is_redirect or not location:
                    raise DownloadError(msg("download.bilibili_short_link_invalid"))
                current = urljoin(current, location)
        raise DownloadError(msg("download.bilibili_short_link_hops"))

    def _finish(
        self,
        url: str,
        platform: VideoPlatform,
        work_dir: Path,
        request: DownloadRequest,
        fetched: _Fetched,
        tools: tuple[str, str],
    ) -> DownloadResult:
        ffmpeg, ffprobe = tools
        need_audio = request.transcript and fetched.subtitles is None
        result = DownloadResult(
            self._metadata(url, platform, fetched.info),
            subtitles=fetched.subtitles,
            language=self._spoken_language(platform, fetched.info),
        )
        self._remove_kept_video(work_dir)
        if not (need_audio or request.video):
            return result
        if fetched.media is None:
            raise DownloadError(msg("download.media_missing"))
        media = self._resolve_source_media(work_dir, fetched.media)
        self._validate_media_limits(media)
        probe = self._probe_media(ffprobe, media)
        self._validate_media_limits(media, duration_seconds=probe.duration)
        if need_audio:
            if not probe.has_audio:
                raise DownloadError(msg("download.no_audio_track"))
            result.audio_path = self._transcode_to_mp3(ffmpeg, media, work_dir)
        if request.video and probe.has_video:
            # Without a picture video understanding records why and the job goes on.
            result.video_path = self._keep_video(media, work_dir)
        return result

    @staticmethod
    def _probe_media(ffprobe: str, media: Path) -> _MediaProbe:
        try:
            probe = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type:stream_disposition=attached_pic:format=duration",
                    "-of",
                    "json",
                    str(media),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=FFPROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise DownloadError(msg("download.probe_timeout", seconds=FFPROBE_TIMEOUT_SECONDS)) from exc
        return VideoDownloader._parse_probe(probe)

    @staticmethod
    def _parse_probe(probe: subprocess.CompletedProcess[str]) -> _MediaProbe:
        unreadable = msg("download.media_unreadable")
        if probe.returncode != 0 or not probe.stdout.strip():
            raise DownloadError(unreadable)
        try:
            probe_data = json.loads(probe.stdout)
        except json.JSONDecodeError as exc:
            raise DownloadError(unreadable) from exc
        try:
            streams = probe_data.get("streams", [])
            return _MediaProbe(
                duration=float(probe_data.get("format", {}).get("duration") or 0),
                has_audio=any(stream.get("codec_type") == "audio" for stream in streams),
                # A cover image is stored as a video stream marked attached_pic.
                has_video=any(
                    stream.get("codec_type") == "video"
                    and not (stream.get("disposition") or {}).get("attached_pic")
                    for stream in streams
                ),
            )
        except (ValueError, TypeError, AttributeError) as exc:
            raise DownloadError(msg("download.duration_unreadable")) from exc

    @staticmethod
    def _transcode_to_mp3(ffmpeg: str, downloaded: Path, work_dir: Path) -> Path:
        audio_path = work_dir / "audio.mp3"
        partial_audio_path = work_dir / "audio.partial.mp3"
        partial_audio_path.unlink(missing_ok=True)
        command = [
            ffmpeg,
            "-y",
            "-i",
            str(downloaded),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-codec:a",
            "libmp3lame",
            "-b:a",
            "64k",
            str(partial_audio_path),
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=FFMPEG_EXTRACT_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            partial_audio_path.unlink(missing_ok=True)
            raise DownloadError(msg("download.extract_timeout", seconds=FFMPEG_EXTRACT_TIMEOUT_SECONDS)) from exc
        if result.returncode != 0 or not partial_audio_path.exists():
            partial_audio_path.unlink(missing_ok=True)
            raise DownloadError(msg("download.extract_failed"))
        partial_audio_path.replace(audio_path)
        return audio_path

    @staticmethod
    def _keep_video(media: Path, work_dir: Path) -> Path | None:
        ext = media.suffix.lstrip(".").lower()
        if ext not in VIDEO_EXTS:
            return None
        kept = work_dir / f"video.{ext}"
        media.replace(kept)
        return kept

    @staticmethod
    def _remove_kept_video(work_dir: Path) -> None:
        for path in work_dir.glob("video.*"):
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)

    def _metadata(self, url: str, platform: VideoPlatform, info: dict[str, Any]) -> VideoMetadata:
        video_id = str(info.get("id") or "")
        # Douyin IDs stay bare as they always were; the other platforms' IDs
        # are namespaced so two sites never claim each other's videos.
        if video_id and platform is not VideoPlatform.douyin:
            video_id = f"{platform.value}:{video_id}"
        return VideoMetadata(
            source_url=url,
            canonical_url=str(info.get("webpage_url") or url),
            title=self._title_from_info(info),
            description=str(info.get("description") or ""),
            author=str(info.get("uploader") or info.get("channel") or info.get("creator") or ""),
            published_at=str(info.get("upload_date") or ""),
            video_id=video_id,
        )

    @staticmethod
    def _spoken_language(platform: VideoPlatform, info: dict[str, Any]) -> str:
        # YouTube says what is spoken; Douyin and Bilibili videos are Chinese
        # unless the extractor says otherwise.
        language = spoken_language(info)
        return language or ("" if platform is VideoPlatform.youtube else "zh")

    @staticmethod
    def _resolve_source_media(work_dir: Path, downloaded: Path) -> Path:
        if not downloaded.is_symlink() and downloaded.is_file():
            return downloaded
        # yt-dlp can save under a different extension than it predicted.
        candidates = [
            path for path in work_dir.glob("source.*") if not path.is_symlink() and path.is_file()
        ]
        if not candidates:
            raise DownloadError(msg("download.media_missing"))
        return max(candidates, key=lambda item: item.stat().st_mtime)

    @staticmethod
    def _remove_source_files(work_dir: Path) -> None:
        for path in work_dir.glob("source.*"):
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)

    @staticmethod
    def _title_from_info(info: dict) -> str:
        for key in ("title", "fulltitle", "alt_title", "description"):
            title = usable_video_title(info.get(key))
            if title:
                return title
        return ""

    @staticmethod
    def _duration_of(info: dict[str, Any]) -> float | None:
        try:
            duration = float(info.get("duration"))
        except (TypeError, ValueError):
            return None
        return duration if duration > 0 else None

    @staticmethod
    def _validate_media_limits(media_path: Path, *, duration_seconds: float | None = None) -> None:
        if media_path.stat().st_size > MAX_MEDIA_BYTES:
            raise DownloadError(TOO_LARGE)
        if duration_seconds is not None and duration_seconds > MAX_DURATION_SECONDS:
            raise DownloadError(TOO_LONG)

    @staticmethod
    def _media_limit(info: dict) -> Message | None:
        duration = info.get("duration")
        if duration is not None and float(duration) > MAX_DURATION_SECONDS:
            return TOO_LONG
        estimated_size = info.get("filesize") or info.get("filesize_approx")
        if estimated_size is not None and int(estimated_size) > MAX_MEDIA_BYTES:
            return TOO_LARGE
        return None

    @staticmethod
    def _media_match_filter(info: dict, *, incomplete: bool) -> str | None:
        # yt-dlp calls match_filter(info_dict, *, incomplete=...). The flag is
        # part of that callback signature; these limits do not depend on it.
        del incomplete
        limit = VideoDownloader._media_limit(info)
        return limit.code if limit is not None else None

    def _with_network_retries(self, action: Callable[[], _T]) -> _T:
        started = time.monotonic()
        for attempt in range(1, YTDLP_NETWORK_ATTEMPTS + 1):
            try:
                return action()
            except Exception as exc:
                if isinstance(exc, DownloadError) or not self._is_transient_ytdlp_error(exc):
                    raise
                remaining = YTDLP_RETRY_BUDGET_SECONDS - (time.monotonic() - started)
                if attempt >= YTDLP_NETWORK_ATTEMPTS or remaining <= 0:
                    raise
                time.sleep(min(float(2 ** (attempt - 1)), remaining))
        raise AssertionError("unreachable")

    @staticmethod
    def _ytdlp_message(exc: Exception) -> Message | str:
        """A known yt-dlp error in the user's terms, or yt-dlp's own trimmed text."""
        text = str(exc).replace("\n", " ").strip()
        lowered = text.lower()
        for markers, code in _YTDLP_MESSAGES:
            if any(marker in lowered for marker in markers):
                return msg(code)
        trimmed = _YTDLP_PREFIX.sub("", text, count=1).strip()
        return trimmed[:240] or exc.__class__.__name__

    @staticmethod
    def _is_transient_ytdlp_error(exc: Exception) -> bool:
        message = str(exc).lower()
        if any(marker in message for marker in _YTDLP_UNRECOVERABLE_MARKERS):
            return False
        if isinstance(exc, (TimeoutError, ConnectionError)):
            return True
        if isinstance(exc, OSError) and exc.errno in _YTDLP_TRANSIENT_ERRNOS:
            return True
        return any(marker in message for marker in _YTDLP_TRANSIENT_MARKERS)
