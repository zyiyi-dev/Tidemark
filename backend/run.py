from __future__ import annotations

import sys

if __name__ == "__main__":
    # Until _configure_logging() replaces this hook, a crash (a broken bundle,
    # a failed import) reports only its type. The traceback carries the private
    # venv path, and redaction itself may be what failed to import.
    sys.excepthook = lambda exc_type, exc, tb: print(
        f"Worker failed before logging was configured: {exc_type.__name__}",
        file=sys.stderr,
    )
    # The App passes its own environment on, and an inherited PYTHONFAULTHANDLER
    # would dump every thread's source paths to the log on a crash.
    import faulthandler

    faulthandler.disable()

from dataclasses import dataclass
import json
import logging
import os
import signal
import subprocess
import threading
import time
import traceback
from typing import Any

BOOTSTRAP_LINE_LIMIT = 256 * 1024

# The worker runs from inside the signed App bundle.  Writing __pycache__ next
# to those sources changes the bundle contents and breaks its code signature.
sys.dont_write_bytecode = True


def _isolate_process_group() -> None:
    if os.environ.get("TIDEMARK_MANAGED_PROCESS") != "1" or os.name != "posix":
        return
    try:
        os.setsid()
    except OSError:
        try:
            os.setpgid(0, 0)
        except OSError as exc:
            raise SystemExit("无法建立后端独立进程组") from exc
    if os.getpgrp() != os.getpid():
        raise SystemExit("后端进程组隔离校验失败")


# Matches the App's own stop: the group gets this long after SIGTERM, then
# whatever is left of it is killed.
PARENT_GONE_TERM_GRACE_SECONDS = 2.0

# Runs in its own session, so the group signals never reach it, and outlives
# the worker, so a member that ignores SIGTERM is still killed after the worker
# exits. It stops as soon as the group is empty.
_GROUP_REAPER = """
import os, signal, sys, time
group, grace = int(sys.argv[1]), float(sys.argv[2])
def alive():
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    return True
try:
    os.killpg(group, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    if alive():
        os.killpg(group, signal.SIGKILL)
except ProcessLookupError:
    pass
"""


def _start_parent_watch() -> None:
    # setsid() detaches us from the App.  Without this watch, a force-quit
    # leaves the worker and its Chrome/ffmpeg children running, holding the
    # workspace lock, and the next launch fails.
    if os.environ.get("TIDEMARK_MANAGED_PROCESS") != "1" or os.name != "posix":
        return
    parent = os.getppid()
    if parent <= 1:
        raise SystemExit("macOS App 已退出，后端不再启动")

    def _wait() -> None:
        while True:
            try:
                if os.getppid() != parent:
                    break
            except OSError:
                break
            time.sleep(0.2)
        group = os.getpgrp()
        # Only a group this worker leads is signalled: _isolate_process_group()
        # made it. Anything else falls back to stopping this process alone.
        if group == os.getpid():
            try:
                subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", _GROUP_REAPER, str(group), str(PARENT_GONE_TERM_GRACE_SECONDS)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return
            except OSError:
                os.killpg(group, signal.SIGKILL)
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except OSError:
            os._exit(1)
        time.sleep(1)
        try:
            os.kill(os.getpid(), signal.SIGKILL)
        except OSError:
            os._exit(1)

    threading.Thread(target=_wait, name="parent-watch", daemon=True).start()


_isolate_process_group()

from app.redaction import redact


class _RedactingLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return False
        record.msg = redact(message)
        record.args = ()
        if record.exc_info:
            try:
                record.exc_text = redact(
                    "".join(traceback.format_exception(*record.exc_info))
                )
            except Exception:
                record.exc_text = "<redacted-exception>"
            record.exc_info = None
        return True


def _require_loopback_bind(host: str) -> str:
    if host != "127.0.0.1":
        raise SystemExit("本地服务只能绑定 127.0.0.1")
    return host


def _read_bootstrap_line(limit: int = BOOTSTRAP_LINE_LIMIT) -> str:
    try:
        raw = sys.stdin.readline(limit + 1)
    except OSError:
        raise SystemExit("缺少来自 macOS App 的安全启动配置") from None
    if not raw:
        raise SystemExit("缺少来自 macOS App 的安全启动配置")
    if len(raw) > limit:
        raise SystemExit("macOS App 启动配置无效")
    return raw


