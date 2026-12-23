import asyncio
import json
from pathlib import Path

import httpx
import pytest

from agent_gateway.adapters.hermes import HermesAdapter
from agent_gateway.config import GatewayConfig
from agent_gateway.stream_bus import SessionStreamBus


@pytest.mark.asyncio
async def test_hermes_adapter_runs_sse_and_approval(tmp_path: Path):
    recorded_requests: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        recorded_requests.append((request.method, request.url.path, body))

        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"object": "hermes.api_server.capabilities"})
        if request.url.path == "/api/model/options":
            return httpx.Response(200, json={"providers": [{"name": "DeepSeek", "models": ["deepseek-v4.1-flash"]}]})
        if request.url.path == "/p/dev/api/sessions" and request.method == "POST":
            return httpx.Response(201, json={"id": "sess_h1"})
        if request.url.path == "/p/dev/v1/runs" and request.method == "POST":
            return httpx.Response(202, json={"run_id": "run_123"})
        if request.url.path == "/p/dev/v1/runs/run_123/events":
            sse_body = (
                'event: message.delta\ndata: {"event":"message.delta","delta":"Working..."}\n\n'
                'event: approval.request\ndata: {"event":"approval.request","request_id":"h_apr_1","tool_name":"terminal","command":"ls -la","choices":["once","deny"]}\n\n'
                'event: run.completed\ndata: {"event":"run.completed","output":"Done!"}\n\n'
            ).encode("utf-8")
            return httpx.Response(200, content=sse_body, headers={"Content-Type": "text/event-stream"})
        if request.url.path == "/p/dev/v1/runs/run_123/approval":
            return httpx.Response(200, json={"resolved": 1})
        if request.url.path == "/p/dev/v1/runs/run_123/steer":
            return httpx.Response(200, json={"accepted": True})
        if request.url.path == "/p/dev/v1/runs/run_123/stop":
            return httpx.Response(200, json={"status": "stopping"})
        return httpx.Response(404)

    cfg = GatewayConfig(
        api_token="t",
        state_dir=tmp_path,
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:8642",
        hermes_api_key="h_secret",
        hermes_home=tmp_path,
        approval_mode="manual",
    )
    bus = SessionStreamBus()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = HermesAdapter(cfg, bus, http_client=client)

    try:
        status = await adapter.get_status()
        assert status.available is True
        assert status.models[0].id == "deepseek-v4.1-flash"

        created = await adapter.create_session(str(tmp_path), profile="dev")
        sid = created["session"]["session_id"]
        assert sid == "sess_h1"

        run_info = await adapter.start_prompt(sid, "Check git status", profile="dev")
        assert run_info["run_id"] == "run_123"

        for _ in range(40):
            events = await bus.replay_since(sid, 0)
            if any(e.type == "done" for e in events):
                break
            await asyncio.sleep(0.02)

        types = [e.type for e in events]
        assert "message.delta" in types
        assert "approval.request" in types
        assert "message.final" in types
        assert "done" in types

        assert await adapter.respond_approval("h_apr_1", "once") is True
        assert any(path == "/p/dev/v1/runs/run_123/approval" for _, path, _ in recorded_requests)
    finally:
        await adapter.shutdown()
        await client.aclose()


