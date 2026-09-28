import json
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosedError

from app import browser_downloader
from app.browser_downloader import AnonymousChromeDownloader, BrowserDownloadError, _Cdp
from app.downloader import DouyinDownloader
from tests.fakes import anonymous_chrome, response_body_cdp


def test_browser_fallback_is_narrow() -> None:
    assert DouyinDownloader._needs_browser_fallback(
        RuntimeError("ERROR: [Douyin] 123: Fresh cookies are needed")
    )
    assert not DouyinDownloader._needs_browser_fallback(RuntimeError("Fresh cookies are needed"))
    assert not DouyinDownloader._needs_browser_fallback(RuntimeError("Douyin network timeout"))


def test_video_response_requires_https_allowlisted_host_and_video_mime() -> None:
    check = AnonymousChromeDownloader._is_video_response
    assert check("https://v3.douyinvod.com/video/tos/test", "video/mp4", 206)
    assert check("https://v5-dy-ov-experiment.zjcdn.com/media/test", "video/mp4", 200)
    assert not check(
        "https://lf-douyin-pc-web.douyinstatic.com/obj/douyin-pc-web/uuu_265.mp4",
        "video/mp4",
        200,
        "Media",
    )
    assert not check("http://v3.douyinvod.com/video/tos/test", "video/mp4", 200)
    assert not check("https://evil.example/video.mp4", "video/mp4", 200)
    assert not check("https://v3.douyinvod.com/image/test", "image/jpeg", 200)
    assert check("https://v3.douyinvod.com/video/tos/test", "application/octet-stream", 206, "Media")


def test_page_validation_accepts_only_douyin_hosts() -> None:
    check = AnonymousChromeDownloader._is_douyin_page
    assert check("https://www.douyin.com/video/123")
    assert check("https://www.iesdouyin.com/share/video/7000000000000000001/")
    assert not check("https://douyin.com.evil.example/video/123")
    assert not check("https://iesdouyin.com.evil.example/share/video/123")


def test_play_url_extraction_matches_target_and_uses_only_trusted_https_media() -> None:
    payload = {
        "recommended": {"aweme_id": "999", "video": {"play_addr": {"url_list": ["https://v3.douyinvod.com/wrong.mp4"]}}},
        "aweme_detail": {
            "aweme_id": "123",
            "video": {
                "play_addr": {
                    "url_list": [
                        "https://evil.example/not-allowed.mp4",
                        "https://v3.douyinvod.com/video/full.mp4",
                    ]
                }
            }
        }
    }
    aweme = AnonymousChromeDownloader._find_target_aweme(payload, "123")
    assert AnonymousChromeDownloader._find_play_url(aweme) == "https://v3.douyinvod.com/video/full.mp4"
    assert AnonymousChromeDownloader._find_target_aweme(payload, "456") is None
    assert AnonymousChromeDownloader._find_play_url({"play_addr": {"url_list": ["http://v3.douyinvod.com/a"]}}) is None


def test_aweme_json_requires_numeric_target_id() -> None:
    check = AnonymousChromeDownloader._aweme_json_video_id
    assert check("https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=123", "application/json") == "123"
    assert (
        check(
            "https://www.iesdouyin.com/aweme/v1/web/aweme/detail/?aweme_id=123",
            "application/json",
        )
        == "123"
    )
    assert check("https://www.douyin.com/aweme/list", "application/json") is None
    assert check("https://evil.example/aweme/detail/?aweme_id=123", "application/json") is None


def test_api_details_provide_title_when_page_metadata_has_not_rendered() -> None:
    body = {
        "aweme_detail": {
            "aweme_id": "123",
            "desc": "作品原始标题",
            "author": {"nickname": "作者"},
            "video": {
                "play_addr": {
                    "url_list": ["https://v3.douyinvod.com/video/full.mp4"]
                }
            },
        }
    }

    media_url, metadata = AnonymousChromeDownloader._extract_api_details(
        response_body_cdp(body), "request", "123"
    )

    assert media_url == "https://v3.douyinvod.com/video/full.mp4"
    assert metadata == {"title": "作品原始标题", "description": "作品原始标题", "author": "作者"}


def test_api_title_beats_generic_page_title() -> None:
    select = AnonymousChromeDownloader._select_title

    assert select("在抖音记录美好生活20260810 - 抖音", "作品原始标题") == "作品原始标题"
    assert select("在抖音记录美好生活20260810 - 抖音", "") == ""
    assert select("校招薪资谈判要点", "") == "校招薪资谈判要点"


def test_empty_api_metadata_does_not_erase_existing_title() -> None:
    merge = AnonymousChromeDownloader._merge_api_metadata
    merged = merge({"title": "作品原始标题", "author": "作者"}, {})
    assert merged == {"title": "作品原始标题", "author": "作者"}
    overwritten = merge(
        {"title": "短标题"},
        {"title": "更完整的作品原始标题", "author": "作者"},
    )
    assert overwritten["title"] == "更完整的作品原始标题"
    assert overwritten["author"] == "作者"


def test_share_title_fills_in_when_desc_is_empty() -> None:
    body = {
        "aweme_detail": {
            "aweme_id": "123",
            "desc": "",
            "preview_title": "",
            "share_info": {"share_title": "分享标题也能当作品文案"},
            "author": {"nickname": "作者"},
            "video": {
                "play_addr": {
                    "url_list": ["https://v3.douyinvod.com/video/full.mp4"]
                }
            },
        }
    }

    media_url, metadata = AnonymousChromeDownloader._extract_api_details(
        response_body_cdp(body), "request", "123"
    )
    assert media_url == "https://v3.douyinvod.com/video/full.mp4"
    assert metadata["title"] == "分享标题也能当作品文案"


