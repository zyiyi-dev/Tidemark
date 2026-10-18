import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.messages import msg
from app.browser_downloader import AnonymousChromeDownloader, BrowserDownloadError
from app import media_tools
from app.downloader import (
    MAX_DURATION_SECONDS,
    MAX_MEDIA_BYTES,
    DownloadError,
    DownloadRequest,
    VideoDownloader,
)
from tests.fakes import anonymous_chrome


def test_downloaded_media_size_and_duration_limits(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"
    media.write_bytes(b"x" * 8)
    with pytest.raises(DownloadError, match=r"download\.too_long"):
        VideoDownloader._validate_media_limits(media, duration_seconds=MAX_DURATION_SECONDS + 1)
    monkeypatch.setattr("app.downloader.MAX_MEDIA_BYTES", 7)
    with pytest.raises(DownloadError, match=r"download\.too_large"):
        VideoDownloader._validate_media_limits(media, duration_seconds=1)


def test_extractor_metadata_is_rejected_before_download() -> None:
    check = VideoDownloader._media_match_filter
    assert check({"duration": MAX_DURATION_SECONDS + 1}, incomplete=False) == "download.too_long"
    assert check({"filesize": MAX_MEDIA_BYTES + 1}, incomplete=False) == "download.too_large"
    assert check({"duration": 60, "filesize": 1024}, incomplete=False) is None


def test_media_tool_prefers_path_then_macos_homebrew(tmp_path: Path, monkeypatch) -> None:
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_text("", encoding="utf-8")
    ffmpeg.chmod(0o755)
    monkeypatch.setattr(media_tools, "FFMPEG_BINARY_DIRECTORIES", (tmp_path,))
    monkeypatch.setattr(media_tools.shutil, "which", lambda _name: "/custom/bin/ffmpeg")
    assert media_tools.find_media_tool("ffmpeg") == "/custom/bin/ffmpeg"

    monkeypatch.setattr(media_tools.shutil, "which", lambda _name: None)
    assert media_tools.find_media_tool("ffmpeg") == str(ffmpeg)
    assert media_tools.find_media_tool("ffprobe") is None


@pytest.mark.parametrize("url", ["https://v.douyin.com/a", "https://youtu.be/abc"])
def test_missing_media_tool_fails_before_any_download(tmp_path: Path, monkeypatch, url: str) -> None:
    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: None if name == "ffprobe" else name)
    downloader = VideoDownloader()
    forbidden = lambda *_args: (_ for _ in ()).throw(AssertionError("缺少 ffprobe 时不得下载"))
    monkeypatch.setattr(downloader, "_download_with_ytdlp", forbidden)
    monkeypatch.setattr(downloader, "_download_with_browser", forbidden)

    with pytest.raises(DownloadError, match=r"media\.tool_missing .*ffprobe"):
        downloader._download_sync(url, tmp_path, DownloadRequest())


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
    with pytest.raises(BrowserDownloadError, match=r"download\.too_large"):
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


@pytest.mark.parametrize("probed", [True, False])
@pytest.mark.parametrize(
    ("info", "message"),
    [({"duration": MAX_DURATION_SECONDS + 1}, r"download\.too_long"), ({"filesize": MAX_MEDIA_BYTES + 1}, r"download\.too_large")],
)
def test_ytdlp_limit_rejection_reports_the_limit(
    tmp_path: Path, monkeypatch, info: dict, message: str, probed: bool
) -> None:
    class FilteredYoutubeDL:
        def __init__(self, _options) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url: str, download: bool = True, process: bool = True):
            # The probe either already knows the limit, or only the chosen format does.
            return {"id": "abc", "_type": "video", **(info if probed else {})}

        def process_ie_result(self, result: dict, download: bool = True):
            return {**result, "ext": "mp4", **info}  # match_filter skipped the download

        def prepare_filename(self, _info: dict) -> str:
            return str(tmp_path / "source.mp4")

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FilteredYoutubeDL))
    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: name)
    with pytest.raises(DownloadError, match=message):
        VideoDownloader()._download_sync("https://www.youtube.com/watch?v=abc", tmp_path, DownloadRequest())


@pytest.mark.parametrize(("returncode", "stdout"), [(1, ""), (0, ""), (0, "not-json")])
def test_unreadable_ffprobe_output_is_one_message(returncode: int, stdout: str) -> None:
    probe = subprocess.CompletedProcess(["ffprobe"], returncode, stdout=stdout, stderr="")
    with pytest.raises(DownloadError) as caught:
        VideoDownloader._parse_probe(probe)
    assert caught.value.message == msg("download.media_unreadable")


def test_ffprobe_tells_a_cover_image_from_a_picture() -> None:
    def probe(*streams: dict):
        payload = json.dumps({"format": {"duration": "4"}, "streams": list(streams)})
        return VideoDownloader._parse_probe(subprocess.CompletedProcess(["ffprobe"], 0, stdout=payload, stderr=""))

    cover = {"codec_type": "video", "disposition": {"attached_pic": 1}}
    assert (probe({"codec_type": "audio"}, cover).has_audio, probe(cover).has_video) == (True, False)
    assert probe({"codec_type": "video", "disposition": {"attached_pic": 0}}).has_video


def test_media_without_audio_is_refused_when_words_need_it(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"
    stdout = json.dumps({"format": {"duration": "4"}, "streams": [{"codec_type": "video"}]})
    monkeypatch.setattr("app.downloader.AnonymousChromeDownloader", anonymous_chrome(media))
    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: name)
    monkeypatch.setattr("app.downloader.subprocess.run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=stdout))

    with pytest.raises(DownloadError, match=r"download\.no_audio_track"):
        VideoDownloader()._download_sync("https://v.douyin.com/a", tmp_path, DownloadRequest())


def test_ffprobe_timeout_raises_download_error(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.mp4"

    def fake_run(_command, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["ffprobe"], timeout=60)

    monkeypatch.setattr("app.downloader.AnonymousChromeDownloader", anonymous_chrome(media))
    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: name)
    monkeypatch.setattr("app.downloader.subprocess.run", fake_run)

    with pytest.raises(DownloadError, match=r"download\.(probe|extract)_timeout"):
        VideoDownloader()._download_sync("https://v.douyin.com/a", tmp_path, DownloadRequest())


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
    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: name)
    monkeypatch.setattr("app.downloader.subprocess.run", fake_run)

    with pytest.raises(DownloadError, match=r"download\.(probe|extract)_timeout"):
        VideoDownloader()._download_sync("https://v.douyin.com/a", tmp_path, DownloadRequest())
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
    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: name)
    monkeypatch.setattr("app.downloader.subprocess.run", fake_run)

    result = VideoDownloader()._download_sync("https://v.douyin.com/a", tmp_path, DownloadRequest())
    assert result.metadata.video_id == "123"
    assert result.audio_path.read_bytes() == b"audio"
    assert len(timeouts) == 2
    probe_timeout, extract_timeout = timeouts
    assert probe_timeout and probe_timeout > 0
    assert extract_timeout and extract_timeout > 0
    assert probe_timeout < extract_timeout
    assert not any(tmp_path.glob("source.*"))
