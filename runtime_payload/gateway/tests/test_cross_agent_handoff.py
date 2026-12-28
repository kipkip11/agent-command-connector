from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.memory_hub import MemoryHub, is_quota_exhausted_error


def _make_app(tmp_path: Path):
    project_dir = tmp_path / "demo_project"
    project_dir.mkdir(parents=True)
    (project_dir / "AGENTS.md").write_text("# Demo Rules\nAlways run pytest.\n", encoding="utf-8")
    (project_dir / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(project_dir), "init", "-q"], check=False)
    subprocess.run(["git", "-C", str(project_dir), "config", "user.email", "t@t.local"], check=False)
    subprocess.run(["git", "-C", str(project_dir), "config", "user.name", "Test"], check=False)
    subprocess.run(["git", "-C", str(project_dir), "add", "."], check=False)
    subprocess.run(["git", "-C", str(project_dir), "commit", "-q", "-m", "init"], check=False)
    # Create an unstaged change so git snapshot captures it!
    (project_dir / "app.py").write_text("print('v2-in-progress')\n", encoding="utf-8")

    agy_home = tmp_path / "agy_home"
    agy_home.mkdir()
    cfg = GatewayConfig(
        api_token="secret-handoff-token",
        workspace_roots=[project_dir, tmp_path],
        state_dir=tmp_path / "state",
        antigravity_home=agy_home,
        hermes_home=tmp_path / "hermes_home",
        dsh_home=tmp_path / "dsh_home",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    return app, project_dir, agy_home


def test_quota_detector_and_persistent_pending_handoff(tmp_path: Path):
    assert is_quota_exhausted_error("⚠ Individual quota reached. Resets in 59h")
    assert is_quota_exhausted_error("HTTP 429 rate limit exceeded")
    assert is_quota_exhausted_error("Bạn đã hết token cho tài khoản này")
    assert not is_quota_exhausted_error("SyntaxError: unexpected EOF")

    app, project_dir, agy_home = _make_app(tmp_path)
    rt: GatewayRuntime = app.state.runtime

    # Seed an Antigravity IDE brain conversation + Markdown plan artifact
    src_sid = "ide-conv-1111"
    brain_dir = agy_home / "brain" / src_sid
    log_dir = brain_dir / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    (brain_dir / "implementation_plan.md").write_text(
        "# Plan\n- Step 1: Fix auth DONE\n- Step 2: Add checkout API IN PROGRESS\n",
        encoding="utf-8",
    )
    (log_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\nWorkspace: {project_dir}\nImplement checkout API in app.py\n</USER_REQUEST>"})
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "Đã sửa auth ở Bước 1, đang triển khai Bước 2 trong app.py."})
        + "\n",
        encoding="utf-8",
    )

    pkt = rt.memory_hub.build_cross_engine_handoff(
        source_engine="antigravity",
        source_session_id=src_sid,
        target_engine="hq",
        cwd=str(project_dir),
        reason="quota_exhausted",
        fallback_messages=[
            {"role": "user", "content": "Implement checkout API in app.py"},
            {"role": "assistant", "content": "Đã sửa auth ở Bước 1, đang triển khai Bước 2 trong app.py."},
        ],
        extra_brain_roots=[agy_home / "brain"],
    )
    seed = pkt["seed_text"]
    assert "Antigravity IDE → HQ Agent" in seed
    assert "implementation_plan.md" in seed
    assert "app.py" in seed
    assert "Always run pytest" in seed
    assert pkt["artifacts_count"] == 1
    assert pkt["git_changed_count"] >= 1

    # Save pending handoff & verify restart durability + exactly-once consumption
    rt.memory_hub.save_pending_handoff(
        target_session_id="hq-target-1",
        source_engine="antigravity",
        source_session_id=src_sid,
        target_engine="hq",
        workspace_cwd=str(project_dir),
        seed_text=seed,
        reason="quota_exhausted",
    )
    reopened = MemoryHub(rt.store)
    first = reopened.consume_pending_handoff("hq-target-1")
    second = reopened.consume_pending_handoff("hq-target-1")
    assert first is not None and "Antigravity IDE → HQ Agent" in first
    assert second is None
    reopened.close()


