from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re

from app.messages import MessageValueError, msg
from app.note_language import NOTE_LANGUAGES
from app.test_guard import require_isolated_path


ROOT = Path(__file__).resolve().parent.parent
APP_IDENTIFIER = "io.github.zyiyidev.tidemark"


_APP_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / APP_IDENTIFIER


def _application_support_dir() -> Path:
    override = os.environ.get("TIDEMARK_DATA_DIR")
    if override:
        return Path(override)
    return _APP_SUPPORT_DIR / "Workspaces" / "default"


DEFAULT_DATA_DIR = _application_support_dir()
DEFAULT_VAULT_PATH = DEFAULT_DATA_DIR / "UnconfiguredVault"
# Speech models every workspace shares; the App installs them on request.
DEFAULT_MODELS_DIR = _APP_SUPPORT_DIR / "Models"
# cloud: Bailian's file transcription. qwen3: Qwen3-ASR on this Mac, an
# optional model download. apple: macOS's own on-device recognizer.
ASR_ENGINES = frozenset({"cloud", "qwen3", "apple"})
_ENV_BOOL_TRUE = frozenset({"1", "true", "yes", "on"})
_ENV_BOOL_FALSE = frozenset({"0", "false", "no", "off"})


def _asr_engine_from_environment() -> str:
    engine = os.environ.get("TIDEMARK_ASR_ENGINE", "cloud").strip() or "cloud"
    if engine not in ASR_ENGINES:
        raise ValueError("TIDEMARK_ASR_ENGINE 必须是 cloud、qwen3 或 apple")
    return engine


