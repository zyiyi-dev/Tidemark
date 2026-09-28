from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import main
from app.browser_downloader import BrowserDownloadError
from app.config import (
    _download_fallback_enabled_from_environment,
    _download_method_from_environment,
)
from app.downloader import DownloadError, DouyinDownloader
from app.models import VideoMetadata
from app.runtime_credentials import RuntimeCredentialStore
from tests.fakes import bootstrap_payload as _bootstrap_payload, restore_bootstrap_env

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
    "TIDEMARK_DOWNLOAD_FALLBACK_ENABLED",
    "TIDEMARK_NOTE_EVIDENCE_ENABLED",
)


class ForbiddenBrowser:
    def __init__(self, **_kwargs) -> None:
        raise AssertionError("关闭后备时不得启动匿名 Chrome")

    def download(self, url: str, _work_dir: Path):
        raise AssertionError("关闭后备时不得启动匿名 Chrome")


def _stub_audio_result(url: str, work_dir: Path, info: dict, _downloaded: Path):
    return VideoMetadata(
        source_url=url,
        canonical_url=str(info["webpage_url"]),
        video_id=str(info["id"]),
    ), work_dir / "audio.mp3"


def test_ytdlp_is_the_default_download_method() -> None:
    assert DouyinDownloader().preferred_method == "yt_dlp"
    assert DouyinDownloader().fallback_enabled is True


def test_ytdlp_title_falls_back_past_generic_branding() -> None:
    title_from = DouyinDownloader._title_from_info
    assert title_from({"title": "作品原始标题"}) == "作品原始标题"
    assert title_from({"title": "抖音视频", "fulltitle": "校招薪资谈判要点"}) == "校招薪资谈判要点"
    assert title_from(
        {
            "title": "在抖音记录美好生活20260810 - 抖音",
            "description": "分享标题也能当作品文案",
        }
    ) == "分享标题也能当作品文案"
    assert title_from({"title": "抖音", "description": ""}) == ""


@pytest.mark.parametrize(
    ("preferred", "first", "second", "first_error"),
    [
        ("browser", "browser", "yt_dlp", BrowserDownloadError("browser failed")),
        ("yt_dlp", "yt_dlp", "browser", RuntimeError("yt-dlp failed")),
    ],
)
def test_preferred_downloader_falls_back_to_the_other_method(
    tmp_path: Path,
    monkeypatch,
    preferred: str,
    first: str,
    second: str,
    first_error: Exception,
) -> None:
    downloader = DouyinDownloader(preferred, fallback_enabled=True)
    calls: list[str] = []
    media = tmp_path / "source.mp4"

    def browser(_url: str, _work_dir: Path):
        calls.append("browser")
        if first == "browser":
            raise first_error
        return {"webpage_url": "https://browser", "id": "browser"}, media

    def yt_dlp(_url: str, _work_dir: Path):
        calls.append("yt_dlp")
        if first == "yt_dlp":
            raise first_error
        return {"webpage_url": "https://yt-dlp", "id": "yt_dlp"}, media

    monkeypatch.setattr(downloader, "_download_with_browser", browser)
    monkeypatch.setattr(downloader, "_download_with_ytdlp", yt_dlp)
    monkeypatch.setattr(downloader, "_extract_audio", _stub_audio_result)

    metadata, _ = downloader._download_sync("https://v.douyin.com/a", tmp_path, preferred, True)

    assert calls == [first, second]
    assert metadata.video_id == second


def test_preferred_downloader_does_not_call_fallback_after_success(
    tmp_path: Path, monkeypatch
) -> None:
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)
    media = tmp_path / "source.mp4"
    monkeypatch.setattr(
        downloader,
        "_download_with_ytdlp",
        lambda _url, _work_dir: ({"webpage_url": "https://yt-dlp", "id": "yt_dlp"}, media),
    )
    monkeypatch.setattr(
        downloader,
        "_download_with_browser",
        lambda _url, _work_dir: (_ for _ in ()).throw(
            AssertionError("首选成功后不应调用后备下载器")
        ),
    )
    monkeypatch.setattr(downloader, "_extract_audio", _stub_audio_result)

    metadata, _ = downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)

    assert metadata.video_id == "yt_dlp"


