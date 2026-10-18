"""Strict reads of everything Python loads from disk or from the App's bootstrap.

There is no migration: a missing required field fails the read (or, for a
checkpoint, voids it so the stage reruns). Nothing is filled in with a default.
A field that is optional by design says why next to its test.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.messages import msg

from tests.fakes import bootstrap_fields


BOOTSTRAP_FIELDS = tuple(bootstrap_fields(Path("/unused")))


def _parent_bootstrap(payload: object):
    import run as launcher

    return launcher._parent_bootstrap(payload)


def test_bootstrap_fixture_matches_every_field_the_app_sends() -> None:
    swift = (
        Path(__file__).resolve().parents[2] / "macos/Sources/TidemarkApp/BackendService.swift"
    ).read_text(encoding="utf-8")
    coding_keys = swift.split("private struct BackendBootstrapPayload", 1)[1]
    coding_keys = coding_keys.split("enum CodingKeys", 1)[1].split("}", 1)[0]
    sent = set()
    for line in coding_keys.splitlines():
        line = line.strip()
        if not line.startswith("case "):
            continue
        name = line.removeprefix("case ")
        sent.add(name.split('"')[1] if '"' in name else name)
    assert sent == set(BOOTSTRAP_FIELDS)


def test_complete_bootstrap_is_accepted_with_empty_optional_values(tmp_path: Path) -> None:
    # "No custom model" is {} and "no Firecrawl key" is "": the field is
    # present, its value is empty.
    bootstrap = _parent_bootstrap(bootstrap_fields(tmp_path))
    assert bootstrap.model_configs == {}
    assert bootstrap.firecrawl_api_key == ""
    assert bootstrap.category_manifest == str(tmp_path / "data" / "workspace.json")


@pytest.mark.parametrize("field", BOOTSTRAP_FIELDS)
def test_bootstrap_missing_any_field_fails(tmp_path: Path, field: str) -> None:
    payload = bootstrap_fields(tmp_path)
    del payload[field]
    with pytest.raises(SystemExit, match="启动配置无效"):
        _parent_bootstrap(payload)


@pytest.mark.parametrize("field", BOOTSTRAP_FIELDS)
def test_bootstrap_null_field_fails(tmp_path: Path, field: str) -> None:
    with pytest.raises(SystemExit, match="启动配置无效"):
        _parent_bootstrap(bootstrap_fields(tmp_path, **{field: None}))


@pytest.mark.parametrize(
    "field,value",
    [
        ("port", "54321"),
        ("port", True),
        ("data_dir", 1),
        ("vault_index_enabled", 1),
        ("vault_context_enabled", "false"),
        ("video_understanding_enabled", "false"),
        ("asr_engine", 0),
        ("models_dir", 1),
        ("note_evidence_enabled", 0),
        ("note_language", 0),
        ("model_configs", []),
        ("firecrawl_api_key", 0),
    ],
)
def test_bootstrap_field_of_wrong_type_fails(tmp_path: Path, field: str, value: object) -> None:
    with pytest.raises(SystemExit, match="启动配置无效"):
        _parent_bootstrap(bootstrap_fields(tmp_path, **{field: value}))


@pytest.mark.parametrize(
    "field", ["data_dir", "vault_path", "category_manifest", "fallback_path"]
)
def test_bootstrap_empty_path_fails(tmp_path: Path, field: str) -> None:
    with pytest.raises(SystemExit, match="启动配置无效"):
        _parent_bootstrap(bootstrap_fields(tmp_path, **{field: ""}))


def test_bootstrap_that_is_not_an_object_fails() -> None:
    with pytest.raises(SystemExit, match="启动配置无效"):
        _parent_bootstrap([])


MODEL_FIELDS = ("base_url", "api_key", "request_format", "model")


def _configure_models(model_configs: dict) -> dict:
    from app.runtime_credentials import RuntimeCredentialStore

    store = RuntimeCredentialStore()
    store.configure(
        api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
        session_token="s" * 64,
        startup_proof_secret="p" * 64,
        model_configs=model_configs,
    )
    return store.get_model_configs()


def test_custom_model_is_optional_as_a_whole() -> None:
    # The App leaves out "ingestion" when no custom model is configured.
    assert _configure_models({}) == {}
    model = {
        "base_url": "https://models.example/v1",
        "api_key": "sk-test-model-key",
        "request_format": "openai_chat_completions",
        "model": "m",
    }
    assert _configure_models({"ingestion": model})["ingestion"].model == "m"


@pytest.mark.parametrize("field", MODEL_FIELDS)
def test_custom_model_missing_any_field_fails(field: str) -> None:
    from app.runtime_credentials import CredentialFormatError

    model = {
        "base_url": "https://models.example/v1",
        "api_key": "sk-test-model-key",
        "request_format": "openai_chat_completions",
        "model": "m",
    }
    del model[field]
    with pytest.raises(CredentialFormatError):
        _configure_models({"ingestion": model})


@pytest.mark.parametrize("ingestion", [None, {}])
def test_custom_model_null_or_empty_fails(ingestion: object) -> None:
    from app.runtime_credentials import CredentialFormatError

    with pytest.raises(CredentialFormatError):
        _configure_models({"ingestion": ingestion})


# --- Checkpoints: a missing field voids the checkpoint and the stage reruns. ---

# Free-form bags whose keys vary by design, so no key inside them is required:
# research_state is the research loop's own resumable state, fetched_excerpts
# holds whatever a page read returned, and verification_queries are model
# reply items that Analysis.from_dict normalises again on every load.
FREE_FORM_KEYS = {"research_state", "fetched_excerpts", "verification_queries"}


def _field_paths(value: object, prefix: tuple = ()) -> list[tuple]:
    """Every key path in a saved checkpoint, through dicts and each list's first dict."""
    paths: list[tuple] = []
    if isinstance(value, dict):
        for key, item in value.items():
            paths.append((*prefix, key))
            if key not in FREE_FORM_KEYS:
                paths.extend(_field_paths(item, (*prefix, key)))
    elif isinstance(value, list) and value and isinstance(value[0], dict):
        paths.extend(_field_paths(value[0], (*prefix, 0)))
    return paths


