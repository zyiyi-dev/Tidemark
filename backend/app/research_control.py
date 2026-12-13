"""Separate a durable research request from the event that wakes a live planner."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.runtime_credentials import RuntimeCredentialStore


def research_provider(
    requested: str | None, state: dict[str, Any], credentials: RuntimeCredentialStore
) -> str:
    return requested or state.get("provider") or (
        "firecrawl" if credentials.get_firecrawl_api_key() else "bailian"
    )


@dataclass
class ResearchControl:
    provider: str = ""
    finish_requested: asyncio.Event = field(default_factory=asyncio.Event)
    force_finish: bool = False

    @property
    def finishing(self) -> bool:
        return self.force_finish or self.finish_requested.is_set()

    @classmethod
    def restore(cls, details: dict[str, Any], credentials: RuntimeCredentialStore) -> ResearchControl:
        request = details.get("research_request") or {}
        return cls(
            provider=research_provider(request.get("provider"), details.get("research_state") or {}, credentials),
            force_finish=bool(request.get("force_finish")),
        )

    def request(self, *, finish: bool = False) -> dict[str, Any]:
        return {"provider": self.provider, "force_finish": finish or self.finishing}

    def snapshot(self, details: dict[str, Any], *, draft_ready: bool = False) -> dict[str, Any]:
        """A progress writer can hold details older than the user's latest stop.

        Keep the stop through every retry and checkpoint. Acknowledge it only in
        the database transition publishing the already-saved draft.
        """
        result = dict(details)
        if draft_ready:
            result.pop("research_request", None)
        elif self.finishing:
            result["research_request"] = self.request()
        return result
