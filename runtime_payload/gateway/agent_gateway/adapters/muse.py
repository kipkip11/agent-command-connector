from __future__ import annotations

from typing import Any

from ..acp_client import AcpAdapterBase
from ..config import GatewayConfig
from ..models import EngineQuotaSummary, EngineStatus, ModelOption


class MuseAdapter(AcpAdapterBase):
    """Adapter for Muse AI CLI (`muse acp` / `muse-acp` over ACP v1 stdio)."""

    engine_id = "muse"
    engine_name = "Muse AI"
    engine_subtitle = "ACP v1 stdio · Autonomous Agent"

    def __init__(
        self,
        config: GatewayConfig,
        bus: Any,
        memory_hub: Any | None = None,
    ) -> None:
        super().__init__(
            list(config.muse_cmd),
            bus,
            auth_method_id=None,
            approval_decider=config.should_auto_approve,
            memory_hub=memory_hub,
        )
        self._config = config
        self._default_models: list[ModelOption] = [
            ModelOption(id="muse-default", name="Muse AI (Default)", group="Muse AI"),
            ModelOption(id="muse-ember-1.1", name="Muse Ember 1.1", group="Muse AI"),
        ]
        self._cached_models: list[ModelOption] = list(self._default_models)
        self._has_live_models = False

    async def get_status(self) -> EngineStatus:
        if not self.is_configured:
            return EngineStatus(
                id="muse",
                name=self.engine_name,
                subtitle=self.engine_subtitle,
                available=False,
                protocol="acp",
                details="Chưa tìm thấy Muse AI CLI (muse / muse-acp). Cấu hình MUSE_BIN hoặc MUSE_ACP_CMD để kích hoạt.",
                models=self._cached_models,
            )
        details = f"{' '.join(self._command)} ready"
        if self._client.is_running:
            info = self._client.server_info
            details = f"{info.get('name', 'muse-acp')} v{info.get('version', '?')}"
        return EngineStatus(
            id="muse",
            name=self.engine_name,
            subtitle=self.engine_subtitle,
            available=True,
            protocol="acp",
            details=details,
            models=self._cached_models,
        )

    async def get_quota(self, *, session_id: str | None = None) -> EngineQuotaSummary:
        return EngineQuotaSummary(
            engine="muse",
            available=self.is_configured,
        )

    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        session_meta, models = await super().create_session(
            cwd, title=title, model=model, reasoning_effort=reasoning_effort
        )
        if models:
            self._cached_models = [ModelOption(**m) for m in models]
            self._has_live_models = True
        return {"session": session_meta, "models": models}

    async def start_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        cwd: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        run_id = await super().start_prompt(
            session_id, prompt, cwd=cwd, model=model, reasoning_effort=reasoning_effort
        )
        return {"run_id": run_id, "session_id": session_id}

    async def list_sessions(
        self, *, cwd: str | None = None, profile: str | None = None
    ) -> list[dict[str, Any]]:
        return await super().list_sessions(cwd=cwd)

    async def stop_session(self, session_id: str) -> bool:
        await self.cancel_session(session_id)
        return True