def _without(payload: dict, path: tuple) -> dict:
    import copy

    trimmed = copy.deepcopy(payload)
    target = trimmed
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    return trimmed


def _assert_each_missing_field_voids(path: Path, load) -> list[tuple]:
    import json

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert load() is not None
    fields = _field_paths(saved)
    kept = [field for field in fields if _rewrite_and_load(path, saved, field, load) is not None]
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert kept == []
    return fields


def _rewrite_and_load(path: Path, saved: dict, field: tuple, load):
    import json

    path.write_text(json.dumps(_without(saved, field)), encoding="utf-8")
    return load()


def _store(tmp_path: Path):
    from app.checkpoints import JobCheckpointStore

    work = tmp_path / "jobs" / "job-1"
    work.mkdir(parents=True)
    return JobCheckpointStore(tmp_path / "jobs", work, expected_job_id="job-1")


def _analysis():
    from app.models import Analysis, CategoryDecision, ContentUnit

    return Analysis(
        "标题",
        "Java",
        "知识讲解",
        verification_queries=[{"query": "q", "unit_ids": ["u1"]}],
        tags=["并发"],
        content_units=[ContentUnit("u1", "claim", "主张", source_segment_ids=["s1"])],
        category_decision=CategoryDecision("Java", "high", "主题明确"),
    )


def _usage():
    from app.models import Usage

    return Usage(input_tokens=1, repair_reasons=["r"], research_state={"provider": "bailian"})


def test_organized_checkpoint_missing_any_field_is_ignored(tmp_path: Path) -> None:
    from app.models import OrganizedNote, SearchSource

    store = _store(tmp_path)
    note = OrganizedNote(
        "标题", "Java", "# 标题\n", unresolved=["待查"], sources=[SearchSource("来源", "https://a.example/")]
    )
    store.save_organized(note, _usage(), _analysis())
    fields = _assert_each_missing_field_voids(store.organized_result_path, store.load_organized)
    assert ("analysis", "category_decision", "reviewed_by") in fields
    assert ("note", "sources", 0, "url") in fields
    assert ("usage", "review_status") in fields


def test_research_checkpoint_missing_any_field_is_ignored(tmp_path: Path) -> None:
    from app.models import Evidence, SearchSource

    store = _store(tmp_path)
    evidence = Evidence("查询", "原因", "摘要", sources=[SearchSource("来源", "https://a.example/")], unit_ids=["u1"])
    store.save_research("转写", _analysis(), [evidence], _usage())
    fields = _assert_each_missing_field_voids(store.research_path, lambda: store.load_research("转写"))
    assert ("evidence", 0, "attempts") in fields
    assert ("analysis", "content_units", 0, "claim_type") in fields


