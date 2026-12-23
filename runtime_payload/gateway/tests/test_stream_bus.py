import asyncio
import pytest

from agent_gateway.models import PendingApproval
from agent_gateway.stream_bus import SessionStreamBus


@pytest.mark.asyncio
async def test_stream_bus_publish_and_replay():
    bus = SessionStreamBus(max_events_per_session=10)
    ev1 = await bus.publish("s1", "antigravity", "message.delta", {"delta": "Hello "})
    ev2 = await bus.publish("s1", "antigravity", "message.delta", {"delta": "world"})
    assert ev1.seq == 1
    assert ev2.seq == 2

    replayed = await bus.replay_since("s1", after_seq=1)
    assert len(replayed) == 1
    assert replayed[0].data["delta"] == "world"


@pytest.mark.asyncio
async def test_stream_bus_live_subscribe_with_backlog():
    bus = SessionStreamBus()
    await bus.publish("s2", "hermes", "status", {"status": "running"})

    received = []

    async def consumer():
        async for ev in bus.subscribe("s2", after_seq=0):
            received.append(ev)
            if ev.type == "done":
                break

    task = asyncio.create_task(consumer())
    await asyncio.sleep(0.02)
    await bus.publish("s2", "hermes", "message.delta", {"delta": "ok"})
    await bus.publish("s2", "hermes", "done", {"stop_reason": "end_turn"})
    await asyncio.wait_for(task, timeout=2.0)

    assert [e.type for e in received] == ["status", "message.delta", "done"]
    assert [e.seq for e in received] == [1, 2, 3]


@pytest.mark.asyncio
async def test_stream_bus_approval_registry():
    bus = SessionStreamBus()
    apr = PendingApproval(
        request_id="req_1",
        session_id="s1",
        engine="harness",
        title="Run shell command",
        command="rm -rf /tmp/foo",
    )
    await bus.add_approval(apr)
    assert len(await bus.list_approvals()) == 1
    assert len(await bus.list_approvals("s1")) == 1
    assert len(await bus.list_approvals("other")) == 0

    resolved = await bus.resolve_approval("req_1")
    assert resolved is not None
    assert resolved.request_id == "req_1"
    assert await bus.list_approvals() == []
