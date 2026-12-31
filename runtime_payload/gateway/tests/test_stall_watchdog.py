from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from agent_gateway.acp_client import AcpAdapterBase
from agent_gateway.adapters.hermes import HermesAdapter
from agent_gateway.config import GatewayConfig
from agent_gateway.stream_bus import SessionStreamBus


class _StubAcpAdapter(AcpAdapterBase):
    engine_id = "antigravity"
    engine_name = "Antigravity"
    engine_subtitle = "Test ACP"


class _FakeAcpClient:
    def __init__(self, handler):
        self._handler = handler
        self.is_running = True
        self.notified: list[tuple[str, dict[str, Any]]] = []

    async def ensure_started(self) -> None:
        self.is_running = True

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
        return await self._handler(method, params or {}, timeout)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.notified.append((method, params or {}))

    async def close(self) -> None:
        self.is_running = False


def test_acp_stall_watchdog_auto_recovers_and_finishes():
    async def _run():
        bus = SessionStreamBus()
        adapter = _StubAcpAdapter(["dummy"], bus)
        adapter.heartbeat_interval_s = 0.05
        adapter.stall_timeout_s = 0.18
        adapter.tool_stall_timeout_s = 0.60
        adapter.max_stall_recoveries = 1
        adapter._sessions["s-1"] = {"session_id": "s-1", "cwd": "/tmp", "status": "idle"}

        calls = {"n": 0}

        async def _handler(method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "session/prompt":
                calls["n"] += 1
                if calls["n"] == 1:
                    # Simulate hung upstream LLM/proxy that never replies
                    await asyncio.sleep(5.0)
                    return {"stopReason": "end_turn"}
                # Second (auto-recovered) call replies immediately
                await adapter._on_notification(
                    "session/update",
                    {
                        "sessionId": "s-1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Đã phục hồi và hoàn tất!"},
                        },
                    },
                )
                return {"stopReason": "end_turn"}
            return {}

        fake_client = _FakeAcpClient(_handler)
        adapter._client = fake_client  # type: ignore[assignment]

        await adapter.start_prompt("s-1", "Kiểm tra hệ thống")
        task = adapter._active_tasks["s-1"]
        await asyncio.wait_for(task, timeout=3.0)

        events = await bus.replay_since("s-1", 0)
        types = [e.type for e in events]
        assert "done" in types
        assert "error" not in types
        assert any(
            e.type == "status" and e.data.get("heartbeat") is True
            for e in events
        )
        assert any(
            e.type == "message.delta" and "Đã phục hồi và hoàn tất!" in str(e.data.get("delta") or "")
            for e in events
        )
        assert any(m == "session/cancel" for m, _ in fake_client.notified)
        assert calls["n"] == 2

    asyncio.run(_run())


def test_acp_stall_watchdog_emits_error_and_done_when_recovery_also_stalls():
    async def _run():
        bus = SessionStreamBus()
        adapter = _StubAcpAdapter(["dummy"], bus)
        adapter.heartbeat_interval_s = 0.05
        adapter.stall_timeout_s = 0.14
        adapter.max_stall_recoveries = 1
        adapter._sessions["s-2"] = {"session_id": "s-2", "cwd": "/tmp", "status": "idle"}

        async def _always_hang(method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "session/prompt":
                await asyncio.sleep(5.0)
            return {}

        adapter._client = _FakeAcpClient(_always_hang)  # type: ignore[assignment]

        await adapter.start_prompt("s-2", "Lệnh bị treo hoàn toàn")
        task = adapter._active_tasks["s-2"]
        await asyncio.wait_for(task, timeout=3.0)

        events = await bus.replay_since("s-2", 0)
        assert any(e.type == "error" and "bị treo" in str(e.data.get("message") or "") for e in events)
        assert any(e.type == "done" and e.data.get("stop_reason") == "error" for e in events)
        assert not adapter.is_session_running("s-2")

    asyncio.run(_run())


def test_hermes_sse_read_timeout_reconciles_completed_run(tmp_path: Path):
    async def _run():
        bus = SessionStreamBus()
        cfg = GatewayConfig(
            state_dir=tmp_path,
            hermes_base_url="http://hermes.local",
            hermes_api_key="test-key",
        )

        class _TimeoutStreamTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/events"):
                    raise httpx.ReadTimeout("simulated idle SSE timeout", request=request)
                if request.url.path.endswith("/v1/runs/run-42"):
                    return httpx.Response(
                        200,
                        json={"status": "completed", "output": "Hermes đã xong từ trước khi SSE rớt."},
                    )
                return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=_TimeoutStreamTransport())
        adapter = HermesAdapter(cfg, bus, http_client=client)
        adapter.sse_idle_timeout_s = 0.2
        adapter.sse_heartbeat_interval_s = 5.0
        try:
            await adapter._consume_run_sse("hermes-s1", "run-42", "", None)
            events = await bus.replay_since("hermes-s1", 0)
            assert any(
                e.type == "message.final" and "Hermes đã xong" in str(e.data.get("text") or "")
                for e in events
            )
            assert any(e.type == "done" and e.data.get("stop_reason") == "end_turn" for e in events)
        finally:
            await client.aclose()

    asyncio.run(_run())
