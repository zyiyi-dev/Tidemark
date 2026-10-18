from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import quote, urlsplit

import httpx

from app.config import settings
from app.messages import Message, MessageRuntimeError, msg
from app.models import (
    SearchSource,
    TranscriptSegment,
    TranscriptionResult,
    Usage,
    collapse_single_speaker,
)
from app.runtime_credentials import ModelConfig, RuntimeCredentialStore


class DashScopeError(MessageRuntimeError):
    def __init__(
        self,
        message: Message,
        *,
        usage: Usage | None = None,
        kind: str = "",
        status_code: int | None = None,
        retryable: bool = False,
        detail: str = "",
    ) -> None:
        super().__init__(message)
        # The provider's own error text (secrets replaced), for callers that read its numbers or wording.
        self.detail = detail
        # Tokens a rejected but billed response consumed; callers add them to the job.
        self.usage = usage
        # "length" is an output-limit stop; "model_unavailable" means Bailian no longer
        # serves the built-in model; "credential_missing" means no Bailian key was
        # supplied. Callers branch on this, not on the message.
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable


# 429/5xx only. Two retries on top of the first response. Each wait and the
# total wait are capped at 8s: long enough for a short Retry-After (usually
# 1–5s) and short enough not to stack on the 180s generation timeout. A
# Retry-After outside 0–8s is ignored and the 0.5s exponential backoff is used.
_HTTP_STATUS_RETRY_LIMIT = 2
_HTTP_STATUS_RETRY_BASE_SECONDS = 0.5
_HTTP_STATUS_RETRY_CAP_SECONDS = 8.0
_ASR_ACTIVE_STATUSES = frozenset({"PENDING", "RUNNING"})
_ASR_TERMINAL_FAILURES = frozenset({"FAILED", "CANCELED", "CANCELLED"})
_ASR_INVALID_STATUS_LIMIT = 3
# Languages qwen3-asr-flash-filetrans takes as a hint; without one it detects
# the language itself.
_ASR_LANGUAGES = frozenset(
    {"zh", "yue", "en", "ja", "ko", "de", "fr", "es", "it", "pt", "ru", "ar"}
)


BAILIAN_KEY_MISSING = msg("model.bailian_key_missing")
_LENGTH_LIMIT = msg("model.length_limit")
_CONTEXT_LIMIT = msg("model.context_limit")
_INVALID_RESPONSE = msg("model.invalid_response")
# Stop reasons across DashScope/Chat Completions (length, content_filter),
# Anthropic (max_tokens, refusal, model_context_window_exceeded), Responses
# incomplete_details (max_output_tokens, content_filter) and Gemini
# finishReason. For an unknown reason the returned text decides.
_LENGTH_REASONS = frozenset({"length", "max_tokens", "MAX_TOKENS", "max_output_tokens"})
_CONTEXT_REASONS = frozenset({"model_context_window_exceeded"})
_FILTER_REASONS = frozenset({
    "content_filter", "refusal",
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY",
})


_generation_http: httpx.AsyncClient | None = None
_generation_loop: asyncio.AbstractEventLoop | None = None


def _generation_http_client() -> httpx.AsyncClient:
    """Process-wide generation HTTP pool, rebound when the running loop changes."""
    global _generation_http, _generation_loop
    loop = asyncio.get_running_loop()
    client = _generation_http
    if (
        client is not None
        and _generation_loop is loop
        and not client.is_closed
    ):
        return client
    _generation_http = httpx.AsyncClient(timeout=180, trust_env=False)
    _generation_loop = loop
    return _generation_http


def _retryable_http_status(status_code: int) -> bool:
    return status_code == 429 or 500 <= status_code <= 599


# Submitting an ASR task is not idempotent: after a 500/502/504 the server may
# already have created the task and only the response was lost, so a resubmit
# would start a second task billed by audio length. 429 and 503 mean the
# request was not accepted, so only those are retried on submit. Polling is a
# read and model generation keeps retrying every 429/5xx.
def _unaccepted_http_status(status_code: int) -> bool:
    return status_code in {429, 503}


def _honored_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        delay = float(text)
    except ValueError:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        delay = moment.timestamp() - time.time()
    if delay < 0 or delay > _HTTP_STATUS_RETRY_CAP_SECONDS:
        return None
    return delay


