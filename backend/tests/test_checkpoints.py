import json
from dataclasses import asdict
from pathlib import Path

import pytest

from app.checkpoints import CheckpointPathError, JobCheckpointStore
from app.messages import msg
from app.models import (
    Analysis,
    CategoryDecision,
    ContentUnit,
    Evidence,
    OrganizedNote,
    SearchSource,
    TranscriptSegment,
    TranscriptionResult,
    Usage,
    VideoMetadata,
)

SOURCE_URL = "https://v.douyin.com/source"


def make_store(tmp_path: Path, job_id: str = "job-1") -> JobCheckpointStore:
    work_dir = tmp_path / "jobs" / job_id
    work_dir.mkdir(parents=True)
    return JobCheckpointStore(tmp_path / "jobs", work_dir, expected_job_id=job_id)


def test_work_dir_must_stay_under_root_match_job_id_and_hold_no_symlinks(tmp_path: Path) -> None:
    jobs_root = tmp_path / "jobs"
    (tmp_path / "job-1").mkdir()
    (jobs_root / "other").mkdir(parents=True)
    with pytest.raises(CheckpointPathError, match=r"checkpoint\.work_dir_outside"):
        JobCheckpointStore(jobs_root, tmp_path / "job-1", expected_job_id="job-1")
    with pytest.raises(CheckpointPathError, match=r"checkpoint\.work_dir_mismatch"):
        JobCheckpointStore(jobs_root, jobs_root / "other", expected_job_id="job-1")

    store = make_store(tmp_path, "job-2")
    (tmp_path / "outside.mp3").write_bytes(b"outside")
    store.audio_path.symlink_to(tmp_path / "outside.mp3")
    with pytest.raises(CheckpointPathError, match=r"checkpoint\.(work_dir_)?symlink"):
        JobCheckpointStore(store.jobs_root, store.work_dir, expected_job_id="job-2")