def test_download_checkpoint_missing_any_field_is_ignored(tmp_path: Path) -> None:
    from app.models import VideoMetadata

    store = _store(tmp_path)
    store.audio_path.write_bytes(b"audio")
    url = "https://v.douyin.com/a/"
    store.save_download(url, VideoMetadata(url, url, "标题", "简介", "作者", "20260101", "v1"), audio=True)
    fields = _assert_each_missing_field_voids(store.download_result_path, lambda: store.load_download(url))
    assert ("metadata", "canonical_url") in fields
    assert ("video_sha256",) in fields


def test_visual_checkpoint_missing_any_field_is_ignored(tmp_path: Path) -> None:
    from app.models import TranscriptionResult, VisualFinding, VisualReading

    store = _store(tmp_path)
    spoken = TranscriptionResult.from_text("转写")
    store.save_visual(spoken.text, VisualReading(findings=[VisualFinding("v1", 0, 1000, "屏幕文字", "标题")]))
    fields = _assert_each_missing_field_voids(store.visual_path, lambda: store.load_visual(spoken))
    assert ("findings", 0, "kind") in fields


def test_structured_transcript_missing_any_field_is_ignored(tmp_path: Path) -> None:
    from app.models import TranscriptSegment, TranscriptWord, TranscriptionResult

    store = _store(tmp_path)
    segment = TranscriptSegment("s1", 0, 900, "你好", words=[TranscriptWord("你好", 0, 900, 0.9)])
    store.save_transcription(TranscriptionResult("你好", [segment]))
    fields = _assert_each_missing_field_voids(store.transcript_json_path, store.load_transcription)
    assert ("schema_version",) in fields
    assert ("segments", 0, "words", 0, "confidence") in fields


@pytest.mark.parametrize("version", [None, 2])
def test_structured_transcript_of_other_version_is_ignored(tmp_path: Path, version: object) -> None:
    import json

    from app.models import TranscriptionResult

    store = _store(tmp_path)
    store.save_transcription(TranscriptionResult("你好"))
    payload = json.loads(store.transcript_json_path.read_text(encoding="utf-8"))
    payload["schema_version"] = version
    store.transcript_json_path.write_text(json.dumps(payload), encoding="utf-8")
    assert store.load_transcription() is None


# --- Task database: older versions upgrade; newer versions and other layouts refuse to open. ---


def _version_1_schema() -> str:
    from app.database import SCHEMA

    current = "    description TEXT NOT NULL,\n    source TEXT NOT NULL,"
    assert SCHEMA.count(current) == 1
    return SCHEMA.replace(
        current,
        "    description TEXT NOT NULL,\n"
        "    include_rules_json TEXT NOT NULL DEFAULT '[]',\n"
        "    exclude_rules_json TEXT NOT NULL DEFAULT '[]',\n"
        "    source TEXT NOT NULL,",
    )


def test_every_older_database_version_has_an_upgrade_step() -> None:
    from app.database import SCHEMA_VERSION
    from app.database_migrations import STEPS

    assert sorted(STEPS) == list(range(1, SCHEMA_VERSION))


def test_only_upgrades_read_old_sentences() -> None:
    """The old-text table converts stored data once; reads never fall back to it."""
    import ast

    backend = Path(__file__).resolve().parents[1]
    users: dict[str, set[str]] = {}
    for source in [*sorted((backend / "app").glob("*.py")), backend / "run.py"]:
        if source.name == "legacy_messages.py":
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"))
        imports = {
            node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        if "app.legacy_messages" not in imports:
            continue
        users[source.name] = {
            function.name
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef)
            and any(isinstance(node, ast.Name) and node.id == "legacy_message" for node in ast.walk(function))
        }
    assert users == {
        "database_migrations.py": {"_messages_from_text", "_encoded", "_column"},
        "checkpoints.py": {"_load_research_payload"},
    }
    swift = backend.parent / "macos" / "Sources"
    assert not [path for path in swift.rglob("*.swift") if "legacy" in path.read_text(encoding="utf-8").lower()]