@pytest.mark.asyncio
async def test_runtime_change_only_affects_downloads_started_after_change(
    tmp_path: Path, monkeypatch
) -> None:
    downloader = DouyinDownloader("browser")
    first_started = threading.Event()
    release_first = threading.Event()
    observed: list[str] = []

    def download_sync(url: str, work_dir: Path, method: str, _fallback_enabled: bool):
        observed.append(method)
        if len(observed) == 1:
            first_started.set()
            assert release_first.wait(timeout=3)
        return VideoMetadata(url, url, video_id=method), work_dir / "audio.mp3"

    monkeypatch.setattr(downloader, "_download_sync", download_sync)
    first = asyncio.create_task(downloader.download("https://v.douyin.com/first", tmp_path))
    assert await asyncio.to_thread(first_started.wait, 1)

    downloader.set_preferred_method("yt_dlp")
    release_first.set()
    first_metadata, _ = await first
    second_metadata, _ = await downloader.download(
        "https://v.douyin.com/second", tmp_path
    )

    assert first_metadata.video_id == "browser"
    assert second_metadata.video_id == "yt_dlp"
    assert observed == ["browser", "yt_dlp"]


def test_environment_download_method_is_strictly_validated(monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_DOWNLOAD_METHOD", "Browser")

    with pytest.raises(ValueError, match="browser 或 yt_dlp"):
        _download_method_from_environment()


def test_environment_download_fallback_is_validated(monkeypatch) -> None:
    monkeypatch.delenv("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED", raising=False)
    assert _download_fallback_enabled_from_environment() is True

    monkeypatch.setenv("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED", "0")
    assert _download_fallback_enabled_from_environment() is False

    monkeypatch.setenv("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED", "1")
    assert _download_fallback_enabled_from_environment() is True

    monkeypatch.setenv("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED", "maybe")
    with pytest.raises(ValueError, match="必须是 1 或 0"):
        _download_fallback_enabled_from_environment()


def test_fallback_disabled_ytdlp_failure_never_starts_browser(
    tmp_path: Path, monkeypatch
) -> None:
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=False)

    monkeypatch.setattr("app.downloader.AnonymousChromeDownloader", ForbiddenBrowser)
    monkeypatch.setattr(
        downloader,
        "_download_with_ytdlp",
        lambda _url, _work_dir: (_ for _ in ()).throw(RuntimeError("yt-dlp failed")),
    )

    with pytest.raises(DownloadError, match="yt-dlp") as caught:
        downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", False)
    assert "后备" not in str(caught.value)
    assert "匿名浏览器" not in str(caught.value)


def test_fallback_disabled_browser_failure_never_imports_ytdlp(
    tmp_path: Path, monkeypatch
) -> None:
    downloader = DouyinDownloader("browser", fallback_enabled=False)
    imported = {"yt_dlp": False}
    real_import = __import__

    def tracking_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "yt_dlp" or name.startswith("yt_dlp."):
            imported["yt_dlp"] = True
        return real_import(name, globals, locals, fromlist, level)

    class ForbiddenYtdlp:
        def __init__(self, *_args, **_kwargs) -> None:
            raise AssertionError("关闭后备时不得导入或调用 yt-dlp")

    monkeypatch.setattr("builtins.__import__", tracking_import)
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=ForbiddenYtdlp))
    monkeypatch.setattr(
        downloader,
        "_download_with_browser",
        lambda _url, _work_dir: (_ for _ in ()).throw(
            BrowserDownloadError("browser failed")
        ),
    )

    with pytest.raises(DownloadError, match="匿名浏览器") as caught:
        downloader._download_sync("https://v.douyin.com/a", tmp_path, "browser", False)
    assert "后备" not in str(caught.value)
    assert "yt-dlp" not in str(caught.value)
    assert imported["yt_dlp"] is False


def test_fallback_enabled_combined_error_is_preserved(
    tmp_path: Path, monkeypatch
) -> None:
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)
    monkeypatch.setattr(
        downloader,
        "_download_with_ytdlp",
        lambda _url, _work_dir: (_ for _ in ()).throw(RuntimeError("yt-dlp failed")),
    )
    monkeypatch.setattr(
        downloader,
        "_download_with_browser",
        lambda _url, _work_dir: (_ for _ in ()).throw(
            BrowserDownloadError("browser failed")
        ),
    )

    with pytest.raises(DownloadError, match="后备匿名浏览器") as caught:
        downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)
    assert "yt-dlp failed" in str(caught.value)
    assert "browser failed" in str(caught.value)


