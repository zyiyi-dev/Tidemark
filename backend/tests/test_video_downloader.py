"""YouTube and Bilibili through yt-dlp, with a fake YoutubeDL; Douyin is in test_browser_downloader."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import media_tools
from app.messages import msg
from app.downloader import DownloadError, DownloadRequest, VideoDownloader

YOUTUBE = "https://www.youtube.com/watch?v=abc"
BILIBILI = "https://www.bilibili.com/video/BV1xx411c7mD"
VTT = (
    "WEBVTT\n\n"
    "00:00:00.000 --> 00:00:04.000\n大家好，\n\n"
    "00:00:04.000 --> 00:00:09.000\n今天讲缓存。\n\n"
    "00:00:09.500 --> 00:00:10.000\n今天讲缓存。\n"
)


def _info(**overrides) -> dict:
    info = {
        "_type": "video",
        "id": "abc",
        "webpage_url": YOUTUBE,
        "title": "缓存入门",
        "uploader": "示例频道",
        "upload_date": "20260101",
        "duration": 12,
        "language": "zh-Hans",
        "subtitles": {},
        "automatic_captions": {},
    }
    info.update(overrides)
    return info


def _fake_ytdlp(tmp_path: Path, info: dict, *, media_ext: str = "mkv", subtitle_body: str = VTT):
    calls: dict = {"options": [], "formats": [], "urls": [], "probes": []}

    class FakeYoutubeDL:
        def __init__(self, options) -> None:
            self.options = options
            calls["options"].append(options)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, url: str, download: bool = True, process: bool = True):
            assert (download, process) == (False, False)
            calls["probes"].append(url)
            return json.loads(json.dumps(info))

        def urlopen(self, url: str):
            calls["urls"].append(url)
            return io.BytesIO(subtitle_body.encode("utf-8"))

        def process_ie_result(self, result: dict, download: bool = True):
            calls["formats"].append(self.options["format"])
            (tmp_path / f"source.{media_ext}").write_bytes(b"media")
            return {**result, "ext": media_ext}

        def prepare_filename(self, result: dict) -> str:
            return str(tmp_path / f"source.{result['ext']}")

    return FakeYoutubeDL, calls


@pytest.fixture
def media(monkeypatch):
    """ffprobe reports what the test says the file holds; ffmpeg writes the mp3."""
    streams = {"value": [{"codec_type": "audio"}, {"codec_type": "video"}]}

    def run(command, **_kwargs):
        if command[0] == "ffprobe":
            payload = {"format": {"duration": "12"}, "streams": streams["value"]}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload))
        Path(command[-1]).write_bytes(b"mp3")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(media_tools, "find_media_tool", lambda name: name)
    monkeypatch.setattr("app.downloader.subprocess.run", run)
    monkeypatch.setattr(
        "app.downloader.AnonymousChromeDownloader",
        lambda **_kwargs: pytest.fail("YouTube 和 B站不得启动浏览器"),
    )
    return streams


def _download(monkeypatch, tmp_path: Path, url: str, info: dict, request: DownloadRequest, **fake):
    FakeYoutubeDL, calls = _fake_ytdlp(tmp_path, info, **fake)
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    return VideoDownloader()._download_sync(url, tmp_path, request), calls


def test_creator_subtitles_in_the_spoken_language_replace_the_audio(tmp_path: Path, monkeypatch, media) -> None:
    info = _info(subtitles={
        "en": [{"ext": "vtt", "url": "https://subs.example/en.vtt"}],
        "zh-Hans": [{"ext": "json3", "url": "https://subs.example/zh.json3"}, {"ext": "vtt", "url": "https://subs.example/zh.vtt"}],
    })
    result, calls = _download(monkeypatch, tmp_path, YOUTUBE, info, DownloadRequest())

    assert calls["formats"] == []  # nothing downloaded but the track
    assert calls["urls"] == ["https://subs.example/zh.vtt"]
    assert result.audio_path is None and result.video_path is None
    assert [segment.text for segment in result.subtitles.segments] == ["大家好，今天讲缓存。"]
    assert result.subtitles.segments[0].end_ms == 10_000  # the repeated cue extends, not repeats
    assert result.language == "zh-Hans"
    assert result.metadata.video_id == "youtube:abc"
    assert (result.metadata.author, result.metadata.title) == ("示例频道", "缓存入门")
    options = calls["options"][0]
    assert options["allowed_extractors"] == ["youtube"] and options["noplaylist"] is True


def test_ytdlp_keeps_nothing_in_its_disk_cache(tmp_path: Path, monkeypatch, media) -> None:
    # Its default cache is ~/.cache/yt-dlp, which gains a player copy per YouTube player version.
    _result, calls = _download(monkeypatch, tmp_path, YOUTUBE, _info(), DownloadRequest())

    assert len(calls["options"]) > 1
    assert all(options["cachedir"] is False for options in calls["options"])


@pytest.mark.parametrize(
    "info",
    [
        _info(subtitles={}),
        # A translation or a machine caption is not the creator's words.
        _info(subtitles={"en": [{"ext": "vtt", "url": "https://subs.example/en.vtt"}]}),
        _info(subtitles={}, automatic_captions={"zh-Hans": [{"ext": "vtt", "url": "https://subs.example/auto.vtt"}]}),
        _info(subtitles={"ai-zh": [{"ext": "srt", "data": "1\n00:00:00,000 --> 00:00:09,000\n机器字幕\n"}]}),
        _info(subtitles={"danmaku": [{"ext": "xml", "url": "https://subs.example/danmaku.xml"}]}),
        # Under 30% of the video timed is a title card, not the speech.
        _info(duration=60, subtitles={"zh-Hans": [{"ext": "vtt", "url": "https://subs.example/zh.vtt"}]}),
    ],
)
def test_audio_is_recognized_without_a_usable_creator_track(tmp_path: Path, monkeypatch, media, info: dict) -> None:
    result, calls = _download(monkeypatch, tmp_path, YOUTUBE, info, DownloadRequest())

    assert calls["formats"] == ["bestaudio/best"]
    assert result.subtitles is None
    assert result.audio_path == tmp_path / "audio.mp3" and result.audio_path.read_bytes() == b"mp3"
    assert not any(tmp_path.glob("source.*"))


def test_unreadable_track_falls_back_to_the_audio(tmp_path: Path, monkeypatch, media) -> None:
    info = _info(subtitles={"zh-Hans": [{"ext": "vtt", "url": "https://subs.example/zh.vtt"}]})
    result, calls = _download(monkeypatch, tmp_path, YOUTUBE, info, DownloadRequest(), subtitle_body="not a subtitle")

    assert (result.subtitles, calls["formats"]) == (None, ["bestaudio/best"])


def test_video_understanding_keeps_only_the_picture_when_subtitles_carry_the_words(
    tmp_path: Path, monkeypatch, media
) -> None:
    info = _info(subtitles={"zh-Hans": [{"ext": "vtt", "url": "https://subs.example/zh.vtt"}]})
    result, calls = _download(monkeypatch, tmp_path, YOUTUBE, info, DownloadRequest(video=True))

    assert calls["formats"] == ["bv/b"]
    assert calls["options"][-1]["format_sort"] == ["res:720"]
    assert result.audio_path is None and result.subtitles is not None
    assert result.video_path == tmp_path / "video.mkv" and result.video_path.read_bytes() == b"media"


def test_video_understanding_with_recognition_keeps_audio_and_picture(tmp_path: Path, monkeypatch, media) -> None:
    result, calls = _download(monkeypatch, tmp_path, YOUTUBE, _info(duration=3600), DownloadRequest(video=True))

    assert calls["formats"] == ["bv+ba/b"]
    assert calls["options"][-1]["format_sort"] == ["res:480"]  # long videos stay under the media cap
    assert result.audio_path.read_bytes() == b"mp3"
    assert result.video_path == tmp_path / "video.mkv"


def test_a_file_without_a_picture_keeps_the_job_going_without_video(tmp_path: Path, monkeypatch, media) -> None:
    media["value"] = [{"codec_type": "audio"}, {"codec_type": "video", "disposition": {"attached_pic": 1}}]
    result, _calls = _download(monkeypatch, tmp_path, YOUTUBE, _info(), DownloadRequest(video=True))

    assert result.video_path is None and result.audio_path is not None


def test_a_retry_drops_a_picture_kept_by_an_earlier_attempt(tmp_path: Path, monkeypatch, media) -> None:
    (tmp_path / "video.webm").write_bytes(b"old")
    _download(monkeypatch, tmp_path, YOUTUBE, _info(), DownloadRequest())

    assert not (tmp_path / "video.webm").exists()


@pytest.mark.parametrize(
    ("info", "message"),
    [
        (_info(_type="playlist"), r"download\.not_single_video"),
        (_info(live_status="is_live"), r"download\.live"),
        (_info(live_status="is_upcoming"), r"download\.live"),
    ],
)
def test_playlists_and_unfinished_lives_are_refused_before_download(
    tmp_path: Path, monkeypatch, media, info: dict, message: str
) -> None:
    FakeYoutubeDL, calls = _fake_ytdlp(tmp_path, info)
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    with pytest.raises(DownloadError, match=message):
        VideoDownloader()._download_sync(YOUTUBE, tmp_path, DownloadRequest())
    assert calls["formats"] == []


def test_bilibili_uses_its_own_extractor_and_inline_tracks_without_login(
    tmp_path: Path, monkeypatch, media
) -> None:
    srt = "1\n00:00:00,000 --> 00:00:09,000\n这是UP主上传的字幕\n"
    info = _info(
        id="BV1xx411c7mD", webpage_url=BILIBILI, language=None, uploader="示例UP主",
        subtitles={"zh-CN": [{"ext": "srt", "data": srt}], "danmaku": [{"ext": "xml", "url": "https://x"}]},
    )
    result, calls = _download(monkeypatch, tmp_path, "https://m.bilibili.com/video/BV1xx411c7mD", info, DownloadRequest())

    assert calls["probes"] == [BILIBILI]  # the extractor knows only www.bilibili.com
    assert calls["options"][0]["allowed_extractors"] == ["bilibili"]
    # No language from the extractor: Bilibili videos are taken as Chinese,
    # so a creator track is not trusted and the audio is recognized.
    assert result.language == "zh"
    assert result.metadata.video_id == "bilibili:BV1xx411c7mD"


def test_bilibili_short_link_resolves_only_to_bilibili(monkeypatch) -> None:
    hops = {
        "https://b23.tv/AbC": "https://m.bilibili.com/video/BV1xx411c7mD?share=1",
        "https://b23.tv/Evil": "https://example.com/video/1",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": hops[str(request.url)]})

    real_client = httpx.Client
    monkeypatch.setattr(
        "app.downloader.httpx.Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    assert VideoDownloader._resolve_bilibili_short_link("https://b23.tv/AbC") == (
        "https://www.bilibili.com/video/BV1xx411c7mD?share=1"
    )
    with pytest.raises(DownloadError, match=r"download\.bilibili_short_link_elsewhere"):
        VideoDownloader._resolve_bilibili_short_link("https://b23.tv/Evil")


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("ERROR: [youtube] abc: Sign in to confirm you're not a bot", msg("download.sign_in_required")),
        ("ERROR: [youtube] abc: Sign in to confirm your age", msg("download.age_restricted")),
        ("ERROR: [youtube] abc: Video unavailable", msg("download.unavailable")),
        ("ERROR: [youtube] abc: Private video", msg("download.private")),
        ("ERROR: [youtube] abc: Something new happened", "Something new happened"),
    ],
)
def test_ytdlp_errors_are_said_in_the_users_terms(tmp_path: Path, monkeypatch, media, raw: str, message) -> None:
    class FailingYoutubeDL:
        def __init__(self, _options) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, *_args, **_kwargs):
            raise RuntimeError(raw)

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FailingYoutubeDL))
    with pytest.raises(DownloadError) as caught:
        VideoDownloader()._download_sync(YOUTUBE, tmp_path, DownloadRequest())
    assert caught.value.message == msg("download.platform_failed", platform=msg("platform.youtube"), reason=message)


@pytest.mark.parametrize(
    ("fail_times", "error", "expected_calls", "succeeds"),
    [
        (2, TimeoutError("The read operation timed out"), 3, True),
        (9, TimeoutError("The read operation timed out"), 3, False),
        (9, RuntimeError("ERROR: [youtube] abc: Video unavailable"), 1, False),
    ],
)
def test_ytdlp_retries_only_transient_errors(
    tmp_path: Path, monkeypatch, media, fail_times: int, error: Exception, expected_calls: int, succeeds: bool
) -> None:
    FakeYoutubeDL, _calls = _fake_ytdlp(tmp_path, _info())
    state = {"calls": 0}
    real_extract = FakeYoutubeDL.extract_info

    def flaky(self, *args, **kwargs):
        state["calls"] += 1
        if state["calls"] <= fail_times:
            raise error
        return real_extract(self, *args, **kwargs)

    FakeYoutubeDL.extract_info = flaky
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    monkeypatch.setattr("app.downloader.time.sleep", lambda _seconds: None)

    if succeeds:
        assert VideoDownloader()._download_sync(YOUTUBE, tmp_path, DownloadRequest()).audio_path is not None
    else:
        with pytest.raises(DownloadError, match=r"^download\.platform_failed .*platform\.youtube"):
            VideoDownloader()._download_sync(YOUTUBE, tmp_path, DownloadRequest())
    assert state["calls"] == expected_calls


def test_unsupported_sites_are_refused_before_any_tool_runs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(media_tools, "find_media_tool", lambda _name: pytest.fail("不应查找工具"))
    with pytest.raises(DownloadError, match=r"download\.unsupported_link"):
        VideoDownloader()._download_sync("https://vimeo.com/1", tmp_path, DownloadRequest())


def test_title_falls_back_past_generic_branding() -> None:
    title_from = VideoDownloader._title_from_info
    assert title_from({"title": "作品原始标题"}) == "作品原始标题"
    assert title_from({"title": "抖音视频", "fulltitle": "校招薪资谈判要点"}) == "校招薪资谈判要点"
    assert title_from(
        {"title": "在抖音记录美好生活20260810 - 抖音", "description": "分享标题也能当作品文案"}
    ) == "分享标题也能当作品文案"
    assert title_from({"title": "抖音", "description": ""}) == ""
