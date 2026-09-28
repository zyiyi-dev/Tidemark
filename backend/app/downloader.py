from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from app.async_utils import to_thread_cancellation_safe
from app.browser_downloader import (
    AnonymousChromeDownloader,
    BrowserDownloadError,
    usable_video_title,
)
from app.config import settings
from app.models import VideoMetadata

logger = logging.getLogger(__name__)


class DownloadError(RuntimeError):
    pass


class MediaLimitError(DownloadError):
    """The media is over a product limit; another download method cannot help."""


MAX_MEDIA_BYTES = settings.max_media_bytes
MAX_DURATION_SECONDS = settings.max_video_seconds
MAX_MEDIA_LABEL = f"{MAX_MEDIA_BYTES // (1024 * 1024)} MB"
MAX_DURATION_LABEL = f"{MAX_DURATION_SECONDS // 60} 分钟"
FFPROBE_TIMEOUT_SECONDS = 60
FFMPEG_EXTRACT_TIMEOUT_SECONDS = 1800
FFMPEG_BINARY_DIRECTORIES = (
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)
SOURCE_COMPLETE_MARKER = "source.complete.json"
SOURCE_COMPLETE_MARKER_PARTIAL = f"{SOURCE_COMPLETE_MARKER}.partial"
_SOURCE_MARKER_NAMES = frozenset(
    {SOURCE_COMPLETE_MARKER, SOURCE_COMPLETE_MARKER_PARTIAL}
)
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
    "fresh cookies",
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
    "需要登录",
    "视频不存在",
    "作品已删除",
    "视频时长超过限制",
    "视频体积超过限制",
)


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