@pytest.mark.asyncio
async def test_runtime_fallback_change_only_affects_downloads_started_after_change(
    tmp_path: Path, monkeypatch
) -> None:
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)
    first_started = threading.Event()
    release_first = threading.Event()
    observed: list[bool] = []

    def download_sync(url: str, work_dir: Path, _method: str, enabled: bool):
        observed.append(enabled)
        if len(observed) == 1:
            first_started.set()
            assert release_first.wait(timeout=3)
        return VideoMetadata(url, url, video_id=str(enabled)), work_dir / "audio.mp3"

    monkeypatch.setattr(downloader, "_download_sync", download_sync)
    first = asyncio.create_task(downloader.download("https://v.douyin.com/first", tmp_path))
    assert await asyncio.to_thread(first_started.wait, 1)

    downloader.set_fallback_enabled(False)
    release_first.set()
    first_metadata, _ = await first
    second_metadata, _ = await downloader.download(
        "https://v.douyin.com/second", tmp_path
    )

    assert first_metadata.video_id == "True"
    assert second_metadata.video_id == "False"
    assert observed == [True, False]


def _track_bootstrap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    restore_bootstrap_env(monkeypatch, _BOOTSTRAP_ENV_KEYS)


def _bootstrap_download_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **overrides: object
) -> None:
    import run as launcher

    monkeypatch.setattr(
        "app.runtime_credentials.runtime_credentials", RuntimeCredentialStore()
    )
    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(_bootstrap_payload(tmp_path, **overrides)))
    launcher._bootstrap_from_parent()


def test_bootstrap_download_fallback_false_is_applied(
    monkeypatch, tmp_path: Path
) -> None:
    _bootstrap_download_fallback(
        monkeypatch, tmp_path, download_fallback_enabled=False
    )
    assert os.environ.get("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED") == "0"


def test_bootstrap_download_fallback_rejects_non_bool(
    monkeypatch, tmp_path: Path
) -> None:
    import run as launcher

    monkeypatch.setattr(
        "app.runtime_credentials.runtime_credentials", RuntimeCredentialStore()
    )
    _track_bootstrap_env(monkeypatch)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(_bootstrap_payload(tmp_path, download_fallback_enabled="false")),
    )
    with pytest.raises(SystemExit, match="启动配置无效"):
        launcher._bootstrap_from_parent()


def test_download_method_api_updates_status_and_rejects_unknown_value(monkeypatch) -> None:
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    original_method = main.manager.downloader.preferred_method
    original_fallback = main.manager.downloader.fallback_enabled

    async def verify() -> None:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            updated = await client.post(
                "/api/settings/download-method",
                json={"download_method": "yt_dlp", "download_fallback_enabled": True},
            )
            assert updated.status_code == 200
            assert updated.json() == {
                "download_method": "yt_dlp",
                "download_fallback_enabled": True,
            }
            status = (await client.get("/api/settings/status")).json()
            assert status["download_method"] == "yt_dlp"
            assert status["download_fallback_enabled"] is True

            fallback_off = await client.post(
                "/api/settings/download-method",
                json={"download_fallback_enabled": False},
            )
            assert fallback_off.status_code == 200
            assert fallback_off.json() == {
                "download_method": "yt_dlp",
                "download_fallback_enabled": False,
            }
            assert (await client.get("/api/settings/status")).json()[
                "download_fallback_enabled"
            ] is False

            invalid = await client.post(
                "/api/settings/download-method", json={"download_method": "unknown"}
            )
            assert invalid.status_code == 422

            empty = await client.post("/api/settings/download-method", json={})
            assert empty.status_code == 422

    try:
        asyncio.run(verify())
    finally:
        main.manager.downloader.set_preferred_method(original_method)
        main.manager.downloader.set_fallback_enabled(original_fallback)


def _fake_ytdlp(
    tmp_path: Path,
    *,
    fail_times: int = 0,
    error: Exception | None = None,
):
    state = {"calls": 0}

    class FakeYoutubeDL:
        def __init__(self, _options) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url: str, download: bool = True):
            state["calls"] += 1
            if state["calls"] <= fail_times:
                raise error if error is not None else TimeoutError(
                    "The read operation timed out"
                )
            return {"id": "yt_dlp", "webpage_url": "https://yt-dlp", "ext": "mp4"}

        def prepare_filename(self, _info: dict) -> str:
            media = tmp_path / "source.mp4"
            media.write_bytes(b"x" * 2048)
            return str(media)

    return FakeYoutubeDL, state


