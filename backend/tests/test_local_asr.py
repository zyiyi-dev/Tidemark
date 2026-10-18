"""Local speech recognition with fakes: a fake helper, a fake ffmpeg and a fake sherpa_onnx."""

from __future__ import annotations

import array
import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import local_asr
from app.local_asr import LocalAsrError, apple_locale, transcribe_locally


async def _no_progress(_percent: int) -> None:
    return None


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o700)
    return path


@pytest.mark.parametrize(
    ("language", "locale"),
    [
        ("", "zh-CN"),
        ("zh", "zh-CN"),
        ("zh-Hans", "zh-CN"),
        ("zh-Hant", "zh-TW"),
        ("zh_HK", "zh-TW"),
        ("en", "en-US"),
        ("en-GB", "en-GB"),
        ("ja", "ja-JP"),
        ("fr-FR", "fr-FR"),
    ],
)
def test_apple_locale_follows_the_spoken_language(language: str, locale: str) -> None:
    assert apple_locale(language) == locale


def test_engines_are_unavailable_without_model_or_helper() -> None:
    # The test settings point the model directory at an empty test path and name no helper.
    assert local_asr.local_engines_available() == {"qwen3": False, "apple": False}


@pytest.mark.asyncio
async def test_qwen3_without_its_model_says_how_to_get_it(tmp_path: Path) -> None:
    with pytest.raises(LocalAsrError, match=r"asr\.qwen3_missing"):
        await transcribe_locally("qwen3", tmp_path / "audio.mp3", language="zh", hotwords=[], progress=_no_progress)


HELPER = """
import json, sys
request = json.loads(sys.stdin.readline())
open(sys.argv[0] + ".request", "w").write(json.dumps({"argv": sys.argv[1:], **request}))
mode = request["hints"][0] if request["hints"] else "ok"
if mode == "fail":
    print(json.dumps({"event": "error", "code": "unsupported_locale"}), flush=True)
    sys.exit(1)
print("not json", flush=True)
print(json.dumps({"event": "progress", "fraction": 0.5}), flush=True)
print(json.dumps({"event": "segment", "begin_ms": 0, "end_ms": 1500, "text": "第一句 "}), flush=True)
print(json.dumps({"event": "segment", "begin_ms": 1500, "end_ms": 3000, "text": "  "}), flush=True)
print(json.dumps({"event": "segment", "begin_ms": 3000, "end_ms": 5000, "text": "第二句"}), flush=True)
print(json.dumps({"event": "done"}), flush=True)
"""


@pytest.mark.asyncio
async def test_apple_helper_gets_the_request_on_stdin_and_streams_segments(tmp_path: Path, monkeypatch) -> None:
    helper = _script(tmp_path / "TidemarkSpeech", HELPER)
    monkeypatch.setattr(local_asr, "apple_helper", lambda: helper)
    reported: list[int] = []

    async def progress(percent: int) -> None:
        reported.append(percent)

    result = await transcribe_locally(
        "apple", tmp_path / "audio.mp3", language="zh-Hans", hotwords=["Redis", "缓存"], progress=progress
    )

    request = json.loads((tmp_path / "TidemarkSpeech.request").read_text(encoding="utf-8"))
    # Paths and titles stay off the command line.
    assert request == {"argv": ["transcribe"], "audio": str(tmp_path / "audio.mp3"), "locale": "zh-CN", "hints": ["Redis", "缓存"]}
    assert [(s.segment_id, s.begin_ms, s.end_ms, s.text, s.language) for s in result.segments] == [
        ("s1", 0, 1500, "第一句", "zh-CN"),
        ("s2", 3000, 5000, "第二句", "zh-CN"),
    ]
    assert reported == [50]


@pytest.mark.asyncio
async def test_apple_helper_error_codes_become_user_messages(tmp_path: Path, monkeypatch) -> None:
    helper = _script(tmp_path / "TidemarkSpeech", HELPER)
    monkeypatch.setattr(local_asr, "apple_helper", lambda: helper)

    with pytest.raises(LocalAsrError, match=r"asr\.apple_unsupported_locale .*fr-FR"):
        await transcribe_locally("apple", tmp_path / "a.mp3", language="fr-FR", hotwords=["fail"], progress=_no_progress)


@pytest.mark.asyncio
async def test_missing_apple_helper_is_a_reinstall_message(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(local_asr, "apple_helper", lambda: None)
    with pytest.raises(LocalAsrError, match=r"asr\.apple_helper_missing"):
        await transcribe_locally("apple", tmp_path / "a.mp3", language="zh", hotwords=[], progress=_no_progress)


@pytest.mark.asyncio
async def test_cancelling_apple_recognition_kills_the_helper(tmp_path: Path, monkeypatch) -> None:
    started = tmp_path / "started"
    helper = _script(
        tmp_path / "TidemarkSpeech",
        f"import sys, time\nsys.stdin.readline()\nopen({str(started)!r}, 'w').close()\ntime.sleep(30)\n",
    )
    monkeypatch.setattr(local_asr, "apple_helper", lambda: helper)
    task = asyncio.create_task(
        transcribe_locally("apple", tmp_path / "a.mp3", language="zh", hotwords=[], progress=_no_progress)
    )
    for _ in range(200):
        if started.exists():
            break
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)


