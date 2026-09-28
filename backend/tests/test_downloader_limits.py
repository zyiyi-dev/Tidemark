import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.browser_downloader import AnonymousChromeDownloader, BrowserDownloadError
from app.downloader import (
    SOURCE_COMPLETE_MARKER,
    DownloadError,
    DouyinDownloader,
    MAX_DURATION_SECONDS,
    MAX_MEDIA_BYTES,
)
from app.models import VideoMetadata
from tests.fakes import anonymous_chrome


def test_downloaded_media_size_limit(tmp_path: Path) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x" * 8)
    with pytest.raises(DownloadError, match="体积超过限制"):
        DouyinDownloader._validate_media_limits(media, duration_seconds=1, max_media_bytes=7)


def test_downloaded_media_duration_limit(tmp_path: Path) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x")
    with pytest.raises(DownloadError, match="时长超过限制"):
        DouyinDownloader._validate_media_limits(media, duration_seconds=MAX_DURATION_SECONDS + 1)


def test_extractor_metadata_is_rejected_before_download() -> None:
    check = DouyinDownloader._media_match_filter
    assert "时长超过限制" in check({"duration": MAX_DURATION_SECONDS + 1}, incomplete=False)
    assert "体积超过限制" in check({"filesize": MAX_MEDIA_BYTES + 1}, incomplete=False)
    assert check({"duration": 60, "filesize": 1024}, incomplete=False) is None


def test_media_tool_uses_macos_homebrew_path_when_launcher_path_is_limited(
    tmp_path: Path, monkeypatch
) -> None:
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("", encoding="utf-8")
    ffmpeg.chmod(0o755)
    monkeypatch.setattr("app.downloader.FFMPEG_BINARY_DIRECTORIES", (tmp_path,))
    monkeypatch.setattr("app.downloader.shutil.which", lambda _name: None)

    assert DouyinDownloader._find_media_tool("ffmpeg") == str(ffmpeg)


def test_media_tool_prefers_path_over_macos_fallback(monkeypatch) -> None:
    monkeypatch.setattr("app.downloader.shutil.which", lambda _name: "/custom/bin/ffmpeg")

    assert DouyinDownloader._find_media_tool("ffmpeg") == "/custom/bin/ffmpeg"


class _MediaClient:
    def __init__(self, response) -> None:
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def build_request(self, *_args, **_kwargs):
        return object()

    def send(self, *_args, **_kwargs):
        return self.response


def test_browser_streaming_stops_before_exceeding_size(tmp_path: Path, monkeypatch) -> None:
    class Response:
        is_redirect = False
        status_code = 200
        headers = {"content-length": str(MAX_MEDIA_BYTES + 1)}

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.browser_downloader.httpx.Client", lambda **_kwargs: _MediaClient(Response()))
    with pytest.raises(BrowserDownloadError, match="体积超过限制"):
        AnonymousChromeDownloader._save_media(
            "https://v3.douyinvod.com/video/test", {}, tmp_path / "source.mp4"
        )


def test_browser_media_network_error_becomes_browser_error_and_drops_partial_file(
    tmp_path: Path, monkeypatch
) -> None:
    class Response:
        is_redirect = False
        status_code = 200
        headers: dict[str, str] = {}

        def iter_bytes(self):
            yield b"x" * 4096
            raise httpx.ReadTimeout("The read operation timed out")

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.browser_downloader.httpx.Client", lambda **_kwargs: _MediaClient(Response()))
    output = tmp_path / "source.mp4"
    with pytest.raises(BrowserDownloadError, match="ReadTimeout"):
        AnonymousChromeDownloader._save_media("https://v3.douyinvod.com/video/test", {}, output)
    assert not output.exists()


@pytest.mark.parametrize("fallback_enabled", [False, True])
@pytest.mark.parametrize(
    ("info", "message"),
    [({"duration": MAX_DURATION_SECONDS + 1}, "时长超过限制"), ({"filesize": MAX_MEDIA_BYTES + 1}, "体积超过限制")],
)
def test_ytdlp_filter_rejection_reports_the_limit_without_fallback(
    tmp_path: Path, monkeypatch, info: dict, message: str, fallback_enabled: bool
) -> None:
    class FilteredYoutubeDL:
        def __init__(self, _options) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url: str, download: bool = True):
            return {"id": "123", "ext": "mp4", **info}  # match_filter skipped the download

        def prepare_filename(self, _info: dict) -> str:
            return str(tmp_path / "source.mp4")

    def forbidden_browser(_url: str, _work_dir: Path):
        raise AssertionError("产品限额已拒绝时不得启动浏览器后备")

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FilteredYoutubeDL))
    downloader = DouyinDownloader()
    monkeypatch.setattr(downloader, "_download_with_browser", forbidden_browser)
    with pytest.raises(DownloadError, match=message):
        downloader._download_sync(
            "https://v.douyin.com/a", tmp_path, "yt_dlp", fallback_enabled
        )