class DouyinDownloader:
    def __init__(
        self,
        preferred_method: str = settings.download_method,
        *,
        fallback_enabled: bool = settings.download_fallback_enabled,
    ) -> None:
        self._preference_lock = threading.Lock()
        self._preferred_method = self._validated_method(preferred_method)
        self._fallback_enabled = bool(fallback_enabled)

    @property
    def preferred_method(self) -> str:
        with self._preference_lock:
            return self._preferred_method

    @property
    def fallback_enabled(self) -> bool:
        with self._preference_lock:
            return self._fallback_enabled

    def set_preferred_method(self, method: str) -> None:
        validated = self._validated_method(method)
        with self._preference_lock:
            self._preferred_method = validated

    def set_fallback_enabled(self, enabled: bool) -> None:
        with self._preference_lock:
            self._fallback_enabled = bool(enabled)

    def _preference_snapshot(self) -> tuple[str, bool]:
        with self._preference_lock:
            return self._preferred_method, self._fallback_enabled

    async def download(self, url: str, work_dir: Path) -> tuple[VideoMetadata, Path]:
        preferred_method, fallback_enabled = self._preference_snapshot()
        return await to_thread_cancellation_safe(
            self._download_sync,
            url,
            work_dir,
            preferred_method,
            fallback_enabled,
        )

    def _download_sync(
        self,
        url: str,
        work_dir: Path,
        preferred_method: str,
        fallback_enabled: bool,
    ) -> tuple[VideoMetadata, Path]:
        work_dir.mkdir(parents=True, exist_ok=True)
        cached = self._complete_source_from_marker(work_dir)
        if cached is not None:
            info, downloaded = cached
            return self._extract_audio(url, work_dir, info, downloaded)

        info, downloaded = self._fetch_source_media(
            url, work_dir, preferred_method, fallback_enabled
        )
        info, downloaded = self._finalize_fetched_source(work_dir, info, downloaded)
        return self._extract_audio(url, work_dir, info, downloaded)

    def _fetch_source_media(
        self,
        url: str,
        work_dir: Path,
        preferred_method: str,
        fallback_enabled: bool,
    ) -> tuple[dict, Path]:
        if preferred_method == "yt_dlp":
            try:
                return self._download_with_ytdlp(url, work_dir)
            except Exception as primary_exc:
                if not fallback_enabled or isinstance(primary_exc, MediaLimitError):
                    raise DownloadError(
                        "抖音下载失败：yt-dlp："
                        f"{self._safe_message(primary_exc)}"
                    ) from primary_exc
                self._cleanup_method_artifacts(work_dir, "yt_dlp")
                try:
                    result = self._download_with_browser(url, work_dir)
                except BrowserDownloadError as fallback_exc:
                    raise DownloadError(
                        "抖音下载失败：yt-dlp："
                        f"{self._safe_message(primary_exc)}；后备匿名浏览器：{fallback_exc}"
                    ) from fallback_exc
                self._cleanup_method_artifacts(work_dir, "yt_dlp")
                return result

        try:
            return self._download_with_browser(url, work_dir)
        except BrowserDownloadError as primary_exc:
            if not fallback_enabled:
                raise DownloadError(
                    f"抖音下载失败：匿名浏览器：{primary_exc}"
                ) from primary_exc
            self._cleanup_method_artifacts(work_dir, "browser")
            try:
                result = self._download_with_ytdlp(url, work_dir)
            except ImportError as fallback_exc:
                raise DownloadError(
                    f"抖音下载失败：{primary_exc}；且缺少 yt-dlp 后备下载器"
                ) from fallback_exc
            except Exception as fallback_exc:
                fallback_message = (
                    "yt-dlp 仍要求新的匿名 Cookie"
                    if self._needs_browser_fallback(fallback_exc)
                    else self._safe_message(fallback_exc)
                )
                raise DownloadError(
                    f"抖音下载失败：匿名浏览器：{primary_exc}；"
                    f"后备下载：{fallback_message}"
                ) from fallback_exc
            self._cleanup_method_artifacts(work_dir, "browser")
            return result

    @staticmethod
    def _download_with_browser(url: str, work_dir: Path) -> tuple[dict, Path]:
        metadata, downloaded = AnonymousChromeDownloader(
            max_media_bytes=MAX_MEDIA_BYTES
        ).download(url, work_dir)
        return {
            "webpage_url": metadata.canonical_url,
            "title": metadata.title,
            "description": metadata.description,
            "uploader": metadata.author,
            "upload_date": metadata.published_at,
            "id": metadata.video_id,
        }, downloaded

    def _download_with_ytdlp(self, url: str, work_dir: Path) -> tuple[dict, Path]:
        import yt_dlp

        options = {
            "format": "bestaudio/best",
            "outtmpl": str(work_dir / "source.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "logger": _YTDLP_LOGGER,
            "retries": 0,
            "socket_timeout": 15,
            "max_filesize": MAX_MEDIA_BYTES,
            "match_filter": self._media_match_filter,
        }
        started = time.monotonic()
        for attempt in range(1, YTDLP_NETWORK_ATTEMPTS + 1):
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=True)
                    # A match_filter rejection only skips the download; report the limit instead.
                    rejection = self._media_match_filter(info or {}, incomplete=False)
                    if rejection:
                        raise MediaLimitError(rejection)
                    return info, Path(ydl.prepare_filename(info))
            except Exception as exc:
                if not self._is_transient_ytdlp_error(exc):
                    raise
                remaining = YTDLP_RETRY_BUDGET_SECONDS - (time.monotonic() - started)
                if attempt >= YTDLP_NETWORK_ATTEMPTS or remaining <= 0:
                    raise
                time.sleep(min(float(2 ** (attempt - 1)), remaining))

    def _extract_audio(
        self, url: str, work_dir: Path, info: dict, downloaded: Path
    ) -> tuple[VideoMetadata, Path]:
        downloaded = self._resolve_source_media(work_dir, downloaded)
        self._validate_media_limits(downloaded)
        ffmpeg, ffprobe = self._require_media_tools()
        duration = self._probe_audio_duration(ffprobe, downloaded)
        self._validate_media_limits(downloaded, duration_seconds=duration)
        audio_path = self._transcode_to_mp3(ffmpeg, downloaded, work_dir)
        self._cleanup_source_media(work_dir)
        return self._metadata_from_download(url, info), audio_path

    def _require_media_tools(self) -> tuple[str, str]:
        ffmpeg = self._find_media_tool("ffmpeg")
        if not ffmpeg:
            raise DownloadError("未找到 ffmpeg，请安装 ffmpeg 后重试")
        ffprobe = self._find_media_tool("ffprobe")
        if not ffprobe:
            raise DownloadError("未找到 ffprobe，请安装 ffmpeg 后重试")
        return ffmpeg, ffprobe

    @staticmethod
    def _probe_audio_duration(ffprobe: str, downloaded: Path) -> float:
        try:
            probe = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type:format=duration",
                    "-of",
                    "json",
                    str(downloaded),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=FFPROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise DownloadError(
                f"读取媒体信息超时（超过 {FFPROBE_TIMEOUT_SECONDS} 秒），"
                "视频可能已损坏，请稍后重试或更换视频链接"
            ) from exc
        return DouyinDownloader._duration_with_audio(probe)

    @staticmethod
    def _duration_with_audio(probe: subprocess.CompletedProcess[str]) -> float:
        unreadable = "无法读取媒体信息，文件可能已损坏或格式不受支持"
        if probe.returncode != 0 or not probe.stdout.strip():
            raise DownloadError(unreadable)
        try:
            probe_data = json.loads(probe.stdout)
        except json.JSONDecodeError as exc:
            raise DownloadError(unreadable) from exc
        try:
            duration = float(probe_data.get("format", {}).get("duration") or 0)
            has_audio = any(
                stream.get("codec_type") == "audio" for stream in probe_data.get("streams", [])
            )
        except (ValueError, TypeError) as exc:
            raise DownloadError("无法读取媒体时长") from exc
        if not has_audio:
            raise DownloadError("下载到的媒体没有音轨，可能是浏览器分段视频")
        return duration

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
            raise DownloadError(
                f"音频提取超时（超过 {FFMPEG_EXTRACT_TIMEOUT_SECONDS} 秒），"
                "视频可能已损坏，请稍后重试或更换视频链接"
            ) from exc
        if result.returncode != 0 or not partial_audio_path.exists():
            partial_audio_path.unlink(missing_ok=True)
            raise DownloadError("ffmpeg 音频提取失败")
        partial_audio_path.replace(audio_path)
        return audio_path

    def _metadata_from_download(self, url: str, info: dict) -> VideoMetadata:
        return VideoMetadata(
            source_url=url,
            canonical_url=str(info.get("webpage_url") or url),
            title=self._title_from_info(info),
            description=str(info.get("description") or ""),
            author=str(info.get("uploader") or info.get("creator") or ""),
            published_at=str(info.get("upload_date") or ""),
            video_id=str(info.get("id") or ""),
        )

    @classmethod
    def _finalize_fetched_source(
        cls, work_dir: Path, info: dict, downloaded: Path
    ) -> tuple[dict, Path]:
        try:
            media = cls._resolve_source_media(work_dir, downloaded)
        except DownloadError:
            return info, downloaded
        cls._write_source_complete_marker(work_dir, media, info)
        return info, media

    @classmethod
    def _complete_source_from_marker(cls, work_dir: Path) -> tuple[dict, Path] | None:
        payload = cls._read_source_marker(work_dir / SOURCE_COMPLETE_MARKER)
        if payload is None:
            return None
        media = cls._marked_media_file(work_dir, payload)
        if media is None or not cls._marker_matches_media(media, payload):
            return None
        info = payload.get("info")
        if not isinstance(info, dict):
            info = {}
        return info, media

    @staticmethod
    def _read_source_marker(marker_path: Path) -> dict | None:
        if marker_path.is_symlink() or not marker_path.is_file():
            return None
        try:
            payload = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        return payload

    @staticmethod
    def _marked_media_file(work_dir: Path, payload: dict) -> Path | None:
        filename = str(payload.get("filename") or "")
        if (
            not filename
            or Path(filename).name != filename
            or filename in _SOURCE_MARKER_NAMES
            or not filename.startswith("source.")
        ):
            return None
        media = work_dir / filename
        if media.is_symlink() or not media.is_file():
            return None
        return media

    @classmethod
    def _marker_matches_media(cls, media: Path, payload: dict) -> bool:
        try:
            actual_size = media.stat().st_size
        except OSError:
            return False
        expected_sha = str(payload.get("sha256") or "")
        return (
            payload.get("size") == actual_size
            and bool(expected_sha)
            and cls._sha256_file(media) == expected_sha
        )

    @classmethod
    def _write_source_complete_marker(
        cls, work_dir: Path, media: Path, info: dict
    ) -> None:
        if media.is_symlink() or not media.is_file():
            raise DownloadError("下载完成但未找到媒体文件")
        payload = {
            "filename": media.name,
            "size": media.stat().st_size,
            "sha256": cls._sha256_file(media),
            "info": {
                "webpage_url": info.get("webpage_url"),
                "title": info.get("title"),
                "fulltitle": info.get("fulltitle"),
                "alt_title": info.get("alt_title"),
                "description": info.get("description"),
                "uploader": info.get("uploader"),
                "creator": info.get("creator"),
                "upload_date": info.get("upload_date"),
                "id": info.get("id"),
            },
        }
        partial = work_dir / SOURCE_COMPLETE_MARKER_PARTIAL
        partial.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        partial.replace(work_dir / SOURCE_COMPLETE_MARKER)

    @classmethod
    def _resolve_source_media(cls, work_dir: Path, downloaded: Path | None) -> Path:
        if (
            downloaded is not None
            and not downloaded.is_symlink()
            and downloaded.is_file()
        ):
            return downloaded
        candidates = list(cls._iter_source_media(work_dir))
        if not candidates:
            raise DownloadError("下载完成但未找到媒体文件")
        return max(candidates, key=lambda item: item.stat().st_mtime)

    @staticmethod
    def _iter_source_media(work_dir: Path):
        for path in work_dir.glob("source.*"):
            if path.name in _SOURCE_MARKER_NAMES:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            yield path

    @classmethod
    def _cleanup_source_media(cls, work_dir: Path) -> None:
        cls._unlink_source_files(work_dir, markers=True)

    @classmethod
    def _cleanup_method_artifacts(cls, work_dir: Path, method: str) -> None:
        if method == "browser":
            cls._unlink_source_files(work_dir, prefix="source.browser.")
            return
        cls._unlink_source_files(work_dir, skip_prefix="source.browser.", markers=True)

    @classmethod
    def _unlink_source_files(
        cls,
        work_dir: Path,
        *,
        prefix: str | None = None,
        skip_prefix: str | None = None,
        markers: bool = False,
    ) -> None:
        for path in work_dir.glob("source.*"):
            name = path.name
            if name in _SOURCE_MARKER_NAMES:
                if markers:
                    cls._unlink_regular_file(path)
                continue
            if prefix is not None and not name.startswith(prefix):
                continue
            if skip_prefix is not None and name.startswith(skip_prefix):
                continue
            cls._unlink_regular_file(path)

    @staticmethod
    def _unlink_regular_file(path: Path) -> None:
        try:
            if path.is_symlink() or not path.is_file():
                return
            path.unlink()
        except OSError:
            return

    @staticmethod
    def _sha256_file(path: Path) -> str:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    @staticmethod
    def _title_from_info(info: dict) -> str:
        for key in ("title", "fulltitle", "alt_title", "description"):
            title = usable_video_title(info.get(key))
            if title:
                return title
        return ""

    @staticmethod
    def _validated_method(method: str) -> str:
        if method not in {"browser", "yt_dlp"}:
            raise ValueError("视频下载方式必须是 browser 或 yt_dlp")
        return method

    @staticmethod
    def _validate_media_limits(
        media_path: Path,
        *,
        duration_seconds: float | None = None,
        max_media_bytes: int = MAX_MEDIA_BYTES,
    ) -> None:
        if media_path.stat().st_size > max_media_bytes:
            raise DownloadError(f"视频体积超过限制（最大 {MAX_MEDIA_LABEL}）")
        if duration_seconds is not None and duration_seconds > MAX_DURATION_SECONDS:
            raise DownloadError(f"视频时长超过限制（最大 {MAX_DURATION_LABEL}）")

    @staticmethod
    def _find_media_tool(name: str) -> str | None:
        path = shutil.which(name)
        if path:
            return path
        for directory in FFMPEG_BINARY_DIRECTORIES:
            candidate = directory / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    @staticmethod
    def _media_match_filter(info: dict, *, incomplete: bool) -> str | None:
        # yt-dlp calls match_filter(info_dict, *, incomplete=...). The flag is
        # part of that callback signature; these limits do not depend on it.
        del incomplete
        duration = info.get("duration")
        if duration is not None and float(duration) > MAX_DURATION_SECONDS:
            return f"视频时长超过限制（最大 {MAX_DURATION_LABEL}）"
        estimated_size = info.get("filesize") or info.get("filesize_approx")
        if estimated_size is not None and int(estimated_size) > MAX_MEDIA_BYTES:
            return f"视频体积超过限制（最大 {MAX_MEDIA_LABEL}）"
        return None

    @staticmethod
    def _safe_message(exc: Exception) -> str:
        text = str(exc).replace("\n", " ").strip()
        return text[:240] or exc.__class__.__name__

    @staticmethod
    def _needs_browser_fallback(exc: Exception) -> bool:
        message = str(exc).lower()
        return "fresh cookies" in message and "douyin" in message

    @classmethod
    def _is_unrecoverable_ytdlp_error(cls, exc: Exception) -> bool:
        message = str(exc).lower()
        return any(marker in message for marker in _YTDLP_UNRECOVERABLE_MARKERS)

    @classmethod
    def _is_transient_ytdlp_error(cls, exc: Exception) -> bool:
        if cls._is_unrecoverable_ytdlp_error(exc):
            return False
        if isinstance(exc, (TimeoutError, ConnectionError, BrokenPipeError)):
            return True
        if isinstance(exc, OSError) and exc.errno in _YTDLP_TRANSIENT_ERRNOS:
            return True
        message = str(exc).lower()
        return any(marker in message for marker in _YTDLP_TRANSIENT_MARKERS)