def _bool_from_environment(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _ENV_BOOL_TRUE:
        return True
    if value in _ENV_BOOL_FALSE:
        return False
    raise ValueError(f"{name} 必须是 1 或 0")


def _note_evidence_enabled_from_environment() -> bool:
    return _bool_from_environment("TIDEMARK_NOTE_EVIDENCE_ENABLED")


def _video_understanding_enabled_from_environment() -> bool:
    return _bool_from_environment("TIDEMARK_VIDEO_UNDERSTANDING_ENABLED", default=False)


def _note_language_from_environment() -> str:
    """run.py sets it from the App's launch config; there is no fallback language."""
    language = os.environ.get("TIDEMARK_NOTE_LANGUAGE", "").strip()
    if language not in NOTE_LANGUAGES:
        raise ValueError("TIDEMARK_NOTE_LANGUAGE 必须是 zh 或 en")
    return language


def _positive_int_from_environment(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"{name} 必须是正整数") from exc
    if value < 1:
        raise ValueError(f"{name} 必须是正整数")
    return value


class NoteOutputPreferences:
    """Process-memory note output choices. Defaults match Settings at import.

    Evidence applies when a note is written. The note language is the App's
    resolved choice ("follow the interface" is resolved there); it is read when
    a job is created, so a job keeps the language it was submitted with.
    """

    def __init__(self, evidence_enabled: bool = True, *, language: str) -> None:
        self._evidence_enabled = bool(evidence_enabled)
        self._language = self._validated_language(language)

    @property
    def evidence_enabled(self) -> bool:
        return self._evidence_enabled

    def set_evidence_enabled(self, enabled: bool) -> bool:
        self._evidence_enabled = bool(enabled)
        return self._evidence_enabled

    @property
    def language(self) -> str:
        return self._language

    def set_language(self, language: str) -> str:
        self._language = self._validated_language(language)
        return self._language

    @staticmethod
    def _validated_language(language: str) -> str:
        if language not in NOTE_LANGUAGES:
            raise MessageValueError(msg("settings.note_language_invalid"))
        return language


class ProcessingPreferences:
    """Process-memory processing choices. Defaults match Settings at import.

    The ASR engine applies when a job's transcription starts. Video
    understanding is read when a job is created, so a job keeps the choice it
    was submitted with.
    """

    def __init__(self, asr_engine: str = "cloud", video_understanding_enabled: bool = False) -> None:
        self._asr_engine = self._validated_engine(asr_engine)
        self._video_understanding_enabled = bool(video_understanding_enabled)

    @property
    def asr_engine(self) -> str:
        return self._asr_engine

    def set_asr_engine(self, engine: str) -> str:
        self._asr_engine = self._validated_engine(engine)
        return self._asr_engine

    @property
    def video_understanding_enabled(self) -> bool:
        return self._video_understanding_enabled

    def set_video_understanding_enabled(self, enabled: bool) -> bool:
        self._video_understanding_enabled = bool(enabled)
        return self._video_understanding_enabled

    @staticmethod
    def _validated_engine(engine: str) -> str:
        if engine not in ASR_ENGINES:
            raise ValueError("转写引擎必须是 cloud、qwen3 或 apple")
        return engine


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = int(os.environ.get("TIDEMARK_PORT", "0"))
    data_dir: Path = DEFAULT_DATA_DIR
    vault_path: Path = Path(
        os.environ.get("TIDEMARK_VAULT_PATH", str(DEFAULT_VAULT_PATH))
    )
    note_policy_path: Path = ROOT / "app" / "resources" / "note_policy.md"
    category_manifest_path: Path = Path(
        os.environ.get(
            "TIDEMARK_CATEGORY_MANIFEST",
            str(DEFAULT_DATA_DIR / "workspace.json"),
        )
    )
    vault_index_enabled: bool = os.environ.get("TIDEMARK_VAULT_INDEX_ENABLED") == "1"
    vault_metadata_context_enabled: bool = (
        os.environ.get("TIDEMARK_VAULT_METADATA_CONTEXT_ENABLED") == "1"
    )
    vault_context_enabled: bool = os.environ.get("TIDEMARK_VAULT_CONTEXT_ENABLED") == "1"
    note_evidence_enabled: bool = _note_evidence_enabled_from_environment()
    note_language: str = _note_language_from_environment()
    asr_engine: str = _asr_engine_from_environment()
    video_understanding_enabled: bool = _video_understanding_enabled_from_environment()
    models_dir: Path = Path(os.environ.get("TIDEMARK_MODELS_DIR", str(DEFAULT_MODELS_DIR)))
    # The App's Apple speech helper; empty when the App did not ship one.
    speech_helper_path: str = os.environ.get("TIDEMARK_SPEECH_HELPER", "")
    dashscope_api_root: str = "https://dashscope.aliyuncs.com/api/v1"
    asr_model: str = "qwen3-asr-flash-filetrans"
    # Video understanding reads frames with this Bailian model. Settings text names it too.
    vision_model: str = "qwen3.8-flash"
    # Bailian search also runs on this model, so a replacement must be one
    # Model Studio lists for web search. Settings and onboarding text name it too.
    organizer_model: str = "deepseek-v4-flash-0731"
    review_model: str = "deepseek-v4-flash-0731"
    download_concurrency: int = _positive_int_from_environment(
        "TIDEMARK_DOWNLOAD_CONCURRENCY", 2
    )
    asr_concurrency: int = _positive_int_from_environment(
        "TIDEMARK_ASR_CONCURRENCY", 3
    )
    # Local recognition already uses several CPU cores for one job.
    local_asr_concurrency: int = _positive_int_from_environment(
        "TIDEMARK_LOCAL_ASR_CONCURRENCY", 1
    )
    vision_concurrency: int = _positive_int_from_environment(
        "TIDEMARK_VISION_CONCURRENCY", 2
    )
    organize_concurrency: int = _positive_int_from_environment(
        "TIDEMARK_ORGANIZE_CONCURRENCY", 2
    )
    max_inflight_jobs: int = _positive_int_from_environment(
        "TIDEMARK_MAX_INFLIGHT_JOBS", 8
    )
    max_urls: int = 20
    max_search_sources_per_round: int = 4
    max_media_bytes: int = 500 * 1024 * 1024
    max_video_seconds: int = 3_600
    analysis_max_tokens: int = 8_000
    search_max_tokens: int = 2_000
    render_max_tokens: int = 8_000
    asr_poll_timeout_seconds: int = 30 * 60

    def __post_init__(self) -> None:
        if self.host != "127.0.0.1":
            raise ValueError("本地服务只能绑定 127.0.0.1")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "workbench.sqlite3"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def vault_index_path(self) -> Path:
        return self.data_dir / "vault_index.sqlite3"


settings = Settings()
note_output = NoteOutputPreferences(settings.note_evidence_enabled, language=settings.note_language)
processing = ProcessingPreferences(settings.asr_engine, settings.video_understanding_enabled)

# Output budgets are estimates, not live-model measurements. A 60-minute Chinese
# talk is about 18_000 characters at 5 characters/second. A quote-copying analysis
# runs at 1.5–2 tokens per character; omitting the quotes leaves about half a
# token of JSON fields, plus 1_500 tokens for title, tags and category. A note that
# keeps the talk's details is about 0.7 tokens per character plus 2_000 tokens of
# Markdown. Review can echo the draft in corrected_markdown, so it budgets one
# token per draft character plus 1_500. The floor is 8_000, enough for short videos.
# The default DashScope cap is 24_000: the 60-minute render estimate is
# 0.7*18_000+2_000 = 14_600, and 1.5× that is 21_900. The other request formats
# cap at 16_384, a common completion ceiling that still holds that 14_600.
_OUTPUT_TOKEN_ESTIMATE = {
    "analysis": (1, 2, 1_500),
    "render": (7, 10, 2_000),
    "review": (1, 1, 1_500),
}
OUTPUT_TOKEN_CAP = {
    "dashscope_native": 24_000,
    "anthropic_messages": 16_384,
    "openai_chat_completions": 16_384,
    "openai_responses": 16_384,
    "gemini_generate_content": 16_384,
}


def request_format_of(client: object) -> str:
    """Generation request format for output caps. The default connection is native."""
    configs = getattr(client, "model_configs", None)
    config = configs.get("ingestion") if isinstance(configs, dict) else None
    if config is not None and getattr(config, "configured", False):
        fmt = str(getattr(config, "request_format", "") or "")
        if fmt in OUTPUT_TOKEN_CAP:
            return fmt
    return "dashscope_native"


def output_token_budget(char_count: int, stage: str, request_format: str = "dashscope_native") -> int:
    """max(8_000, estimate) capped for this request format. ``stage`` is analysis, render or review."""
    numerator, denominator, margin = _OUTPUT_TOKEN_ESTIMATE[stage]
    estimated = max(0, int(char_count)) * numerator // denominator + margin
    floor = settings.analysis_max_tokens
    return min(OUTPUT_TOKEN_CAP[request_format], max(floor, estimated))


def expanded_output_tokens(current: int, request_format: str) -> int | None:
    """One length-retry budget: double ``current``, never above the format cap.

    None means ``current`` is already at the cap, so the caller must not retry.
    """
    cap = OUTPUT_TOKEN_CAP[request_format]
    if current >= cap:
        return None
    expanded = min(cap, current * 2)
    if expanded <= current:
        return None
    return expanded


# The estimated caps may exceed a model's real output limit, which the provider
# rejects with HTTP 400, e.g. DashScope's "Range of max_tokens should be [1, 8192]".
# Only a number right after the range bracket, "at most" or "maximum" counts.
_STATED_OUTPUT_LIMIT = re.compile(
    r"\[\s*1\s*,\s*(\d+)\s*\]|\bat most\s+(\d+)|\bmaximum(?:\s+is|\s+of)?[\s:]+(\d+)",
    re.IGNORECASE,
)


def lowered_output_tokens(requested: int, message: str) -> int | None:
    """One retry budget after an HTTP 400 on ``requested``.

    None when ``requested`` is not above the 8_000 floor, which providers accept,
    so the 400 has another cause. Otherwise
    the limit the message states when it is below ``requested``, else 8_000.
    """
    floor = settings.analysis_max_tokens
    if requested <= floor:
        return None
    match = _STATED_OUTPUT_LIMIT.search(message)
    stated = int(next(group for group in match.groups() if group)) if match else 0
    return stated if 0 < stated < requested else floor

if os.environ.get("TIDEMARK_TEST_MODE", "").strip() == "1":
    require_isolated_path(settings.data_dir)
    require_isolated_path(settings.vault_path)
    require_isolated_path(settings.models_dir)

FALLBACK_CATEGORY_PATH = os.environ.get("TIDEMARK_FALLBACK_PATH", "待归类").strip(" /") or "待归类"

INITIAL_CATEGORIES = (
    (FALLBACK_CATEGORY_PATH, FALLBACK_CATEGORY_PATH.rpartition("/")[0], "用户确认的低置信度内容目标"),
)

EXCLUDED_VAULT_COMPONENTS = frozenset({".obsidian", ".trash", ".git", "Clippings"})
RESERVED_CATEGORY_NAMES = frozenset(
    name for name in EXCLUDED_VAULT_COMPONENTS if not name.startswith(".")
)


def is_hidden_or_reserved_component(component: str) -> bool:
    """Vault path components that scans skip and category paths reject."""
    return (
        component.startswith(".")
        or component in EXCLUDED_VAULT_COMPONENTS
        or "\\" in component
        or any(ord(character) < 32 for character in component)
    )