def test_version_1_database_upgrades_in_place_and_keeps_its_records(tmp_path: Path) -> None:
    import sqlite3

    from app.database import SCHEMA_VERSION, Database, _SCHEMA_LAYOUTS, _table_layouts

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(_version_1_schema())
        conn.execute(
            "INSERT INTO jobs (id, source_url, status, stage, created_at, updated_at) "
            "VALUES ('kept', 'https://v.douyin.com/kept/', 'succeeded', '完成', 't0', 't0')"
        )
        conn.execute(
            "INSERT INTO categories (path, normalized_path, parent_path, description, source, status, "
            "creation_reason, created_at, updated_at) "
            "VALUES ('技术', '技术', '', '已有分类', 'user', 'active', '用户确认', 't0', 't0')"
        )
        conn.execute("PRAGMA user_version=1")
    conn.close()

    database = Database(path)
    database.initialize()

    assert database.get_job("kept")["source_url"] == "https://v.douyin.com/kept/"
    category = database.get_category("技术")
    assert (category.description, category.source, category.creation_reason) == ("已有分类", "user", "用户确认")
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert _table_layouts(conn) == _SCHEMA_LAYOUTS
    conn.close()


def test_version_2_upgrade_renames_only_the_old_writing_stage_label(tmp_path: Path) -> None:
    import sqlite3

    from app.database import SCHEMA, Database

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        for job_id, stage in (("old", "按 Skill 生成知识文章"), ("other", "联网核实 按 Skill 生成知识文章")):
            conn.execute(
                "INSERT INTO jobs (id, source_url, status, stage, created_at, updated_at) "
                "VALUES (?, 'https://v.douyin.com/a/', 'failed', ?, 't0', 't0')",
                (job_id, stage),
            )
        conn.execute("PRAGMA user_version=2")
    conn.close()

    database = Database(path)
    database.initialize()

    # The later upgrade to messages carries the renamed label into its code.
    assert database.get_job("old")["stage"] == msg("stage.writing").to_dict()
    assert database.get_job("other")["stage"] == msg("stage.verifying_query", query="按 Skill 生成知识文章").to_dict()


def test_version_3_upgrade_renames_only_the_old_download_stage_label(tmp_path: Path) -> None:
    import sqlite3

    from app.database import SCHEMA, Database

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        for job_id, stage in (("old", "下载抖音音频"), ("other", "等待下载")):
            conn.execute(
                "INSERT INTO jobs (id, source_url, status, stage, created_at, updated_at) "
                "VALUES (?, 'https://v.douyin.com/a/', 'failed', ?, 't0', 't0')",
                (job_id, stage),
            )
        conn.execute("PRAGMA user_version=3")
    conn.close()

    database = Database(path)
    database.initialize()

    assert database.get_job("old")["stage"] == msg("stage.fetching_video", platform=msg("platform.douyin")).to_dict()
    assert database.get_job("other")["stage"] == msg("stage.waiting_download").to_dict()


def test_version_5_upgrade_turns_stored_sentences_into_messages(tmp_path: Path) -> None:
    import json
    import sqlite3

    from app.database import SCHEMA, Database

    path = tmp_path / "jobs.sqlite3"
    details = {
        "visual_error": "画面理解模型的回复不是有效 JSON",
        "index_error": "",
        "research_state": {"status": "paused", "stop_reason": "检索服务连续三次临时失败，未切换其他服务"},
        "category": "待归类",
        "note_language": "zh",
    }
    rows = (
        ("known", "确认写入草稿", "", "临时文件清理失败：目录正被占用", details),
        ("pattern", "理解画面：细看 4/8 处", "同名笔记已存在且内容不同：Java/笔记.md", "",
         {"research_state": {"stop_reason": ""}, "note_language": "en"}),
        ("unknown", "某个旧版阶段", "Connection reset by peer", "", {"note_language": "zh"}),
        ("not-an-object", "等待下载", "", "", ["visual_error"]),
    )
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        for job_id, stage, error, cleanup_error, job_details in rows:
            conn.execute(
                "INSERT INTO jobs (id, source_url, status, stage, error, cleanup_error, details_json, created_at, updated_at) "
                "VALUES (?, 'https://v.douyin.com/a/', 'failed', ?, ?, ?, ?, 't0', 't0')",
                (job_id, stage, error, cleanup_error, json.dumps(job_details, ensure_ascii=False)),
            )
        conn.execute("PRAGMA user_version=5")
    conn.close()

    database = Database(path)
    database.initialize()

    known = database.get_job("known")
    assert (known["stage"], known["error"]) == (msg("stage.awaiting_confirmation").to_dict(), None)
    assert known["cleanup_error"] == msg("job.cleanup_failed", reason=msg("legacy.text", text="目录正被占用")).to_dict()
    assert known["details"] == {
        "visual_error": msg("vision.invalid_reply").to_dict(),
        "index_error": None,
        "research_state": {"status": "paused", "stop_reason": msg("research.temporary_failures").to_dict()},
        "category": "待归类",
        "note_language": "zh",
    }
    pattern = database.get_job("pattern")
    assert pattern["stage"] == msg("stage.vision_look", done=4, total=8).to_dict()
    assert pattern["error"] == msg("vault.note_exists_different", path="Java/笔记.md").to_dict()
    assert pattern["details"] == {"research_state": {"stop_reason": None}, "note_language": "en"}
    # Text no release step knows is kept whole for the App to show as is.
    unknown = database.get_job("unknown")
    assert unknown["stage"] == msg("legacy.text", text="某个旧版阶段").to_dict()
    assert unknown["error"] == msg("legacy.text", text="Connection reset by peer").to_dict()
    # Details that are not an object stay as stored; the columns are still upgraded.
    assert database.get_job("not-an-object")["stage"] == msg("stage.waiting_download").to_dict()