# Until bootstrap registers the credentials, redact() only knows the `sk-`
# shape, so uncaught exceptions report their type and location but no message.
_secrets_registered = False


def _log_uncaught(exc_type, exc, tb, where: str) -> None:
    logger = logging.getLogger("tidemark.uncaught")
    if _secrets_registered:
        logger.error("Uncaught exception in %s", where, exc_info=(exc_type, exc, tb))
        return
    frames = traceback.extract_tb(tb)
    location = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else "<unknown>"
    logger.error(
        "Uncaught exception in %s before credential registration: %s at %s",
        where,
        exc_type.__name__,
        location,
    )


def _log_uncaught_thread_exception(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else "<unknown>"
    _log_uncaught(args.exc_type, args.exc_value, args.exc_traceback, f"thread {name}")


def _log_unraisable(unraisable: sys.UnraisableHookArgs) -> None:
    # err_msg and object quote the failing object's repr, which can carry
    # request data; the traceback already locates the failure.
    _log_uncaught(
        unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback, "unraisable hook"
    )


# The App rotates the log only when it starts a worker, so one long session
# must bound itself. Normal operation writes nothing; this catches a failure
# that repeats, such as an endpoint raising on every event-stream reconnect.
LOG_BYTE_LIMIT = 1024 * 1024


class _CappedStreamHandler(logging.StreamHandler):
    def __init__(self, stream) -> None:
        super().__init__(stream)
        self._written = 0
        self._stopped = False

    def emit(self, record: logging.LogRecord) -> None:
        if self._stopped:
            return
        try:
            size = len(self.format(record).encode("utf-8")) + 1
        except Exception:
            self.handleError(record)
            return
        if self._written + size > LOG_BYTE_LIMIT:
            self._stopped = True
            self.stream.write("日志已达本次运行上限，后续日志不再写入\n")
            self.flush()
            return
        self._written += size
        super().emit(record)


def _configure_logging() -> None:
    handler = _CappedStreamHandler(sys.stderr)
    handler.addFilter(_RedactingLogFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    # WARNING, not INFO: httpx logs every request URL and uvicorn every
    # request it serves at INFO. The worker itself logs nothing below WARNING.
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    logging.captureWarnings(True)
    sys.excepthook = lambda exc_type, exc, tb: _log_uncaught(exc_type, exc, tb, "main thread")
    threading.excepthook = _log_uncaught_thread_exception
    sys.unraisablehook = _log_unraisable


@dataclass(frozen=True)
class _ParentBootstrap:
    port: int
    data_dir: str
    vault_path: str
    api_key: str
    session_token: str
    startup_proof_secret: str
    model_configs: dict[str, Any]
    firecrawl_api_key: str
    category_manifest: str
    fallback_path: str
    vault_index_enabled: bool
    vault_metadata_context_enabled: bool
    vault_context_enabled: bool
    note_evidence_enabled: bool
    note_language: str
    asr_engine: str
    video_understanding_enabled: bool
    models_dir: str
    speech_helper_path: str


# Every field the App's BackendBootstrapPayload sends. App and worker ship in
# one bundle, so a missing field is a broken payload, not an older App.
_BOOTSTRAP_FIELD_TYPES: dict[str, type] = {
    "port": int,
    "data_dir": str,
    "vault_path": str,
    "api_key": str,
    "session_token": str,
    "startup_proof_secret": str,
    "model_configs": dict,
    "firecrawl_api_key": str,
    "category_manifest": str,
    "fallback_path": str,
    "vault_index_enabled": bool,
    "vault_metadata_context_enabled": bool,
    "vault_context_enabled": bool,
    "note_evidence_enabled": bool,
    "note_language": str,
    "asr_engine": str,
    "video_understanding_enabled": bool,
    "models_dir": str,
    "speech_helper_path": str,
}
_BOOTSTRAP_NONEMPTY_FIELDS = ("data_dir", "vault_path", "category_manifest", "fallback_path", "models_dir")
_ASR_ENGINES = ("cloud", "qwen3", "apple")
_NOTE_LANGUAGES = ("zh", "en")


def _parent_bootstrap(payload: Any) -> _ParentBootstrap:
    if not isinstance(payload, dict):
        raise SystemExit("macOS App 启动配置无效")
    for name, expected in _BOOTSTRAP_FIELD_TYPES.items():
        # type() rather than isinstance(): a bool must not pass as the port.
        if name not in payload or type(payload[name]) is not expected:
            raise SystemExit("macOS App 启动配置无效")
    if any(not payload[name] for name in _BOOTSTRAP_NONEMPTY_FIELDS):
        raise SystemExit("macOS App 启动配置无效")
    if not 1024 <= payload["port"] <= 65535:
        raise SystemExit("本地服务端口无效")
    if payload["asr_engine"] not in _ASR_ENGINES:
        raise SystemExit("转写引擎无效")
    if payload["note_language"] not in _NOTE_LANGUAGES:
        raise SystemExit("笔记语言无效")
    return _ParentBootstrap(**{name: payload[name] for name in _BOOTSTRAP_FIELD_TYPES})


def _export_parent_environment(bootstrap: _ParentBootstrap) -> None:
    os.environ["TIDEMARK_PORT"] = str(bootstrap.port)
    os.environ["TIDEMARK_DATA_DIR"] = bootstrap.data_dir
    os.environ["TIDEMARK_VAULT_PATH"] = bootstrap.vault_path
    os.environ["TIDEMARK_CATEGORY_MANIFEST"] = bootstrap.category_manifest
    os.environ["TIDEMARK_FALLBACK_PATH"] = bootstrap.fallback_path
    os.environ["TIDEMARK_VAULT_INDEX_ENABLED"] = "1" if bootstrap.vault_index_enabled else "0"
    os.environ["TIDEMARK_VAULT_METADATA_CONTEXT_ENABLED"] = (
        "1" if bootstrap.vault_metadata_context_enabled else "0"
    )
    os.environ["TIDEMARK_VAULT_CONTEXT_ENABLED"] = "1" if bootstrap.vault_context_enabled else "0"
    os.environ["TIDEMARK_NOTE_EVIDENCE_ENABLED"] = (
        "1" if bootstrap.note_evidence_enabled else "0"
    )
    os.environ["TIDEMARK_NOTE_LANGUAGE"] = bootstrap.note_language
    os.environ["TIDEMARK_ASR_ENGINE"] = bootstrap.asr_engine
    os.environ["TIDEMARK_VIDEO_UNDERSTANDING_ENABLED"] = (
        "1" if bootstrap.video_understanding_enabled else "0"
    )
    os.environ["TIDEMARK_MODELS_DIR"] = bootstrap.models_dir
    os.environ["TIDEMARK_SPEECH_HELPER"] = bootstrap.speech_helper_path
    # yt-dlp runs deno for YouTube, and deno always keeps a small analysis
    # cache; it goes in the workspace rather than ~/Library/Caches/deno.
    os.environ["DENO_DIR"] = os.path.join(bootstrap.data_dir, "deno")


def _bootstrap_from_parent() -> None:
    global _secrets_registered
    if os.environ.get("TIDEMARK_TEST_MODE") == "1" and sys.stdin.isatty():
        return
    raw = _read_bootstrap_line()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit("macOS App 启动配置无效") from exc
    bootstrap = _parent_bootstrap(payload)
    _export_parent_environment(bootstrap)

    from app.runtime_credentials import CredentialFormatError, runtime_credentials

    try:
        runtime_credentials.configure(
            api_key=bootstrap.api_key,
            session_token=bootstrap.session_token,
            startup_proof_secret=bootstrap.startup_proof_secret,
            model_configs=bootstrap.model_configs,
            firecrawl_api_key=bootstrap.firecrawl_api_key,
            note_evidence_enabled=bootstrap.note_evidence_enabled,
        )
    except CredentialFormatError as exc:
        # Only this type has fixed text. Other ValueErrors, e.g. from urlparse,
        # can echo the model base URL with its credentials, so they propagate.
        raise SystemExit(str(exc)) from None
    _secrets_registered = True
    try:
        sys.stdin.close()
    except OSError:
        pass


if __name__ == "__main__":
    # Logging comes first so bootstrap failures go through the redacting handler.
    _configure_logging()
    _bootstrap_from_parent()
    _start_parent_watch()

    import uvicorn
    from app.config import settings

    uvicorn.run(
        "app.main:app",
        host=_require_loopback_bind(settings.host),
        port=settings.port,
        reload=False,
        log_config=None,
        access_log=False,
    )