def test_base64_api_body_still_yields_title() -> None:
    payload = {
        "aweme_detail": {
            "aweme_id": "123",
            "desc": "base64 里的作品文案",
            "author": {"nickname": "作者"},
            "video": {
                "play_addr": {
                    "url_list": ["https://v3.douyinvod.com/video/full.mp4"]
                }
            },
        }
    }

    media_url, metadata = AnonymousChromeDownloader._extract_api_details(
        response_body_cdp(payload, base64_encoded=True), "request", "123"
    )
    assert media_url == "https://v3.douyinvod.com/video/full.mp4"
    assert metadata["title"] == "base64 里的作品文案"


def test_cdp_command_buffers_events_received_before_its_response() -> None:
    event = {"method": "Network.responseReceived", "params": {"requestId": "one"}}
    response = {"id": 1, "result": {"ok": True}}

    class FakeWebSocket:
        def __init__(self) -> None:
            self.messages = iter((json.dumps(event), json.dumps(response)))

        def send(self, _message: str) -> None:
            pass

        def recv(self, timeout: float) -> str:
            return next(self.messages)

    cdp = object.__new__(_Cdp)
    cdp.websocket = FakeWebSocket()
    cdp.next_id = 1
    cdp.events = deque()
    assert cdp.command("Page.navigate") == {"ok": True}
    assert cdp.receive(0.1) == event


def _closed_cdp(*, send_fails: bool) -> _Cdp:
    class ClosedWebSocket:
        def send(self, _message: str) -> None:
            if send_fails:
                raise ConnectionClosedError(None, None)

        def recv(self, timeout: float) -> str:
            raise ConnectionClosedError(None, None)

    cdp = object.__new__(_Cdp)
    cdp.websocket = ClosedWebSocket()
    cdp.next_id = 1
    cdp.events = deque()
    return cdp


def test_cdp_connection_failures_become_browser_errors(monkeypatch) -> None:
    def refused(*_args, **_kwargs):
        raise OSError("fake connection refused")

    monkeypatch.setattr(browser_downloader, "connect", refused)
    with pytest.raises(BrowserDownloadError):
        _Cdp("ws://127.0.0.1:1/devtools/page/fake")
    with pytest.raises(BrowserDownloadError):
        _closed_cdp(send_fails=True).command("Page.enable")
    with pytest.raises(BrowserDownloadError):
        _closed_cdp(send_fails=False).command("Page.enable")
    with pytest.raises(BrowserDownloadError):
        _closed_cdp(send_fails=False).receive(0.1)


def test_cdp_failure_cleans_up_chrome_then_uses_ytdlp_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    chrome = tmp_path / "fake-chrome"
    chrome.write_text("")
    profiles: list[str] = []
    terminated: list[bool] = []

    class FakeProcess:
        def __init__(self, command, **_kwargs) -> None:
            profiles.append(
                next(arg for arg in command if arg.startswith("--user-data-dir=")).split("=", 1)[1]
            )

        def terminate(self) -> None:
            terminated.append(True)

        def wait(self, timeout: float) -> int:
            return 0

    def closed(*_args, **_kwargs):
        raise ConnectionClosedError(None, None)

    monkeypatch.setattr(browser_downloader, "CHROME_PATHS", (chrome,))
    monkeypatch.setattr(browser_downloader.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(AnonymousChromeDownloader, "_new_page", lambda _self, _port: "ws://fake")
    monkeypatch.setattr(browser_downloader, "connect", closed)
    downloader = DouyinDownloader()
    media = tmp_path / "source.mp4"
    monkeypatch.setattr(
        downloader,
        "_download_with_ytdlp",
        lambda _url, _work_dir: ({"webpage_url": "https://yt-dlp", "id": "1"}, media),
    )

    info, downloaded = downloader._fetch_source_media(
        "https://v.douyin.com/a/", tmp_path / "work", "browser", True
    )

    assert (info["id"], downloaded) == ("1", media)
    assert terminated == [True]
    assert profiles and not Path(profiles[0]).exists()


def test_downloader_uses_anonymous_browser_before_ytdlp(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "source.browser.mp4"
    media.write_bytes(b"x" * 2048)

    class ForbiddenYtdlp:
        def __init__(self, *_args, **_kwargs) -> None:
            raise AssertionError("浏览器成功时不应导入或调用 yt-dlp")

    def fake_run(command, **_kwargs):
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
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=ForbiddenYtdlp))

    metadata, audio = DouyinDownloader()._download_sync(
        "https://v.douyin.com/a", tmp_path, "browser", True
    )
    assert metadata.video_id == "123"
    assert audio.read_bytes() == b"audio"
    assert not media.exists()
    assert not any(tmp_path.glob("source.*"))


def test_modal_id_url_provides_the_video_id() -> None:
    downloader = AnonymousChromeDownloader.__new__(AnonymousChromeDownloader)
    state = SimpleNamespace(api_metadata={})
    metadata = downloader._metadata_from_page(
        "https://v.douyin.com/a",
        "https://www.douyin.com/jingxuan?modal_id=7512345678901234567",
        {"title": "标题"},
        state,
    )
    assert metadata.video_id == "7512345678901234567"
