from pathlib import Path

import pytest

from agent_gateway.session_store import SessionStore
from agent_gateway.stream_bus import SessionStreamBus


@pytest.mark.asyncio
async def test_sqlite_session_store_persists_projects_and_events(tmp_path: Path):
    db_path = tmp_path / "sessions.db"
    store = SessionStore(db_path)
    store.upsert_session(
        session_id="sess_proj_a",
        engine="antigravity",
        title="Dự án A - Fix Auth",
        cwd="/tmp/project_a",
    )
    store.upsert_session(
        session_id="sess_proj_b",
        engine="harness",
        title="Dự án B - Build UI",
        cwd="/tmp/project_b",
    )

    bus = SessionStreamBus(store=store)
    await bus.publish("sess_proj_a", "antigravity", "user.message", {"text": "Check Project A"})
    await bus.publish("sess_proj_a", "antigravity", "message.delta", {"delta": "Done A"})
    await bus.publish("sess_proj_b", "harness", "user.message", {"text": "Check Project B"})
    store.close()

    # Re-open from disk (simulates Gateway restart)
    reopened = SessionStore(db_path)
    bus2 = SessionStreamBus(store=reopened)

    all_sessions = reopened.list_sessions()
    assert len(all_sessions) == 2
    assert len(reopened.list_sessions(cwd="/tmp/project_a")) == 1
    assert len(reopened.list_sessions(cwd="/tmp/project_b")) == 1

    events_a = await bus2.replay_since("sess_proj_a", after_seq=0)
    assert [e.type for e in events_a] == ["user.message", "message.delta"]
    assert events_a[1].data["delta"] == "Done A"

    ev_next = await bus2.publish("sess_proj_a", "antigravity", "done", {"stop_reason": "end_turn"})
    assert ev_next.seq == 3

    assert reopened.delete_session("sess_proj_b") is True
    assert len(reopened.list_sessions()) == 1
    reopened.close()
