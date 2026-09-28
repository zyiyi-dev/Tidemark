import json
from dataclasses import asdict
from pathlib import Path

import pytest

from app import checkpoints
from app.checkpoints import CheckpointPathError, JobCheckpointStore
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


def make_store(tmp_path: Path, job_id: str = "job-1") -> JobCheckpointStore:
    jobs_root = tmp_path / "jobs"
    work_dir = jobs_root / job_id
    work_dir.mkdir(parents=True)
    return JobCheckpointStore(jobs_root, work_dir, expected_job_id=job_id)


def test_work_dir_must_stay_under_root_and_match_job_id(tmp_path: Path) -> None:
    jobs_root = tmp_path / "jobs"
    jobs_root.mkdir()
    outside = tmp_path / "job-1"
    outside.mkdir()
    with pytest.raises(CheckpointPathError, match="越出"):
        JobCheckpointStore(jobs_root, outside, expected_job_id="job-1")

    wrong = jobs_root / "other"
    wrong.mkdir()
    with pytest.raises(CheckpointPathError, match="任务 ID"):
        JobCheckpointStore(jobs_root, wrong, expected_job_id="job-1")


def test_checkpoint_symlink_is_rejected(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(b"outside")
    store.audio_path.symlink_to(outside)

    with pytest.raises(CheckpointPathError, match="符号链接"):
        JobCheckpointStore(
            store.jobs_root,
            store.work_dir,
            expected_job_id="job-1",
        )


def test_structured_transcript_roundtrips_segments(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    result = TranscriptionResult(
        text="结构化转写",
        segments=[
            TranscriptSegment(
                "s1",
                100,
                200,
                "结构化转写",
                "zh",
                speaker="说话人1",
                uncertain_spans=["转写"],
            )
        ],
    )
    store.save_transcription(result)

    saved = json.loads(store.transcript_json_path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == checkpoints.CHECKPOINT_VERSION
    assert saved["segments"][0]["begin_ms"] == 100
    assert sorted(path.name for path in store.work_dir.iterdir()) == ["transcript.json"]
    loaded = store.load_transcription()
    assert loaded.segments[0].language == "zh"
    assert loaded.segments[0].uncertain_spans == ["转写"]


def test_download_sidecar_requires_matching_source_and_audio_digest(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    source_url = "https://v.douyin.com/source"
    store.audio_path.write_bytes(b"audio")
    metadata = VideoMetadata(
        source_url=source_url,
        canonical_url="https://www.douyin.com/video/123",
        title="标题",
        video_id="123",
    )
    store.save_download(source_url, metadata)

    restored = store.load_download(source_url)
    assert restored is not None
    assert restored.video_id == "123"
    assert store.load_download("https://v.douyin.com/other") is None

    store.audio_path.write_bytes(b"changed")
    assert store.load_download(source_url) is None


@pytest.mark.parametrize("bad_json", ["{损坏的 JSON", "[]"])
def test_corrupted_organized_result_json_is_ignored(
    tmp_path: Path, bad_json: str
) -> None:
    store = make_store(tmp_path)
    store.organized_path.write_text("合法 markdown 正文", encoding="utf-8")
    store.organized_result_path.write_text(bad_json, encoding="utf-8")
    assert (
        checkpoints.load_organized_checkpoint(
            store.organized_path, store.organized_result_path
        )
        is None
    )


@pytest.mark.parametrize("bad_json", ["{损坏", "[]"])
def test_corrupted_research_checkpoint_json_is_ignored(
    tmp_path: Path, bad_json: str
) -> None:
    store = make_store(tmp_path)
    store.research_path.write_text(bad_json, encoding="utf-8")
    assert (
        checkpoints.load_research_checkpoint(store.research_path, "转写内容") is None
    )


@pytest.mark.parametrize("checkpoint_kind", ["organized", "research", "download", "draft"])
def test_checkpoint_non_utf8_content_is_ignored(
    tmp_path: Path, checkpoint_kind: str
) -> None:
    store = make_store(tmp_path)
    if checkpoint_kind == "organized":
        store.organized_path.write_text("# 正文", encoding="utf-8")
        store.organized_result_path.write_bytes(b"\xff\xfe")
        restored = store.load_organized()
    elif checkpoint_kind == "research":
        store.research_path.write_bytes(b"\xff\xfe")
        restored = store.load_research("转写内容")
    elif checkpoint_kind == "download":
        store.audio_path.write_bytes(b"audio")
        store.download_result_path.write_bytes(b"\xff\xfe")
        restored = store.load_download("https://v.douyin.com/source")
    else:
        store.draft_path.write_bytes(b"\xff\xfe")
        restored = store.load_draft()

    assert restored is None


@pytest.mark.parametrize("checkpoint_kind", ["organized", "research", "download", "draft"])
def test_checkpoint_read_oserror_is_ignored(
    tmp_path: Path, monkeypatch, checkpoint_kind: str
) -> None:
    store = make_store(tmp_path)
    if checkpoint_kind == "organized":
        store.organized_path.write_text("# 正文", encoding="utf-8")
        store.organized_result_path.write_text("{}", encoding="utf-8")
        target = store.organized_result_path
        load = store.load_organized
    elif checkpoint_kind == "research":
        store.research_path.write_text("{}", encoding="utf-8")
        target = store.research_path
        load = lambda: store.load_research("转写内容")
    elif checkpoint_kind == "download":
        store.audio_path.write_bytes(b"audio")
        store.download_result_path.write_text("{}", encoding="utf-8")
        target = store.download_result_path
        load = lambda: store.load_download("https://v.douyin.com/source")
    else:
        store.draft_path.write_text("# 草稿", encoding="utf-8")
        target = store.draft_path
        load = store.load_draft
    original_read_text = Path.read_text

    def fail_target_read(path: Path, *args, **kwargs) -> str:
        if path == target:
            raise OSError("模拟读取失败")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_target_read)

    assert load() is None


@pytest.mark.parametrize("checkpoint_kind", ["organized", "research", "download", "draft"])
def test_checkpoint_symlink_error_is_not_swallowed(
    tmp_path: Path, checkpoint_kind: str
) -> None:
    store = make_store(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("{}", encoding="utf-8")
    if checkpoint_kind == "organized":
        store.organized_path.symlink_to(outside)
        load = store.load_organized
    elif checkpoint_kind == "research":
        store.research_path.symlink_to(outside)
        load = lambda: store.load_research("转写内容")
    elif checkpoint_kind == "download":
        store.audio_path.write_bytes(b"audio")
        store.download_result_path.symlink_to(outside)
        load = lambda: store.load_download("https://v.douyin.com/source")
    else:
        store.draft_path.symlink_to(outside)
        load = store.load_draft

    with pytest.raises(CheckpointPathError, match="符号链接"):
        load()


def test_research_checkpoint_rejects_non_mapping_analysis(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    payload = {
        "schema_version": checkpoints.CHECKPOINT_VERSION,
        "transcript_sha256": checkpoints.content_sha256("转写内容"),
        "analysis": "不是对象",
        "evidence": [],
        "usage": {},
    }
    store.research_path.write_text(json.dumps(payload), encoding="utf-8")

    assert store.load_research("转写内容") is None


def test_organized_checkpoint_does_not_split_scalar_list_fields(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    checkpoints.save_organized_checkpoint(
        store.organized_path,
        store.organized_result_path,
        OrganizedNote("标题", "Java", "# 标题\n", unresolved=["原值"]),
        Usage(repair_reasons=["原修复"], review_reasons=["原复核"]),
        Analysis("标题", "Java", "知识讲解"),
    )
    payload = json.loads(store.organized_result_path.read_text(encoding="utf-8"))
    payload["note"]["unresolved"] = "不得按字符拆分"
    payload["usage"]["repair_reasons"] = "不得按字符拆分"
    payload["usage"]["review_reasons"] = ["保留", 1, None]
    store.organized_result_path.write_text(json.dumps(payload), encoding="utf-8")

    restored = store.load_organized()

    assert restored is not None
    note, usage, _analysis = restored
    assert note.unresolved == []
    assert usage.repair_reasons == []
    assert usage.review_reasons == ["保留"]


def test_research_checkpoint_sanitizes_nested_collection_shapes(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    checkpoints.save_research_checkpoint(
        store.research_path,
        "转写内容",
        Analysis("标题", "Java", "知识讲解"),
        [Evidence("查询", "原因", "摘要", fetched_excerpts=[{"text": "摘录"}])],
        Usage(),
    )
    payload = json.loads(store.research_path.read_text(encoding="utf-8"))
    payload["analysis"]["verification_queries"] = "不得按字符拆分"
    payload["analysis"]["tags"] = "不得按字符拆分"
    payload["analysis"]["content_units"] = [
        {**asdict(ContentUnit("u1", "claim", "主张")), "source_segment_ids": "s1"}
    ]
    payload["evidence"][0]["sources"] = "不得按字符拆分"
    payload["evidence"][0]["fetched_excerpts"] = "不得按字符拆分"
    payload["usage"]["repair_reasons"] = "不得按字符拆分"
    store.research_path.write_text(json.dumps(payload), encoding="utf-8")

    restored = store.load_research("转写内容")

    assert restored is not None
    analysis, evidence, usage = restored
    assert analysis.verification_queries == []
    assert analysis.tags == []
    assert analysis.content_units[0].source_segment_ids == []
    assert evidence[0].sources == []
    assert evidence[0].fetched_excerpts == []
    assert usage.repair_reasons == []


def test_research_checkpoint_roundtrip_keeps_state_and_unit_associations_without_keys(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path, job_id="research-state")
    analysis = Analysis(
        "研究状态",
        "Java",
        "知识讲解",
        verification_queries=[
            {"query": "官方定义", "reason": "外部事实", "unit_ids": ["u1"]}
        ],
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "字幕中的原句",
                claim_type="external_fact",
                verification_required=True,
            )
        ],
    )
    evidence = [
        Evidence(
            "官方定义",
            "外部事实",
            "已确认",
            sources=[SearchSource("官方", "https://official.example/doc")],
            status="verified",
            confidence="high",
            unit_ids=["u1"],
        )
    ]
    usage = Usage(
        search_rounds=7,
        research_state={
            "provider": "bailian",
            "status": "paused",
            "search_count": 7,
            "read_count": 2,
            "elapsed_seconds": 12.5,
            "current_query": "官方定义",
            "stop_reason": "用户停止",
            "actions": [{"type": "search", "query": "官方定义"}],
            "query_cache": {"官方定义": {"items": []}},
            "api_key": "fc-" + "should-never-persist",
        },
    )

    store.save_research("转写内容", analysis, evidence, usage)
    payload_text = store.research_path.read_text(encoding="utf-8")
    assert "fc-" + "should-never-persist" not in payload_text

    restored = store.load_research("转写内容")
    assert restored is not None
    restored_analysis, restored_evidence, restored_usage = restored
    assert restored_analysis.content_units[0].claim_type == "external_fact"
    assert restored_analysis.verification_queries[0]["unit_ids"] == ["u1"]
    assert restored_evidence[0].unit_ids == ["u1"]
    assert restored_usage.research_state["status"] == "paused"
    assert restored_usage.research_state["search_count"] == 7
    assert restored_usage.research_state["query_cache"] == {"官方定义": {"items": []}}
    assert "api_key" not in restored_usage.research_state


def test_empty_claim_type_roundtrips_unchanged(tmp_path: Path) -> None:
    store = make_store(tmp_path, job_id="empty-claim-type")
    analysis = Analysis(
        "缺类型主张",
        "待归类",
        "知识讲解",
        content_units=[
            ContentUnit(
                "u1",
                "claim",
                "未标类型的主张",
                claim_type="",
                verification_required=True,
            )
        ],
    )

    store.save_research("旧转写", analysis, [], Usage())
    payload = json.loads(store.research_path.read_text(encoding="utf-8"))
    assert payload["analysis"]["content_units"][0]["claim_type"] == ""

    restored = store.load_research("旧转写")
    assert restored is not None
    restored_analysis, _evidence, _usage = restored
    assert restored_analysis.content_units[0].claim_type == ""


def test_organized_checkpoint_roundtrip_preserves_note_usage_and_analysis(
    tmp_path: Path,
) -> None:
    note = OrganizedNote(
        title="注意点笔记",
        category="机器学习/系统设计",
        markdown="# 注意点\n\n正文内容",
        unresolved=["待核实项"],
        sources=[SearchSource("来源标题", "https://example.com/article")],
    )
    usage = Usage(
        input_tokens=12,
        output_tokens=34,
        search_rounds=2,
        asr_seconds=56,
        repair_used=True,
        repair_reasons=["r1"],
        review_used=True,
        review_model="deepseek-v4-flash",
        review_status="pass",
        review_reasons=["原因"],
    )
    analysis = Analysis(
        proposed_title="注意点笔记",
        category="机器学习/系统设计",
        content_type="经验复盘",
        verification_queries=[{"query": "q", "reason": "r", "critical": True}],
        tags=["机器学习", "系统设计"],
        content_units=[
            ContentUnit(
                unit_id="u1",
                kind="claim",
                text="正文",
                source_segment_ids=["s1"],
                importance="core",
                attribution="author",
                confidence="high",
                verification_required=True,
            )
        ],
        category_decision=CategoryDecision(
            path="机器学习/系统设计",
            confidence="high",
            reason="主题明确",
            candidate_path="机器学习",
            reviewed_by="user",
        ),
    )
    store = make_store(tmp_path)
    checkpoints.save_organized_checkpoint(
        store.organized_path,
        store.organized_result_path,
        note,
        usage,
        analysis,
    )

    restored = checkpoints.load_organized_checkpoint(
        store.organized_path, store.organized_result_path
    )
    assert restored is not None
    restored_note, restored_usage, restored_analysis = restored

    assert restored_note.title == note.title
    assert restored_note.category == note.category
    assert restored_note.markdown == note.markdown
    assert restored_note.unresolved == note.unresolved
    assert [(s.title, s.url) for s in restored_note.sources] == [
        (s.title, s.url) for s in note.sources
    ]

    # asr_seconds 不在 _usage_payload 中（检查点不持久化），故不参与往返断言
    assert restored_usage.input_tokens == usage.input_tokens
    assert restored_usage.output_tokens == usage.output_tokens
    assert restored_usage.search_rounds == usage.search_rounds
    assert restored_usage.repair_used == usage.repair_used
    assert restored_usage.repair_reasons == usage.repair_reasons
    assert restored_usage.review_used == usage.review_used
    assert restored_usage.review_model == usage.review_model
    assert restored_usage.review_status == usage.review_status
    assert restored_usage.review_reasons == usage.review_reasons

    assert restored_analysis.proposed_title == analysis.proposed_title
    assert restored_analysis.category == analysis.category
    assert restored_analysis.content_type == analysis.content_type
    assert restored_analysis.verification_queries == analysis.verification_queries
    assert restored_analysis.tags == analysis.tags
    assert len(restored_analysis.content_units) == 1
    unit = restored_analysis.content_units[0]
    assert unit.unit_id == "u1"
    assert unit.kind == "claim"
    assert unit.text == "正文"
    assert unit.source_segment_ids == ["s1"]
    assert unit.importance == "core"
    assert unit.attribution == "author"
    assert unit.confidence == "high"
    assert unit.verification_required is True
    decision = restored_analysis.category_decision
    assert decision is not None
    assert decision.path == "机器学习/系统设计"
    assert decision.confidence == "high"
    assert decision.reason == "主题明确"
    assert decision.candidate_path == "机器学习"
    assert decision.reviewed_by == "user"


@pytest.mark.parametrize(
    "payload",
    [
        "{损坏",
        "[]",
        '{"schema_version": 1, "text": "", "segments": []}',
        '{"schema_version": 1, "text": "x", "segments": [{"text": "x", "speaker_id": Infinity}]}',
        '{"schema_version": 1, "text": "x", "segments": 5}',
        '{"schema_version": 1, "text": "x", "segments": [{"text": "x", "begin_ms": "bad"}]}',
        '{"schema_version": 1, "text": "x", "segments": [{"text": "x", "words": 7}]}',
        "[" * 5000,
    ],
)
def test_invalid_structured_transcript_is_ignored(tmp_path: Path, payload: str) -> None:
    store = make_store(tmp_path)
    store.transcript_json_path.write_text(payload, encoding="utf-8")

    assert store.load_transcription() is None


def test_non_utf8_structured_transcript_is_ignored(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.transcript_json_path.write_bytes(b"\xff\xfe")

    assert store.load_transcription() is None