def test_ytdlp_errors_use_redacted_logging_without_changing_user_message(
    tmp_path: Path, monkeypatch, capfd
) -> None:
    import yt_dlp

    from run import _RedactingLogFilter

    private_path = "/Users/example/private/video.mp4"
    error_message = f"ERROR: [Douyin] cannot write {private_path}"
    real_youtube_dl = yt_dlp.YoutubeDL

    class OfflineYoutubeDL(real_youtube_dl):
        def extract_info(self, _url: str, download: bool = True):
            self.to_screen("hidden progress")
            self.report_warning("hidden warning")
            self.report_error(f"[Douyin] cannot write {private_path}")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", OfflineYoutubeDL)
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.addFilter(logging.Filter("app.downloader"))
    handler.addFilter(_RedactingLogFilter())
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        with pytest.raises(DownloadError) as caught:
            DouyinDownloader("yt_dlp", fallback_enabled=False)._fetch_source_media(
                "https://v.douyin.com/a", tmp_path, "yt_dlp", False
            )
    finally:
        root_logger.removeHandler(handler)

    assert str(caught.value) == f"抖音下载失败：yt-dlp：{error_message}"
    captured = capfd.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert output.getvalue() == (
        "ERROR app.downloader ERROR: [Douyin] cannot write "
        "<home>/private/video.mp4\n"
    )


def test_transient_ytdlp_error_retries_then_succeeds_without_browser(
    tmp_path: Path, monkeypatch
) -> None:
    FakeYoutubeDL, state = _fake_ytdlp(tmp_path, fail_times=2)
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr("app.downloader.time.sleep", lambda _seconds: None)
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)
    monkeypatch.setattr(
        downloader,
        "_download_with_browser",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("瞬时错误重试成功后不应启动浏览器")
        ),
    )
    monkeypatch.setattr(downloader, "_extract_audio", _stub_audio_result)

    metadata, _ = downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)

    assert state["calls"] == 3
    assert metadata.video_id == "yt_dlp"
    assert (tmp_path / "source.complete.json").is_file()


def test_unrecoverable_ytdlp_error_does_not_retry_before_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    FakeYoutubeDL, state = _fake_ytdlp(
        tmp_path,
        fail_times=9,
        error=RuntimeError("ERROR: [Douyin] 123: Video unavailable"),
    )
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr("app.downloader.time.sleep", lambda _seconds: None)
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)
    media = tmp_path / "source.browser.mp4"
    media.write_bytes(b"x" * 2048)

    def browser(_url: str, _work_dir: Path):
        return {"webpage_url": "https://browser", "id": "browser"}, media

    monkeypatch.setattr(downloader, "_download_with_browser", browser)
    monkeypatch.setattr(downloader, "_extract_audio", _stub_audio_result)

    metadata, _ = downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)

    assert state["calls"] == 1
    assert metadata.video_id == "browser"


def test_fallback_disabled_transient_ytdlp_retries_never_starts_browser(
    tmp_path: Path, monkeypatch
) -> None:
    FakeYoutubeDL, state = _fake_ytdlp(
        tmp_path, fail_times=9, error=TimeoutError("The read operation timed out")
    )
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr("app.downloader.time.sleep", lambda _seconds: None)

    monkeypatch.setattr("app.downloader.AnonymousChromeDownloader", ForbiddenBrowser)
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=False)

    with pytest.raises(DownloadError, match="yt-dlp") as caught:
        downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", False)
    assert "后备" not in str(caught.value)
    assert state["calls"] == 3


def test_fallback_success_cleans_failed_method_residue(
    tmp_path: Path, monkeypatch
) -> None:
    leftover = tmp_path / "source.mp4"
    leftover.write_bytes(b"ytdlp-partial")
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)

    def ytdlp(_url: str, work_dir: Path):
        (work_dir / "source.mp4").write_bytes(b"ytdlp-partial")
        raise RuntimeError("yt-dlp failed")

    def browser(_url: str, work_dir: Path):
        media = work_dir / "source.browser.mp4"
        media.write_bytes(b"x" * 2048)
        return {"webpage_url": "https://browser", "id": "browser"}, media

    monkeypatch.setattr(downloader, "_download_with_ytdlp", ytdlp)
    monkeypatch.setattr(downloader, "_download_with_browser", browser)
    monkeypatch.setattr(downloader, "_extract_audio", _stub_audio_result)

    metadata, _ = downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)

    assert metadata.video_id == "browser"
    assert not leftover.exists()
    assert (tmp_path / "source.browser.mp4").is_file()
