import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.browser_downloader import AnonymousChromeDownloader, BrowserDownloadError
from app.downloader import DownloadError, DouyinDownloader, MAX_DURATION_SECONDS, MAX_MEDIA_BYTES
from tests.fakes import anonymous_chrome


def test_downloaded_media_size_and_duration_limits(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x" * 8)
    with pytest.raises(DownloadError, match="时长超过限制"):
        DouyinDownloader._validate_media_limits(media, duration_seconds=MAX_DURATION_SECONDS + 1)
    monkeypatch.setattr("app.downloader.MAX_MEDIA_BYTES", 7)
    with pytest.raises(DownloadError, match="体积超过限制"):
        DouyinDownloader._validate_media_limits(media, duration_seconds=1)


def test_extractor_metadata_is_rejected_before_download() -> None:
    check = DouyinDownloader._media_match_filter
    assert "时长超过限制" in check({"duration": MAX_DURATION_SECONDS + 1}, incomplete=False)
    assert "体积超过限制" in check({"filesize": MAX_MEDIA_BYTES + 1}, incomplete=False)
    assert check({"duration": 60, "filesize": 1024}, incomplete=False) is None


def test_media_tool_prefers_path_then_macos_homebrew(tmp_path: Path, monkeypatch) -> None:
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("", encoding="utf-8")
    ffmpeg.chmod(0o755)
    monkeypatch.setattr("app.downloader.FFMPEG_BINARY_DIRECTORIES", (tmp_path,))
    monkeypatch.setattr("app.downloader.shutil.which", lambda _name: "/custom/bin/ffmpeg")
    assert DouyinDownloader._find_media_tool("ffmpeg") == "/custom/bin/ffmpeg"

    monkeypatch.setattr("app.downloader.shutil.which", lambda _name: None)
    assert DouyinDownloader._find_media_tool("ffmpeg") == str(ffmpeg)
    assert DouyinDownloader._find_media_tool("ffprobe") is None


def test_missing_media_tool_fails_before_any_download(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(DouyinDownloader, "_find_media_tool", staticmethod(lambda name: None if name == "ffprobe" else name))
    downloader = DouyinDownloader("yt_dlp", fallback_enabled=True)
    forbidden = lambda *_args: (_ for _ in ()).throw(AssertionError("缺少 ffprobe 时不得下载"))
    monkeypatch.setattr(downloader, "_download_with_ytdlp", forbidden)
    monkeypatch.setattr(downloader, "_download_with_browser", forbidden)

    with pytest.raises(DownloadError, match="未找到 ffprobe"):
        downloader._download_sync("https://v.douyin.com/a", tmp_path, "yt_dlp", True)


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
    monkeypatch.setattr(DouyinDownloader, "_find_media_tool", staticmethod(lambda name: name))
    downloader = DouyinDownloader()
    monkeypatch.setattr(downloader, "_download_with_browser", forbidden_browser)
    with pytest.raises(DownloadError, match=message):
        downloader._download_sync(
            "https://v.douyin.com/a", tmp_path, "yt_dlp", fallback_enabled
        )


@pytest.mark.parametrize(
    ("returncode", "stdout", "message"),
    [
        (1, "", "无法读取媒体信息，文件可能已损坏或格式不受支持"),
        (0, "", "无法读取媒体信息，文件可能已损坏或格式不受支持"),
        (0, "not-json", "无法读取媒体信息，文件可能已损坏或格式不受支持"),
        (0, json.dumps({"format": {"duration": "4"}, "streams": [{"codec_type": "video"}]}),
         "下载到的媒体没有音轨，可能是浏览器分段视频"),
    ],
)
def test_ffprobe_failure_and_missing_audio_have_distinct_messages(returncode: int, stdout: str, message: str) -> None:
    probe = subprocess.CompletedProcess(["ffprobe"], returncode, stdout=stdout, stderr="")
    with pytest.raises(DownloadError) as caught:
        DouyinDownloader._duration_with_audio(probe)
    assert str(caught.value) == message


def test_ffprobe_timeout_raises_download_error(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"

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
    assert not any(tmp_path.glob("source.*"))


def test_media_subprocess_calls_receive_timeouts(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"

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
    assert not any(tmp_path.glob("source.*"))
