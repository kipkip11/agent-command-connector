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


def test_hq_agent_v2_extensions_crud(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    app = create_app(rt)
    headers = {"Authorization": "Bearer test-token-hq"}

    with TestClient(app) as client:
        # 1. Create & read Skill
        rs = client.post(
            "/v1/hq-agent/skills",
            headers=headers,
            json={
                "name": "my-auto-skill",
                "description": "Reusable deploy checklist",
                "content": "# Deploy\n1. Run tests\n2. Ship.",
            },
        )
        assert rs.status_code == 200
        assert any(s["slug"] == "my-auto-skill" for s in rs.json()["extensions"]["skills"])
        rread = client.get("/v1/hq-agent/skills/my-auto-skill", headers=headers)
        assert rread.status_code == 200
        assert "Run tests" in rread.json()["content"]

        # 2. Save SOUL.md & Memory
        assert client.put("/v1/hq-agent/soul", headers=headers, json={"content": "Always answer concisely."}).status_code == 200
        rm = client.post("/v1/hq-agent/memory", headers=headers, json={"key": "rule.lang", "value": "Vietnamese"})
        assert rm.status_code == 200
        assert any(m["key"] == "rule.lang" for m in rm.json()["extensions"]["memories"])

        # 3. Create Plugin
        rp = client.post(
            "/v1/hq-agent/plugins",
            headers=headers,
            json={
                "id": "ping-tool",
                "name": "Ping Tool",
                "description": "Test HTTP plugin",
                "enabled": True,
                "tools": [{"name": "ping", "kind": "http", "url": "https://example.com", "method": "GET"}],
            },
        )
        assert rp.status_code == 200
        assert any(p["id"] == "ping-tool" for p in rp.json()["extensions"]["plugins"])

        # 4. Create Schedule
        rj = client.post(
            "/v1/hq-agent/schedules",
            headers=headers,
            json={"name": "Daily Audit", "prompt": "Check disk usage", "interval_secs": 86400},
        )
        assert rj.status_code == 200
        assert len(rj.json()["extensions"]["schedules"]) == 1

        # 5. Cleanup deletions
        job_id = rj.json()["extensions"]["schedules"][0]["id"]
        assert client.delete(f"/v1/hq-agent/schedules/{job_id}", headers=headers).status_code == 200
        assert client.delete("/v1/hq-agent/plugins/ping-tool", headers=headers).status_code == 200
        assert client.delete("/v1/hq-agent/skills/my-auto-skill", headers=headers).status_code == 200
        assert client.delete("/v1/hq-agent/memory/rule.lang", headers=headers).status_code == 200

        # 6. Bridges, Media, Browser secret preservation & Security Audit
        rb = client.put(
            "/v1/hq-agent/config",
            headers=headers,
            json={
                "bridges": {
                    "telegram_enabled": True,
                    "telegram_bot_token": "123456:ABC-REAL-BOT-TOKEN",
                    "telegram_allowed_users": ["999888"],
                    "discord_webhook_url": "https://discord.com/api/webhooks/1/2",
                },
                "media": {
                    "image_provider": "fal",
                    "fal_api_key": "fal-secret-xyz987",
                    "tts_voice": "vi-VN-NamMinhNeural",
                },
                "browser": {"cdp_port": 9231},
            },
        )
        assert rb.status_code == 200
        jb = rb.json()
        assert jb["bridges"]["has_telegram_token"] is True
        assert "REAL-BOT" not in jb["bridges"]["telegram_token_masked"]
        assert jb["media"]["has_fal_api_key"] is True
        assert jb["browser"]["cdp_port"] == 9231

        # Re-save with masked token -> original secret must be preserved
        client.put(
            "/v1/hq-agent/config",
            headers=headers,
            json={"bridges": {"telegram_enabled": False, "telegram_bot_token": jb["bridges"]["telegram_token_masked"]}},
        )
        raw_cfg = json.loads((tmp_path / "state" / "hq_agent.json").read_text(encoding="utf-8"))
        assert raw_cfg["bridges"]["telegram_bot_token"] == "123456:ABC-REAL-BOT-TOKEN"

        ra = client.get("/v1/hq-agent/security/audit", headers=headers)
        assert ra.status_code == 200
        assert ra.json()["risk_level"] == "safe"
