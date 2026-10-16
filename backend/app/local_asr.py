"""Speech recognition on this Mac, as an alternative to Bailian's.

- qwen3: Qwen3-ASR-0.6B (int8 ONNX) through sherpa-onnx on the CPU. Its model
  is an optional download of about 880 MB that the user starts from Settings;
  without it the engine is simply unavailable.
- apple: macOS's on-device SpeechTranscriber, run by the helper the App ships.
  Tidemark downloads nothing for it; macOS may fetch its own language assets.

Audio never leaves the Mac with either engine.
"""

from __future__ import annotations

import array
import asyncio
import importlib.util
import json
import math
import operator
import os
import re
import subprocess
import threading
from contextlib import suppress
from pathlib import Path
from typing import Awaitable, Callable

from app import media_tools
from app.async_utils import await_cancellation_safe
from app.config import settings
from app.models import TranscriptSegment, TranscriptionResult


LOCAL_ENGINE_LABELS = {"qwen3": "Qwen3-ASR", "apple": "Apple 语音识别"}
QWEN3_MODEL_DIR_NAME = "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
_QWEN3_FILES = (
    "conv_frontend.onnx",
    "encoder.int8.onnx",
    "decoder.int8.onnx",
    "tokenizer/vocab.json",
    "tokenizer/merges.txt",
    "tokenizer/tokenizer_config.json",
)
SAMPLE_RATE = 16_000
# Qwen3-ASR keeps one utterance in a 1024-token context, which past about 30 s
# of speech overflows. Each window is cut at its quietest 100 ms after 16 s.
_WINDOW_SAMPLES = 28 * SAMPLE_RATE
_MIN_CUT_SAMPLES = 16 * SAMPLE_RATE
_FRAME_SAMPLES = SAMPLE_RATE // 10
# Below this RMS a window is silence; decoding it only invites made-up text.
_SILENCE_RMS = 0.002
_MAX_TOTAL_LEN = 1024
_MAX_NEW_TOKENS = 512
# What the model emits when it has nothing to transcribe.
_EMPTY_OUTPUTS = frozenset({"", "language", "language none"})
_SENTENCE_BREAK = re.compile(r"(?<=[。！？!?；;])\s*|(?<=[.])\s+")
_MIN_SENTENCE_CHARS = 4
_HELPER_LINE_LIMIT = 1024 * 1024
_APPLE_LOCALES = {"zh": "zh-CN", "en": "en-US", "ja": "ja-JP", "ko": "ko-KR"}
_TRADITIONAL_CHINESE = re.compile(r"^zh[-_](?:hant|tw|hk|mo)\b", re.IGNORECASE)
_APPLE_ERRORS = {
    "unsupported_locale": "Apple 语音识别不支持这个视频的语言（{locale}），请改用 Qwen3-ASR 或云端转写",
    "assets_unavailable": "macOS 没能准备好该语言的语音模型，请检查网络后重试",
    "unreadable_audio": "Apple 语音识别无法读取这段音频",
    "not_authorized": "Tidemark 没有语音识别权限，请在“系统设置 > 隐私与安全性 > 语音识别”中允许，或改用其他转写方式",
    "failed": "Apple 语音识别失败",
}

Progress = Callable[[int], Awaitable[None]]


class LocalAsrError(RuntimeError):
    pass


class _Stopped(Exception):
    pass


def qwen3_model_dir() -> Path:
    return settings.models_dir / QWEN3_MODEL_DIR_NAME


def qwen3_available() -> bool:
    model = qwen3_model_dir()
    return importlib.util.find_spec("sherpa_onnx") is not None and all(
        (model / name).is_file() for name in _QWEN3_FILES
    )


def apple_helper() -> Path | None:
    raw = settings.speech_helper_path.strip()
    if not raw:
        return None
    helper = Path(raw)
    return helper if helper.is_absolute() and helper.is_file() and os.access(helper, os.X_OK) else None


def local_engines_available() -> dict[str, bool]:
    return {"qwen3": qwen3_available(), "apple": apple_helper() is not None}


async def transcribe_locally(
    engine: str,
    audio_path: Path,
    *,
    language: str,
    hotwords: list[str],
    progress: Progress,
) -> TranscriptionResult:
    """Recognize ``audio_path`` with a local engine; ``progress`` gets whole percents."""
    if engine == "qwen3":
        return await _transcribe_with_qwen3(audio_path, hotwords, progress)
    if engine == "apple":
        return await _transcribe_with_apple(audio_path, language, hotwords, progress)
    raise ValueError(f"不是本机转写引擎：{engine}")


