"""The picture-reading agent with fake frames and a fake vision model; no ffmpeg, no network."""

from __future__ import annotations

import base64
import json
import random
from pathlib import Path

import pytest

from app import video_understanding
from app.messages import msg
from app.models import TranscriptSegment, TranscriptionResult, Usage, VideoMetadata
from app.video_understanding import (
    MAX_LOOKS,
    Shot,
    VideoUnderstanding,
    VideoUnderstandingError,
    shots_from_frames,
    storyboard,
)

WIDTH, HEIGHT = 32, 18
RISING = bytes(x * 8 for _y in range(HEIGHT) for x in range(WIDTH))
FALLING = bytes((WIDTH - 1 - x) * 8 for _y in range(HEIGHT) for x in range(WIDTH))
BLANK = bytes([100]) * (WIDTH * HEIGHT)
SPOKEN = TranscriptionResult(
    text="今天讲缓存\n看这段代码",
    segments=[TranscriptSegment("s1", 0, 3000, "今天讲缓存"), TranscriptSegment("s2", 3000, 6000, "看这段代码")],
)


def test_frames_group_into_shots_and_a_returning_picture_points_back() -> None:
    frames = [(0, RISING), (1000, RISING), (2000, RISING), (3000, FALLING), (4000, FALLING), (5000, BLANK), (6000, RISING), (7000, RISING)]
    shots = shots_from_frames(frames, 8000)

    assert [(s.number, s.begin_ms, s.end_ms, s.repeat_of) for s in shots] == [
        (1, 0, 3000, 0),
        (2, 3000, 6000, 0),
        (3, 6000, 8000, 1),  # the fade between is no shot of its own
    ]


def test_storyboard_keeps_every_distinct_shot_under_the_limit() -> None:
    shots = [Shot(1, 0, 1000, 0), Shot(2, 1000, 2000, 1), Shot(3, 2000, 3000, 0, repeat_of=1)]
    assert [shot.number for shot in storyboard(shots, SPOKEN, limit=5)] == [1, 2]


def test_storyboard_over_the_limit_keeps_the_shots_the_speaker_points_at() -> None:
    shots = [Shot(number, (number - 1) * 1000, number * 1000, number) for number in range(1, 13)]
    pointed = TranscriptionResult(
        text="看这段代码", segments=[TranscriptSegment("s1", 7000, 8000, "看这段代码")]
    )
    chosen = [shot.number for shot in storyboard(shots, pointed, limit=6)]

    assert len(chosen) == 6 and 8 in chosen
    assert chosen == sorted(chosen)


class FakeVision:
    def __init__(self, *replies: object) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[list, int]] = []

    async def look(self, messages: list, *, max_tokens: int):
        self.calls.append((messages, max_tokens))
        reply = self.replies.pop(0)
        return (reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)), Usage(input_tokens=100, output_tokens=10)


@pytest.fixture
def fake_video(tmp_path: Path, monkeypatch):
    frames = [(0, RISING), (1000, RISING), (2000, RISING), (3000, FALLING), (4000, FALLING), (6000, RISING)]
    extracted: list[tuple[int, int, object]] = []

    def extract_frame(_ffmpeg, _video, at_ms, _output, *, box, crop=None):
        extracted.append((at_ms, box, crop))
        return f"jpeg-{at_ms}-{box}".encode()

    monkeypatch.setattr("app.media_tools.find_media_tool", lambda name: name)
    monkeypatch.setattr(video_understanding, "_index_video", lambda *_args: frames)
    monkeypatch.setattr(video_understanding, "_video_duration_ms", lambda _video: 8000)
    monkeypatch.setattr(video_understanding, "extract_frame", extract_frame)
    video = tmp_path / "video.mkv"
    video.write_bytes(b"picture")
    return video, extracted


async def _read(client: FakeVision, video: Path) -> tuple:
    stages: list[str] = []

    async def progress(stage: str) -> None:
        stages.append(stage)

    metadata = VideoMetadata("u", "u", title="缓存入门", author="示例作者")
    return await VideoUnderstanding(client).read(video, metadata, SPOKEN, progress), stages


def _text_parts(messages: list) -> str:
    return "\n".join(part["text"] for message in messages for part in message["content"] if "text" in part)


