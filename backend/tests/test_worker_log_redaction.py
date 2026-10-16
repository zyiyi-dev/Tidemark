"""Worker output that bypasses logging reaches the App log unredacted.

These run in subprocesses because the fixes install process-wide hooks.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from tests.fakes import bootstrap_payload

BACKEND = Path(__file__).resolve().parents[1]
PRIVATE_PATH = "/" + "Users/alice/Library/secret-note.md"
RAW_KEY = "sk-" + "leakcheck0123456789abcdef"
MESSAGE = f"boom {PRIVATE_PATH} {RAW_KEY}"


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("TIDEMARK_MANAGED_PROCESS", None)
    return env


def _run_snippet(body: str) -> subprocess.CompletedProcess[str]:
    code = f"import sys\nsys.path.insert(0, {str(BACKEND)!r})\nimport run\n" + body
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND,
        env=_env(),
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def _run_worker(stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BACKEND / "run.py")],
        cwd=BACKEND,
        env=_env(),
        input=stdin,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def _run_worker_with_broken_redaction(
    tmp_path: Path, redaction_source: str, **env: str
) -> subprocess.CompletedProcess[str]:
    # A copy of run.py whose `app.redaction` import fails the way a damaged
    # bundle would, before _configure_logging() has run.
    source = (BACKEND / "run.py").read_text(encoding="utf-8")
    (tmp_path / "run.py").write_text(source, encoding="utf-8")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "redaction.py").write_text(redaction_source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(tmp_path / "run.py")],
        cwd=tmp_path,
        env={**_env(), **env},
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def _assert_redacted(result: subprocess.CompletedProcess[str]) -> None:
    for stream in (result.stdout, result.stderr):
        assert PRIVATE_PATH not in stream
        assert "alice" not in stream
        assert RAW_KEY not in stream
    assert "<home>" in result.stderr
    assert "sk-***" in result.stderr


def test_uncaught_main_thread_exception_is_logged_redacted() -> None:
    result = _run_snippet(
        "run._configure_logging()\n"
        "run._secrets_registered = True\n"
        f"raise RuntimeError({MESSAGE!r})\n"
    )
    assert result.returncode == 1
    assert "ERROR tidemark.uncaught Uncaught exception in main thread" in result.stderr
    assert "RuntimeError: boom" in result.stderr
    _assert_redacted(result)


def test_uncaught_exception_before_credential_registration_withholds_message() -> None:
    result = _run_snippet(f"run._configure_logging()\nraise RuntimeError({MESSAGE!r})\n")
    assert result.returncode == 1
    assert "before credential registration: RuntimeError at <string>:" in result.stderr
    assert "boom" not in result.stderr
    for stream in (result.stdout, result.stderr):
        assert RAW_KEY not in stream
        assert PRIVATE_PATH not in stream


def _assert_fixed_bootstrap_failure(result: subprocess.CompletedProcess[str], text: str) -> None:
    assert result.returncode == 1
    assert result.stderr == text + "\n"
    assert result.stdout == ""


def test_worker_credential_format_error_logs_only_the_fixed_reason(tmp_path: Path) -> None:
    # configure() rejects the Firecrawl key before any secret is registered.
    result = _run_worker(bootstrap_payload(tmp_path, api_key=RAW_KEY, firecrawl_api_key="short"))
    _assert_fixed_bootstrap_failure(result, "Firecrawl API Key 格式无效")
    assert RAW_KEY not in result.stderr


def test_worker_short_api_key_logs_only_the_fixed_reason(tmp_path: Path) -> None:
    result = _run_worker(bootstrap_payload(tmp_path, api_key="sk-short"))
    _assert_fixed_bootstrap_failure(result, "API Key 格式无效")


def test_worker_urlparse_error_does_not_echo_model_url(tmp_path: Path) -> None:
    # urlparse's own message quotes the host; it must not become the exit text.
    host_secret = "zz-model-host-secret"
    model_configs = {
        "ingestion": {
            "base_url": f"https://[{host_secret}]/v1",
            "api_key": RAW_KEY,
            "request_format": "openai_chat_completions",
            "model": "m",
        }
    }
    result = _run_worker(bootstrap_payload(tmp_path, model_configs=model_configs))
    assert result.returncode == 1
    assert "before credential registration: ValueError at " in result.stderr
    for stream in (result.stdout, result.stderr):
        assert host_secret not in stream
        assert RAW_KEY not in stream
        assert "Traceback" not in stream
        assert "/" + "Users/" not in stream


def test_uncaught_thread_exception_is_logged_redacted_with_thread_name() -> None:
    result = _run_snippet(
        "import threading\n"
        "run._configure_logging()\n"
        "run._secrets_registered = True\n"
        "def boom():\n"
        f"    raise RuntimeError({MESSAGE!r})\n"
        "thread = threading.Thread(target=boom, name='parent-watch')\n"
        "thread.start()\n"
        "thread.join()\n"
    )
    assert result.returncode == 0
    assert "Uncaught exception in thread parent-watch" in result.stderr
    _assert_redacted(result)


def test_python_warnings_are_logged_redacted() -> None:
    result = _run_snippet(
        "import warnings\n"
        "run._configure_logging()\n"
        f"warnings.warn({MESSAGE!r})\n"
    )
    assert result.returncode == 0
    assert "WARNING py.warnings" in result.stderr
    _assert_redacted(result)


def test_percent_signs_are_logged_once() -> None:
    result = _run_snippet(
        "import logging\n"
        "run._configure_logging()\n"
        "logging.getLogger('n').warning('progress %s', '50%')\n"
        "logging.getLogger('n').warning('literal 50%')\n"
        "try:\n"
        "    raise ValueError('failed at 50%')\n"
        "except ValueError:\n"
        "    logging.getLogger('n').exception('rate 50%')\n"
    )
    assert result.returncode == 0
    lines = result.stderr.splitlines()
    assert lines[0].endswith(" WARNING n progress 50%")
    assert lines[1].endswith(" WARNING n literal 50%")
    assert " ERROR n rate 50%" in lines[2]
    assert "ValueError: failed at 50%" in lines[3]
    assert "%%" not in result.stderr


def test_bootstrap_failures_write_fixed_text_to_the_log() -> None:
    missing = _run_worker("")
    assert missing.returncode == 1
    assert missing.stderr == "缺少来自 macOS App 的安全启动配置\n"
    assert missing.stdout == ""

    invalid = _run_worker("{not-json\n")
    assert invalid.returncode == 1
    assert invalid.stderr == "macOS App 启动配置无效\n"


def test_unraisable_exception_is_logged_redacted_without_object_repr() -> None:
    result = _run_snippet(
        "run._configure_logging()\n"
        "run._secrets_registered = True\n"
        "class Leaky:\n"
        "    def __repr__(self):\n"
        "        return 'transcript-marker'\n"
        "    def __del__(self):\n"
        f"        raise RuntimeError({MESSAGE!r})\n"
        "Leaky()\n"
    )
    assert result.returncode == 0
    assert "Uncaught exception in unraisable hook" in result.stderr
    assert "RuntimeError: boom" in result.stderr
    assert "transcript-marker" not in result.stderr
    assert "Exception ignored" not in result.stderr
    _assert_redacted(result)


def test_unraisable_exception_before_credential_registration_withholds_message() -> None:
    result = _run_snippet(
        "run._configure_logging()\n"
        "class Leaky:\n"
        "    def __del__(self):\n"
        f"        raise RuntimeError({MESSAGE!r})\n"
        "Leaky()\n"
    )
    assert result.returncode == 0
    assert (
        "Uncaught exception in unraisable hook before credential registration: "
        "RuntimeError at <string>:"
    ) in result.stderr
    assert "boom" not in result.stderr
    for stream in (result.stdout, result.stderr):
        assert RAW_KEY not in stream
        assert PRIVATE_PATH not in stream


def test_import_failure_before_logging_reports_only_the_type(tmp_path: Path) -> None:
    result = _run_worker_with_broken_redaction(tmp_path, f"raise ImportError({MESSAGE!r})\n")
    assert result.returncode == 1
    assert result.stderr == "Worker failed before logging was configured: ImportError\n"
    assert result.stdout == ""


def test_inherited_faulthandler_does_not_dump_source_paths(tmp_path: Path) -> None:
    result = _run_worker_with_broken_redaction(
        tmp_path, "import faulthandler\nfaulthandler._sigsegv()\n", PYTHONFAULTHANDLER="1"
    )
    assert result.returncode == -11
    for stream in (result.stdout, result.stderr):
        assert str(tmp_path) not in stream
        assert "redaction.py" not in stream
        assert "Fatal Python error" not in stream


def test_routine_library_info_logs_do_not_reach_the_log() -> None:
    # httpx logs every request URL at INFO, uvicorn every request it serves,
    # and the ASR poll alone makes hundreds of requests per job.
    result = _run_snippet(
        "import httpx, logging\n"
        "run._configure_logging()\n"
        "client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))\n"
        "client.get('https://dashscope.invalid/api/v1/tasks/poll-marker')\n"
        "logging.getLogger('uvicorn.access').info('GET /api/events access-marker')\n"
        "logging.getLogger('uvicorn.error').info('Application startup complete.')\n"
    )
    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout == ""


def test_log_output_stops_at_the_size_limit() -> None:
    result = _run_snippet(
        "import logging\n"
        "run.LOG_BYTE_LIMIT = 4096\n"
        "run._configure_logging()\n"
        "for index in range(500):\n"
        "    logging.getLogger('loop').error('repeated failure %d ' + 'x' * 80, index)\n"
        f"raise RuntimeError({MESSAGE!r})\n"
    )
    assert result.returncode == 1
    log = result.stderr.encode("utf-8")
    assert len(log) <= 4096 + 200
    assert result.stderr.count("日志已达本次运行上限") == 1
    assert "repeated failure 0 " in result.stderr
    assert "repeated failure 499 " not in result.stderr


def test_media_tool_output_does_not_reach_the_log(tmp_path: Path) -> None:
    marker = "child-output-marker"
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_text(
        "#!/bin/sh\n"
        f"echo {marker}-stdout\n"
        f"echo 'frame=1 size=1kB {marker}-progress' >&2\n"
        'for last; do :; done\nprintf x > "$last"\n',
        encoding="utf-8",
    )
    fake_ffprobe = tmp_path / "ffprobe"
    fake_ffprobe.write_text(
        "#!/bin/sh\n"
        f"echo {marker}-probe >&2\n"
        "echo '{\"format\": {\"duration\": \"1\"}, \"streams\": [{\"codec_type\": \"audio\"}]}'\n",
        encoding="utf-8",
    )
    fake_chrome = tmp_path / "chrome"
    fake_chrome.write_text(f"#!/bin/sh\necho {marker}-chrome\necho {marker}-chrome >&2\n", encoding="utf-8")
    for tool in (fake_ffmpeg, fake_ffprobe, fake_chrome):
        tool.chmod(0o700)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"media")
    result = _run_snippet(
        "import time\n"
        "from pathlib import Path\n"
        "from app import browser_downloader\n"
        "from app.downloader import VideoDownloader\n"
        "run._configure_logging()\n"
        f"VideoDownloader._probe_media({str(fake_ffprobe)!r}, Path({str(source)!r}))\n"
        f"VideoDownloader._transcode_to_mp3({str(fake_ffmpeg)!r}, Path({str(source)!r}), Path({str(tmp_path)!r}))\n"
        f"browser_downloader.CHROME_PATHS = (Path({str(fake_chrome)!r}),)\n"
        "def no_page(self, port):\n"
        "    time.sleep(0.3)\n"
        "    raise browser_downloader.BrowserDownloadError('no page')\n"
        "browser_downloader.AnonymousChromeDownloader._new_page = no_page\n"
        "try:\n"
        f"    browser_downloader.AnonymousChromeDownloader().download('https://v.douyin.com/a/', Path({str(tmp_path)!r}))\n"
        "except browser_downloader.BrowserDownloadError:\n"
        "    pass\n"
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "audio.mp3").exists()
    assert marker not in result.stdout
    assert marker not in result.stderr


def test_yt_dlp_runs_quiet_through_the_silent_logger(monkeypatch, tmp_path: Path) -> None:
    # quiet also passes `-loglevel quiet` to the ffmpeg yt-dlp starts for HLS,
    # which inherits the worker's stderr.
    import yt_dlp

    from app import downloader

    captured: dict = {}

    class FakeYoutubeDL:
        def __init__(self, options):
            captured.update(options)

        def __enter__(self):
            raise downloader.DownloadError("stop")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYoutubeDL)
    try:
        downloader.VideoDownloader()._download_with_ytdlp(
            "https://www.youtube.com/watch?v=abc", downloader.VideoPlatform.youtube, tmp_path,
            downloader.DownloadRequest(), "ffmpeg",
        )
    except Exception:
        pass
    assert captured["quiet"] is True
    assert captured["no_warnings"] is True
    assert captured["logger"] is downloader._YTDLP_LOGGER
