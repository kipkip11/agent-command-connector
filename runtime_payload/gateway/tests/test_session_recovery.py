from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agent_gateway.acp_client import AcpAdapterBase, AcpSessionBusyError
from agent_gateway.adapters.antigravity import AntigravityAdapter
from agent_gateway.config import GatewayConfig
from agent_gateway.models import StreamEvent
from agent_gateway.session_store import SessionStore
from agent_gateway.stream_bus import SessionStreamBus


def test_session_store_load_events_preserves_newest_tail_beyond_limit(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    try:
        store.upsert_session(
            session_id="long-sess",
            engine="antigravity",
            title="Long Session",
            status="running",
        )
        for seq in range(1, 1251):
            store.append_event(
                StreamEvent(
                    seq=seq,
                    event_id=f"ev-{seq}",
                    session_id="long-sess",
                    engine="antigravity",
                    type="message.delta",
                    data={"delta": f"chunk-{seq}"},
                )
            )

        loaded = store.load_events("long-sess", after_seq=0, limit=1000)
        assert len(loaded) == 1000
        assert loaded[0].seq == 251
        assert loaded[-1].seq == 1250
        assert loaded[-1].data["delta"] == "chunk-1250"

        # Reset stale running sessions on startup
        reset_count = store.reset_stale_running_sessions()
        assert reset_count == 1
        meta = store.get_session("long-sess")
        assert meta is not None and meta["status"] == "idle"

        # Explicit status update works
        store.update_session_status("long-sess", "running")
        assert store.get_session("long-sess")["status"] == "running"
        store.update_session_status("long-sess", "idle")
        assert store.get_session("long-sess")["status"] == "idle"
    finally:
        store.close()


class _FakeAcpAdapter(AcpAdapterBase):
    engine_id = "antigravity"
    engine_name = "Antigravity IDE"
    engine_subtitle = "Fake ACP"


@pytest.mark.asyncio
async def test_acp_adapter_auto_continues_on_empty_end_turn(tmp_path: Path):
    bus = SessionStreamBus()
    adapter = _FakeAcpAdapter(["fake-acp"], bus)
    adapter._sessions["sess-empty-1"] = {
        "session_id": "sess-empty-1",
        "engine": "antigravity",
        "title": "Test",
        "cwd": str(tmp_path),
        "status": "idle",
    }

    prompt_calls: list[str] = []

    class _FakeClient:
        is_running = True
        auth_result: dict[str, Any] = {}

        async def ensure_started(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
            assert method == "session/prompt"
            text = (params or {})["prompt"][0]["text"]
            prompt_calls.append(text)
            if len(prompt_calls) == 1:
                # Model runs a tool then outputs only whitespace "\n" and stops prematurely
                await adapter._on_notification(
                    "session/update",
                    {
                        "sessionId": "sess-empty-1",
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc1",
                            "title": "Read file",
                            "status": "running",
                        },
                    },
                )
                await adapter._on_notification(
                    "session/update",
                    {
                        "sessionId": "sess-empty-1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "\n"},
                        },
                    },
                )
                return {"stopReason": "end_turn"}

            # Auto-continue attempt succeeds with real visible reply
            await adapter._on_notification(
                "session/update",
                {
                    "sessionId": "sess-empty-1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Đã hoàn tất sửa lỗi và chạy test thành công!"},
                    },
                },
            )
            return {"stopReason": "end_turn"}

    adapter._client = _FakeClient()  # type: ignore[assignment]
    await adapter.start_prompt("sess-empty-1", "Sửa lỗi giúp tôi", cwd=str(tmp_path))
    task = adapter._active_tasks.get("sess-empty-1")
    if task is not None:
        await task

    assert len(prompt_calls) == 2
    assert "bị ngắt trước khi hoàn tất" in prompt_calls[1]
    events = await bus.replay_since("sess-empty-1", after_seq=0)
    done_events = [e for e in events if e.type == "done"]
    assert len(done_events) == 1
    assert done_events[0].data["stop_reason"] == "end_turn"
    deltas = "".join(e.data.get("delta", "") for e in events if e.type == "message.delta")
    assert "Đã hoàn tất sửa lỗi" in deltas


