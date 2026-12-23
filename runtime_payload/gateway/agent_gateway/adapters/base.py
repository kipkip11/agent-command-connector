from __future__ import annotations

from typing import Any, Protocol

from ..models import EngineStatus


class AgentAdapter(Protocol):
    async def get_status(self) -> EngineStatus: ...
    async def list_sessions(self, cwd: str | None = None, profile: str | None = None) -> list[dict[str, Any]]: ...
    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]: ...
    async def start_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        cwd: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]: ...
    async def respond_approval(self, request_id: str, choice: str) -> bool: ...
    async def stop_session(self, session_id: str) -> bool: ...
    async def shutdown(self) -> None: ...