async def _transcribe_with_qwen3(
    audio_path: Path, hotwords: list[str], progress: Progress
) -> TranscriptionResult:
    if not qwen3_available():
        raise LocalAsrError("本机 Qwen3-ASR 模型尚未安装；可在设置中安装，或改用其他转写方式")
    stop = threading.Event()
    fraction = [0.0]
    task = asyncio.ensure_future(
        asyncio.to_thread(_qwen3_transcribe, audio_path, hotwords, stop, fraction)
    )
    reported = -1
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=2)
            percent = min(99, int(fraction[0] * 100))
            if not task.done() and percent != reported:
                reported = percent
                await progress(percent)
        return task.result()
    except asyncio.CancelledError:
        # The model keeps a CPU busy; stop it before letting the job go.
        stop.set()
        with suppress(Exception, _Stopped):
            await await_cancellation_safe(task)
        raise


def _qwen3_transcribe(
    audio_path: Path, hotwords: list[str], stop: threading.Event, fraction: list[float]
) -> TranscriptionResult:
    import sherpa_onnx

    ffmpeg = media_tools.require_media_tool("ffmpeg")
    total = max(_audio_seconds(audio_path) * SAMPLE_RATE, 1.0)
    model = qwen3_model_dir()
    recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=str(model / "conv_frontend.onnx"),
        encoder=str(model / "encoder.int8.onnx"),
        decoder=str(model / "decoder.int8.onnx"),
        tokenizer=str(model / "tokenizer"),
        num_threads=max(1, min(4, (os.cpu_count() or 2) // 2)),
        max_total_len=_MAX_TOTAL_LEN,
        max_new_tokens=_MAX_NEW_TOKENS,
        hotwords=",".join(word for word in hotwords if "," not in word),
    )
    segments: list[TranscriptSegment] = []
    for offset, samples in _speech_windows(ffmpeg, audio_path, stop):
        fraction[0] = offset / total
        if _rms(samples) < _SILENCE_RMS:
            continue
        stream = recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples.tolist())
        recognizer.decode_stream(stream)
        text = re.sub(r"\s+", " ", str(stream.result.text or "")).strip()
        if text.lower() in _EMPTY_OUTPUTS:
            continue
        begin_ms = offset * 1000 // SAMPLE_RATE
        end_ms = (offset + len(samples)) * 1000 // SAMPLE_RATE
        segments.extend(_sentence_segments(text, begin_ms, end_ms, len(segments)))
    if stop.is_set():
        raise _Stopped()
    if not segments:
        raise LocalAsrError("本机转写没有识别出语音")
    return TranscriptionResult(text="\n".join(segment.text for segment in segments), segments=segments)