def test_version_4_upgrade_marks_only_jobs_without_a_note_language_as_chinese(tmp_path: Path) -> None:
    import json
    import sqlite3

    from app.database import SCHEMA, Database

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        for job_id, details in (
            ("empty", "{}"),
            ("other", '{"video_understanding": true, "category": "技术"}'),
            ("english", '{"note_language": "en"}'),
        ):
            conn.execute(
                "INSERT INTO jobs (id, source_url, status, stage, details_json, created_at, updated_at) "
                "VALUES (?, 'https://v.douyin.com/a/', 'awaiting_confirmation', '确认写入草稿', ?, 't0', 't0')",
                (job_id, details),
            )
        conn.execute("PRAGMA user_version=4")
    conn.close()

    database = Database(path)
    database.initialize()

    assert database.get_job("empty")["details"] == {"note_language": "zh"}
    assert database.get_job("other")["details"] == {"video_understanding": True, "category": "技术", "note_language": "zh"}
    assert database.get_job("english")["details"] == {"note_language": "en"}
    assert {database.get_job(job_id)["updated_at"] for job_id in ("empty", "other", "english")} == {"t0"}
    with sqlite3.connect(path) as conn:
        stored = conn.execute("SELECT details_json FROM jobs WHERE id='other'").fetchone()[0]
    conn.close()
    assert json.loads(stored)["category"] == "技术"


def test_failed_upgrade_leaves_the_database_unchanged(tmp_path: Path) -> None:
    # Labelled version 1 but already missing a column the 1 → 2 step drops.
    import sqlite3

    from app.database import SCHEMA, Database

    path = tmp_path / "jobs.sqlite3"
    partial = _version_1_schema().replace("    exclude_rules_json TEXT NOT NULL DEFAULT '[]',\n", "")
    assert partial != SCHEMA
    with sqlite3.connect(path) as conn:
        conn.executescript(partial)
        conn.execute("PRAGMA user_version=1")
    conn.close()

    with pytest.raises(sqlite3.OperationalError):
        Database(path).initialize()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        columns = [row[1] for row in conn.execute("PRAGMA table_info(categories)")]
        assert "include_rules_json" in columns
    conn.close()


def test_database_with_current_version_but_other_columns_refuses_to_open(tmp_path: Path) -> None:
    import sqlite3

    from app.database import SCHEMA, SCHEMA_VERSION, Database

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA.replace("    final_relative_path TEXT NOT NULL DEFAULT ''\n", "    unused TEXT\n"))
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.close()
    with pytest.raises(RuntimeError, match="任务数据库"):
        Database(path).initialize()


@pytest.mark.parametrize(
    ("current", "other"),
    [
        ("normalized_path TEXT NOT NULL UNIQUE,", "normalized_path TEXT NOT NULL,"),
        ("progress INTEGER NOT NULL DEFAULT 0,", "progress TEXT NOT NULL DEFAULT 0,"),
    ],
)
@pytest.mark.parametrize("version", ["zero", "current"])
def test_database_with_same_column_names_but_other_constraints_refuses_to_open(
    tmp_path: Path, current: str, other: str, version: str
) -> None:
    import sqlite3

    from app.database import SCHEMA, SCHEMA_VERSION, Database

    assert current in SCHEMA
    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA.replace(current, other, 1))
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION if version == 'current' else 0}")
    conn.close()
    with pytest.raises(RuntimeError, match="任务数据库"):
        Database(path).initialize()


