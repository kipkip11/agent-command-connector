from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from agent_gateway.aios_hub import AiosHub
from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.provider_sync import _upsert_action_first_playbook


def test_classify_bypass_greetings_and_casual():
    for msg in (
        "HI",
        "hi!",
        "Hello",
        "chào bạn",
        "Alo",
        "ping",
        "test",
        "ok",
        "thanks",
        "cảm ơn bạn nhé",
        "bye",
        "haha",
    ):
        res = AiosHub.classify_aios_intent(msg)
        assert res["tier"] == "bypass", f"Expected bypass for {msg!r}, got {res}"
        assert res["forced"] is False


def test_classify_active_task_continuation_vs_closing():
    # Continuation inside an already-active task stays full
    for msg in ("ok", "tiếp tục", "triển khai đi", "yes", "continue"):
        res = AiosHub.classify_aios_intent(msg, has_active_task=True)
        assert res["tier"] == "full", f"Expected full continuation for {msg!r}, got {res}"

    # Pure gratitude / farewell still bypasses even with active task
    for msg in ("cảm ơn", "thanks", "bye"):
        res = AiosHub.classify_aios_intent(msg, has_active_task=True)
        assert res["tier"] == "bypass", f"Expected bypass for {msg!r}, got {res}"


def test_classify_lightweight_qa():
    for msg in (
        "Python GIL là gì?",
        "Giải thích sự khác nhau giữa REST và GraphQL",
        "Dịch câu này sang tiếng Anh: Chào buổi sáng",
        "Viết một bài thơ ngắn về mùa thu Hà Nội",
        "So sánh SQLite và PostgreSQL cho người mới học",
    ):
        res = AiosHub.classify_aios_intent(msg)
        assert res["tier"] == "light", f"Expected light for {msg!r}, got {res}"


def test_classify_full_engineering_tasks():
    for msg in (
        "Sửa bug login trong app.py",
        "fix auth token refresh error",
        "Viết unit test cho module thanh toán",
        "phương án B triển khai",
        "Audit bảo mật cho toàn bộ Gateway",
        "Kiểm tra lỗi Traceback: KeyError ở dòng 42",
        "Chạy pytest và xác nhận không còn lỗi",
        "Tạo API endpoint mới cho quản lý người dùng",
        "1. Đọc code auth\n2. Thêm rate limit\n3. Viết test",
    ):
        res = AiosHub.classify_aios_intent(msg)
        assert res["tier"] == "full", f"Expected full for {msg!r}, got {res}"

    # Attachment forces full even with short prompt
    att_res = AiosHub.classify_aios_intent("xem hộ", has_attachments=True)
    assert att_res["tier"] == "full"
    assert att_res["reason"] == "has_attachments"


def test_classify_explicit_overrides():
    on1 = AiosHub.classify_aios_intent("/aios hi")
    assert on1["tier"] == "full"
    assert on1["forced"] is True
    assert on1["clean_prompt"] == "hi"

    on2 = AiosHub.classify_aios_intent("hi #aios")
    assert on2["tier"] == "full"
    assert on2["forced"] is True
    assert on2["clean_prompt"] == "hi"

    off1 = AiosHub.classify_aios_intent("/fast sửa bug login trong app.py")
    assert off1["tier"] == "bypass"
    assert off1["forced"] is True
    assert off1["clean_prompt"] == "sửa bug login trong app.py"

    off2 = AiosHub.classify_aios_intent("refactor auth #noaios")
    assert off2["tier"] == "bypass"
    assert off2["forced"] is True
    assert off2["clean_prompt"] == "refactor auth"


