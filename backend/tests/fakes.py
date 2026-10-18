"""Shared test doubles and constructors.

Factories return a new class so call counters stay with the importing module.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from app.database import Database
from app.downloader import DownloadResult
from app.models import (
    Analysis,
    ContentUnit,
    OrganizedNote,
    TranscriptionResult,
    Usage,
    VideoMetadata,
)
from app.organizer_protocols import align_analysis_sources
from app.pipeline import JobManager
from app.vault import NoteWriteClaim, VaultWriter, content_sha256

TEST_BOOTSTRAP_API_KEY = "sk-test-abcdefghijklmnopqrstuvwxyz"


class FakeRuntimeCredentials:
    @staticmethod
    def get() -> str:
        return "test-key"

    @staticmethod
    def get_firecrawl_api_key() -> str:
        return ""

    @staticmethod
    def get_model_configs() -> dict:
        return {}


class FakeWriter(VaultWriter):
    def __init__(self, target: Path) -> None:
        super().__init__(target.parent.parent)
        self.target = target

    def target_for(self, _note) -> Path:
        return self.target

    def write(self, note, *, record_claim=None, **_kwargs) -> Path:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.target.write_text(note.markdown, encoding="utf-8")
        if record_claim is not None:
            status = self.target.stat()
            record_claim(
                NoteWriteClaim(
                    status.st_dev,
                    status.st_ino,
                    content_sha256(note.markdown),
                    self._relative(self.target),
                )
            )
        return self.target


class DummyClient:
    def __init__(self, *_args, **_kwargs) -> None:
        pass


class NoOpFetcher:
    async def fetch_many(self, _sources, _max_pages):
        return []


def fake_transcriber(*, transcript: str, asr_seconds: int, record_task_id: bool = False):
    class FakeClient:
        transcribe_calls = 0
        if record_task_id:
            existing_task_ids: list[str | None] = []

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def transcribe(
            self, _audio_path: Path, progress=None, existing_task_id=None, **_kwargs
        ):
            type(self).transcribe_calls += 1
            if record_task_id:
                type(self).existing_task_ids.append(existing_task_id)
            return TranscriptionResult.from_text(transcript), Usage(asr_seconds=asr_seconds)

    return FakeClient


def fake_organizer(
    *,
    markdown: str,
    input_tokens: int,
    output_tokens: int,
    unresolved: list[str] | None = None,
    fixed_search_rounds: int | None = None,
    record_attempts: bool = False,
):
    class FakeOrganizer:
        calls = 0
        if record_attempts:
            initial_search_attempts = 0

        def __init__(self, _client, **_kwargs) -> None:
            pass

        async def organize(
            self, _metadata, _transcript, _progress, *, initial_search_attempts=0, **_kwargs
        ):
            type(self).calls += 1
            if record_attempts:
                type(self).initial_search_attempts = initial_search_attempts
            rounds = (
                initial_search_attempts
                if fixed_search_rounds is None
                else fixed_search_rounds
            )
            note_fields = {
                "title": "恢复笔记",
                "category": "Java",
                "markdown": markdown,
            }
            if unresolved is not None:
                note_fields["unresolved"] = list(unresolved)
            return (
                OrganizedNote(**note_fields),
                Usage(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    search_rounds=rounds,
                ),
                Analysis("恢复笔记", "Java", "知识讲解"),
                [],
            )

    return FakeOrganizer


def fake_downloader(*, author_and_id_from_url: bool = False):
    class FakeDownloader:
        calls = 0

        async def download(self, source_url: str, work_dir: Path, _request=None):
            type(self).calls += 1
            audio = work_dir / "audio.mp3"
            audio.write_bytes(b"audio")
            if author_and_id_from_url:
                suffix = source_url.rstrip("/").rsplit("/", 1)[-1]
                metadata = VideoMetadata(
                    source_url,
                    source_url,
                    title="标题",
                    author=f"作者{suffix}",
                    video_id=f"vid-{suffix}",
                )
            else:
                metadata = VideoMetadata(source_url, source_url, title="标题")
            return DownloadResult(metadata, audio_path=audio, language="zh")

    return FakeDownloader


def make_pipeline_job(tmp_path: Path, downloader_cls, writer_cls) -> tuple[JobManager, str, Path]:
    root = tmp_path / "jobs"
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    job_id = "job-1"
    work = root / job_id
    work.mkdir(parents=True)
    seed_job(database, job_id, "https://v.douyin.com/example", str(work))
    manager = JobManager(
        database,
        jobs_root=root,
        vault_path=tmp_path / "vault",
    )
    manager.downloader = downloader_cls()
    manager.writer = writer_cls(tmp_path / "vault" / "Java" / "恢复笔记.md")
    return manager, job_id, work


def make_database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "jobs.sqlite3")
    database.initialize()
    return database


def seed_job(database: Database, job_id: str, source_url: str, temp_dir: str) -> dict:
    """Insert a queued job without the duplicate check, so tests can seed odd states."""
    with database._connect() as conn:
        return database._insert_queued_job(conn, job_id, source_url, temp_dir, {"note_language": "zh"})


def clear_runtime_probe_cache() -> None:
    from app import main

    main._runtime_probe_cache["expires_at"] = 0.0
    main._runtime_probe_cache["value"] = None


def bootstrap_fields(tmp_path: Path, **overrides: object) -> dict[str, object]:
    """Every field the App's BackendBootstrapPayload sends; none may be left out."""
    payload: dict[str, object] = {
        "port": 54321,
        "data_dir": str(tmp_path / "data"),
        "vault_path": str(tmp_path / "vault"),
        "category_manifest": str(tmp_path / "data" / "workspace.json"),
        "fallback_path": "待归类",
        "vault_index_enabled": False,
        "vault_metadata_context_enabled": False,
        "vault_context_enabled": False,
        "api_key": TEST_BOOTSTRAP_API_KEY,
        "model_configs": {},
        "firecrawl_api_key": "",
        "note_evidence_enabled": True,
        "note_language": "zh",
        "asr_engine": "cloud",
        "video_understanding_enabled": False,
        "models_dir": str(tmp_path / "models"),
        "speech_helper_path": "",
        "session_token": "s" * 64,
        "startup_proof_secret": "p" * 64,
    }
    payload.update(overrides)
    return payload


