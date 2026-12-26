from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.telemetry import TelemetryTracker, infer_context_window


def _make_app(tmp_path: Path):
    proj = tmp_path / "demo_ws"
    proj.mkdir(parents=True)
    cfg = GatewayConfig(
        api_token="mem-telemetry-secret",
        workspace_roots=[proj, tmp_path],
        state_dir=tmp_path / "state",
        antigravity_home=tmp_path / "agy",
        hermes_home=tmp_path / "hermes",
        dsh_home=tmp_path / "dsh",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    return app, rt, proj


def test_shared_memory_3_tiers_and_mcp_rpc(tmp_path: Path):
    app, rt, proj = _make_app(tmp_path)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer mem-telemetry-secret"}

    # 1. Agent A (Antigravity) saves a fact & warms working state
    r_fact = client.post(
        "/v1/memory/facts",
        headers=hdr,
        json={
            "topic": "auth-jwt-secret",
            "fact": "Auth service uses RS256 keys stored in /etc/secrets/jwt.pem",
            "scope": "workspace",
            "workspace_cwd": str(proj),
            "author_engine": "antigravity",
        },
    )
    assert r_fact.status_code == 200
    f1_id = r_fact.json()["fact"]["fact_id"]

    # 2. Agent B (HQ) updates the same topic -> bi-temporal supersede replaces old fact
    r_fact2 = client.post(
        "/v1/memory/facts",
        headers=hdr,
        json={
            "topic": "auth-jwt-secret",
            "fact": "Auth service migrated to Ed25519 keys in /etc/secrets/ed25519.key",
            "scope": "workspace",
            "workspace_cwd": str(proj),
            "author_engine": "hq",
        },
    )
    assert r_fact2.status_code == 200
    f2_id = r_fact2.json()["fact"]["fact_id"]
    assert f2_id != f1_id

    # 3. Agent C (Hermes) queries via MCP JSON-RPC -> receives ONLY active Ed25519 fact
    r_init = client.post(
        "/v1/mcp/memory",
        headers=hdr,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert r_init.status_code == 200
    assert r_init.json()["result"]["serverInfo"]["name"] == "hq-studio-memory"

    r_list = client.post(
        "/v1/mcp/memory",
        headers=hdr,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    tool_names = [t["name"] for t in r_list.json()["result"]["tools"]]
    assert "memory_get_working_state" in tool_names
    assert "memory_recall" in tool_names
    assert "memory_save_fact" in tool_names
    assert "memory_read_turn_detail" in tool_names

    r_recall = client.post(
        "/v1/mcp/memory",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "memory_recall",
                "arguments": {"query": "Ed25519", "workspace_cwd": str(proj)},
            },
        },
    )
    body = r_recall.json()["result"]
    assert len(body["structuredContent"]["facts"]) == 1
    assert "Ed25519" in body["content"][0]["text"]
    assert "RS256" not in body["content"][0]["text"]

    # 4. Working State Capsule stays compact (<= 2400 chars) even after large transcript
    rt.store.upsert_session(
        session_id="big-sess-1",
        engine="antigravity",
        title="Large Session",
        cwd=str(proj),
        model="gemini-3-pro",
    )
    big_msg = "Phân tích chi tiết kiến trúc module auth và database migration. " * 120
    pkt = rt.memory_hub.build_cross_engine_handoff(
        source_engine="antigravity",
        source_session_id="big-sess-1",
        target_engine="hq",
        cwd=str(proj),
        fallback_messages=[
            {"role": "user", "content": big_msg},
            {"role": "assistant", "content": "Đã hoàn tất phân tích src/auth.py. " + big_msg},
        ],
    )
    assert len(pkt["seed_text"]) <= 2400
    assert pkt["saved_tokens_est"] > 1000
    assert "Ed25519" in pkt["seed_text"]

    # 5. State PUT/GET REST endpoint works
    r_put = client.put(
        "/v1/memory/state",
        headers=hdr,
        json={
            "session_id": "big-sess-1",
            "workspace_cwd": str(proj),
            "goal": "Triển khai Shared Memory Pha 1",
            "next_step": "Viết UI Telemetry",
        },
    )
    assert r_put.status_code == 200
    r_get = client.get("/v1/memory/state", headers=hdr, params={"session_id": "big-sess-1"})
    assert r_get.status_code == 200
    assert "Viết UI Telemetry" in r_get.json()["capsule"]
    rt.memory_hub.close()
    rt.store.close()
    rt.auth_store.close()
    rt.fleet_store.close()


@pytest.mark.asyncio
async def test_telemetry_tracker_exact_and_estimated_metrics(tmp_path: Path):
    app, rt, proj = _make_app(tmp_path)
    sid = "sess-telem-1"
    rt.store.upsert_session(
        session_id=sid,
        engine="hq",
        title="Telemetry Test",
        cwd=str(proj),
        model="claude-sonnet-4",
    )

    assert infer_context_window("claude-sonnet-4", "hq") == 200_000
    assert infer_context_window("gemini-3-pro", "antigravity") == 1_000_000
    assert infer_context_window("deepseek-chat", "harness") == 128_000

    await rt.bus.publish(sid, "hq", "user.message", {"text": "Hãy giải thích thuật toán BM25 ngắn gọn."})
    await asyncio.sleep(0.05)
    await rt.bus.publish(sid, "hq", "message.delta", {"delta": "BM25 là thuật toán xếp hạng toàn văn..."})
    await asyncio.sleep(0.05)
    await rt.bus.publish(
        sid,
        "hq",
        "done",
        {
            "stop_reason": "end_turn",
            "usage": {"inputTokens": 4200, "outputTokens": 320, "cacheReadTokens": 1200},
        },
    )
    await asyncio.sleep(0.08)

    client = TestClient(app)
    hdr = {"Authorization": "Bearer mem-telemetry-secret"}
    r = client.get(f"/v1/sessions/hq/{sid}/metrics", headers=hdr)
    assert r.status_code == 200
    m = r.json()["metrics"]
    assert m["context_window_tokens"] == 200_000
    assert m["context_used_tokens"] == 4520
    assert m["context_remaining_tokens"] == 200_000 - 4520
    assert m["total_input_tokens"] == 4200
    assert m["total_output_tokens"] == 320
    assert m["last_turn"]["estimated"] is False
    assert m["last_turn"]["tokens_per_sec"] > 0
    assert m["system_avg_tps"] > 0

    r_sys = client.get("/v1/telemetry/system", headers=hdr)
    assert r_sys.status_code == 200
    assert r_sys.json()["system_avg_tps"] > 0


def test_memory_hub_sqlite_vec_hybrid_search(tmp_path: Path):
    app, rt, proj = _make_app(tmp_path)
    try:
        assert rt.memory_hub._vec_enabled is True
        f_old = rt.memory_hub.save_fact(
            topic="ndms-login",
            fact="Màn hình đăng nhập cũ bị nền trắng đè lên chữ trắng ở ô mật khẩu.",
            scope="workspace",
            workspace_cwd=str(proj),
        )
        f_new = rt.memory_hub.save_fact(
            topic="ndms-login",
            fact="Đã sửa lỗi ô mật khẩu đăng nhập NDMS Pro hiển thị dấu sao và chữ sáng.",
            scope="workspace",
            workspace_cwd=str(proj),
        )
        rt.memory_hub.save_fact(
            topic="other-proj",
            fact="Ghi chú mật khẩu đăng nhập của dự án khác không được lẫn vào đây.",
            scope="workspace",
            workspace_cwd=str(tmp_path / "other"),
        )
        # Accent-stripped Vietnamese query hits via sqlite-vec even though FTS5 misses exact diacritics
        hits = rt.memory_hub.recall_facts(
            query="mat khau dang nhap",
            workspace_cwd=str(proj),
            limit=5,
        )
        ids = [h["fact_id"] for h in hits]
        assert f_new["fact_id"] in ids
        assert f_old["fact_id"] not in ids  # superseded excluded
        assert len(hits) == 1  # workspace isolation intact

        assert rt.memory_hub.delete_fact(int(f_new["fact_id"])) is True
        assert rt.memory_hub.recall_facts(query="mat khau dang nhap", workspace_cwd=str(proj)) == []
    finally:
        rt.memory_hub.close()
        rt.store.close()
        rt.auth_store.close()
        rt.fleet_store.close()