@pytest.mark.parametrize(
    "probe",
    [
        subprocess.CompletedProcess(["ffprobe"], 1, stdout="", stderr="Invalid data"),
        subprocess.CompletedProcess(["ffprobe"], 0, stdout="", stderr=""),
        subprocess.CompletedProcess(["ffprobe"], 0, stdout="not-json", stderr=""),
    ],
)
def test_ffprobe_failure_is_not_reported_as_missing_audio(probe) -> None:
    with pytest.raises(
        DownloadError, match="无法读取媒体信息，文件可能已损坏或格式不受支持"
    ) as caught:
        DouyinDownloader._duration_with_audio(probe)
    assert "没有音轨" not in str(caught.value)


def test_media_without_audio_stream_keeps_missing_track_message() -> None:
    probe = subprocess.CompletedProcess(
        ["ffprobe"],
        0,
        stdout=json.dumps(
            {"format": {"duration": "4"}, "streams": [{"codec_type": "video"}]}
        ),
        stderr="",
    )
    with pytest.raises(
        DownloadError, match="下载到的媒体没有音轨，可能是浏览器分段视频"
    ) as caught:
        DouyinDownloader._duration_with_audio(probe)
    assert str(caught.value) == "下载到的媒体没有音轨，可能是浏览器分段视频"


def test_ffprobe_timeout_raises_download_error(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x" * 2048)

    def fake_run(_command, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["ffprobe"], timeout=60)

    monkeypatch.setattr("app.downloader.AnonymousChromeDownloader", anonymous_chrome(media))
    monkeypatch.setattr(DouyinDownloader, "_find_media_tool", staticmethod(lambda name: name))
    monkeypatch.setattr("app.downloader.subprocess.run", fake_run)

    with pytest.raises(DownloadError, match="超时"):
        DouyinDownloader()._download_sync("https://v.douyin.com/a", tmp_path, "browser", True)


def test_ffmpeg_timeout_cleans_partial_and_raises_download_error(
    tmp_path: Path, monkeypatch
) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x" * 2048)

    def fake_run(command, **_kwargs):
        if "ffprobe" in str(command[0]):
            return SimpleNamespace(
                returncode=0,
                stdout='{"format":{"duration":"10"},"streams":[{"codec_type":"audio"}]}',
            )
        Path(command[-1]).write_bytes(b"partial")
        raise subprocess.TimeoutExpired(cmd=command, timeout=1800)

    monkeypatch.setattr("app.downloader.AnonymousChromeDownloader", anonymous_chrome(media))
    monkeypatch.setattr(DouyinDownloader, "_find_media_tool", staticmethod(lambda name: name))
    monkeypatch.setattr("app.downloader.subprocess.run", fake_run)

    with pytest.raises(DownloadError, match="超时"):
        DouyinDownloader()._download_sync("https://v.douyin.com/a", tmp_path, "browser", True)
    assert not (tmp_path / "audio.partial.mp3").exists()
    assert media.is_file()
    assert (tmp_path / SOURCE_COMPLETE_MARKER).is_file()


def test_media_subprocess_calls_receive_timeouts(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x" * 2048)

    timeouts: list = []

    def fake_run(command, **_kwargs):
        timeouts.append(_kwargs.get("timeout"))
        if "ffprobe" in str(command[0]):
            return SimpleNamespace(
                returncode=0,
                stdout='{"format":{"duration":"10"},"streams":[{"codec_type":"audio"}]}',
            )
        Path(command[-1]).write_bytes(b"audio")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr("app.downloader.AnonymousChromeDownloader", anonymous_chrome(media))
    monkeypatch.setattr(DouyinDownloader, "_find_media_tool", staticmethod(lambda name: name))
    monkeypatch.setattr("app.downloader.subprocess.run", fake_run)

    metadata, audio = DouyinDownloader()._download_sync(
        "https://v.douyin.com/a", tmp_path, "browser", True
    )
    assert metadata.video_id == "123"
    assert audio.read_bytes() == b"audio"
    assert len(timeouts) == 2
    probe_timeout, extract_timeout = timeouts
    assert probe_timeout and probe_timeout > 0
    assert extract_timeout and extract_timeout > 0
    assert probe_timeout < extract_timeout
    assert not media.exists()
    assert not (tmp_path / SOURCE_COMPLETE_MARKER).exists()
    assert not any(tmp_path.glob("source.*"))


def _fake_ffmpeg_run(fail_extract_times: int = 0):
    state = {"extract": 0}

    def fake_run(command, **_kwargs):
        if "ffprobe" in str(command[0]):
            return SimpleNamespace(
                returncode=0,
                stdout='{"format":{"duration":"10"},"streams":[{"codec_type":"audio"}]}',
            )
        state["extract"] += 1
        if state["extract"] <= fail_extract_times:
            Path(command[-1]).write_bytes(b"partial")
            raise subprocess.TimeoutExpired(cmd=command, timeout=1800)
        Path(command[-1]).write_bytes(b"audio")
        return SimpleNamespace(returncode=0, stdout="")

    return fake_run, state


def test_extract_interrupt_retry_skips_network_download(
    tmp_path: Path, monkeypatch
) -> None:
    media = tmp_path / "source.mp4"
    network_calls: list[str] = []

    def ytdlp(_url: str, work_dir: Path):
        network_calls.append("yt_dlp")
        target = work_dir / "source.mp4"
        target.write_bytes(b"x" * 2048)
        return {"webpage_url": "https://yt-dlp", "id": "yt_dlp", "title": "t"}, target

    fake_run, _state = _fake_ffmpeg_run(fail_extract_times=1)
    monkeypatch.setattr(DouyinDownloader, "_find_media_tool", staticmethod(lambda name: name))
    monkeypatch.setattr("app.downloader.subprocess.run", fake_run)
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)
    monkeypatch.setattr(downloader, "_download_with_ytdlp", ytdlp)
    monkeypatch.setattr(
        downloader,
        "_download_with_browser",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("提取中断后不应启动浏览器")
        ),
    )

    with pytest.raises(DownloadError, match="超时"):
        downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)
    assert network_calls == ["yt_dlp"]
    assert media.is_file()
    assert (tmp_path / SOURCE_COMPLETE_MARKER).is_file()

    metadata, audio = downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)
    assert network_calls == ["yt_dlp"]
    assert metadata.video_id == "yt_dlp"
    assert audio.read_bytes() == b"audio"
    assert not media.exists()
    assert not (tmp_path / SOURCE_COMPLETE_MARKER).exists()


