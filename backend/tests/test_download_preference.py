from __future__ import annotations

import asyncio
import io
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
from tests.fakes import bootstrap_payload, restore_bootstrap_env

URL = "https://v.douyin.com/a"


@pytest.fixture(autouse=True)
def media_tools(monkeypatch) -> None:
    monkeypatch.setattr(DouyinDownloader, "_find_media_tool", staticmethod(lambda name: name))


def _stub_audio_result(url: str, work_dir: Path, info: dict, _downloaded: Path, _tools):
    return VideoMetadata(url, str(info["webpage_url"]), video_id=str(info["id"])), work_dir / "audio.mp3"


def _raise(exc: BaseException):
    def fail(*_args, **_kwargs):
        raise exc

    return fail


def _downloader(monkeypatch, preferred: str, fallback: bool, *, browser=None, yt_dlp=None) -> DouyinDownloader:
    downloader = DouyinDownloader(preferred, fallback_enabled=fallback)
    monkeypatch.setattr(downloader, "_download_with_browser", browser or _raise(AssertionError("不得启动匿名浏览器")))
    monkeypatch.setattr(downloader, "_download_with_ytdlp", yt_dlp or _raise(AssertionError("不得调用 yt-dlp")))
    monkeypatch.setattr(downloader, "_extract_audio", _stub_audio_result)
    return downloader


def test_ytdlp_is_the_default_download_method() -> None:
    assert DouyinDownloader().preferred_method == "yt_dlp"
    assert DouyinDownloader().fallback_enabled is True


def test_ytdlp_title_falls_back_past_generic_branding() -> None:
    title_from = DouyinDownloader._title_from_info
    assert title_from({"title": "作品原始标题"}) == "作品原始标题"
    assert title_from({"title": "抖音视频", "fulltitle": "校招薪资谈判要点"}) == "校招薪资谈判要点"
    assert title_from(
        {"title": "在抖音记录美好生活20260810 - 抖音", "description": "分享标题也能当作品文案"}
    ) == "分享标题也能当作品文案"
    assert title_from({"title": "抖音", "description": ""}) == ""


@pytest.mark.parametrize(
    ("preferred", "first_error"),
    [("browser", BrowserDownloadError("browser failed")), ("yt_dlp", RuntimeError("yt-dlp failed"))],
)
def test_preferred_downloader_falls_back_to_the_other_method(
    tmp_path: Path, monkeypatch, preferred: str, first_error: Exception
) -> None:
    calls: list[str] = []

    def method(name: str):
        def download(_url: str, work_dir: Path):
            calls.append(name)
            if name == preferred:
                (work_dir / f"source.{name}.part").write_bytes(b"partial")
                raise first_error
            assert not any(work_dir.glob("source.*")), "后备前必须清掉首选方式的残留"
            return {"webpage_url": f"https://{name}", "id": name}, work_dir / "source.mp4"

        return download

    downloader = _downloader(monkeypatch, preferred, True, browser=method("browser"), yt_dlp=method("yt_dlp"))
    metadata, _ = downloader._download_sync(URL, tmp_path, preferred, True)

    second = "yt_dlp" if preferred == "browser" else "browser"
    assert calls == [preferred, second]
    assert metadata.video_id == second


def test_preferred_downloader_does_not_call_fallback_after_success(tmp_path: Path, monkeypatch) -> None:
    downloader = _downloader(
        monkeypatch, "yt_dlp", True,
        yt_dlp=lambda _url, _work: ({"webpage_url": "https://yt-dlp", "id": "yt_dlp"}, tmp_path / "source.mp4"),
    )
    metadata, _ = downloader._download_sync(URL, tmp_path, "yt_dlp", True)
    assert metadata.video_id == "yt_dlp"


def test_fallback_disabled_browser_failure_never_calls_ytdlp(tmp_path: Path, monkeypatch) -> None:
    downloader = _downloader(monkeypatch, "browser", False, browser=_raise(BrowserDownloadError("browser failed")))

    with pytest.raises(DownloadError, match="匿名浏览器") as caught:
        downloader._download_sync(URL, tmp_path, "browser", False)
    assert "后备" not in str(caught.value) and "yt-dlp" not in str(caught.value)


def test_fallback_enabled_combined_error_is_preserved(tmp_path: Path, monkeypatch) -> None:
    downloader = _downloader(
        monkeypatch, "yt_dlp", True,
        yt_dlp=_raise(RuntimeError("yt-dlp failed")), browser=_raise(BrowserDownloadError("browser failed")),
    )

    with pytest.raises(DownloadError, match="后备匿名浏览器") as caught:
        downloader._download_sync(URL, tmp_path, "yt_dlp", True)
    assert "yt-dlp failed" in str(caught.value)
    assert "browser failed" in str(caught.value)


@pytest.mark.asyncio
async def test_runtime_changes_only_affect_downloads_started_after_change(tmp_path: Path, monkeypatch) -> None:
    downloader = DouyinDownloader("browser", fallback_enabled=True)
    first_started, release_first = threading.Event(), threading.Event()
    observed: list[tuple[str, bool]] = []

    def download_sync(url: str, work_dir: Path, method: str, fallback: bool):
        observed.append((method, fallback))
        if len(observed) == 1:
            first_started.set()
            assert release_first.wait(timeout=3)
        return VideoMetadata(url, url), work_dir / "audio.mp3"

    monkeypatch.setattr(downloader, "_download_sync", download_sync)
    first = asyncio.create_task(downloader.download("https://v.douyin.com/first", tmp_path))
    assert await asyncio.to_thread(first_started.wait, 1)
    downloader.set_preferred_method("yt_dlp")
    downloader.set_fallback_enabled(False)
    release_first.set()
    await first
    await downloader.download("https://v.douyin.com/second", tmp_path)

    assert observed == [("browser", True), ("yt_dlp", False)]
    with pytest.raises(ValueError, match="browser 或 yt_dlp"):
        downloader.set_preferred_method("Browser")


