import pytest

from app.models import TranscriptionResult
from app.subtitles import covers_speech, creator_subtitle_track, parse_subtitles, spoken_language


def test_webvtt_cues_lose_markup_and_merge_into_sentences() -> None:
    vtt = (
        "﻿WEBVTT\nKind: captions\n\n"
        "NOTE written by the creator\n\n"
        "STYLE\n::cue { color: white }\n\n"
        "intro\n00:00:01.000 --> 00:00:02.500 align:start\n<c.colorE5E5E5>Redis</c> 是 一个\n\n"
        "00:00:02.500 --> 00:00:04.000\n内存&amp;数据库。\n\n"
        "00:00:09.000 --> 00:00:10.000\nNext <i>topic</i>\n\n"
        "1:00:00.000 --> 1:00:01.000\n一小时后\n"
    )
    result = parse_subtitles(vtt, "zh-Hans")

    assert [(s.segment_id, s.begin_ms, s.end_ms, s.text) for s in result.segments] == [
        ("s1", 1000, 4000, "Redis 是一个内存&数据库。"),
        ("s2", 9000, 10000, "Next topic"),
        ("s3", 3_600_000, 3_601_000, "一小时后"),
    ]
    assert result.segments[0].language == "zh-Hans"
    assert result.text == "Redis 是一个内存&数据库。\nNext topic\n一小时后"


def test_srt_cues_parse_with_comma_millis_and_crlf() -> None:
    srt = "1\r\n00:00:00,000 --> 00:00:02,000\r\nfirst line\r\nsecond line\r\n\r\n2\r\n00:00:05,5 --> 00:00:06,000\r\nlater\r\n"
    result = parse_subtitles(srt, "en")

    assert [(s.begin_ms, s.end_ms, s.text) for s in result.segments] == [
        (0, 2000, "first line second line"),
        (5500, 6000, "later"),
    ]


def test_segments_break_at_a_sentence_end_a_gap_or_twelve_seconds() -> None:
    def cue(begin: int, end: int, text: str) -> str:
        return f"00:00:{begin:02d}.000 --> 00:00:{end:02d}.000\n{text}\n\n"

    vtt = "WEBVTT\n\n" + cue(0, 5, "一") + cue(5, 10, "二") + cue(10, 14, "三") + cue(14, 15, "完。") + cue(15, 16, "新句")
    texts = [segment.text for segment in parse_subtitles(vtt, "zh").segments]

    assert texts == ["一二", "三完。", "新句"]


def test_rolling_repeated_cues_are_kept_once() -> None:
    vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n同一句\n\n00:00:02.000 --> 00:00:03.000\n同一句\n"
    result = parse_subtitles(vtt, "zh")
    assert [(s.text, s.end_ms) for s in result.segments] == [("同一句", 3000)]


def test_spoken_language_comes_from_the_extractor_or_the_original_caption() -> None:
    assert spoken_language({"language": "ja"}) == "ja"
    assert spoken_language({"automatic_captions": {"en": [], "ko-orig": []}}) == "ko"
    assert spoken_language({}) == ""


@pytest.mark.parametrize(
    ("subtitles", "expected"),
    [
        ({"zh-Hant": [{"ext": "vtt", "url": "t"}], "zh-Hans": [{"ext": "vtt", "url": "s"}]}, "zh-Hans"),
        ({"zh-TW": [{"ext": "vtt", "url": "t"}], "zh-CN": [{"ext": "srt", "url": "s"}]}, "zh-CN"),
        ({"zh": [{"ext": "vtt", "url": "z"}], "zh-Hans": [{"ext": "vtt", "url": "s"}]}, "zh"),
        ({"zh-Hans": [{"ext": "json3", "url": "s"}]}, None),
        ({"live_chat": [{"ext": "vtt", "url": "c"}], "ai-zh": [{"ext": "vtt", "url": "a"}]}, None),
        ({"en": [{"ext": "vtt", "url": "e"}]}, None),
    ],
)
def test_creator_track_matches_the_spoken_language_and_prefers_simplified(subtitles: dict, expected) -> None:
    track = creator_subtitle_track({"language": "zh", "subtitles": subtitles})
    assert (track.language if track else None) == expected


def test_no_spoken_language_means_no_track() -> None:
    assert creator_subtitle_track({"subtitles": {"zh": [{"ext": "vtt", "url": "z"}]}}) is None


def test_inline_track_data_is_kept_for_bilibili() -> None:
    track = creator_subtitle_track({"language": "zh", "subtitles": {"zh-CN": [{"ext": "srt", "data": "1\n"}]}})
    assert (track.url, track.data) == ("", "1\n")


def test_coverage_needs_thirty_percent_of_the_duration() -> None:
    vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\n字幕\n"
    result = parse_subtitles(vtt, "zh")

    assert covers_speech(result, 10)
    assert not covers_speech(result, 11)
    assert covers_speech(result, None)
    assert not covers_speech(TranscriptionResult(""), 10)