@pytest.mark.asyncio
async def test_hermes_adapter_reloads_profile_api_key_on_env_change_and_401(tmp_path: Path):
    prof_dir = tmp_path / "profiles" / "kiemtien"
    prof_dir.mkdir(parents=True)
    env_file = prof_dir / ".env"
    env_file.write_text("DEEPSEEK_API_KEY=sk-test\n", encoding="utf-8")

    expected_key = "a" * 32
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        seen_auth.append(auth)
        if request.url.path == "/p/kiemtien/v1/runs" and request.method == "POST":
            if auth != f"Bearer {expected_key}":
                # Simulate profile key being added right after first 401
                env_file.write_text(
                    f"DEEPSEEK_API_KEY=sk-test\nAPI_SERVER_KEY={expected_key}\n",
                    encoding="utf-8",
                )
                return httpx.Response(
                    401,
                    json={"error": {"message": "Invalid gateway API key (API_SERVER_KEY)", "code": "gateway_auth_failed"}},
                )
            return httpx.Response(202, json={"run_id": "run_ok"})
        if request.url.path == "/p/kiemtien/v1/runs/run_ok/events":
            return httpx.Response(
                200,
                content=b'event: run.completed\ndata: {"event":"run.completed","output":"OK"}\n\n',
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(404)

    cfg = GatewayConfig(
        api_token="t",
        state_dir=tmp_path,
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:8642",
        hermes_api_key="default_key",
        hermes_home=tmp_path,
    )
    bus = SessionStreamBus()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = HermesAdapter(cfg, bus, http_client=client)

    try:
        # First call caches empty profile key, then 401 triggers reload_keys() and succeeds
        assert adapter._api_key_for_profile("kiemtien") == "default_key"
        res = await adapter.start_prompt("sess_k1", "Hello", profile="kiemtien")
        assert res["run_id"] == "run_ok"
        assert f"Bearer {expected_key}" in seen_auth

        # reconnect() clears caches cleanly
        await adapter.reconnect()
        assert adapter._api_key_for_profile("kiemtien") == expected_key
    finally:
        await adapter.shutdown()
        await client.aclose()


@pytest.mark.asyncio
async def test_harness_adapter_reads_custom_models_from_acp_patch(tmp_path: Path):
    from agent_gateway.adapters.harness import HarnessAdapter

    acp_dir = tmp_path / "profiles" / "acp"
    acp_dir.mkdir(parents=True)
    (acp_dir / "cordis.patch.yml").write_text(
        """
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      ai:
        displayName: AI
        apiKeyEnv: AI_API_KEY
        api: openai-completions
        baseURL: http://localhost:1909/v1
        models:
          - id: AI
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cfg = GatewayConfig(
        api_token="t",
        state_dir=tmp_path,
        workspace_roots=[tmp_path],
        dsh_home=tmp_path,
        harness_cmd=["node", "bin.js", "--profile", "acp"],
    )
    adapter = HarnessAdapter(cfg, SessionStreamBus())
    status = await adapter.get_status()
    assert status.available is True
    assert status.models[0].id == '["ai","AI"]'
    assert status.models[0].group == "AI"


@pytest.mark.asyncio
async def test_hermes_adapter_falls_back_to_acp_when_http_port_8642_offline(tmp_path: Path):
    def offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    cfg = GatewayConfig(
        api_token="t",
        state_dir=tmp_path,
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:8642",
        hermes_api_key="",
        hermes_home=tmp_path,
        hermes_acp_cmd=["hermes-acp", "--accept-hooks"],
    )
    bus = SessionStreamBus()
    client = httpx.AsyncClient(transport=httpx.MockTransport(offline_handler))
    adapter = HermesAdapter(cfg, bus, http_client=client)

    class _MockAcpFallback:
        is_configured = True

        async def create_session(self, cwd: str, **kwargs):
            return (
                {"session_id": "hermes_acp_1", "engine": "hermes", "title": "Hermes ACP", "cwd": cwd, "status": "idle"},
                [],
            )

        async def start_prompt(self, sid: str, prompt: str, **kwargs):
            return "run_acp_99"

        async def cancel_session(self, sid: str):
            pass

        async def respond_approval(self, req_id: str, choice: str) -> bool:
            return True

        async def shutdown(self):
            pass

    adapter._acp_fallback = _MockAcpFallback()  # type: ignore[assignment]
    try:
        st = await adapter.get_status(force=True)
        assert st.available is True
        assert st.protocol == "hermes-acp"

        created = await adapter.create_session(str(tmp_path), title="Win Test")
        assert created["session"]["session_id"] == "hermes_acp_1"

        run_info = await adapter.start_prompt("hermes_acp_1", "Xin chào Hermes")
        assert run_info["run_id"] == "run_acp_99"
        assert await adapter.stop_session("hermes_acp_1") is True
    finally:
        await adapter.shutdown()
        await client.aclose()

