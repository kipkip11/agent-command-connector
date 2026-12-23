import asyncio
import sys
import textwrap
from pathlib import Path

import pytest

from agent_gateway.acp_client import AcpAdapterBase, map_choice_to_acp_outcome
from agent_gateway.stream_bus import SessionStreamBus


class FakeAcpAdapter(AcpAdapterBase):
    engine_id = "harness"
    engine_name = "Fake ACP"
    engine_subtitle = "Test"


def test_map_choice_to_acp_outcome():
    options = [
        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
    ]
    assert map_choice_to_acp_outcome("once", options) == {"outcome": {"outcome": "selected", "optionId": "allow-once"}}
    assert map_choice_to_acp_outcome("deny", options) == {"outcome": {"outcome": "selected", "optionId": "reject-once"}}
    assert map_choice_to_acp_outcome("deny", []) == {"outcome": {"outcome": "cancelled"}}


@pytest.mark.asyncio
async def test_acp_adapter_full_roundtrip_with_permission(tmp_path: Path):
    mock_server = tmp_path / "mock_acp.py"
    mock_server.write_text(
        textwrap.dedent(
            """
            import json, sys

            def send(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()

            for line in sys.stdin:
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    send({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "protocolVersion": 1,
                            "agentInfo": {"name": "mock-acp", "version": "0.1"},
                            "authMethods": [{"id": "default", "name": "Default"}]
                        }
                    })
                elif method == "authenticate":
                    send({"jsonrpc": "2.0", "id": mid, "result": {}})
                elif method == "session/new":
                    send({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "sessionId": "sess_mock_1",
                            "models": {"availableModels": [{"modelId": "m1", "name": "Model 1"}]}
                        }
                    })
                elif method == "session/prompt":
                    sid = msg["params"]["sessionId"]
                    send({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}}
                        }
                    })
                    send({
                        "jsonrpc": "2.0",
                        "id": 9001,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {"toolCallId": "tc1", "title": "Run pytest", "rawInput": {"command": "pytest"}},
                            "options": [
                                {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                                {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"}
                            ]
                        }
                    })
                    perm_resp = json.loads(sys.stdin.readline())
                    chosen = perm_resp["result"]["outcome"]["optionId"]
                    send({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": sid,
                            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"Approved via {chosen}"}}
                        }
                    })
                    send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
            """
        ).strip()
    )

    bus = SessionStreamBus()
    adapter = FakeAcpAdapter([sys.executable, str(mock_server)], bus, auth_method_id="default")
    try:
        created, models = await adapter.create_session(str(tmp_path), title="Mock")
        assert created["session_id"] == "sess_mock_1"
        assert models == [{"id": "m1", "name": "Model 1"}]

        await adapter.start_prompt("sess_mock_1", "Run tests")

        # Wait until approval request is published
        for _ in range(50):
            approvals = await bus.list_approvals("sess_mock_1")
            if approvals:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("Expected approval request from mock ACP server")

        ok = await adapter.respond_approval(approvals[0].request_id, "once")
        assert ok is True

        # Wait for done event
        for _ in range(50):
            events = await bus.replay_since("sess_mock_1", 0)
            if any(e.type == "done" for e in events):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("Expected done event")

        deltas = [e.data["delta"] for e in events if e.type == "message.delta"]
        assert "".join(deltas) == "Approved via allow-once"
    finally:
        await adapter.shutdown()


@pytest.mark.asyncio
async def test_acp_failed_auth_cleans_up_process_and_retries_cleanly(tmp_path: Path):
    from agent_gateway.acp_client import AcpError

    # 1. Server where authenticate fails on first spawn, then succeeds once flag file appears.
    flag_file = tmp_path / "authed.ok"
    mock_server = tmp_path / "auth_switch_acp.py"
    mock_server.write_text(
        textwrap.dedent(
            f"""
            import json, sys
            from pathlib import Path

            def send(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()

            for line in sys.stdin:
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    send({{
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {{"protocolVersion": 1, "agentInfo": {{"name": "mock", "version": "1"}}, "authMethods": [{{"id": "oauth-personal"}}]}}
                    }})
                elif method == "authenticate":
                    if not Path({repr(str(flag_file))}).exists():
                        send({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32000, "message": "Unauthenticated: sign in again"}}}})
                    else:
                        send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
                elif method == "session/new":
                    send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "fresh-sid-1"}}}})
            """
        ).strip(),
        encoding="utf-8",
    )

    bus = SessionStreamBus()
    adapter = FakeAcpAdapter([sys.executable, str(mock_server)], bus, auth_method_id="oauth-personal")
    try:
        with pytest.raises(AcpError):
            await adapter.create_session(str(tmp_path))
        # Critically: failed authenticate must NOT leave a zombie unauthenticated process.
        assert adapter._client.is_running is False

        flag_file.write_text("1", encoding="utf-8")
        created, _ = await adapter.create_session(str(tmp_path))
        assert created["session_id"] == "fresh-sid-1"
        assert adapter._client.is_running is True
    finally:
        await adapter.shutdown()


@pytest.mark.asyncio
async def test_tool_events_strip_heavy_raw_input_into_compact_preview():
    bus = SessionStreamBus()
    adapter = FakeAcpAdapter(["/bin/true"], bus)
    huge_content = "x" * 25000
    await adapter._on_notification(
        "session/update",
        {
            "sessionId": "sess-compact",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-big",
                "title": "write_file",
                "status": "running",
                "rawInput": {
                    "Path": "/Users/demo/project/main.dart",
                    "Content": huge_content,
                },
            },
        },
    )
    events = await bus.replay_since("sess-compact", 0)
    assert len(events) == 1
    ev = events[0]
    assert ev.type == "tool.started"
    assert "raw_input" not in ev.data
    assert ev.data["preview"] == "/Users/demo/project/main.dart"
    assert len(ev.model_dump_json()) < 500
