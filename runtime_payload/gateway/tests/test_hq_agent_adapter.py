from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig


def _make_runtime(tmp_path: Path) -> GatewayRuntime:
    hq_bin = Path.home() / ".agent-command" / "bin" / "hq-agent"
    cfg = GatewayConfig(
        api_token="test-token-hq",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        agy_bin="",
        harness_cmd=[],
        hermes_acp_cmd=[],
        hq_agent_cmd=[str(hq_bin), "--acp"] if hq_bin.is_file() else [],
    )
    return GatewayRuntime(cfg)


def test_hq_agent_config_crud_preserves_secret(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    app = create_app(rt)
    headers = {"Authorization": "Bearer test-token-hq"}

    with TestClient(app) as client:
        r0 = client.get("/v1/hq-agent/config", headers=headers)
        assert r0.status_code == 200
        body0 = r0.json()
        assert body0["ok"] is True
        assert isinstance(body0["providers"], list)
        assert len(body0["presets"]) >= 5

        # Save a custom provider with a real API key
        r1 = client.put(
            "/v1/hq-agent/config",
            headers=headers,
            json={
                "active_provider_id": "toke-custom",
                "active_model": "toke-custom::claude-sonnet-4",
                "max_turns": 50,
                "providers": [
                    {
                        "id": "toke-custom",
                        "name": "Toke Proxy",
                        "kind": "openai_compat",
                        "base_url": "https://toke.hoangquoc.click/v1",
                        "api_key": "sk-super-secret-123456",
                        "default_model": "claude-sonnet-4",
                        "models": ["claude-sonnet-4", "gpt-4.1"],
                        "headers": {"X-Custom": "yes"},
                        "enabled": True,
                    }
                ],
                "mcp_servers": [
                    {
                        "id": "fs",
                        "name": "Filesystem MCP",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
                        "enabled": False,
                    }
                ],
            },
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["active_provider_id"] == "toke-custom"
        assert b1["providers"][0]["has_api_key"] is True
        assert "123456" not in b1["providers"][0]["api_key_masked"]
        assert b1["providers"][0]["api_key_masked"].startswith("sk-s")

        # Update provider with masked key -> secret MUST be preserved on disk
        r2 = client.put(
            "/v1/hq-agent/config",
            headers=headers,
            json={
                "providers": [
                    {
                        "id": "toke-custom",
                        "name": "Toke Proxy Renamed",
                        "kind": "openai_compat",
                        "base_url": "https://toke.hoangquoc.click/v1",
                        "api_key": b1["providers"][0]["api_key_masked"],
                        "default_model": "gpt-4.1",
                        "models": ["gpt-4.1", "claude-sonnet-4"],
                        "enabled": True,
                    }
                ]
            },
        )
        assert r2.status_code == 200
        raw_disk = json.loads((tmp_path / "state" / "hq_agent.json").read_text(encoding="utf-8"))
        assert raw_disk["providers"][0]["api_key"] == "sk-super-secret-123456"
        assert raw_disk["providers"][0]["name"] == "Toke Proxy Renamed"

        # Engines list includes HQ Agent with its configured models
        engs = client.get("/v1/engines", headers=headers).json()["engines"]
        hq_eng = next(e for e in engs if e["id"] == "hq")
        assert hq_eng["name"] == "HQ Agent"
        model_ids = [m["id"] for m in hq_eng["models"]]
        assert "toke-custom::gpt-4.1" in model_ids


@pytest.mark.asyncio
async def test_hq_agent_live_rust_acp_handshake_and_session(tmp_path: Path) -> None:
    hq_bin = Path.home() / ".agent-command" / "bin" / "hq-agent"
    if not hq_bin.is_file():
        pytest.skip("hq-agent binary not built locally")

    rt = _make_runtime(tmp_path)
    try:
        created = await rt.hq.create_session(str(tmp_path), title="Rust ACP Test")
        sid = created["session"]["session_id"]
        assert sid.startswith("hq_")
        assert rt.hq._client.is_running is True
        assert rt.hq._client.server_info.get("name") == "hq-agent"

        sessions = await rt.hq.list_sessions(cwd=str(tmp_path))
        assert any(s["session_id"] == sid for s in sessions)

        st = await rt.supervisor.get_engine_status("hq")
        assert st["installed"] is True
        assert st["running"] is True
    finally:
        await rt.shutdown()