def _make_prompt_test_app(tmp_path: Path):
    project_dir = tmp_path / "demo_repo"
    project_dir.mkdir()
    cfg = GatewayConfig(
        api_token="secret-token",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path / "hermes",
        antigravity_home=tmp_path / "antigravity",
        dsh_home=tmp_path / "dsh",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    return create_app(rt), rt, project_dir


def test_send_prompt_1on1_gate_and_lazy_escalation(tmp_path: Path):
    app, rt, project_dir = _make_prompt_test_app(tmp_path)
    sent_prompts: list[str] = []
    ensured_calls: list[dict[str, Any]] = []

    async def fake_start_prompt(session_id: str, prompt: str, **kwargs: Any) -> dict[str, Any]:
        sent_prompts.append(prompt)
        return {"ok": True, "session_id": session_id}

    def fake_ensure_session_task(**kwargs: Any) -> dict[str, Any]:
        ensured_calls.append(kwargs)
        sess_key = f"{kwargs['engine']}:{kwargs['session_id']}"
        rt.aios_hub._session_tasks[sess_key] = {
            "task_id": "TASK-TEST01",
            "project_id": "demo_repo",
            "policy_sig": "standard:v1",
            "turns": len(ensured_calls),
        }
        return {
            "ok": True,
            "task_id": "TASK-TEST01",
            "budget_blocked": False,
            "header": "[AI-OS PRO | task=TASK-TEST01 | policy=standard v1 | budget=warn]",
        }

    rt.hq.start_prompt = fake_start_prompt
    rt.aios_hub.ensure_session_task = fake_ensure_session_task

    client = TestClient(app)
    headers = {"Authorization": "Bearer secret-token"}
    url = "/v1/sessions/hq/sess-gate-1/prompt"

    # Turn 1: "HI" -> bypasses AI-OS PRO completely (0 RPC, no header)
    r1 = client.post(url, headers=headers, params={"cwd": str(project_dir)}, json={"prompt": "HI"})
    assert r1.status_code == 200
    assert len(ensured_calls) == 0
    assert sent_prompts[-1] == "HI"
    assert "[AI-OS PRO" not in sent_prompts[-1]

    # Turn 2: Lightweight Q&A -> still does not create task
    r2 = client.post(url, headers=headers, params={"cwd": str(project_dir)}, json={"prompt": "Python GIL là gì?"})
    assert r2.status_code == 200
    assert len(ensured_calls) == 0
    assert "[AI-OS PRO" not in sent_prompts[-1]

    # Turn 3: Real engineering task -> lazy escalation activates AI-OS PRO
    r3 = client.post(url, headers=headers, params={"cwd": str(project_dir)}, json={"prompt": "Sửa bug login trong app.py"})
    assert r3.status_code == 200
    assert len(ensured_calls) == 1
    assert "[AI-OS PRO | task=TASK-TEST01" in sent_prompts[-1]

    # Turn 4: Short "ok" inside now-active task -> stays in active AI-OS PRO task
    r4 = client.post(url, headers=headers, params={"cwd": str(project_dir)}, json={"prompt": "ok"})
    assert r4.status_code == 200
    assert len(ensured_calls) == 2

    # Turn 5: Explicit /fast override bypasses AI-OS PRO & strips prefix
    r5 = client.post(url, headers=headers, params={"cwd": str(project_dir)}, json={"prompt": "/fast sửa bug app.py"})
    assert r5.status_code == 200
    assert len(ensured_calls) == 2
    assert sent_prompts[-1] == "sửa bug app.py"

    # Turn 6: Explicit /aios override on a fresh session forces AI-OS PRO & strips prefix
    r6 = client.post(
        "/v1/sessions/hq/sess-gate-2/prompt",
        headers=headers,
        params={"cwd": str(project_dir)},
        json={"prompt": "/aios hi"},
    )
    assert r6.status_code == 200
    assert len(ensured_calls) == 3
    assert "[AI-OS PRO | task=TASK-TEST01" in sent_prompts[-1]
    assert sent_prompts[-1].endswith("hi")


def test_group_aios_pro_fast_path_for_greeting(tmp_path: Path):
    _, rt, project_dir = _make_prompt_test_app(tmp_path)
    roster = rt.agent_roster

    grp = roster.create_or_update_group(
        {
            "name": "Team AI-OS",
            "mode": "aios_pro",
            "workspace_cwd": str(project_dir),
            "members": [
                {"agent_id": "hq", "aios_role": "assistant"},
                {"agent_id": "hermes", "aios_role": "developer"},
                {"agent_id": "harness", "aios_role": "qc"},
            ],
        },
        rt=rt,
    )
    gid = grp["group"]["group_id"]

    aios_calls: list[str] = []
    stream_calls: list[tuple[str, str]] = []

    def fake_aios_call(action: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        aios_calls.append(action)
        if action == "create_task":
            return {"ok": True, "task_id": "TASK-GRP01"}
        if action == "qc_evaluate":
            return {"ok": True, "qc_status": "PASS", "decision": "All good"}
        return {"ok": True}

    async def fake_health(_rt: Any, force: bool = False) -> dict[str, Any]:
        return {
            "hq": {"online": True},
            "hermes": {"online": True},
            "harness": {"online": True},
        }

    async def fake_run_member(
        _rt: Any,
        group: dict[str, Any],
        member: dict[str, Any],
        prompt_text: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        stream_calls.append((member["agent_id"], prompt_text))
        return {"ok": True, "output": f"Chào bạn từ {member['agent_id']}!", "elapsed_s": 0.1}

    rt.aios_hub.call = fake_aios_call
    roster.get_agents_health = fake_health
    roster._run_member_streaming = fake_run_member

    async def _run_round(text: str) -> None:
        await roster.dispatch_group_message(rt, gid, text=text)
        task = roster._active_group_tasks.get(gid)
        assert task is not None
        await task

    # Greeting "HI" -> fast-path: only @assistant ("hq") answers, 0 AI-OS PRO RPC calls
    asyncio.run(_run_round("HI"))
    assert aios_calls == []
    assert stream_calls == [("hq", "HI")]
    # Non-responding members must be reset to idle (not stuck in queued)
    g_after = roster.get_group(gid)
    assert g_after is not None
    states = g_after["member_states"]
    for aid in ("hermes", "harness"):
        assert states[aid]["state"] == "idle"

    # Real engineering task -> full AI-OS PRO pipeline runs create_task + all 3 roles + qc_evaluate
    stream_calls.clear()
    asyncio.run(_run_round("Sửa lỗi đăng nhập trong app.py"))
    assert "create_task" in aios_calls
    assert "qc_evaluate" in aios_calls
    assert [aid for aid, _ in stream_calls] == ["hq", "hermes", "harness"]


def test_playbook_upgrades_to_v4_without_tool_bias(tmp_path: Path):
    soul = tmp_path / "SOUL.md"
    soul.write_text(
        "# User Rules\nKeep me.\n\n"
        "<!-- HQ-STUDIO-ACTION-FIRST-PLAYBOOK-v3 -->\n"
        "## Old Playbook\n- Old rule with aios_get_policy\n",
        encoding="utf-8",
    )
    _upsert_action_first_playbook(soul)
    updated = soul.read_text(encoding="utf-8")
    assert "# User Rules\nKeep me." in updated
    assert "HQ-STUDIO-ACTION-FIRST-PLAYBOOK-v4" in updated
    assert "HQ-STUDIO-ACTION-FIRST-PLAYBOOK-v3" not in updated
    assert "0 TOOL CALL" in updated
    assert "<system-reminder>" in updated
    # Eliminate tool-bias from always-on system prompt
    assert "aios_get_policy" not in updated
    assert "aios_record_evidence" not in updated
    assert "repo_search" not in updated


def test_acp_skips_workspace_recall_on_hi_then_lazily_recalls(tmp_path: Path):
    _, rt, project_dir = _make_prompt_test_app(tmp_path)
    harness = rt.harness
    recall_calls: list[str] = []

    class FakeMemoryHub:
        def consume_pending_handoff(self, sid: str) -> str:
            return ""

        def build_workspace_recall_seed(self, cwd: str, **kwargs: Any) -> str:
            recall_calls.append(cwd)
            return "[BỘ NHỚ WORKSPACE CŨ]: Đang sửa auth.py"

    async def fake_ensure_started() -> None:
        return None

    harness._client.ensure_started = fake_ensure_started
    harness._memory_hub = FakeMemoryHub()
    harness._sessions["s-fresh"] = {"cwd": str(project_dir), "model": ""}
    harness._fresh_unseeded_sessions.add("s-fresh")

    # Turn 1: "hi" -> must NOT inject workspace recall & keeps session eligible for lazy recall
    _, eff1 = asyncio.run(
        harness._prepare_target_session(
            "s-fresh",
            "hi",
            resume_cwd=str(project_dir),
            model=None,
            reasoning_effort=None,
        )
    )
    assert eff1 == "hi"
    assert recall_calls == []
    assert "s-fresh" in harness._fresh_unseeded_sessions

    # Turn 2: Real coding prompt -> lazily injects workspace recall exactly once
    _, eff2 = asyncio.run(
        harness._prepare_target_session(
            "s-fresh",
            "Sửa bug login trong app.py",
            resume_cwd=str(project_dir),
            model=None,
            reasoning_effort=None,
        )
    )
    assert "[BỘ NHỚ WORKSPACE CŨ]" in eff2
    assert len(recall_calls) == 1
    assert "s-fresh" not in harness._fresh_unseeded_sessions


def test_sync_freefall_mcp_to_all_agents(tmp_path: Path):
    import json
    from agent_gateway.studio_ops import StudioOpsHub

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    dsh_home = tmp_path / "dsh"
    gem_dir = tmp_path / "gemini_cfg"
    fake_bin = tmp_path / "freefall"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    # Seed existing MCP server to confirm non-destructive merge
    (state_dir / "hq_agent.json").write_text(
        json.dumps({"mcp_servers": [{"id": "existing-mcp", "url": "http://127.0.0.1:9999"}]}),
        encoding="utf-8",
    )

    ops = StudioOpsHub(state_dir, hermes_home=hermes_home)
    res = ops.sync_freefall_mcp_to_all_agents(
        freefall_bin=fake_bin,
        hermes_home=hermes_home,
        dsh_home=dsh_home,
        gemini_config_dir=gem_dir,
    )
    assert res["ok"] is True
    assert res["results"]["hq"]["ok"] is True
    assert res["results"]["hermes"]["ok"] is True
    assert res["results"]["antigravity"]["ok"] is True
    assert res["results"]["harness"]["ok"] is True

    hq_doc = json.loads((state_dir / "hq_agent.json").read_text(encoding="utf-8"))
    ids = [s["id"] for s in hq_doc["mcp_servers"]]
    assert "existing-mcp" in ids
    assert "freefall" in ids

    agy_doc = json.loads((gem_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert agy_doc["mcpServers"]["freefall"]["command"] == str(fake_bin)
    assert agy_doc["mcpServers"]["freefall"]["args"] == ["mcp"]
    assert agy_doc["mcpServers"]["freefall"]["env"]["FREEFALL_PORT"] == "8769"

    # Cross-OS Windows resolution: prefers venv/Scripts/python.exe + bin/freefall_launcher.py mcp
    win_py = state_dir / "tools" / "freefall" / ".venv" / "Scripts" / "python.exe"
    win_py.parent.mkdir(parents=True, exist_ok=True)
    win_py.write_text("", encoding="utf-8")
    win_launcher = state_dir / "bin" / "freefall_launcher.py"
    win_launcher.parent.mkdir(parents=True, exist_ok=True)
    win_launcher.write_text("# launcher\n", encoding="utf-8")
    win_res = ops.sync_freefall_mcp_to_all_agents(
        hermes_home=hermes_home,
        dsh_home=dsh_home,
        gemini_config_dir=gem_dir,
        is_windows=True,
    )
    assert win_res["ok"] is True
    assert win_res["command"] == str(win_py)
    assert win_res["args"] == [str(win_launcher), "mcp"]