@pytest.mark.asyncio
async def test_acp_adapter_emits_empty_turn_error_and_blocks_concurrent_prompt(tmp_path: Path):
    bus = SessionStreamBus()
    adapter = _FakeAcpAdapter(["fake-acp"], bus)
    adapter.max_empty_turn_retries = 1
    adapter._sessions["sess-stuck"] = {
        "session_id": "sess-stuck",
        "engine": "antigravity",
        "title": "Stuck",
        "cwd": str(tmp_path),
        "status": "idle",
    }

    gate = asyncio.Event()

    class _AlwaysEmptyClient:
        is_running = True
        auth_result: dict[str, Any] = {}

        async def ensure_started(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
            await gate.wait()
            return {"stopReason": "end_turn"}

    adapter._client = _AlwaysEmptyClient()  # type: ignore[assignment]
    await adapter.start_prompt("sess-stuck", "Làm tác vụ", cwd=str(tmp_path))
    await asyncio.sleep(0)

    # Overlapping prompt on same running session must raise AcpSessionBusyError instead of cancelling!
    with pytest.raises(AcpSessionBusyError):
        await adapter.start_prompt("sess-stuck", "xong chưa", cwd=str(tmp_path))

    gate.set()
    task = adapter._active_tasks.get("sess-stuck")
    if task is not None:
        await task

    events = await bus.replay_since("sess-stuck", after_seq=0)
    assert any(e.type == "error" and "phản hồi rỗng" in e.data.get("message", "") for e in events)
    done_events = [e for e in events if e.type == "done"]
    assert len(done_events) == 1
    assert done_events[0].data["stop_reason"] == "empty_turn"


def test_antigravity_adapter_reads_cli_transcript_path(tmp_path: Path):
    gemini_root = tmp_path / ".gemini"
    agy_home = gemini_root / "antigravity"
    agy_home.mkdir(parents=True)
    sid = "86f4a844-26c2-4b77-895e-b0b29522615e"
    cli_transcript = (
        gemini_root
        / "antigravity-cli"
        / "brain"
        / sid
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    cli_transcript.parent.mkdir(parents=True)
    cli_transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "USER_INPUT",
                        "content": "<USER_REQUEST>\nKiểm tra dự án\n</USER_REQUEST>",
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "thinking": "Đang đọc cấu trúc",
                        "content": "Đã kiểm tra xong toàn bộ dự án thành công!",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = GatewayConfig(
        api_token="tok",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        antigravity_home=agy_home,
        agy_bin="",
        harness_cmd=[],
    )
    adapter = AntigravityAdapter(cfg, SessionStreamBus())
    turns = adapter._read_session_messages_sync(sid)
    assert len(turns) == 2
    assert turns[0]["role"] == "user"
    assert turns[0]["content"] == "Kiểm tra dự án"
    assert turns[1]["role"] == "assistant"
    assert "Đã kiểm tra xong" in turns[1]["content"]


@pytest.mark.asyncio
async def test_acp_adapter_auto_continues_when_silent_after_tool_call(tmp_path: Path):
    bus = SessionStreamBus()
    adapter = _FakeAcpAdapter(["fake-acp"], bus)
    adapter._sessions["sess-post-tool"] = {
        "session_id": "sess-post-tool",
        "engine": "antigravity",
        "title": "Post-tool silent stop",
        "cwd": str(tmp_path),
        "status": "idle",
    }

    prompt_calls: list[str] = []

    class _PreTextThenToolClient:
        is_running = True
        auth_result: dict[str, Any] = {}

        async def ensure_started(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
            assert method == "session/prompt"
            prompt_calls.append((params or {})["prompt"][0]["text"])
            if len(prompt_calls) == 1:
                # Emit mid-turn progress text BEFORE running tool call, then stop silently after tool completes!
                await adapter._on_notification(
                    "session/update",
                    {
                        "sessionId": "sess-post-tool",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Đang kiểm tra và chạy lệnh triển khai..."},
                        },
                    },
                )
                await adapter._on_notification(
                    "session/update",
                    {
                        "sessionId": "sess-post-tool",
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-deploy",
                            "title": "Run shell command",
                            "status": "running",
                        },
                    },
                )
                await adapter._on_notification(
                    "session/update",
                    {
                        "sessionId": "sess-post-tool",
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "tc-deploy",
                            "title": "Run shell command",
                            "status": "completed",
                        },
                    },
                )
                return {"stopReason": "end_turn"}

            # Auto-continue attempt emits the final post-tool report
            await adapter._on_notification(
                "session/update",
                {
                    "sessionId": "sess-post-tool",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Báo cáo cuối cùng: Triển khai và kiểm tra thành công 100%."},
                    },
                },
            )
            return {"stopReason": "end_turn"}

    adapter._client = _PreTextThenToolClient()  # type: ignore[assignment]
    await adapter.start_prompt("sess-post-tool", "Triển khai giúp tôi", cwd=str(tmp_path))
    task = adapter._active_tasks.get("sess-post-tool")
    if task is not None:
        await task

    assert len(prompt_calls) == 2
    assert "chưa xuất kết quả trả lời cuối cùng" in prompt_calls[1]
    events = await bus.replay_since("sess-post-tool", after_seq=0)
    done_events = [e for e in events if e.type == "done"]
    assert len(done_events) == 1
    assert done_events[0].data["stop_reason"] == "end_turn"
    deltas = "".join(e.data.get("delta", "") for e in events if e.type == "message.delta")
    assert "Báo cáo cuối cùng" in deltas