def bootstrap_payload(tmp_path: Path, **overrides: object) -> str:
    return json.dumps(bootstrap_fields(tmp_path, **overrides)) + "\n"


def seed_download(work: Path, source_url: str, video_id: str, audio: bytes = b"audio") -> None:
    """Write the audio and download checkpoint the way the pipeline does."""
    from app.checkpoints import JobCheckpointStore

    store = JobCheckpointStore(work.parent, work)
    store.audio_path.write_bytes(audio)
    store.save_download(
        source_url,
        VideoMetadata(source_url, f"https://www.douyin.com/video/{video_id}", title="标题", video_id=video_id),
        audio=True,
    )


def seed_transcript(work: Path, text: str) -> None:
    """Write the transcription checkpoint the way the pipeline does."""
    from app.checkpoints import JobCheckpointStore

    JobCheckpointStore(work.parent, work).save_transcription(TranscriptionResult.from_text(text))


def workspace_manifest(*categories: str | dict, **fields: object) -> str:
    """workspace.json text with every field the Python readers require."""
    payload: dict[str, object] = {
        "schema_version": 1,
        "categories": [
            item
            if isinstance(item, dict)
            else {"path": item, "parent_path": item.rpartition("/")[0], "description": f"目录：{item}"}
            for item in categories
        ],
        "author_categories": {},
        "excluded_category_paths": [],
    }
    payload.update(fields)
    return json.dumps(payload, ensure_ascii=False)


# Every environment key run._bootstrap_from_parent writes.
BOOTSTRAP_ENV_KEYS = (
    "TIDEMARK_PORT",
    "TIDEMARK_DATA_DIR",
    "TIDEMARK_VAULT_PATH",
    "TIDEMARK_CATEGORY_MANIFEST",
    "TIDEMARK_FALLBACK_PATH",
    "TIDEMARK_VAULT_INDEX_ENABLED",
    "TIDEMARK_VAULT_METADATA_CONTEXT_ENABLED",
    "TIDEMARK_VAULT_CONTEXT_ENABLED",
    "TIDEMARK_NOTE_EVIDENCE_ENABLED",
    "TIDEMARK_NOTE_LANGUAGE",
    "TIDEMARK_ASR_ENGINE",
    "TIDEMARK_VIDEO_UNDERSTANDING_ENABLED",
    "TIDEMARK_MODELS_DIR",
    "TIDEMARK_SPEECH_HELPER",
    "DENO_DIR",
)


def restore_bootstrap_env(monkeypatch) -> None:
    for key in BOOTSTRAP_ENV_KEYS:
        if key in os.environ:
            monkeypatch.setenv(key, os.environ[key])
        else:
            monkeypatch.delenv(key, raising=False)


def calibration_analysis(text: str = "Quantum sensor calibration") -> Analysis:
    analysis = Analysis(
        "校准", "待归类", "知识型",
        content_units=[ContentUnit("u1", "claim", text, verification_required=True)],
        verification_queries=[{"query": "校准条件", "unit_ids": ["u1"], "source_text": "模型伪造原句"}],
    )
    align_analysis_sources(analysis, TranscriptionResult.from_text(text))
    return analysis