def test_environment_download_settings_are_strictly_validated(monkeypatch) -> None:
    monkeypatch.setenv("TIDEMARK_DOWNLOAD_METHOD", "Browser")
    with pytest.raises(ValueError, match="browser 或 yt_dlp"):
        _download_method_from_environment()

    monkeypatch.delenv("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED", raising=False)
    assert _download_fallback_enabled_from_environment() is True
    for raw, expected in (("0", False), ("1", True)):
        monkeypatch.setenv("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED", raw)
        assert _download_fallback_enabled_from_environment() is expected
    monkeypatch.setenv("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED", "maybe")
    with pytest.raises(ValueError, match="必须是 1 或 0"):
        _download_fallback_enabled_from_environment()


def test_bootstrap_download_fallback_false_is_applied(monkeypatch, tmp_path: Path) -> None:
    import run as launcher

    monkeypatch.setattr("app.runtime_credentials.runtime_credentials", RuntimeCredentialStore())
    restore_bootstrap_env(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(bootstrap_payload(tmp_path, download_fallback_enabled=False)))
    launcher._bootstrap_from_parent()
    assert os.environ.get("TIDEMARK_DOWNLOAD_FALLBACK_ENABLED") == "0"


def test_download_method_api_updates_status_and_rejects_unknown_value(monkeypatch) -> None:
    monkeypatch.setattr(main.DouyinDownloader, "_find_media_tool", lambda _name: None)
    monkeypatch.setattr(main, "CHROME_PATHS", ())
    monkeypatch.setattr(main.manager, "downloader", DouyinDownloader("browser", fallback_enabled=True))

    async def verify() -> None:
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            updated = await client.post(
                "/api/settings/download-method",
                json={"download_method": "yt_dlp", "download_fallback_enabled": True},
            )
            assert updated.json() == {"download_method": "yt_dlp", "download_fallback_enabled": True}
            fallback_off = await client.post(
                "/api/settings/download-method", json={"download_fallback_enabled": False}
            )
            assert fallback_off.json() == {"download_method": "yt_dlp", "download_fallback_enabled": False}
            status = (await client.get("/api/settings/status")).json()
            assert (status["download_method"], status["download_fallback_enabled"]) == ("yt_dlp", False)
            for payload in ({"download_method": "unknown"}, {}):
                assert (await client.post("/api/settings/download-method", json=payload)).status_code == 422

    asyncio.run(verify())


def _fake_ytdlp(tmp_path: Path, *, fail_times: int, error: Exception):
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
                raise error
            return {"id": "yt_dlp", "webpage_url": "https://yt-dlp", "ext": "mp4"}

        def prepare_filename(self, _info: dict) -> str:
            return str(tmp_path / "source.mp4")

    return FakeYoutubeDL, state


def test_ytdlp_errors_use_redacted_logging_without_changing_user_message(
    tmp_path: Path, monkeypatch, capfd
) -> None:
    import yt_dlp

    from run import _RedactingLogFilter

    private_path = "/Users/example/private/video.mp4"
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
            DouyinDownloader("yt_dlp", fallback_enabled=False)._fetch_source_media(URL, tmp_path, "yt_dlp", False)
    finally:
        root_logger.removeHandler(handler)

    assert str(caught.value) == f"抖音下载失败：yt-dlp：ERROR: [Douyin] cannot write {private_path}"
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")
    assert output.getvalue() == "ERROR app.downloader ERROR: [Douyin] cannot write <home>/private/video.mp4\n"


@pytest.mark.parametrize(
    ("fail_times", "error", "fallback", "expected_calls"),
    [
        (2, TimeoutError("The read operation timed out"), True, 3),
        (9, TimeoutError("The read operation timed out"), False, 3),
        (9, RuntimeError("ERROR: [Douyin] 123: Video unavailable"), True, 1),
    ],
)
def test_ytdlp_retries_only_transient_errors(
    tmp_path: Path, monkeypatch, fail_times: int, error: Exception, fallback: bool, expected_calls: int
) -> None:
    FakeYoutubeDL, state = _fake_ytdlp(tmp_path, fail_times=fail_times, error=error)
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr("app.downloader.time.sleep", lambda _seconds: None)
    browser = lambda _url, _work: ({"webpage_url": "https://browser", "id": "browser"}, tmp_path / "source.mp4")
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=fallback)
    monkeypatch.setattr(downloader, "_download_with_browser", browser if fallback else _raise(AssertionError("关闭后备")))
    monkeypatch.setattr(downloader, "_extract_audio", _stub_audio_result)

    if fail_times < expected_calls:
        assert downloader._download_sync(URL, tmp_path, "yt_dlp", fallback)[0].video_id == "yt_dlp"
    elif fallback:
        assert downloader._download_sync(URL, tmp_path, "yt_dlp", fallback)[0].video_id == "browser"
    else:
        with pytest.raises(DownloadError, match="yt-dlp") as caught:
            downloader._download_sync(URL, tmp_path, "yt_dlp", fallback)
        assert "后备" not in str(caught.value)
    assert state["calls"] == expected_calls