@pytest.mark.asyncio
async def test_acp_user_cancel_emits_notice_while_shutdown_preserves_running_state(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    try:
        bus = SessionStreamBus(store=store)

        # Case 1: User explicitly cancels running session -> visible stop notice + done(cancelled)
        adapter_cancel = _FakeAcpAdapter(["fake-acp"], bus)
        adapter_cancel._sessions["sess-user-stop"] = {
            "session_id": "sess-user-stop",
            "engine": "antigravity",
            "title": "User Stop",
            "cwd": str(tmp_path),
            "status": "idle",
        }
        started_cancel = asyncio.Event()
        block_cancel = asyncio.Event()

        class _HangingClient:
            is_running = True
            auth_result: dict[str, Any] = {}

            def __init__(self, started_ev: asyncio.Event, block_ev: asyncio.Event) -> None:
                self._started = started_ev
                self._block = block_ev

            async def ensure_started(self) -> None:
                return None

            async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
                return None

            async def close(self) -> None:
                return None

            async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
                self._started.set()
                await self._block.wait()
                return {"stopReason": "end_turn"}

        adapter_cancel._client = _HangingClient(started_cancel, block_cancel)  # type: ignore[assignment]
        await adapter_cancel.start_prompt("sess-user-stop", "Chạy lâu", cwd=str(tmp_path))
        await started_cancel.wait()
        await adapter_cancel.cancel_session("sess-user-stop")
        task1 = adapter_cancel._active_tasks.get("sess-user-stop")
        if task1 is not None:
            await asyncio.gather(task1, return_exceptions=True)

        cancel_events = await bus.replay_since("sess-user-stop", after_seq=0)
        assert any(
            e.type == "message.delta" and "đã được dừng theo yêu cầu" in e.data.get("delta", "")
            for e in cancel_events
        )
        assert any(e.type == "done" and e.data.get("stop_reason") == "cancelled" for e in cancel_events)

        # Case 2: Gateway shutdown interrupts running session -> NO done(cancelled), running status preserved!
        store.upsert_session(
            session_id="sess-gw-restart",
            engine="antigravity",
            title="Gateway Restart",
            cwd=str(tmp_path),
            status="running",
        )
        adapter_shut = _FakeAcpAdapter(["fake-acp"], bus)
        adapter_shut._sessions["sess-gw-restart"] = {
            "session_id": "sess-gw-restart",
            "engine": "antigravity",
            "title": "Gateway Restart",
            "cwd": str(tmp_path),
            "status": "idle",
        }
        started_shut = asyncio.Event()
        block_shut = asyncio.Event()
        adapter_shut._client = _HangingClient(started_shut, block_shut)  # type: ignore[assignment]
        await adapter_shut.start_prompt("sess-gw-restart", "Khởi động lại gateway", cwd=str(tmp_path))
        await started_shut.wait()
        await adapter_shut.shutdown()

        shut_events = await bus.replay_since("sess-gw-restart", after_seq=0)
        assert not any(e.type == "done" for e in shut_events)
        assert store.get_session("sess-gw-restart")["status"] == "running"
    finally:
        store.close()


def test_session_store_claim_interrupted_running_sessions_prevents_loop(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    try:
        store.upsert_session(
            session_id="sess-loop-guard",
            engine="antigravity",
            title="Restart Task",
            cwd=str(tmp_path),
            status="running",
        )
        first = store.claim_interrupted_running_sessions()
        assert len(first) == 1
        assert first[0]["session_id"] == "sess-loop-guard"
        assert first[0]["recovery_attempted"] == 0
        assert store.get_session("sess-loop-guard")["status"] == "idle"

        # Simulate recovery running and crashing again (recovery_attempted preserved as 1)
        store.upsert_session(
            session_id="sess-loop-guard",
            engine="antigravity",
            title="",
            cwd=str(tmp_path),
            status="running",
            recovery_attempted=1,
        )
        second = store.claim_interrupted_running_sessions()
        assert len(second) == 1
        assert second[0]["recovery_attempted"] == 1

        # New normal user prompt resets recovery_attempted back to 0
        store.upsert_session(
            session_id="sess-loop-guard",
            engine="antigravity",
            title="",
            cwd=str(tmp_path),
            status="running",
        )
        third = store.claim_interrupted_running_sessions()
        assert len(third) == 1
        assert third[0]["recovery_attempted"] == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_gateway_runtime_auto_resumes_interrupted_sessions_on_startup(tmp_path: Path):
    from agent_gateway.app import GatewayRuntime

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    seed_store = SessionStore(state_dir / "sessions.db")
    seed_store.upsert_session(
        session_id="sess-interrupted-1",
        engine="antigravity",
        title="Restarted Work",
        cwd=str(tmp_path),
        status="running",
    )
    seed_store.upsert_session(
        session_id="sess-interrupted-twice",
        engine="antigravity",
        title="Double Crash",
        cwd=str(tmp_path),
        status="running",
        recovery_attempted=1,
    )
    seed_store.close()

    cfg = GatewayConfig(
        api_token="tok",
        state_dir=state_dir,
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="/usr/bin/true",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    try:
        rt.antigravity._sessions["sess-interrupted-1"] = {
            "session_id": "sess-interrupted-1",
            "engine": "antigravity",
            "title": "Restarted Work",
            "cwd": str(tmp_path),
            "status": "idle",
        }
        received_prompts: list[str] = []

        class _RecoveryClient:
            is_running = True
            auth_result: dict[str, Any] = {}

            async def ensure_started(self) -> None:
                return None

            async def close(self) -> None:
                return None

            async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
                if method == "session/prompt":
                    received_prompts.append((params or {})["prompt"][0]["text"])
                    await rt.antigravity._on_notification(
                        "session/update",
                        {
                            "sessionId": "sess-interrupted-1",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "Báo cáo sau khi Gateway khởi động lại: mọi dịch vụ đã chạy ổn định."},
                            },
                        },
                    )
                    return {"stopReason": "end_turn"}
                return {}

        rt.antigravity._client = _RecoveryClient()  # type: ignore[assignment]
        resumed = await rt.recover_interrupted_sessions(delay_seconds=0.0)
        assert resumed == ["sess-interrupted-1"]

        task = rt.antigravity._active_tasks.get("sess-interrupted-1")
        if task is not None:
            await task
        await asyncio.sleep(0.05)

        assert len(received_prompts) == 1
        assert "KHÔNG khởi động lại Gateway thêm lần nữa" in received_prompts[0]
        ev1 = await rt.bus.replay_since("sess-interrupted-1", after_seq=0)
        assert any(e.type == "status" and "khởi động lại" in e.data.get("message", "") for e in ev1)
        assert any(
            e.type == "message.delta" and "mọi dịch vụ đã chạy ổn định" in e.data.get("delta", "")
            for e in ev1
        )
        assert any(e.type == "done" and e.data.get("stop_reason") == "end_turn" for e in ev1)
        assert rt.store.get_session("sess-interrupted-1")["status"] == "idle"

        # Double-crash session must NOT be auto-prompted again, but MUST emit a visible interrupted notice
        ev2 = await rt.bus.replay_since("sess-interrupted-twice", after_seq=0)
        assert any(
            e.type == "message.delta" and "dừng tự động nối tiếp" in e.data.get("delta", "")
            for e in ev2
        )
        assert any(e.type == "done" and e.data.get("stop_reason") == "interrupted" for e in ev2)
    finally:
        await rt.shutdown()
