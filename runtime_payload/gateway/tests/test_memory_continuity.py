from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent_gateway.adapters.antigravity import AntigravityAdapter
from agent_gateway.adapters.harness import HarnessAdapter
from agent_gateway.adapters.hermes import HermesAdapter
from agent_gateway.adapters.hq import HqAgentAdapter
from agent_gateway.config import GatewayConfig
from agent_gateway.memory_hub import MemoryHub
from agent_gateway.session_store import SessionStore
from agent_gateway.stream_bus import SessionStreamBus


def _make_config(tmp_path: Path) -> GatewayConfig:
    return GatewayConfig(
        api_token="test-token",
        host="127.0.0.1",
        port=8765,
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        agy_bin="",
        harness_cmd=[],
        hq_agent_cmd=[],
        hermes_base_url="http://127.0.0.1:8642",
        hermes_home=tmp_path / "hermes",
        antigravity_home=tmp_path / "agy",
        dsh_home=tmp_path / "dsh",
    )


@pytest.mark.asyncio
async def test_antigravity_multi_hop_gmail_a_to_b_to_c_retains_all_work(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = SessionStore(cfg.state_dir / "sessions.db")
    bus = SessionStreamBus(store=store)
    hub = MemoryHub(store)
    adapter = AntigravityAdapter(cfg, bus, memory_hub=hub)

    sid = "agy_multihop_001"
    cwd = str(tmp_path / "my_project")
    store.upsert_session(
        session_id=sid,
        engine="antigravity",
        title="Fix Auth & Billing",
        cwd=cwd,
        profile="gmail_a@example.com",
        model="gemini-4",
    )

    # Hop 1: User works on Gmail A
    await bus.publish(sid, "antigravity", "user.message", {"text": "Sửa lỗi login trong src/auth_fix.py và gắn mã TOKEN_GMAIL_A"})
    await bus.publish(sid, "antigravity", "tool.started", {"title": "edit_file", "preview": "src/auth_fix.py"})
    await bus.publish(sid, "antigravity", "message.delta", {"delta": "Đã sửa xong src/auth_fix.py với mã TOKEN_GMAIL_A và pass test."})
    hub.record_turn_from_session_store(sid, "antigravity", profile="gmail_a@example.com", model="gemini-4")

    # Gmail A runs out of quota -> switch to Gmail B
    hub.note_account_switch("antigravity", "gmail_b@example.com")
    seed_b = await adapter._build_context_seed(sid)
    assert "gmail_b@example.com" in seed_b
    assert "src/auth_fix.py" in seed_b
    assert "TOKEN_GMAIL_A" in seed_b

    # Hop 2: User continues on Gmail B in the SAME logical session
    await bus.publish(sid, "antigravity", "user.message", {"text": "Tiếp tục cập nhật src/billing_patch.py với mã TOKEN_GMAIL_B"})
    await bus.publish(sid, "antigravity", "tool.started", {"title": "edit_file", "preview": "src/billing_patch.py"})
    await bus.publish(sid, "antigravity", "message.delta", {"delta": "Đã hoàn tất src/billing_patch.py và gắn TOKEN_GMAIL_B."})
    hub.record_turn_from_session_store(sid, "antigravity", profile="gmail_b@example.com", model="claude-sonnet")

    # Gmail B ALSO runs out of quota -> switch to Gmail C!
    hub.note_account_switch("antigravity", "gmail_c@example.com")
    seed_c = await adapter._build_context_seed(sid)
    assert "gmail_c@example.com" in seed_c
    # CRITICAL: Gmail C MUST remember BOTH Gmail A's and Gmail B's work!
    assert "src/auth_fix.py" in seed_c
    assert "TOKEN_GMAIL_A" in seed_c
    assert "src/billing_patch.py" in seed_c
    assert "TOKEN_GMAIL_B" in seed_c

    hub.close()
    store.close()


@pytest.mark.asyncio
async def test_cross_engine_workspace_memory_and_dedup(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = SessionStore(cfg.state_dir / "sessions.db")
    bus = SessionStreamBus(store=store)
    hub = MemoryHub(store)

    cwd = str(tmp_path / "shared_repo")
    sid_agy = "agy_sess_1"
    store.upsert_session(
        session_id=sid_agy,
        engine="antigravity",
        title="API Migration",
        cwd=cwd,
        model="gemini-4-neon",
    )
    await bus.publish(sid_agy, "antigravity", "user.message", {"text": "Refactor gateway/routes.py cho endpoint v2"})
    await bus.publish(sid_agy, "antigravity", "tool.completed", {"title": "edit_file", "preview": "gateway/routes.py"})
    await bus.publish(sid_agy, "antigravity", "message.delta", {"delta": "Đã hoàn tất refactor gateway/routes.py (MIGRATION_OK_42)."})

    # Calling record_turn_from_session_store twice for the same turn must deduplicate
    ep1 = hub.record_turn_from_session_store(sid_agy, "antigravity", profile="acct1@gmail.com")
    ep2 = hub.record_turn_from_session_store(sid_agy, "antigravity", profile="acct1@gmail.com")
    assert ep1 is not None and ep1 == ep2

    # Record an HQ episode in the same workspace too
    hub.record_episode(
        session_id="hq_sess_1",
        engine="hq",
        workspace_cwd=cwd + "/",
        model="deepseek::deepseek-chat",
        user_intent="Thêm test cho HQ",
        actions_summary="write_file(tests/test_hq.py)",
        files_touched="tests/test_hq.py",
        outcome_summary="Pass 100%",
    )

    # New session on Hermes / Harness sees BOTH Antigravity & HQ work in the same workspace
    ws_seed_hermes = hub.build_workspace_recall_seed(cwd, exclude_session_id="hermes_new")
    assert "gateway/routes.py" in ws_seed_hermes
    assert "MIGRATION_OK_42" in ws_seed_hermes
    assert "tests/test_hq.py" in ws_seed_hermes

    # New session on HQ Agent receives Antigravity's episode (cross-engine) without duplicating HQ's own episodes
    ws_seed_hq = hub.build_workspace_recall_seed(cwd, exclude_session_id="hq_new", exclude_engine="hq")
    assert "gateway/routes.py" in ws_seed_hq
    assert "MIGRATION_OK_42" in ws_seed_hq
    assert "tests/test_hq.py" not in ws_seed_hq

    # Hermes, Harness, and HQ adapters all inherit MemoryHub seed cleanly
    hermes = HermesAdapter(cfg, bus, memory_hub=hub)
    harness = HarnessAdapter(cfg, bus, memory_hub=hub)
    hq = HqAgentAdapter(cfg, bus, memory_hub=hub)

    h_seed = await hermes._build_context_seed(sid_agy, None)
    assert "MIGRATION_OK_42" in h_seed
    d_seed = await harness._build_context_seed(sid_agy)
    assert "MIGRATION_OK_42" in d_seed
    q_seed = await hq._build_context_seed(sid_agy)
    assert "MIGRATION_OK_42" in q_seed

    await hermes.shutdown()
    hub.close()
    store.close()