@pytest.mark.parametrize("table", ["jobs", "categories"])
def test_database_with_current_version_but_missing_table_refuses_to_open(tmp_path: Path, table: str) -> None:
    import sqlite3

    from app.database import SCHEMA, SCHEMA_VERSION, Database

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.close()
    with pytest.raises(RuntimeError, match="任务数据库"):
        Database(path).initialize()


def test_database_with_version_zero_and_some_current_tables_is_completed(tmp_path: Path) -> None:
    # A first start that stopped after creating only some tables or indexes.
    import sqlite3

    from app.database import SCHEMA, SCHEMA_VERSION, Database

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA.split("CREATE INDEX", 1)[0])
    conn.close()
    Database(path).initialize()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='categories'").fetchone()[0] == 1
    conn.close()


def test_database_with_version_zero_and_older_tables_refuses_to_open(tmp_path: Path) -> None:
    # Version 0 with tables means a first start stopped before stamping the
    # version (see Database.initialize); it is completed only if the tables are current.
    import sqlite3

    from app.database import Database

    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, source_url TEXT NOT NULL)")
    conn.close()
    with pytest.raises(RuntimeError, match="任务数据库"):
        Database(path).initialize()


# --- workspace.json: the fields Python reads are required. ---

# Python reads schema_version, categories (path, description), author_categories
# and excluded_category_paths. The App always writes them; the rest of the file
# is the App's own and is decoded strictly by Swift.
WORKSPACE_FIELDS = ("schema_version", "categories", "author_categories", "excluded_category_paths")


def _workspace(tmp_path: Path) -> tuple[Path, Path]:
    import json

    vault = tmp_path / "vault"
    (vault / "待归类").mkdir(parents=True)
    (vault / "Java").mkdir()
    manifest = tmp_path / "workspace.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "categories": [
                    {"path": "待归类", "parent_path": "", "description": "低置信度"},
                    {"path": "Java", "parent_path": "", "description": "Java 笔记"},
                ],
                "author_categories": {"作者": "Java"},
                "excluded_category_paths": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return manifest, vault


def _drop_manifest_field(manifest: Path, *path: object) -> None:
    import json

    payload = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps(_without(payload, path), ensure_ascii=False), encoding="utf-8")


def _workspace_readers(manifest: Path, vault: Path):
    from app import workspace

    category = workspace.WorkspaceCategory("Java", "", "确认")
    return {
        "load_workspace_categories": lambda: workspace.load_workspace_categories(manifest, vault),
        "reconcile_workspace_manifest": lambda: workspace.reconcile_workspace_manifest(manifest, vault),
        "append_confirmed_categories": lambda: workspace.append_confirmed_categories(manifest, [category]),
        "save_author_category": lambda: workspace.save_author_category(manifest, "作者", "Java"),
        "load_author_categories": lambda: workspace.load_author_categories(manifest),
    }


def test_complete_workspace_manifest_is_read_by_every_reader(tmp_path: Path) -> None:
    manifest, vault = _workspace(tmp_path)
    for read in _workspace_readers(manifest, vault).values():
        read()


@pytest.mark.parametrize(
    "reader",
    [
        "load_workspace_categories",
        "reconcile_workspace_manifest",
        "append_confirmed_categories",
        "save_author_category",
        "load_author_categories",
    ],
)
@pytest.mark.parametrize("field", WORKSPACE_FIELDS)
def test_workspace_manifest_missing_any_field_fails(tmp_path: Path, reader: str, field: str) -> None:
    manifest, vault = _workspace(tmp_path)
    _drop_manifest_field(manifest, field)
    before = manifest.read_bytes()
    with pytest.raises(ValueError, match=r"workspace\.manifest_"):
        _workspace_readers(manifest, vault)[reader]()
    assert manifest.read_bytes() == before


@pytest.mark.parametrize("field", ["path", "description"])
def test_workspace_category_missing_field_fails(tmp_path: Path, field: str) -> None:
    from app import workspace

    manifest, vault = _workspace(tmp_path)
    _drop_manifest_field(manifest, "categories", 1, field)
    with pytest.raises(ValueError, match=r"workspace\."):
        workspace.load_workspace_categories(manifest, vault)
    with pytest.raises(ValueError, match=r"workspace\."):
        workspace.reconcile_workspace_manifest(manifest, vault)
