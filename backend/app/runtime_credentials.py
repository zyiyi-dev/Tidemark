from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
from typing import Any
from urllib.parse import urlparse

from app.config import note_output
from app.redaction import register_runtime_secrets


SUPPORTED_REQUEST_FORMATS = frozenset(
    {
        "dashscope_native",
        "anthropic_messages",
        "openai_chat_completions",
        "openai_responses",
        "gemini_generate_content",
    }
)


# Settings that call Alibaba Cloud Model Studio with the Bailian key, in the
# order the App lists them. `CredentialRequirements` in StartupPlanner.swift is
# the App's twin; tests/fixtures/bailian_key_requirements.json holds both to
# the same answers.
BAILIAN_FEATURES = ("cloud_asr", "builtin_model", "bailian_search", "video_understanding")


def bailian_features(
    *, asr_engine: str, video_understanding: bool, custom_model: bool, firecrawl: bool
) -> list[str]:
    """The features these settings would run on Bailian."""
    used = {
        "cloud_asr": asr_engine == "cloud",
        "builtin_model": not custom_model,
        "bailian_search": not firecrawl,
        "video_understanding": video_understanding,
    }
    return [feature for feature in BAILIAN_FEATURES if used[feature]]


class CredentialFormatError(ValueError):
    """Bootstrap credential rejection; its text is fixed and never includes the input."""


@dataclass(frozen=True)
class ModelConfig:
    """Optional per-role generation endpoint supplied only at worker bootstrap."""

    base_url: str = ""
    api_key: str = ""
    request_format: str = ""
    model: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.request_format and self.model)


@dataclass(frozen=True)
class RuntimeCredentialSnapshot:
    api_key: str
    session_token: str
    startup_proof_secret: str
    model_configs: dict[str, ModelConfig]
    firecrawl_api_key: str = ""


