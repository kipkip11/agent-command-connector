from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.flow_tracker import FlowTracker, resolve_engine_node
from agent_gateway.memory_hub import MemoryHub
from agent_gateway.session_store import SessionStore
from agent_gateway.studio_vault import StudioVault


def test_flow_tracker_ring_buffer_and_hops() -> None:
    broadcasted: list[dict] = []
    tracker = FlowTracker(on_emit=broadcasted.append, max_events=3)

    ev1 = tracker.emit(
        source="hermes",
        via="mcp_vault",
        target="vault_repos",
        kind="read",
        label="Tìm repo",
        detail="sqlite-vec",
        engine="hermes",
    )
    assert ev1["hops"] == ["hermes->mcp_vault", "mcp_vault->vault_repos"]
    assert ev1["kind"] == "read"
    assert len(broadcasted) == 1

    tracker.emit(source="hq", via="mcp_memory", target="memory_facts", kind="write", label="Lưu fact")
    tracker.emit(source="user", via="gateway", target="harness", kind="run", label="Chạy")
    tracker.emit(source="connections", target="vault_repos", kind="sync", label="Auto-Scan")

    recent = tracker.recent_events(limit=10)
    assert len(recent) == 3  # ring buffer capped
    assert resolve_engine_node("agy-pro") == "antigravity"
    assert resolve_engine_node("claude") == "harness"
    assert resolve_engine_node("unknown") == "gateway"


def test_memory_hub_and_vault_emit_flow_events(tmp_path: Path) -> None:
    events: list[dict] = []
    store = SessionStore(tmp_path / "sessions.db")
    hub = MemoryHub(store, on_flow_event=events.append)

    res = hub.handle_mcp_rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "memory_save_fact",
                "arguments": {
                    "topic": "theme",
                    "fact": "Use T3Colors tokens",
                    "author_engine": "hermes",
                },
            },
        }
    )
    assert "result" in res
    assert any(e["source"] == "hermes" and e["target"] == "memory_facts" and e["kind"] == "write" for e in events)

    rec = hub.handle_mcp_rpc(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "memory_recall",
                "arguments": {"query": "T3Colors", "author_engine": "hq"},
            },
        }
    )
    assert "result" in rec
    assert any(e["source"] == "hq" and e["target"] == "memory_facts" and e["kind"] == "read" for e in events)

    vault = StudioVault(
        tmp_path,
        agents_skills_dir=tmp_path / "s_agy",
        hermes_skills_dir=tmp_path / "s_hermes",
        claude_skills_dir=tmp_path / "s_claude",
        on_flow_event=events.append,
    )
    vault.save_skill(
        slug="demo-skill",
        name="Demo Skill",
        description="Test skill",
        content="# Demo\nStep 1",
        assigned_agents=["hq"],
    )
    assert any(e["target"] == "vault_skills" and e["kind"] == "write" for e in events)

    v_res = vault.handle_mcp_rpc(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "repo_list_assigned",
                "arguments": {"agent_id": "antigravity"},
            },
        }
    )
    assert "result" in v_res
    assert any(e["source"] == "antigravity" and e["via"] == "mcp_vault" and e["target"] == "vault_repos" for e in events)


def test_flow_snapshot_api_returns_topology_and_real_counts(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        api_token="tok-test-flow",
        state_dir=tmp_path / "state",
        hermes_home=tmp_path / "hermes",
        dsh_home=tmp_path / "dsh",
    )
    app = create_app(GatewayRuntime(cfg))
    client = TestClient(app)
    headers = {"Authorization": "Bearer tok-test-flow"}

    # Trigger a real memory save via REST so the flow event appears in snapshot.
    post_res = client.post(
        "/v1/memory/facts",
        headers=headers,
        json={"topic": "db", "fact": "SQLite WAL enabled", "author_engine": "hq"},
    )
    assert post_res.status_code == 200

    snap_res = client.get("/v1/studio/flow/snapshot", headers=headers)
    assert snap_res.status_code == 200
    body = snap_res.json()
    assert body["ok"] is True
    assert len(body["nodes"]) == 16
    assert len(body["edges"]) > 20
    assert body["stats"]["facts"] == 1
    assert body["stats"]["total_events"] >= 1
    assert any(ev["target"] == "memory_facts" and ev["kind"] == "write" for ev in body["recent_events"])