async def _status_retry_delay(
    response: httpx.Response,
    retry_index: int,
    budget: float,
    retryable: Callable[[int], bool] = _retryable_http_status,
) -> float | None:
    """Seconds waited for another try, or None when this response is final."""
    if retry_index >= _HTTP_STATUS_RETRY_LIMIT or not retryable(response.status_code):
        return None
    delay = _honored_retry_after(response)
    if delay is None:
        delay = min(
            _HTTP_STATUS_RETRY_CAP_SECONDS,
            _HTTP_STATUS_RETRY_BASE_SECONDS * (2 ** retry_index),
        )
    if delay > budget:
        return None
    if delay > 0:
        await asyncio.sleep(delay)
    return delay


async def _send_with_status_retry(
    send: Callable[[], Awaitable[httpx.Response]],
    retryable: Callable[[int], bool] = _retryable_http_status,
) -> httpx.Response:
    budget = _HTTP_STATUS_RETRY_CAP_SECONDS
    retries = 0
    while True:
        response = await send()
        waited = await _status_retry_delay(response, retries, budget, retryable)
        if waited is None:
            return response
        budget -= waited
        retries += 1


async def _collect_native_stream(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], payload: dict[str, Any]
) -> httpx.Response:
    """POST a DashScope SSE request and fold its events into one non-streamed body.

    A non-2xx reply or an error event comes back as that error response, so the
    caller's status retries and error messages apply unchanged.
    """
    async with client.stream("POST", url, headers=headers, json=payload) as response:
        streamed = "text/event-stream" in response.headers.get("content-type", "")
        if not 200 <= response.status_code < 300 or not streamed:
            # An error, or a gateway that ignored the SSE header and sent one body.
            await response.aread()
            return response
        parts: list[str] = []
        last: dict[str, Any] = {}
        status = 0
        async for line in response.aiter_lines():
            if line.startswith(":HTTP_STATUS/"):
                # Each event repeats its HTTP status as a comment; an error event's is 4xx/5xx.
                code = line.removeprefix(":HTTP_STATUS/").strip()
                status = int(code) if code.isdigit() else 0
                continue
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line.removeprefix("data:"))
            except ValueError as exc:
                raise DashScopeError(_INVALID_RESPONSE) from exc
            if not isinstance(event, dict):
                raise DashScopeError(_INVALID_RESPONSE)
            if "output" not in event:
                return httpx.Response(status if status >= 400 else 500, json=event)
            choices = (event.get("output") or {}).get("choices") or [{}]
            parts.append(str((choices[0].get("message") or {}).get("content") or ""))
            last = event
    if not last:
        return httpx.Response(200, json={})
    # Each event carries one increment of the answer; the last holds the stop reason and usage.
    choice = (last["output"].get("choices") or [{}])[0]
    message = {**(choice.get("message") or {}), "content": "".join(parts)}
    output = {**last["output"], "choices": [{**choice, "message": message}]}
    return httpx.Response(200, json={**last, "output": output})


async def aclose_generation_http_client() -> None:
    global _generation_http, _generation_loop
    client = _generation_http
    _generation_http = None
    _generation_loop = None
    if client is not None and not client.is_closed:
        await client.aclose()