def _audio_seconds(audio_path: Path) -> float:
    ffprobe = media_tools.require_media_tool("ffprobe")
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(audio_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    try:
        return max(float(json.loads(probe.stdout)["format"]["duration"]), 0.0)
    except (KeyError, TypeError, ValueError):
        return 0.0


def _speech_windows(ffmpeg: str, audio_path: Path, stop: threading.Event):
    """(first sample, samples) windows of 16 kHz mono audio, each cut at a quiet moment."""
    process = subprocess.Popen(
        [ffmpeg, "-v", "error", "-nostdin", "-i", str(audio_path), "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert process.stdout is not None
    buffer = array.array("f")
    offset = 0
    decoded_any = False
    try:
        eof = False
        while not stop.is_set():
            if not eof and len(buffer) < _WINDOW_SAMPLES:
                chunk = process.stdout.read((_WINDOW_SAMPLES - len(buffer)) * 4)
                eof = not chunk
                buffer.frombytes(chunk[: len(chunk) - len(chunk) % 4])
                decoded_any = decoded_any or bool(chunk)
                continue
            if not buffer:
                break
            cut = len(buffer) if eof else _quiet_cut(buffer)
            yield offset, buffer[:cut]
            offset += cut
            del buffer[:cut]
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
    if not stop.is_set() and (process.returncode != 0 or not decoded_any):
        raise LocalAsrError("无法读取音频，文件可能已损坏")


def _energy(samples: array.array) -> float:
    return sum(map(operator.mul, samples, samples))


def _frame_energy(samples: array.array, start: int) -> float:
    return _energy(samples[start : start + _FRAME_SAMPLES])


def _quiet_cut(samples: array.array) -> int:
    """The middle of the quietest 100 ms frame after _MIN_CUT_SAMPLES."""
    frames = range(_MIN_CUT_SAMPLES, len(samples) - _FRAME_SAMPLES + 1, _FRAME_SAMPLES)
    quietest = min(frames, key=lambda start: _frame_energy(samples, start), default=len(samples))
    return min(len(samples), quietest + _FRAME_SAMPLES // 2)


def _rms(samples: array.array) -> float:
    if not samples:
        return 0.0
    return math.sqrt(_energy(samples) / len(samples))


def _sentence_segments(text: str, begin_ms: int, end_ms: int, start_index: int) -> list[TranscriptSegment]:
    """One segment per sentence, timed in proportion to its length within the window."""
    pieces: list[str] = []
    for piece in (part.strip() for part in _SENTENCE_BREAK.split(text)):
        if not piece:
            continue
        if pieces and len(piece) < _MIN_SENTENCE_CHARS:
            pieces[-1] += piece
        else:
            pieces.append(piece)
    total = sum(len(piece) for piece in pieces) or 1
    segments: list[TranscriptSegment] = []
    cursor = begin_ms
    for index, piece in enumerate(pieces):
        span = (end_ms - begin_ms) * len(piece) // total
        piece_end = end_ms if index == len(pieces) - 1 else cursor + span
        segments.append(TranscriptSegment(f"s{start_index + len(segments) + 1}", cursor, piece_end, piece))
        cursor = piece_end
    return segments


def apple_locale(language: str) -> str:
    """The SpeechTranscriber locale for a spoken-language tag; Chinese when unknown."""
    tag = language.strip().replace("_", "-")
    if not tag:
        return _APPLE_LOCALES["zh"]
    if _TRADITIONAL_CHINESE.match(tag):
        return "zh-TW"
    primary = tag.split("-", 1)[0].lower()
    if primary == "zh" or (primary in _APPLE_LOCALES and "-" not in tag):
        return _APPLE_LOCALES[primary]
    return tag


async def _transcribe_with_apple(
    audio_path: Path, language: str, hotwords: list[str], progress: Progress
) -> TranscriptionResult:
    helper = apple_helper()
    if helper is None:
        raise LocalAsrError("App 缺少 Apple 语音识别组件，请重新安装 Tidemark")
    locale = apple_locale(language)
    # The request goes over stdin, so titles and paths stay off the command line.
    request = json.dumps(
        {"audio": str(audio_path), "locale": locale, "hints": hotwords[:24]}, ensure_ascii=False
    )
    process = await asyncio.create_subprocess_exec(
        str(helper),
        "transcribe",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=_HELPER_LINE_LIMIT,
    )
    segments: list[TranscriptSegment] = []
    failure = ""
    reported = -1
    try:
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(request.encode("utf-8") + b"\n")
            await process.stdin.drain()
            process.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass  # The helper exited early; its output says why.
        async for raw in process.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("event")
            if kind == "segment":
                text = re.sub(r"\s+", " ", str(event.get("text") or "")).strip()
                if text:
                    segments.append(
                        TranscriptSegment(
                            f"s{len(segments) + 1}",
                            max(int(event.get("begin_ms") or 0), 0),
                            max(int(event.get("end_ms") or 0), 0),
                            text,
                            language=locale,
                        )
                    )
            elif kind == "progress":
                percent = min(99, int(float(event.get("fraction") or 0) * 100))
                if percent != reported:
                    reported = percent
                    await progress(percent)
            elif kind == "error":
                failure = str(event.get("code") or "failed")
        returncode = await process.wait()
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await await_cancellation_safe(process.wait())
        raise
    if failure or returncode != 0:
        raise LocalAsrError(_APPLE_ERRORS.get(failure, _APPLE_ERRORS["failed"]).format(locale=locale))
    if not segments:
        raise LocalAsrError("Apple 语音识别没有识别出语音")
    return TranscriptionResult(text="\n".join(segment.text for segment in segments), segments=segments)