async def idle_progress(*_args, **_kwargs):
    return None


def response_body_cdp(body: dict, *, base64_encoded: bool = False):
    class FakeCdp:
        def command(self, method, _params, **_kwargs):
            assert method == "Network.getResponseBody"
            if base64_encoded:
                encoded = base64.b64encode(json.dumps(body).encode("utf-8")).decode("ascii")
                return {"body": encoded, "base64Encoded": True}
            return {"body": json.dumps(body)}

    return FakeCdp()


def anonymous_chrome(media: Path):
    class FakeBrowser:
        def __init__(self, **_kwargs) -> None:
            pass

        def download(self, url: str, _work_dir: Path):
            media.write_bytes(b"x" * 2048)
            return VideoMetadata(url, "https://www.douyin.com/video/123", video_id="123"), media

    return FakeBrowser


def cleanup_raises_busy(_path: Path) -> None:
    raise OSError("目录正被占用")


VALID_NOTE = """---
title: 测试文章
tags: [人工智能, 工作流, 知识管理]
source: https://v.douyin.com/a/
---
# 测试文章

> [!abstract] 核心摘要
> 一句话结论。
> - 要点一
> - 要点二
> - 要点三

## 正文

正文内容。

## 总结

总结内容。
"""

_STAGE_MARKERS = (
    ("analysis", "工作台的分析器"),
    ("render", "工作台的写作者"),
    ("planner", "工作台的核实员"),
    ("review", "工作台的复核员"),
)


class StageClient:
    """Model double that answers by stage, told apart by the system prompt.

    Each keyword names a stage (analysis, render, planner, review, search) and
    gives one reply or a list of replies; the last reply repeats. A reply is
    a str or dict (returned as text), a (text, sources, usage) tuple, an
    exception (raised) or a callable taking (messages, **kwargs). A planner dict
    holding one ``action`` is sent as a one-item ``actions`` array.
    """

    def __init__(self, **replies) -> None:
        self.replies = {stage: list(value) if isinstance(value, list) else [value] for stage, value in replies.items()}
        self.calls: list[str] = []
        self.requests: list[tuple[str, list[dict[str, str]], dict]] = []

    @staticmethod
    def model_name_for_role(_role: str) -> str:
        return "deepseek-v4-flash"

    @staticmethod
    def stage_of(messages, kwargs) -> str:
        if kwargs.get("enable_search"):
            return "search"
        system = messages[0]["content"]
        return next((stage for stage, marker in _STAGE_MARKERS if marker in system), "other")

    async def generate(self, messages, **kwargs):
        stage = self.stage_of(messages, kwargs)
        self.calls.append(stage)
        self.requests.append((stage, messages, kwargs))
        queue = self.replies.get(stage)
        if not queue:
            raise AssertionError(f"不应调用 {stage} 阶段")
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if callable(reply):
            reply = reply(messages, **kwargs)
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, dict):
            if stage == "planner" and "action" in reply:
                reply = {"actions": [reply]}
            reply = json.dumps(reply, ensure_ascii=False)
        if isinstance(reply, str):
            return reply, [], Usage()
        return reply


def analysis_reply(*units: dict, queries: list[dict] | None = None, category: str = "Java", **fields) -> dict:
    """An analysis JSON reply; each unit defaults to a core author claim on segment s1."""
    return {
        "proposed_title": "测试文章",
        "content_type": "观点型",
        "tags": ["人工智能", "工作流", "知识管理"],
        "content_units": [
            {
                "unit_id": f"u{index + 1}", "kind": "claim", "source_segment_ids": ["s1"],
                "importance": "core", "attribution": "author", "confidence": "high", **unit,
            }
            for index, unit in enumerate(units)
        ],
        "category_decision": {"path": category, "confidence": "high", "reason": "主题明确", "create_new": False},
        "verification_queries": queries or [],
        **fields,
    }


def review_reply(status: str = "pass", reasons: list[str] | None = None, corrected: str = "") -> dict:
    return {"status": status, "reasons": reasons or [], "corrected_markdown": corrected}


def write_note_policy(tmp_path: Path) -> Path:
    policy = tmp_path / "note_policy.md"
    policy.write_text("# 笔记规则\n## 内容账本\n规则", encoding="utf-8")
    return policy


def video_metadata(**fields) -> VideoMetadata:
    return VideoMetadata(
        **{"source_url": "https://v.douyin.com/a/", "canonical_url": "https://www.douyin.com/video/123", **fields}
    )