def test_inconsistent_source_marker_redownloads(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x" * 2048)
    DouyinDownloader._write_source_complete_marker(
        tmp_path,
        media,
        {"id": "old", "webpage_url": "https://old", "title": "old"},
    )
    media.write_bytes(b"y" * 2048)
    network_calls: list[str] = []

    def ytdlp(_url: str, work_dir: Path):
        network_calls.append("yt_dlp")
        target = work_dir / "source.mp4"
        target.write_bytes(b"z" * 2048)
        return {"webpage_url": "https://new", "id": "new"}, target

    downloader = DouyinDownloader("yt_dlp", fallback_enabled=False)
    monkeypatch.setattr(downloader, "_download_with_ytdlp", ytdlp)
    monkeypatch.setattr(
        downloader,
        "_download_with_browser",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("标记不一致时关闭后备不得启动浏览器")
        ),
    )
    monkeypatch.setattr(
        downloader,
        "_extract_audio",
        lambda url, work_dir, info, downloaded: (
            VideoMetadata(url, str(info["webpage_url"]), video_id=str(info["id"])),
            work_dir / "audio.mp3",
        ),
    )

    metadata, _ = downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", False)
    assert network_calls == ["yt_dlp"]
    assert metadata.video_id == "new"
    marker = json.loads((tmp_path / SOURCE_COMPLETE_MARKER).read_text(encoding="utf-8"))
    assert marker["sha256"] == DouyinDownloader._sha256_file(media)


def test_iter_source_media_skips_symlinks_and_marker(tmp_path: Path) -> None:
    regular = tmp_path / "source.mp4"
    regular.write_bytes(b"abc")
    target = tmp_path / "outside.bin"
    target.write_bytes(b"link-target")
    linked = tmp_path / "source.webm"
    linked.symlink_to(target)
    (tmp_path / SOURCE_COMPLETE_MARKER).write_text("{}", encoding="utf-8")
    names = {path.name for path in DouyinDownloader._iter_source_media(tmp_path)}
    assert names == {"source.mp4"}