def _samples(seconds: float, quiet_at: float | None = None) -> array.array:
    count = int(seconds * local_asr.SAMPLE_RATE)
    samples = array.array("f", [0.5 if index % 2 else -0.5 for index in range(count)])
    if quiet_at is not None:
        start = int(quiet_at * local_asr.SAMPLE_RATE)
        for index in range(start, start + local_asr.SAMPLE_RATE // 10):
            samples[index] = 0.0
    return samples


def test_audio_windows_are_cut_at_the_quietest_moment_after_sixteen_seconds(tmp_path: Path) -> None:
    raw = tmp_path / "raw.f32"
    raw.write_bytes(_samples(40, quiet_at=20).tobytes())
    ffmpeg = _script(tmp_path / "ffmpeg", f"import sys\nsys.stdout.buffer.write(open({str(raw)!r}, 'rb').read())\n")

    windows = list(local_asr._speech_windows(str(ffmpeg), tmp_path / "audio.mp3", threading.Event()))

    cut = int(20.05 * local_asr.SAMPLE_RATE)
    assert [(offset, len(samples)) for offset, samples in windows] == [(0, cut), (cut, 40 * local_asr.SAMPLE_RATE - cut)]


def test_unreadable_audio_is_reported(tmp_path: Path) -> None:
    ffmpeg = _script(tmp_path / "ffmpeg", "import sys\nsys.exit(1)\n")
    with pytest.raises(LocalAsrError, match=r"asr\.unreadable_audio"):
        list(local_asr._speech_windows(str(ffmpeg), tmp_path / "audio.mp3", threading.Event()))


def test_sentences_share_the_window_in_proportion_to_their_length() -> None:
    segments = local_asr._sentence_segments("第一句话很长。好。第三句也不短！", 10_000, 22_000, 4)

    assert [(s.segment_id, s.begin_ms, s.end_ms, s.text) for s in segments] == [
        ("s5", 10_000, 16_750, "第一句话很长。好。"),  # a fragment under four characters joins its sentence
        ("s6", 16_750, 22_000, "第三句也不短！"),
    ]


def test_qwen3_skips_silence_and_empty_outputs_and_times_each_sentence(tmp_path: Path, monkeypatch) -> None:
    created: dict = {}
    outputs = iter(["  第一段。第二段说完了。  ", "language None"])

    class Stream:
        def __init__(self) -> None:
            self.result = SimpleNamespace(text="")

        def accept_waveform(self, rate: int, samples: list) -> None:
            assert rate == local_asr.SAMPLE_RATE and samples

    class Recognizer:
        @classmethod
        def from_qwen3_asr(cls, **kwargs):
            created.update(kwargs)
            return cls()

        def create_stream(self) -> Stream:
            return Stream()

        def decode_stream(self, stream: Stream) -> None:
            stream.result.text = next(outputs)

    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=Recognizer))
    monkeypatch.setattr("app.media_tools.find_media_tool", lambda name: name)
    monkeypatch.setattr(local_asr, "_audio_seconds", lambda _path: 60.0)
    silence = array.array("f", [0.0] * local_asr.SAMPLE_RATE)
    speech = _samples(20)
    windows = [(0, silence), (16_000, speech), (16_000 * 21, speech)]
    monkeypatch.setattr(local_asr, "_speech_windows", lambda *_args: iter(windows))
    fraction = [0.0]

    result = local_asr._qwen3_transcribe(tmp_path / "a.mp3", ["Redis", "a,b", "缓存"], threading.Event(), fraction)

    assert created["hotwords"] == "Redis,缓存"  # a comma would split one hotword in two
    assert created["max_total_len"] == 1024
    assert [(s.segment_id, s.begin_ms, s.end_ms, s.text) for s in result.segments] == [
        ("s1", 1000, 8272, "第一段。"),
        ("s2", 8272, 21000, "第二段说完了。"),
    ]
    assert fraction[0] == pytest.approx(21 / 60)


def test_qwen3_with_no_speech_says_so(tmp_path: Path, monkeypatch) -> None:
    class Recognizer:
        @classmethod
        def from_qwen3_asr(cls, **_kwargs):
            return cls()

    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=Recognizer))
    monkeypatch.setattr("app.media_tools.find_media_tool", lambda name: name)
    monkeypatch.setattr(local_asr, "_audio_seconds", lambda _path: 1.0)
    monkeypatch.setattr(local_asr, "_speech_windows", lambda *_args: iter([(0, array.array("f", [0.0] * 1600))]))

    with pytest.raises(LocalAsrError, match=r"asr\.no_speech"):
        local_asr._qwen3_transcribe(tmp_path / "a.mp3", [], threading.Event(), [0.0])


@pytest.mark.asyncio
async def test_cancelling_qwen3_stops_the_model_thread_before_returning(tmp_path: Path, monkeypatch) -> None:
    observed: dict = {}
    entered = threading.Event()

    def blocking(_audio, _hotwords, stop: threading.Event, _fraction):
        entered.set()
        observed["stopped"] = stop.wait(timeout=5)
        raise local_asr._Stopped()

    monkeypatch.setattr(local_asr, "qwen3_available", lambda: True)
    monkeypatch.setattr(local_asr, "_qwen3_transcribe", blocking)
    task = asyncio.create_task(
        transcribe_locally("qwen3", tmp_path / "a.mp3", language="zh", hotwords=[], progress=_no_progress)
    )
    assert await asyncio.to_thread(entered.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observed == {"stopped": True}
