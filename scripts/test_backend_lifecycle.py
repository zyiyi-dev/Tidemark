#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
from pathlib import Path
import sys

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def _require_lifecycle_data_dir() -> Path:
    if os.environ.get("TIDEMARK_TEST_MODE") != "1" or not os.environ.get("TIDEMARK_TEST_ROOT"):
        raise AssertionError("生命周期验收必须在显式测试根目录中运行")
    return Path(os.environ["TIDEMARK_DATA_DIR"]).resolve(strict=True)


def _assert_instance_lock_held(data: Path) -> None:
    from app.service_instance_lock import ServiceInstanceLock

    competitor = ServiceInstanceLock(data)
    try:
        competitor.acquire()
    except RuntimeError:
        return
    competitor.release()
    raise AssertionError("worker 生命周期内必须持有实例锁")


def _assert_instance_lock_released(data: Path) -> None:
    from app.service_instance_lock import ServiceInstanceLock

    released = ServiceInstanceLock(data)
    released.acquire()
    released.release()


async def _assert_public_api(client: httpx.AsyncClient) -> None:
    from app.main import API_VERSION

    health = (await client.get("/api/settings/status")).json()
    assert health["app_id"] == "io.github.zyiyidev.tidemark"
    assert health["api_version"] == API_VERSION
    # No key reached this worker, and its default settings run on Bailian.
    assert health["bailian_key_missing_for"] == ["cloud_asr", "builtin_model", "bailian_search"]
    assert (await client.get("/api/jobs?view=current")).json() == {"jobs": [], "revision": 0}
    rejected = await client.post(
        "/api/jobs",
        headers={"Origin": "https://example.com"},
        json={"text": "https://v.douyin.com/mock/"},
    )
    assert rejected.status_code == 403
    invalid = await client.post("/api/jobs", json={"text": "没有链接"})
    assert invalid.status_code == 422


async def _assert_authenticated_api(
    client: httpx.AsyncClient,
    *,
    challenge: str,
    expected_proof: str,
    token: str,
) -> None:
    probed = await client.get("/api/settings/status", params={"challenge": challenge})
    assert probed.status_code == 200
    assert probed.json()["startup_proof"] == expected_proof
    assert (await client.get("/api/jobs")).status_code == 401
    authorized = await client.get("/api/jobs", headers={"Authorization": f"Bearer {token}"})
    assert authorized.status_code == 200
    assert authorized.json() == {"jobs": [], "revision": 0}
    rejected_token = await client.get(
        "/api/jobs",
        headers={"Authorization": f"Bearer {'x' * 64}"},
    )
    assert rejected_token.status_code == 401


async def verify() -> None:
    from app import main

    data = _require_lifecycle_data_dir()
    transport = httpx.ASGITransport(app=main.app)
    async with main.app.router.lifespan_context(main.app):
        _assert_instance_lock_held(data)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            await _assert_public_api(client)

        from app.runtime_credentials import runtime_credentials

        token = "t" * 64
        proof_secret = "p" * 64
        challenge = "c" * 32
        runtime_credentials.configure(
            api_key="sk-test-abcdefghijklmnopqrstuvwxyz",
            session_token=token,
            startup_proof_secret=proof_secret,
        )
        expected_proof = hmac.new(
            proof_secret.encode("utf-8"),
            challenge.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            await _assert_authenticated_api(
                client,
                challenge=challenge,
                expected_proof=expected_proof,
                token=token,
            )

    _assert_instance_lock_released(data)
    print("后端进程内生命周期、API 与实例锁测试通过")


if __name__ == "__main__":
    asyncio.run(verify())