def test_structured_transcript_roundtrips_segments(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    segments = [
        TranscriptSegment("s1", 100, 200, "结构化", "zh", speaker="说话人1", uncertain_spans=["结构"]),
        TranscriptSegment("s2", 200, 300, "转写", "zh", speaker="说话人2"),
    ]
    store.save_transcription(TranscriptionResult(text="结构化转写", segments=segments))

    assert sorted(path.name for path in store.work_dir.iterdir()) == ["transcript.json"]
    assert store.load_transcription().segments == segments


def test_download_checkpoint_requires_matching_source_and_audio_digest(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.audio_path.write_bytes(b"audio")
    store.save_download(
        SOURCE_URL, VideoMetadata(SOURCE_URL, "https://www.douyin.com/video/123", video_id="123"), audio=True
    )

    restored = store.load_download(SOURCE_URL)
    assert restored.metadata.video_id == "123"
    assert restored.covers(transcript=True, video=False)
    assert not restored.covers(transcript=True, video=True)
    assert store.load_download("https://v.douyin.com/other") is None
    store.audio_path.write_bytes(b"changed")
    assert not store.load_download(SOURCE_URL).covers(transcript=True, video=False)


def test_download_checkpoint_keeps_the_picture_and_drops_it_when_changed(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    video = store.work_dir / "video.mkv"
    video.write_bytes(b"picture")
    metadata = VideoMetadata(SOURCE_URL, "https://www.youtube.com/watch?v=a", video_id="youtube:a")
    # Creator subtitles stood in for the audio, so only the picture was kept.
    store.save_download(SOURCE_URL, metadata, audio=False, video_path=video)

    restored = store.load_download(SOURCE_URL)
    assert restored.video_path == video
    assert restored.covers(transcript=False, video=True)
    assert not restored.covers(transcript=True, video=True)
    video.write_bytes(b"other")
    assert store.load_download(SOURCE_URL).video_path is None

    store.discard_kept_video()
    assert not video.exists()


@pytest.mark.parametrize("name", ["source.mkv", "video.txt", "../video.mkv"])
def test_download_checkpoint_refuses_a_picture_outside_the_kept_names(tmp_path: Path, name: str) -> None:
    store = make_store(tmp_path)
    video = store.work_dir / name
    video.write_bytes(b"picture")
    with pytest.raises(ValueError):
        store.save_download(SOURCE_URL, VideoMetadata(SOURCE_URL, SOURCE_URL, video_id="1"), audio=False, video_path=video)


def test_visual_checkpoint_belongs_to_its_transcript_and_merges_in_time_order(tmp_path: Path) -> None:
    from app.models import VISUAL_SPEAKER, VisualFinding, VisualReading

    store = make_store(tmp_path)
    spoken = TranscriptionResult(
        text="先看代码\n然后运行",
        segments=[TranscriptSegment("s1", 0, 4000, "先看代码"), TranscriptSegment("s2", 9000, 12000, "然后运行")],
    )
    store.save_transcription(spoken)
    reading = VisualReading(
        findings=[VisualFinding("v1", 0, 9000, "代码", "print('hi')")], shots=3, looks=1, input_tokens=900
    )
    store.save_visual(spoken.text, reading)

    assert store.load_visual(spoken) == reading
    assert store.load_visual(TranscriptionResult.from_text("别的转写")) is None
    material = store.load_material()
    assert [segment.segment_id for segment in material.segments] == ["s1", "v1", "s2"]
    assert material.segments[1].speaker == VISUAL_SPEAKER
    assert material.segments[1].text == "代码：print('hi')"


def _loaders(store: JobCheckpointStore):
    store.audio_path.write_bytes(b"audio")
    store.organized_path.write_text("# 正文", encoding="utf-8")
    return {
        "organized": (store.organized_result_path, store.load_organized),
        "research": (store.research_path, lambda: store.load_research("转写内容")),
        "download": (store.download_result_path, lambda: store.load_download(SOURCE_URL)),
        "draft": (store.draft_path, store.load_draft),
        "transcript": (store.transcript_json_path, store.load_transcription),
    }


@pytest.mark.parametrize("kind", ["organized", "research", "download", "draft", "transcript"])
@pytest.mark.parametrize("content", [b"\xff\xfe", "{损坏".encode(), b"[]", b"[" * 5000])
def test_unreadable_checkpoint_is_ignored(tmp_path: Path, kind: str, content: bytes) -> None:
    store = make_store(tmp_path)
    path, load = _loaders(store)[kind]
    path.write_bytes(content)

    if kind == "draft" and content != b"\xff\xfe":
        assert load() == content.decode()
    else:
        assert load() is None


@pytest.mark.parametrize("kind", ["organized", "research", "download", "draft", "transcript"])
def test_checkpoint_symlink_error_is_not_swallowed(tmp_path: Path, kind: str) -> None:
    store = make_store(tmp_path)
    path, load = _loaders(store)[kind]
    (tmp_path / "outside.txt").write_text("{}", encoding="utf-8")
    path.symlink_to(tmp_path / "outside.txt")

    with pytest.raises(CheckpointPathError, match=r"checkpoint\.(work_dir_)?symlink"):
        load()


@pytest.mark.parametrize(
    "payload",
    [
        '{"schema_version": 1, "text": "", "segments": []}',
        '{"schema_version": 1, "text": "x", "segments": [{"text": "x", "speaker_id": Infinity}]}',
        '{"schema_version": 1, "text": "x", "segments": 5}',
        '{"schema_version": 1, "text": "x", "segments": [{"text": "x", "begin_ms": "bad"}]}',
    ],
)
def test_invalid_structured_transcript_is_ignored(tmp_path: Path, payload: str) -> None:
    store = make_store(tmp_path)
    store.transcript_json_path.write_text(payload, encoding="utf-8")

    assert store.load_transcription() is None


def test_wrong_collection_shapes_are_dropped_not_split(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.save_organized(
        OrganizedNote("标题", "Java", "# 标题\n", unresolved=["原值"]),
        Usage(repair_reasons=["原修复"], review_reasons=["原复核"]),
        Analysis("标题", "Java", "知识讲解"),
    )
    payload = json.loads(store.organized_result_path.read_text(encoding="utf-8"))
    payload["note"]["unresolved"] = "不得按字符拆分"
    payload["usage"]["review_reasons"] = ["保留", 1, None]
    store.organized_result_path.write_text(json.dumps(payload), encoding="utf-8")
    note, usage, _analysis = store.load_organized()
    assert (note.unresolved, usage.review_reasons) == ([], ["保留"])

    store.save_research(
        "转写内容", Analysis("标题", "Java", "知识讲解"),
        [Evidence("查询", "原因", "摘要", fetched_excerpts=[{"text": "摘录"}])], Usage(),
    )
    payload = json.loads(store.research_path.read_text(encoding="utf-8"))
    payload["analysis"]["tags"] = "不得按字符拆分"
    payload["analysis"]["content_units"] = [{**asdict(ContentUnit("u1", "claim", "主张")), "source_segment_ids": "s1"}]
    payload["evidence"][0]["sources"] = "不得按字符拆分"
    store.research_path.write_text(json.dumps(payload), encoding="utf-8")
    analysis, evidence, _usage = store.load_research("转写内容")
    assert analysis.tags == []
    assert analysis.content_units[0].source_segment_ids == []
    assert evidence[0].sources == []

    payload["analysis"] = "不是对象"
    store.research_path.write_text(json.dumps(payload), encoding="utf-8")
    assert store.load_research("转写内容") is None


def test_checkpoints_roundtrip_note_usage_analysis_and_research_state(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    note = OrganizedNote(
        "注意点笔记", "机器学习/系统设计", "# 注意点\n\n正文内容", unresolved=["待核实项"],
        sources=[SearchSource("来源标题", "https://example.com/article")],
    )
    usage = Usage(
        input_tokens=12, output_tokens=34, search_rounds=2, repair_used=True, repair_reasons=["r1"],
        review_used=True, review_model="deepseek-v4-flash", review_status="pass", review_reasons=["原因"],
        research_state={"status": "paused", "search_count": 7, "query_cache": {"官方定义": {"items": []}}},
    )
    analysis = Analysis(
        "注意点笔记", "机器学习/系统设计", "经验复盘",
        verification_queries=[{"query": "q", "reason": "r", "critical": True, "unit_ids": ["u1"]}],
        tags=["机器学习", "系统设计"],
        content_units=[
            ContentUnit("u1", "claim", "正文", source_segment_ids=["s1"], importance="core", confidence="high",
                        verification_required=True, claim_type="")
        ],
        category_decision=CategoryDecision("机器学习/系统设计", "high", "主题明确", candidate_path="机器学习", reviewed_by="user"),
    )
    evidence = [Evidence("q", "r", "已确认", sources=note.sources, status="verified", unit_ids=["u1"])]

    store.save_organized(note, usage, analysis)
    store.save_research("转写内容", analysis, evidence, usage)

    restored_note, restored_usage, restored_analysis = store.load_organized()
    research_analysis, restored_evidence, research_usage = store.load_research("转写内容")
    assert restored_note == note
    assert asdict(restored_analysis) == asdict(analysis) == asdict(research_analysis)
    assert restored_evidence == evidence
    for restored in (restored_usage, research_usage):
        assert asdict(restored) == asdict(usage)
    assert store.load_research("其他转写") is None


@pytest.mark.parametrize(("stored", "upgraded"), [
    ("检索服务连续三次临时失败，未切换其他服务", msg("research.temporary_failures").to_dict()),
    ("", None),
])
def test_version_1_research_and_organized_checkpoints_keep_the_draft_with_a_coded_stop_reason(
    tmp_path: Path, stored: str, upgraded
) -> None:
    store = make_store(tmp_path)
    note = OrganizedNote("笔记", "Java", "# 笔记\n")
    usage = Usage(research_state={"status": "paused", "search_count": 3, "stop_reason": upgraded})
    analysis = Analysis("笔记", "Java", "知识讲解")
    store.save_organized(note, usage, analysis)
    store.save_research("转写内容", analysis, [], usage)
    for path in (store.organized_result_path, store.research_path):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema_version"] = 1
        payload["usage"]["research_state"]["stop_reason"] = stored
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    restored_note, organized_usage, _ = store.load_organized()
    _, _, research_usage = store.load_research("转写内容")
    assert restored_note == note
    for restored in (organized_usage, research_usage):
        assert restored.research_state == {"status": "paused", "search_count": 3, "stop_reason": upgraded}
