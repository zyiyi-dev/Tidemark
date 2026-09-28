from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest

from app.service_instance_lock import ServiceInstanceLock
from tests.fakes import bootstrap_fields


ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TEST_API_KEY = "sk-test-abcdefghijklmnopqrstuvwxyz"
TEST_TOKEN = "t" * 64
TEST_PROOF = "p" * 64


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _prepare_root(tmp_path: Path) -> tuple[Path, Path]:
    data = tmp_path / "data"
    vault = tmp_path / "vault"
    data.mkdir(exist_ok=True)
    (vault / ".obsidian").mkdir(parents=True, exist_ok=True)
    (vault / "待归类").mkdir(parents=True, exist_ok=True)
    return data, vault


def _worker_env(tmp_path: Path, data: Path, vault: Path, *, managed: bool) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "TIDEMARK_TEST_MODE": "1",
            "TIDEMARK_TEST_ROOT": str(tmp_path.resolve()),
            "TIDEMARK_DATA_DIR": str(data.resolve()),
            "TIDEMARK_VAULT_PATH": str(vault.resolve()),
            "TIDEMARK_DISABLE_NETWORK": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPYCACHEPREFIX": str(tmp_path / "pycache"),
        }
    )
    env.pop("TIDEMARK_PORT", None)
    if managed:
        env["TIDEMARK_MANAGED_PROCESS"] = "1"
    else:
        env.pop("TIDEMARK_MANAGED_PROCESS", None)
    return env


def _spawn_worker(
    tmp_path: Path,
    *,
    port: int,
    managed: bool = False,
) -> tuple[subprocess.Popen[str], Path, Path]:
    data, vault = _prepare_root(tmp_path)
    stdout_path = tmp_path / "worker.stdout"
    stderr_path = tmp_path / "worker.stderr"
    payload = bootstrap_fields(
        tmp_path,
        port=port,
        api_key=TEST_API_KEY,
        session_token=TEST_TOKEN,
        startup_proof_secret=TEST_PROOF,
    )
    stdout = stdout_path.open("w", encoding="utf-8")
    stderr = stderr_path.open("w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            [sys.executable, str(BACKEND / "run.py")],
            cwd=str(BACKEND),
            stdin=subprocess.PIPE,
            stdout=stdout,
            stderr=stderr,
            text=True,
            env=_worker_env(tmp_path, data, vault, managed=managed),
        )
    except Exception:
        stdout.close()
        stderr.close()
        raise
    stdout.close()
    stderr.close()
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.close()
    return proc, stdout_path, stderr_path


def _stop(proc: subprocess.Popen[str], *, managed: bool) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    # Never signal pytest's process group.  killpg only if this child is
    # the session/group leader created by run.py's setsid().
    use_group = managed and pgid == proc.pid
    try:
        if use_group:
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.send_signal(signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            if use_group:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)


def _wait_http(port: int, proc: subprocess.Popen[str], stderr_path: Path) -> httpx.Response:
    challenge = "c" * 32
    deadline = time.time() + 20
    last_error = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(
                f"worker exited {proc.returncode} before ready:\n{stderr_path.read_text(encoding='utf-8')}"
            )
        try:
            response = httpx.get(
                f"http://127.0.0.1:{port}/api/settings/status",
                params={"challenge": challenge},
                timeout=1.0,
            )
            if response.status_code == 200:
                return response
            last_error = f"status {response.status_code} {response.text}"
        except httpx.TransportError as exc:
            last_error = str(exc)
        time.sleep(0.1)
    raise AssertionError(
        f"worker did not become ready: {last_error}\n{stderr_path.read_text(encoding='utf-8')}"
    )


def test_spawned_worker_hmac_bearer_and_process_group(tmp_path: Path) -> None:
    port = _free_port()
    before_pyc = set(BACKEND.rglob("*.pyc"))
    proc, _, stderr_path = _spawn_worker(
        tmp_path, port=port, managed=True
    )
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                if os.getpgid(proc.pid) == proc.pid:
                    break
            except ProcessLookupError as exc:
                raise AssertionError(stderr_path.read_text(encoding="utf-8")) from exc
            time.sleep(0.05)
        assert os.getpgid(proc.pid) == proc.pid
        assert os.getpgid(proc.pid) != os.getpgrp()

        ready = _wait_http(port, proc, stderr_path)
        expected = hmac.new(TEST_PROOF.encode("utf-8"), b"c" * 32, hashlib.sha256).hexdigest()
        body = ready.json()
        assert body["app_id"] == "io.github.zyiyidev.tidemark"
        assert body["startup_proof"] == expected
        assert httpx.get(f"http://127.0.0.1:{port}/api/jobs", timeout=2.0).status_code == 401
        authorized = httpx.get(
            f"http://127.0.0.1:{port}/api/jobs",
            headers={"Authorization": f"Bearer {TEST_TOKEN}"},
            timeout=2.0,
        )
        assert authorized.status_code == 200
        assert authorized.json() == {"jobs": [], "revision": 0}
        wrong = httpx.get(
            f"http://127.0.0.1:{port}/api/jobs",
            headers={"Authorization": f"Bearer {'x' * 64}"},
            timeout=2.0,
        )
        assert wrong.status_code == 401
        # Serving requests writes nothing: no access lines, no startup chatter.
        assert stderr_path.read_text(encoding="utf-8") == ""
        assert (tmp_path / "worker.stdout").read_text(encoding="utf-8") == ""
        after_pyc = set(BACKEND.rglob("*.pyc"))
        assert after_pyc <= before_pyc
    finally:
        _stop(proc, managed=True)
    assert proc.poll() is not None
    try:
        os.kill(proc.pid, 0)
        still_alive = True
    except OSError:
        still_alive = False
    assert not still_alive


def test_spawned_worker_exits_when_instance_lock_is_held(tmp_path: Path) -> None:
    data, _vault = _prepare_root(tmp_path)
    lock = ServiceInstanceLock(data / "service.lock")
    lock.acquire()
    proc = None
    try:
        port = _free_port()
        proc, _, stderr_path = _spawn_worker(tmp_path, port=port, managed=False)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired as exc:
            _stop(proc, managed=False)
            raise AssertionError(stderr_path.read_text(encoding="utf-8")) from exc
        assert proc.returncode not in (0, None)
        log = stderr_path.read_text(encoding="utf-8")
        assert "另一个 Tidemark 服务实例" in log
    finally:
        if proc is not None:
            _stop(proc, managed=False)
        lock.release()


def test_spawned_worker_exits_when_port_already_bound(tmp_path: Path) -> None:
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = int(holder.getsockname()[1])
    proc = None
    try:
        proc, _, stderr_path = _spawn_worker(tmp_path, port=port, managed=False)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired as exc:
            _stop(proc, managed=False)
            raise AssertionError(stderr_path.read_text(encoding="utf-8")) from exc
        assert proc.returncode not in (0, None)
        log = stderr_path.read_text(encoding="utf-8")
        assert "Address already in use" in log or "address already in use" in log.lower()
    finally:
        if proc is not None:
            _stop(proc, managed=False)
        holder.close()


def test_managed_worker_exits_when_parent_already_gone(monkeypatch) -> None:
    import run as launcher

    monkeypatch.setenv("TIDEMARK_MANAGED_PROCESS", "1")
    monkeypatch.setattr(launcher.os, "getppid", lambda: 1)
    with pytest.raises(SystemExit):
        launcher._start_parent_watch()