def test_cross_agent_handoff_api_and_ide_auto_discovery(tmp_path: Path):
    app, project_dir, agy_home = _make_app(tmp_path)
    rt: GatewayRuntime = app.state.runtime

    # Seed Antigravity IDE conversation on disk
    src_sid = "ide-conv-2222"
    brain_dir = agy_home / "brain" / src_sid
    log_dir = brain_dir / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    (brain_dir / "plan.md").write_text("# Checkout Plan\nBuild payment webhook.\n", encoding="utf-8")
    (log_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\nWorkspace: {project_dir}\nXây webhook thanh toán\n</USER_REQUEST>"})
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "Đã tạo route trong app.py, hết quota trước khi viết test."})
        + "\n",
        encoding="utf-8",
    )

    # Stub HQ adapter to capture exact prompt sent on first & second turns
    captured_prompts: list[tuple[str, str]] = []

    async def fake_create_session(cwd: str, *, title=None, profile=None, model=None, reasoning_effort=None):
        return {
            "session": {
                "session_id": "hq-sess-999",
                "engine": "hq",
                "title": title or "HQ Handoff",
                "cwd": cwd,
                "status": "idle",
            },
            "models": [],
        }

    async def fake_start_prompt(session_id: str, prompt: str, *, cwd=None, profile=None, model=None, reasoning_effort=None):
        seed = rt.memory_hub.consume_pending_handoff(session_id)
        eff = f"{seed}\n\n[Yêu cầu tiếp theo từ người dùng:]\n{prompt}" if seed else prompt
        captured_prompts.append((session_id, eff))
        return {"run_id": "run-hq-1", "session_id": session_id}

    rt.hq.create_session = fake_create_session  # type: ignore[method-assign]
    rt.hq.start_prompt = fake_start_prompt  # type: ignore[method-assign]

    client = TestClient(app)
    hdr = {"Authorization": "Bearer secret-handoff-token"}

    # 1. Auto-discover latest Antigravity IDE conversation and handoff to HQ Agent with auto_continue
    r = client.post(
        "/v1/handoff/from-ide",
        headers=hdr,
        json={
            "target_engine": "hq",
            "cwd": str(project_dir),
            "reason": "quota_exhausted",
            "auto_continue": True,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["source_session_id"] == src_sid
    assert body["target_engine"] == "hq"
    assert body["session"]["session_id"] == "hq-sess-999"
    assert body["artifacts_count"] == 1
    assert body["auto_started"] is True

    # Turn 1 MUST contain full 5-layer handoff packet
    assert len(captured_prompts) == 1
    assert "Antigravity IDE → HQ Agent" in captured_prompts[0][1]
    assert "Checkout Plan" in captured_prompts[0][1]
    assert "app.py" in captured_prompts[0][1]

    # Turn 2 MUST NOT duplicate the handoff packet!
    r2 = client.post(
        "/v1/sessions/hq/hq-sess-999/prompt",
        headers=hdr,
        params={"cwd": str(project_dir)},
        json={"prompt": "Viết thêm test case"},
    )
    assert r2.status_code == 200
    assert len(captured_prompts) == 2
    assert "Antigravity IDE → HQ Agent" not in captured_prompts[1][1]
    assert captured_prompts[1][1].endswith("Viết thêm test case")

    # 2. Direct session-to-session handoff endpoint rejects same engine cleanly
    r_bad = client.post(
        f"/v1/sessions/antigravity/{src_sid}/handoff",
        headers=hdr,
        json={"target_engine": "antigravity"},
    )
    assert r_bad.status_code == 400