class RuntimeCredentialStore:
    """Process-memory credentials supplied by the signed macOS parent process."""

    def __init__(self) -> None:
        self._snapshot = RuntimeCredentialSnapshot("", "", "", {})

    def configure(
        self,
        *,
        api_key: str,
        session_token: str,
        startup_proof_secret: str = "",
        model_configs: dict[str, Any] | None = None,
        note_evidence_enabled: bool | None = None,
        firecrawl_api_key: str = "",
    ) -> None:
        _require_firecrawl_api_key(firecrawl_api_key)
        _require_session_material(api_key, session_token, startup_proof_secret)
        self._snapshot = RuntimeCredentialSnapshot(
            api_key=api_key.strip(),
            session_token=session_token,
            startup_proof_secret=startup_proof_secret,
            model_configs=self._parse_model_configs(model_configs),
            firecrawl_api_key=firecrawl_api_key.strip(),
        )
        register_runtime_secrets(
            api_key.strip(),
            session_token,
            startup_proof_secret,
            *(config.api_key for config in self._snapshot.model_configs.values()),
            self._snapshot.firecrawl_api_key,
        )
        if note_evidence_enabled is not None:
            note_output.set_evidence_enabled(bool(note_evidence_enabled))

    @staticmethod
    def _parse_model_configs(payload: dict[str, Any] | None) -> dict[str, ModelConfig]:
        if payload is None:
            return {}
        if not isinstance(payload, dict):
            raise CredentialFormatError("自定义模型配置格式无效")
        # Only ingestion is a route; any other key is ignored. The App leaves it
        # out when no custom model is configured.
        if "ingestion" not in payload:
            return {}
        return {"ingestion": _ingestion_model_config(payload["ingestion"])}

    def get(self) -> str | None:
        return self._snapshot.api_key or None

    def get_model_configs(self) -> dict[str, ModelConfig]:
        return dict(self._snapshot.model_configs)

    def get_firecrawl_api_key(self) -> str:
        return self._snapshot.firecrawl_api_key

    def bailian_key_missing_for(self, *, asr_engine: str, video_understanding: bool) -> list[str]:
        """Features the current settings run on Bailian although no Bailian key was supplied."""
        if self._snapshot.api_key:
            return []
        return bailian_features(
            asr_engine=asr_engine,
            video_understanding=video_understanding,
            custom_model="ingestion" in self._snapshot.model_configs,
            firecrawl=bool(self._snapshot.firecrawl_api_key),
        )

    def accepts(self, candidate: str) -> bool:
        expected = self._snapshot.session_token
        if not expected or not isinstance(candidate, str):
            return False
        try:
            return hmac.compare_digest(expected, candidate)
        except (TypeError, ValueError):
            return False

    def startup_proof(self, challenge: str) -> str | None:
        secret = self._snapshot.startup_proof_secret
        if not secret:
            return None
        return hmac.new(
            secret.encode("utf-8"), challenge.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    @property
    def configured(self) -> bool:
        return bool(self._snapshot.session_token)


def _require_firecrawl_api_key(value: object) -> None:
    if (
        not isinstance(value, str)
        or (value.strip() and len(value.strip()) < 8)
        or any(char.isspace() for char in value.strip())
        # str.strip() also trims U+001C-U+001F; the App does not, so reject them anywhere.
        or any("\x1c" <= char <= "\x1f" for char in value)
    ):
        raise CredentialFormatError("Firecrawl API Key 格式无效")


def _require_session_material(api_key: str, session_token: str, startup_proof_secret: str) -> None:
    # Empty means no Bailian key: the settings may not need one.
    if api_key.strip() and len(api_key.strip()) < 20:
        raise CredentialFormatError("API Key 格式无效")
    if len(session_token) < 32:
        raise CredentialFormatError("本地会话令牌格式无效")
    if startup_proof_secret and len(startup_proof_secret) < 32:
        raise CredentialFormatError("本地启动证明密钥格式无效")


def _ingestion_model_config(raw: object) -> ModelConfig:
    if not isinstance(raw, dict):
        raise CredentialFormatError("自定义模型配置格式无效")
    fields = ("base_url", "api_key", "request_format", "model")
    if any(not isinstance(raw.get(key), str) for key in fields):
        raise CredentialFormatError("自定义模型配置格式无效")
    config = ModelConfig(
        base_url=raw["base_url"].strip().rstrip("/"),
        api_key=raw["api_key"].strip(),
        request_format=raw["request_format"].strip(),
        model=raw["model"].strip(),
    )
    _require_complete_model_config(config)
    _require_model_base_url(config.base_url)
    return config


def _require_complete_model_config(config: ModelConfig) -> None:
    if not all((config.base_url, config.api_key, config.request_format, config.model)):
        raise CredentialFormatError("自定义模型配置不完整")
    if config.request_format not in SUPPORTED_REQUEST_FORMATS:
        raise CredentialFormatError("不支持的自定义模型请求格式")
    if len(config.api_key) < 8 or any(character.isspace() for character in config.api_key):
        raise CredentialFormatError("自定义模型 API Key 格式无效")


def _require_model_base_url(base_url: str) -> None:
    # urlparse raises ValueError for some hosts and quotes them. Leave that
    # error alone; only this function's own checks use a fixed message.
    parsed_url = urlparse(base_url)
    if (
        parsed_url.scheme not in {"http", "https"}
        or not parsed_url.netloc
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
        or "?" in base_url
        or "#" in base_url
        or not _port_text_is_valid(parsed_url)
    ):
        raise CredentialFormatError("自定义模型 URL 无效")
    if parsed_url.scheme == "http" and not _is_loopback_hostname(parsed_url.hostname or ""):
        raise CredentialFormatError("远程自定义模型 URL 必须使用 HTTPS")


def _port_text_is_valid(parsed_url) -> bool:
    port = _explicit_port(parsed_url)
    if port is None or port == "":
        return True
    if not port.isdigit():
        return False
    return 0 <= int(port) <= 65535


def _explicit_port(parsed_url) -> str | None:
    netloc = parsed_url.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    if netloc.startswith("["):
        bracket = netloc.find("]")
        if bracket < 0:
            return "invalid"
        rest = netloc[bracket + 1 :]
        if rest == "":
            return None
        if not rest.startswith(":"):
            return "invalid"
        return rest[1:]
    if ":" not in netloc:
        return None
    return netloc.rsplit(":", 1)[1]


def _is_loopback_hostname(hostname: str) -> bool:
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return hostname.lower() == "localhost"


runtime_credentials = RuntimeCredentialStore()