@pytest.mark.asyncio
async def test_glance_look_and_zoom_read_what_the_words_leave_out(fake_video) -> None:
    video, extracted = fake_video
    client = FakeVision(
        {
            "visual_role": "essential",
            "overview": "幻灯片讲解，讲者画外音",
            "findings": [
                {"shot": 1, "kind": "屏幕文字", "text": "缓存三问"},
                {"shot": 2, "kind": "代码", "text": "get(k)"},
                {"shot": 99, "kind": "代码", "text": "不存在的镜头"},
                {"shot": 1, "kind": "装饰", "text": ""},
            ],
            "looks": [{"shot": 2, "focus": "完整代码"}, {"shot": 2}, {"shot": "镜头 7"}],
        },
        {
            "readings": [{"shot": 2, "kind": "代码", "text": "def get(k):\n    return cache[k]"}],
            "zoom": [
                {"shot": 2, "crop": [0.5, 0.5, 1, 1], "focus": "右下角注释"},
                {"shot": 2, "crop": [0, 0, 0.01, 0.01]},
                {"shot": 2, "crop": "整张"},
            ],
        },
        {"readings": [{"shot": 2, "kind": "代码", "text": "# O(1)"}]},
    )

    reading, stages = await _read(client, video)

    assert [(f.finding_id, f.begin_ms, f.end_ms, f.kind, f.text) for f in reading.findings] == [
        ("v1", 0, 8000, "画面概况", "幻灯片讲解，讲者画外音"),
        ("v2", 0, 3000, "屏幕文字", "缓存三问"),
        # The close reading replaces what the thumbnail showed of that shot.
        ("v3", 3000, 6000, "代码", "def get(k):\n    return cache[k]"),
        ("v4", 3000, 6000, "代码", "# O(1)"),
    ]
    assert (reading.shots, reading.looks, reading.input_tokens, reading.output_tokens) == (3, 2, 300, 30)
    assert stages == [msg("stage.vision_index"), msg("stage.vision_glance"), msg("stage.vision_look", done=1, total=1), msg("stage.vision_zoom")]
    # Thumbnails mid-shot; the close look after slide builds; one crop that is big enough.
    assert extracted == [(1500, 384, None), (4500, 384, None), (5400, 1280, None), (5400, 1024, (0.5, 0.5, 1.0, 1.0))]
    glance = _text_parts(client.calls[0][0])
    assert "视频标题：缓存入门" in glance and "全片共 3 个镜头，下面是其中 2 个" in glance
    assert "镜头 2｜00:03–00:06｜字幕：看这段代码｜指向画面：代码" in glance
    look = _text_parts(client.calls[1][0])
    assert "镜头 2｜00:03–00:06｜要读：完整代码｜字幕：看这段代码" in look
    images = [part["image"] for part in client.calls[1][0][1]["content"] if "image" in part]
    assert images == ["data:image/jpeg;base64," + base64.b64encode(b"jpeg-5400-1280").decode()]


@pytest.mark.asyncio
async def test_a_talking_head_stops_after_the_glance(fake_video) -> None:
    video, extracted = fake_video
    client = FakeVision({
        "visual_role": "incidental",
        "overview": "口播",
        "findings": [{"shot": 1, "kind": "场景", "text": "书架"}],
        "looks": [{"shot": 1}],
    })

    reading, stages = await _read(client, video)

    assert (reading.findings, reading.overview, reading.looks, len(client.calls)) == ([], "", 0, 1)
    assert stages == [msg("stage.vision_index"), msg("stage.vision_glance")]
    assert [box for _at, box, _crop in extracted] == [384, 384]


@pytest.mark.asyncio
async def test_close_looks_are_bounded_and_batched(fake_video, monkeypatch) -> None:
    video, _extracted = fake_video
    # Seeded noise gives each frame its own hash, so every one is a distinct shot.
    frames = [(index * 2000, random.Random(index).randbytes(WIDTH * HEIGHT)) for index in range(12)]
    monkeypatch.setattr(video_understanding, "_index_video", lambda *_args: frames)
    numbers = list(range(1, 13))
    client = FakeVision(
        {"visual_role": "essential", "overview": "", "findings": [], "looks": [{"shot": n} for n in numbers]},
        {"readings": []},
        {"readings": []},
    )

    reading, stages = await _read(client, video)

    assert reading.looks == MAX_LOOKS
    assert [len([p for p in call[0][1]["content"] if "image" in p]) for call in client.calls[1:]] == [4, 4]
    assert stages[2:] == [msg("stage.vision_look", done=4, total=8), msg("stage.vision_look", done=8, total=8)]


@pytest.mark.asyncio
async def test_a_reply_that_is_not_json_is_an_error(fake_video) -> None:
    video, _extracted = fake_video
    with pytest.raises(VideoUnderstandingError, match=r"vision\.invalid_reply"):
        await _read(FakeVision("我看不清"), video)


@pytest.mark.parametrize(
    ("crop", "expected"),
    [
        ([0, 0, 1, 1], (0.0, 0.0, 1.0, 1.0)),
        ([-1, 0.2, 2, 0.8], (0.0, 0.2, 1.0, 0.8)),
        ([0.5, 0.5, 0.52, 0.9], None),
        ([0.1, 0.1, 0.2, 0.2], None),
        (["a", 0, 1, 1], None),
        ([0, 0, 1], None),
    ],
)
def test_crop_requests_are_clamped_and_tiny_ones_dropped(crop, expected) -> None:
    assert VideoUnderstanding._crop(crop) == expected


def test_the_picture_rule_appears_only_when_the_material_has_picture_segments() -> None:
    from app.organizer_protocols import (
        analysis_system_prompt,
        has_visual_segments,
        render_system_prompt,
        review_system_prompt,
        transcript_lines,
    )
    from app.models import VisualFinding, VisualReading

    material = VisualReading(findings=[VisualFinding("v1", 0, 6000, "代码", "def get(k):\n    return cache[k]")]).merged_into(SPOKEN)

    assert has_visual_segments(material) and not has_visual_segments(SPOKEN)
    assert transcript_lines(material).splitlines() == [
        "<s1> 今天讲缓存",
        "<v1> 画面：代码：def get(k):",
        "      return cache[k]",
        "<s2> 看这段代码",
    ]
    for build in (analysis_system_prompt, render_system_prompt, review_system_prompt):
        assert "标“画面”的句段" in build("# 规则", with_visuals=True, language="zh")
        # Without video understanding the prompts stay as they were.
        plain = build("# 规则", language="zh")
        assert "画面" not in plain and plain == build("# 规则", with_visuals=False, language="zh")