class DashScopeClient:
    _generation_attempts = 3

    def __init__(
        self,
        api_key: str,
        timeout: float = 90.0,
        model_configs: dict[str, ModelConfig] | None = None,
    ) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self.model_configs = dict(model_configs or {})

    @property
    def auth_headers(self) -> dict[str, str]:
        """Every Bailian request takes its key here, so this is the one place a
        missing key stops it before anything is sent."""
        if not self.api_key:
            raise DashScopeError(BAILIAN_KEY_MISSING, kind="credential_missing")
        return {"Authorization": f"Bearer {self.api_key}"}

    @staticmethod
    def upload_timeout_seconds(file_size: int, base: float = 90.0) -> float:
        # 2s/MiB covers ~0.5 MiB/s uploads; cap 600s so a 500 MiB file cannot hang forever.
        return min(600.0, max(float(base), 90.0) + max(int(file_size), 0) / (1024 * 1024) * 2.0)

    async def upload_temporary_file(self, file_path: Path, model: str) -> str:
        file_size = (await asyncio.to_thread(file_path.stat)).st_size
        timeout = self.upload_timeout_seconds(file_size, self.timeout)
        content = await asyncio.to_thread(file_path.read_bytes)
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.get(
                f"{settings.dashscope_api_root}/uploads",
                headers={**self.auth_headers, "Content-Type": "application/json"},
                params={"action": "getPolicy", "model": model},
            )
            self._ensure_success(response, msg("model.action.upload_policy"), secrets=(self.api_key,))
            policy = response.json().get("data") or {}
            required = {
                "upload_dir",
                "oss_access_key_id",
                "signature",
                "policy",
                "x_oss_object_acl",
                "x_oss_forbid_overwrite",
                "upload_host",
            }
            if not required.issubset(policy):
                raise DashScopeError(msg("model.upload_policy_incomplete"))
            key = f"{policy['upload_dir']}/{file_path.name}"
            fields = {
                "OSSAccessKeyId": (None, policy["oss_access_key_id"]),
                "Signature": (None, policy["signature"]),
                "policy": (None, policy["policy"]),
                "x-oss-object-acl": (None, policy["x_oss_object_acl"]),
                "x-oss-forbid-overwrite": (None, policy["x_oss_forbid_overwrite"]),
                "key": (None, key),
                "success_action_status": (None, "200"),
            }
            files = {**fields, "file": (file_path.name, content, "audio/mpeg")}
            uploaded = await client.post(policy["upload_host"], files=files)
            self._ensure_success(uploaded, msg("model.action.upload_audio"), secrets=(self.api_key,))
        return f"oss://{key}"

    async def transcribe(
        self,
        audio_path: Path,
        progress: Callable[[int, str, str], Awaitable[None]] | None = None,
        existing_task_id: str | None = None,
        language: str = "zh",
    ) -> tuple[TranscriptionResult, Usage]:
        """``language`` is a spoken-language tag; one the model does not list is auto-detected."""
        headers = {
            **self.auth_headers,
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
            "X-DashScope-OssResourceResolve": "enable",
        }
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            task_id = existing_task_id
            if not task_id:
                oss_url = await self.upload_temporary_file(audio_path, settings.asr_model)
                payload = self._build_asr_payload(oss_url, language)
                response = await _send_with_status_retry(
                    lambda: client.post(
                        f"{settings.dashscope_api_root}/services/audio/asr/transcription",
                        headers=headers,
                        json=payload,
                    ),
                    retryable=_unaccepted_http_status,
                )
                self._ensure_success(response, msg("model.action.submit_transcription"), secrets=(self.api_key,))
                task_id = ((response.json().get("output") or {}).get("task_id"))
                if not task_id:
                    raise DashScopeError(msg("model.transcription_no_task_id"))
                if progress:
                    await progress(0, "SUBMITTED", str(task_id))
            result = await self._poll_task(client, str(task_id), progress=progress)
            output = result.get("output") or {}
            transcription_url = ((output.get("result") or {}).get("transcription_url"))
            if not transcription_url:
                raise DashScopeError(msg("model.transcription_no_url"))
            transcript_response = await client.get(transcription_url, timeout=60)
            self._ensure_success(transcript_response, msg("model.action.download_transcript"), secrets=(self.api_key,))
            transcript_json = transcript_response.json()
        transcription = self._parse_transcription_result(transcript_json)
        seconds = int(((result.get("usage") or {}).get("seconds")) or 0)
        return transcription, Usage(asr_seconds=seconds)

    @staticmethod
    def _build_asr_payload(oss_url: str, language: str = "zh") -> dict[str, Any]:
        parameters: dict[str, Any] = {
            "channel_id": [0],
            "enable_itn": True,
            "enable_words": True,
        }
        primary = language.strip().replace("_", "-").split("-", 1)[0].lower()
        if primary in _ASR_LANGUAGES:
            parameters["language"] = primary
        return {
            "model": settings.asr_model,
            "input": {"file_url": oss_url},
            "parameters": parameters,
        }

    @staticmethod
    def _parse_transcription_result(transcript_json: dict[str, Any]) -> TranscriptionResult:
        transcripts = transcript_json.get("transcripts") or []
        text = "\n".join(
            str(item.get("text") or "").strip()
            for item in transcripts
            if str(item.get("text") or "").strip()
        )
        if not text:
            raise DashScopeError(msg("model.transcription_empty"))
        segments: list[TranscriptSegment] = []
        for transcript in transcripts:
            transcript_language = str(transcript.get("language") or "").strip()
            for sentence in transcript.get("sentences") or []:
                if not isinstance(sentence, dict) or not str(sentence.get("text") or "").strip():
                    continue
                segment = TranscriptSegment.from_dict(sentence, len(segments))
                if not segment.language:
                    segment.language = transcript_language
                segments.append(segment)
        if not segments:
            segments = [TranscriptSegment("s1", 0, 0, text)]
        collapse_single_speaker(segments)
        return TranscriptionResult(text=text, segments=segments)

    async def _poll_task(
        self,
        client: httpx.AsyncClient,
        task_id: str,
        *,
        progress: Callable[[int, str, str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        started = loop.time()
        last_progress = -30
        invalid_streak = 0
        while loop.time() - started < settings.asr_poll_timeout_seconds:
            response = await _send_with_status_retry(
                lambda: client.get(
                    f"{settings.dashscope_api_root}/tasks/{task_id}",
                    headers={**self.auth_headers, "Content-Type": "application/json"},
                )
            )
            self._ensure_success(response, msg("model.action.poll_transcription"), secrets=(self.api_key,))
            try:
                data = response.json()
            except ValueError:
                data = None
            output = data.get("output") if isinstance(data, dict) else None
            status = ""
            invalid = not isinstance(output, dict) or not str(output.get("task_status") or "").strip()
            if not invalid:
                status = str(output.get("task_status") or "").strip()
                if status == "SUCCEEDED":
                    return data
                if status in _ASR_TERMINAL_FAILURES:
                    if progress:
                        await progress(int(loop.time() - started), status, "")
                    message = str(output.get("message") or output.get("code") or status)
                    raise DashScopeError(msg("model.transcription_failed", detail=message[:240]))
                invalid = status not in _ASR_ACTIVE_STATUSES
            if invalid:
                # A missing or unknown status is one bad poll, not a failed task.
                invalid_streak += 1
                if invalid_streak >= _ASR_INVALID_STATUS_LIMIT:
                    raise DashScopeError(msg("model.transcription_status_invalid"))
            else:
                invalid_streak = 0
                elapsed = int(loop.time() - started)
                if progress and elapsed - last_progress >= 30:
                    await progress(elapsed, status, task_id)
                    last_progress = elapsed
            elapsed = int(loop.time() - started)
            await asyncio.sleep(min(2 + elapsed // 60, 8))
        raise DashScopeError(
            msg("model.transcription_timeout", minutes=settings.asr_poll_timeout_seconds // 60)
        )

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        enable_search: bool = False,
        enable_thinking: bool = False,
        max_tokens: int | None = None,
        model: str | None = None,
        allow_truncated: bool = False,
    ) -> tuple[str, list[SearchSource], Usage]:
        """``allow_truncated`` returns the partial text of an output-limit stop instead of raising."""
        # Search always runs on the native provider; custom endpoints never see it.
        if enable_search:
            model = settings.organizer_model
        else:
            custom_config = self._ingestion_config()
            if custom_config:
                return await self._generate_custom(
                    custom_config,
                    messages,
                    enable_thinking=enable_thinking,
                    max_tokens=max_tokens,
                    allow_truncated=allow_truncated,
                )

        payload = self._build_generation_payload(
            messages,
            enable_search=enable_search,
            enable_thinking=enable_thinking,
            max_tokens=max_tokens,
            model=model,
        )
        # The research loop owns search retries and their visible call counts.
        try:
            response = await self._post_generation(
                f"{settings.dashscope_api_root}/services/aigc/text-generation/generation",
                {**self.auth_headers, "Content-Type": "application/json"},
                payload,
                attempts=1 if enable_search else self._generation_attempts,
                secret=self.api_key,
                label=msg("model.label.deepseek"),
                stream=not enable_search,
            )
        except DashScopeError as exc:
            # Bailian answers a retired or unknown model name with "Model not exist."
            if "model not exist" not in exc.detail.casefold():
                raise
            name = payload["model"]
            # No status code: a retry with other parameters cannot bring the model back.
            raise DashScopeError(
                msg("model.search_model_unavailable" if enable_search else "model.organizer_model_unavailable", model=name),
                kind="model_unavailable",
            ) from exc
        return self._checked_generation(
            response, self._parse_native_generation, self._native_usage, allow_truncated=allow_truncated
        )

    async def look(
        self, messages: list[dict[str, Any]], *, max_tokens: int
    ) -> tuple[str, Usage]:
        """One call to Bailian's vision model. Each message's content is a list of
        ``{"text": ...}`` and ``{"image": "data:image/jpeg;base64,..."}`` parts."""
        payload = {
            "model": settings.vision_model,
            "input": {"messages": messages},
            "parameters": {
                "result_format": "message",
                "enable_thinking": False,
                "max_tokens": max_tokens,
            },
        }
        try:
            response = await self._post_generation(
                f"{settings.dashscope_api_root}/services/aigc/multimodal-generation/generation",
                {**self.auth_headers, "Content-Type": "application/json"},
                payload,
                attempts=self._generation_attempts,
                secret=self.api_key,
                label=msg("model.label.vision"),
            )
        except DashScopeError as exc:
            if "model not exist" not in exc.detail.casefold():
                raise
            raise DashScopeError(
                msg("model.vision_model_unavailable", model=settings.vision_model),
                kind="model_unavailable",
            ) from exc
        text, _sources, usage = self._checked_generation(
            response, self._parse_native_generation, self._native_usage
        )
        return text, usage

    def _ingestion_config(self) -> ModelConfig | None:
        config = self.model_configs.get("ingestion")
        return config if config and config.configured else None

    def model_name_for_role(self, role: str) -> str:
        config = self._ingestion_config()
        if config:
            return config.model
        return settings.review_model if role == "review" else settings.organizer_model

    @staticmethod
    def _custom_endpoint(base_url: str, path: str) -> str:
        normalized_base = base_url.rstrip("/")
        normalized_path = path.strip("/")
        if normalized_base.endswith(f"/{normalized_path}"):
            return normalized_base
        return f"{normalized_base}/{normalized_path}"

    async def _generate_custom(
        self,
        config: ModelConfig,
        messages: list[dict[str, str]],
        *,
        enable_thinking: bool,
        max_tokens: int | None,
        allow_truncated: bool = False,
    ) -> tuple[str, list[SearchSource], Usage]:
        request_format = config.request_format
        # Only the DashScope format carries enable_thinking; the others ignore it.
        bearer = {"Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json"}
        payload: dict[str, Any]
        if request_format == "dashscope_native":
            path, headers, parse, usage_of = (
                "services/aigc/text-generation/generation", bearer, self._parse_native_generation,
                self._native_usage,
            )
            payload = self._build_generation_payload(
                messages,
                enable_search=False,
                enable_thinking=enable_thinking,
                max_tokens=max_tokens,
                model=config.model,
            )
        elif request_format == "anthropic_messages":
            path, parse, usage_of = "messages", self._parse_anthropic_generation, self._reported_usage
            system, dialogue = self._split_system(messages)
            headers = {
                "x-api-key": config.api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
            payload = {
                "model": config.model,
                "max_tokens": max_tokens or settings.render_max_tokens,
                "messages": [
                    {"role": message["role"], "content": message["content"]} for message in dialogue
                ],
            }
            if system:
                payload["system"] = system
        elif request_format == "openai_chat_completions":
            path, headers, parse, usage_of = (
                "chat/completions", bearer, self._parse_openai_generation, self._native_usage,
            )
            payload = {"model": config.model, "messages": messages}
            if max_tokens is not None:
                # OpenAI deprecated max_tokens and its reasoning models reject it;
                # compatible servers often know only max_tokens.
                official = urlsplit(config.base_url).hostname == "api.openai.com"
                payload["max_completion_tokens" if official else "max_tokens"] = max_tokens
        elif request_format == "openai_responses":
            path, headers, parse, usage_of = (
                "responses", bearer, self._parse_openai_responses_generation, self._reported_usage,
            )
            payload = {"model": config.model, "input": messages, "store": False}
            if max_tokens is not None:
                payload["max_output_tokens"] = max_tokens
        elif request_format == "gemini_generate_content":
            path, parse, usage_of = (
                f"models/{quote(config.model, safe='')}:generateContent",
                self._parse_gemini_generation,
                self._gemini_usage,
            )
            system, dialogue = self._split_system(messages)
            headers = {"x-goog-api-key": config.api_key, "Content-Type": "application/json"}
            payload = {
                "contents": [
                    {
                        "role": "model" if message.get("role") == "assistant" else "user",
                        "parts": [{"text": message["content"]}],
                    }
                    for message in dialogue
                ]
            }
            if system:
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            if max_tokens is not None:
                payload["generationConfig"] = {"maxOutputTokens": max_tokens}
        else:
            raise DashScopeError(msg("model.custom_format_unsupported"))
        response = await self._post_generation(
            self._custom_endpoint(config.base_url, path),
            headers,
            payload,
            attempts=self._generation_attempts,
            secret=config.api_key,
            stream=request_format == "dashscope_native",
        )
        return self._checked_generation(response, parse, usage_of, allow_truncated=allow_truncated)

    @staticmethod
    def _split_system(
        messages: list[dict[str, str]],
    ) -> tuple[str, list[dict[str, str]]]:
        system = "\n\n".join(
            message["content"] for message in messages if message.get("role") == "system"
        )
        dialogue = [message for message in messages if message.get("role") in {"user", "assistant"}]
        return system, dialogue

    async def _post_generation(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        attempts: int,
        secret: str,
        label: Message = msg("model.label.custom"),
        stream: bool = False,
    ) -> httpx.Response:
        client = _generation_http_client()
        if stream:
            # Thinking or a long article can take minutes. Unstreamed, the connection
            # stays silent that long and gets dropped; a stream keeps it busy, and the
            # pool's 180s read timeout then applies between events.
            headers = {**headers, "X-DashScope-SSE": "enable"}
            payload = {**payload, "parameters": {**payload["parameters"], "incremental_output": True}}
        transport_attempt = 0
        status_retries = 0
        budget = _HTTP_STATUS_RETRY_CAP_SECONDS
        while True:
            try:
                if stream:
                    response = await _collect_native_stream(client, url, headers, payload)
                else:
                    response = await client.post(url, headers=headers, json=payload)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # The request never reached the server, so nothing was billed.
                if transport_attempt + 1 >= attempts:
                    raise DashScopeError(
                        msg("model.network_retries", model=label, attempts=attempts, error=exc.__class__.__name__)
                    ) from exc
                await asyncio.sleep(0.5 * (2**transport_attempt))
                transport_attempt += 1
                continue
            except httpx.TransportError as exc:
                # The model may already be generating and billing; the user retries by hand.
                raise DashScopeError(msg("model.network", model=label, error=exc.__class__.__name__)) from exc
            waited = await _status_retry_delay(response, status_retries, budget)
            if waited is None:
                break
            budget -= waited
            status_retries += 1
        self._ensure_success(response, msg("model.action.call", model=label), secrets=(secret,))
        return response

    @classmethod
    def _checked_generation(
        cls,
        response: httpx.Response,
        parse: Callable[[dict[str, Any]], tuple[str, list[SearchSource], Usage]],
        usage_of: Callable[[dict[str, Any]], Usage],
        *,
        allow_truncated: bool = False,
    ) -> tuple[str, list[SearchSource], Usage]:
        """Parse a 2xx body; any rejection carries the tokens the provider billed."""
        try:
            data = response.json()
        except ValueError as exc:
            raise DashScopeError(_INVALID_RESPONSE) from exc
        if not isinstance(data, dict):
            raise DashScopeError(_INVALID_RESPONSE)
        try:
            try:
                cls._require_complete(data, allow_truncated=allow_truncated)
                return parse(data)
            except (AttributeError, TypeError, ValueError) as exc:
                raise DashScopeError(_INVALID_RESPONSE) from exc
        except DashScopeError as exc:
            exc.usage = cls._billed_usage(usage_of, data)
            raise

    @staticmethod
    def _billed_usage(usage_of: Callable[[dict[str, Any]], Usage], data: dict[str, Any]) -> Usage | None:
        try:
            usage = usage_of(data)
        except (AttributeError, TypeError, ValueError):
            return None
        if not usage.input_tokens and not usage.output_tokens:
            return None
        # Tokens only: the research loop owns search counts.
        return Usage(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens)

    @staticmethod
    def _reason_code(value: Any) -> str:
        text = str(value or "")
        return text if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", text) else ""

    @classmethod
    def _require_complete(cls, data: dict[str, Any], *, allow_truncated: bool = False) -> None:
        if data.get("status") == "failed":
            error = data.get("error")
            code = cls._reason_code(error.get("code") if isinstance(error, dict) else "")
            raise DashScopeError(msg("model.service_failed_code", code=code) if code else msg("model.service_failed"))
        feedback = data.get("promptFeedback")
        blocked = cls._reason_code(feedback.get("blockReason") if isinstance(feedback, dict) else "")
        if blocked and blocked != "BLOCK_REASON_UNSPECIFIED":
            raise DashScopeError(msg("model.request_blocked", reason=blocked))
        output = data.get("output")
        choices = (output.get("choices") if isinstance(output, dict) else data.get("choices")) or []
        reasons = [item.get("finish_reason") for item in choices if isinstance(item, dict)]
        reasons += [item.get("finishReason") for item in data.get("candidates") or [] if isinstance(item, dict)]
        reasons.append(data.get("stop_reason"))
        incomplete = data.get("status") == "incomplete"
        if incomplete:
            details = data.get("incomplete_details")
            reasons.append(details.get("reason") if isinstance(details, dict) else None)
        truncated = any(reason in _LENGTH_REASONS for reason in reasons)
        if truncated and not allow_truncated:
            raise DashScopeError(_LENGTH_LIMIT, kind="length")
        if any(reason in _CONTEXT_REASONS for reason in reasons):
            raise DashScopeError(_CONTEXT_LIMIT)
        filtered = next((reason for reason in reasons if reason in _FILTER_REASONS), None)
        if filtered:
            raise DashScopeError(msg("model.output_filtered", reason=filtered))
        if incomplete and not truncated:
            reason = cls._reason_code(reasons[-1])
            raise DashScopeError(
                msg("model.output_incomplete_reason", reason=reason) if reason else msg("model.output_incomplete")
            )

    @staticmethod
    def _choice_text(choices: list[dict[str, Any]]) -> str:
        if not choices:
            raise DashScopeError(msg("model.no_text"))
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            )
        text = str(content or "").strip()
        if not text:
            raise DashScopeError(msg("model.empty_text"))
        return text

    @staticmethod
    def _required_text(parts: Iterable[str]) -> str:
        text = "".join(parts).strip()
        if not text:
            raise DashScopeError(msg("model.no_text"))
        return text

    @classmethod
    def _parse_native_generation(cls, data: dict[str, Any]) -> tuple[str, list[SearchSource], Usage]:
        output = data.get("output") or {}
        text = cls._choice_text(output.get("choices") or [])
        search_info = output.get("search_info") or {}
        sources = []
        for item in search_info.get("search_results") or []:
            url = str(item.get("url") or "").strip()
            if url:
                sources.append(
                    SearchSource(
                        title=str(item.get("title") or url).strip(),
                        url=url,
                    )
                )
        return text, sources, cls._usage_from_payload(data, sources)

    @classmethod
    def _parse_openai_generation(cls, data: dict[str, Any]) -> tuple[str, list[SearchSource], Usage]:
        text = cls._choice_text(data.get("choices") or [])
        return text, [], cls._usage_from_payload(data, [])

    @classmethod
    def _parse_anthropic_generation(cls, data: dict[str, Any]) -> tuple[str, list[SearchSource], Usage]:
        text = cls._required_text(
            str(block.get("text") or "")
            for block in data.get("content") or []
            if isinstance(block, dict) and block.get("type") == "text"
        )
        return text, [], cls._reported_usage(data)

    @classmethod
    def _parse_openai_responses_generation(
        cls, data: dict[str, Any]
    ) -> tuple[str, list[SearchSource], Usage]:
        text = cls._required_text(
            str(part.get("text") or "")
            for item in data.get("output") or []
            if isinstance(item, dict) and item.get("type") == "message"
            for part in item.get("content") or []
            if isinstance(part, dict) and part.get("type") == "output_text"
        )
        return text, [], cls._reported_usage(data)

    @classmethod
    def _parse_gemini_generation(cls, data: dict[str, Any]) -> tuple[str, list[SearchSource], Usage]:
        text = cls._required_text(
            str(part.get("text") or "")
            for candidate in (data.get("candidates") or [])[:1]
            if isinstance(candidate, dict)
            for part in ((candidate.get("content") or {}).get("parts") or [])
            if isinstance(part, dict)
        )
        return text, [], cls._gemini_usage(data)

    @staticmethod
    def _gemini_usage(data: dict[str, Any]) -> Usage:
        raw_usage = data.get("usageMetadata") or {}
        return Usage(
            input_tokens=int(raw_usage.get("promptTokenCount") or 0),
            output_tokens=(
                int(raw_usage.get("candidatesTokenCount") or 0)
                + int(raw_usage.get("thoughtsTokenCount") or 0)
            ),
        )

    @staticmethod
    def _reported_usage(data: dict[str, Any]) -> Usage:
        """Anthropic Messages and OpenAI Responses report input/output tokens alike."""
        raw_usage = data.get("usage") or {}
        return Usage(
            input_tokens=int(raw_usage.get("input_tokens") or 0),
            output_tokens=int(raw_usage.get("output_tokens") or 0),
        )

    @classmethod
    def _native_usage(cls, data: dict[str, Any]) -> Usage:
        return cls._usage_from_payload(data, [])

    @staticmethod
    def _usage_from_payload(data: dict[str, Any], sources: list[SearchSource]) -> Usage:
        raw_usage = data.get("usage") or {}
        plugins = raw_usage.get("plugins") or {}
        search_count = int(((plugins.get("search") or {}).get("count")) or 0)
        if sources and search_count == 0:
            search_count = 1
        return Usage(
            input_tokens=int(raw_usage.get("input_tokens") or raw_usage.get("prompt_tokens") or 0),
            output_tokens=int(raw_usage.get("output_tokens") or raw_usage.get("completion_tokens") or 0),
            search_rounds=search_count,
        )

    @staticmethod
    def _build_generation_payload(
        messages: list[dict[str, str]],
        *,
        enable_search: bool,
        enable_thinking: bool,
        max_tokens: int | None,
        model: str | None = None,
    ) -> dict[str, Any]:
        parameters: dict[str, Any] = {
            "result_format": "message",
            "enable_thinking": enable_thinking,
        }
        if max_tokens is not None:
            parameters["max_tokens"] = max_tokens
        if enable_search:
            parameters.update(
                {
                    "enable_search": True,
                    "search_options": {
                        "forced_search": True,
                        "enable_source": True,
                        "enable_citation": True,
                        "citation_format": "[ref_<number>]",
                        "search_strategy": "max",
                    },
                }
            )
        return {
            "model": model or settings.organizer_model,
            "input": {"messages": messages},
            "parameters": parameters,
        }

    @staticmethod
    def _ensure_success(
        response: httpx.Response,
        action: Message,
        *,
        secrets: tuple[str, ...] = (),
    ) -> None:
        if 200 <= response.status_code < 300:
            return
        try:
            data = response.json()
        except ValueError:
            data = None
        # DashScope puts `message` at the top; OpenAI, Anthropic and Gemini nest it in `error`.
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            data = {**data, **data["error"]}
        message = str(data.get("message") or data.get("code") or "") if isinstance(data, dict) else ""
        for secret in secrets:
            if secret:
                message = message.replace(secret, "<secret>")
        detail = message[:240]
        raise DashScopeError(
            msg("model.request_failed", action=action, detail=detail)
            if detail
            else msg("model.request_status", action=action, status=int(response.status_code)),
            status_code=int(response.status_code),
            retryable=_retryable_http_status(response.status_code),
            detail=detail,
        )


def client_from_credentials(
    credentials: RuntimeCredentialStore,
    factory: Callable[..., Any] = DashScopeClient,
) -> Any:
    """Model client for the parent-supplied keys. Without a Bailian key it still
    serves a custom model; a Bailian request then fails in ``auth_headers``."""
    return factory(credentials.get() or "", model_configs=credentials.get_model_configs())
