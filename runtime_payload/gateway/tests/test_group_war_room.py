from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agent_gateway.app import GatewayRuntime
from agent_gateway.config import GatewayConfig
from agent_gateway.group_orchestrator import (
    GroupOrchestrator,
    compute_dag_waves,
    extract_lead_plan,
    parse_group_mentions,
)


def test_parse_group_mentions_all_and_specific():
    members = [
        {"machine_id": "hub", "name": "Mac mini", "hostname": "mac-mini", "os": "macOS"},
        {"machine_id": "win-build-1", "name": "PC Build 01", "hostname": "DESKTOP-01", "os": "Windows"},
    ]
    kind_all, m_all, clean_all = parse_group_mentions("@all kiểm tra RAM giúp tôi", members)
    assert kind_all == "broadcast"
    assert len(m_all) == 2
    assert clean_all == "kiểm tra RAM giúp tôi"

    kind_one, m_one, clean_one = parse_group_mentions("@win-build-1 biên dịch exe", members)
    assert kind_one == "mentions"
    assert [m["machine_id"] for m in m_one] == ["win-build-1"]
    assert clean_one == "biên dịch exe"

    kind_def, m_def, _ = parse_group_mentions("Sửa lỗi và build đủ 2 nền tảng", members)
    assert kind_def == "default"
    assert m_def == []


@pytest.mark.asyncio
async def test_group_orchestrator_lead_auto_split_parallel_and_standalone_guard(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="grp-secret",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    try:
        # Mark win-iso as standalone so Group MUST skip it cleanly!
        rt.fleet_store.upsert_policy("win-iso", collab_mode="standalone")

        calls: list[tuple[str, str]] = []

        async def _fake_exec(machine: dict[str, Any], room_id: str, engine: str, prompt: str) -> str:
            mid = machine["machine_id"]
            calls.append((mid, prompt))
            if "TRƯỞNG NHÓM" in prompt and "JSON" in prompt:
                return (
                    "```json\n"
                    + json.dumps(
                        {
                            "plan_summary": "Mac build dmg, Windows build exe song song",
                            "assignments": [
                                {"machine_id": "hub", "task": "Build bản macOS DMG"},
                                {"machine_id": "win-1", "task": "Build bản Windows EXE"},
                            ],
                        },
                        ensure_ascii=False,
                    )
                    + "\n```"
                )
            if "tổng kết ngắn gọn" in prompt:
                return "Cả Mac mini (DMG) và PC Windows 01 (EXE) đều biên dịch thành công."
            if mid == "hub":
                return "Mac mini đã build xong AgentCommand-macOS.dmg"
            if mid == "win-1":
                return "PC Windows 01 đã build xong AgentCommand-Windows.exe"
            return "OK"

        orch = GroupOrchestrator(rt, custom_executor=_fake_exec)
        room = rt.fleet_store.create_group_room(
            name="Cụm Build App",
            member_machine_ids=["hub", "win-1", "win-iso"],
            lead_machine_id="hub",
            dispatch_mode="lead_auto",
        )
        all_machines = [
            {"machine_id": "hub", "name": "Mac mini", "os": "macOS", "connected": True, "is_hub": True},
            {"machine_id": "win-1", "name": "PC Windows 01", "os": "Windows", "connected": True},
            {"machine_id": "win-iso", "name": "PC Độc lập", "os": "Windows", "connected": True},
        ]

        await orch.start_message(
            room["room_id"],
            text="Build cả bản Mac và Windows giúp tôi",
            sender_name="Quốc",
            all_machines=all_machines,
            is_admin=True,
            caller_owner_id="__master__",
        )
        task = orch._active_runs.get(room["room_id"])
        if task is not None:
            await task

        # Standalone machine must NEVER be called!
        called_ids = [mid for mid, _ in calls]
        assert "win-iso" not in called_ids
        assert "hub" in called_ids
        assert "win-1" in called_ids

        msgs = rt.fleet_store.list_group_messages(room["room_id"])
        # Includes: user message, skipped notice for win-iso, lead plan, mac reply, win reply, lead summary
        assert any("PC Độc lập" in m["content"] and m["sender_role"] == "system" for m in msgs)
        assert any("Kế hoạch chia việc" in m["content"] for m in msgs)
        assert any("AgentCommand-Windows.exe" in m["content"] and m["sender_machine_id"] == "win-1" for m in msgs)
        assert any("Tổng kết từ Mac mini" in m["content"] for m in msgs)

        tasks = rt.fleet_store.list_group_tasks(room["room_id"])
        assert all(t["status"] == "done" for t in tasks)
        assert rt.fleet_store.get_group_room(room["room_id"])["status"] == "idle"
    finally:
        await rt.shutdown()


def test_extract_lead_plan_and_compute_dag_waves():
    raw = """```json
    {
      "plan_summary": "Wave 1 prepare, Wave 2 build",
      "assignments": [
        {"id": "prep", "machine_id": "hub", "task": "Chuẩn bị mã nguồn", "depends_on": [], "verify_criteria": "Lint pass"},
        {"id": "win_pkg", "machine_id": "win-1", "task": "Build Setup.exe", "depends_on": ["prep"], "verify_criteria": "Có file .exe"},
        {"id": "deb_pkg", "machine_id": "ubu-1", "task": "Build .deb", "depends_on": ["prep"]}
      ]
    }
    ```"""
    parsed = extract_lead_plan(raw, {"hub", "win-1", "ubu-1"})
    assert parsed is not None
    summary, items = parsed
    assert "Wave 1" in summary
    waves = compute_dag_waves(items)
    assert len(waves) == 2
    assert [t["id"] for t in waves[0]] == ["prep"]
    assert {t["id"] for t in waves[1]} == {"win_pkg", "deb_pkg"}

    # Cycle safety: never deadlocks
    cyclic = [
        {"id": "a", "machine_id": "hub", "task": "A", "depends_on": ["b"]},
        {"id": "b", "machine_id": "win-1", "task": "B", "depends_on": ["a"]},
    ]
    c_waves = compute_dag_waves(cyclic)
    assert len(c_waves) == 1
    assert len(c_waves[0]) == 2


@pytest.mark.asyncio
async def test_group_v3_dag_waves_blackboard_agent_cards_memory_and_retry(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="grp-v3-secret",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    try:
        win_attempts = 0
        seen_prompts: dict[str, list[str]] = {"plan": [], "hub": [], "win-1": [], "synth": []}

        async def _fake_exec(machine: dict[str, Any], room_id: str, engine: str, prompt: str) -> str:
            nonlocal win_attempts
            mid = machine["machine_id"]
            if "TRƯỞNG NHÓM" in prompt and "JSON" in prompt:
                seen_prompts["plan"].append(prompt)
                return (
                    "```json\n"
                    + json.dumps(
                        {
                            "plan_summary": "Đợt 1 Mac xuất bundle, Đợt 2 Windows đóng gói Setup.exe",
                            "assignments": [
                                {
                                    "id": "t1",
                                    "machine_id": "hub",
                                    "task": "Kiểm tra code và tạo tag v2.4.0",
                                    "depends_on": [],
                                    "verify_criteria": "Tag v2.4.0 đã push",
                                },
                                {
                                    "id": "t2",
                                    "machine_id": "win-1",
                                    "task": "Biên dịch file AgentCommand-Setup.exe từ tag v2.4.0",
                                    "depends_on": ["t1"],
                                    "verify_criteria": "Xuất file .exe hợp lệ",
                                },
                            ],
                        },
                        ensure_ascii=False,
                    )
                    + "\n```"
                )
            if "báo cáo tổng kết" in prompt:
                seen_prompts["synth"].append(prompt)
                return "Đạt 2/2 tiêu chí kiểm chứng: Mac xuất tag v2.4.0, Windows build Setup.exe thành công."
            if mid == "hub":
                seen_prompts["hub"].append(prompt)
                return "ARTIFACT_TAG=v2.4.0_OK"
            if mid == "win-1":
                seen_prompts["win-1"].append(prompt)
                win_attempts += 1
                if win_attempts == 1:
                    raise RuntimeError("Transient network timeout 504")
                return "BUILT_EXE=AgentCommand-Setup-2.4.0.exe"
            return "OK"

        orch = GroupOrchestrator(rt, custom_executor=_fake_exec)
        room = rt.fleet_store.create_group_room(
            name="Swarm Build 3 OS",
            member_machine_ids=["hub", "win-1"],
            lead_machine_id="hub",
            dispatch_mode="lead_auto",
        )
        # Seed prior conversation message to verify Shared Memory injection
        rt.fleet_store.append_group_message(
            room["room_id"],
            sender_role="user",
            sender_name="Quốc",
            content="Nhớ dùng bản phát hành nhánh main v2.4.0",
        )

        all_machines = [
            {
                "machine_id": "hub",
                "name": "Mac mini",
                "os": "macOS",
                "connected": True,
                "is_hub": True,
                "capabilities": {"arch": "arm64", "engines": ["antigravity"], "tools": {"flutter": True, "pkgbuild": True}},
            },
            {
                "machine_id": "win-1",
                "name": "PC Windows 01",
                "os": "Windows",
                "connected": True,
                "capabilities": {"arch": "AMD64", "engines": ["antigravity"], "tools": {"iscc": True, "pyinstaller": True}},
            },
        ]

        await orch.start_message(
            room["room_id"],
            text="Đóng gói bản phát hành Windows từ mã nguồn mới nhất",
            sender_name="Quốc",
            all_machines=all_machines,
            is_admin=True,
            caller_owner_id="__master__",
        )
        task = orch._active_runs.get(room["room_id"])
        if task is not None:
            await task

        # 1. Agent Cards (tools + arch + engines) were injected into Lead Planner prompt
        assert seen_prompts["plan"]
        assert "iscc" in seen_prompts["plan"][0]
        assert "pkgbuild" in seen_prompts["plan"][0]
        # 2. Shared Group Memory from earlier message was injected into Lead Planner prompt
        assert "nhánh main v2.4.0" in seen_prompts["plan"][0]
        # 3. Wave 2 (win-1) received Blackboard handoff output from Wave 1 (hub)
        assert len(seen_prompts["win-1"]) == 2  # 1st failed -> auto-retried 2nd time!
        assert "ARTIFACT_TAG=v2.4.0_OK" in seen_prompts["win-1"][0]
        assert "Shared Blackboard" in seen_prompts["win-1"][0]
        assert "Lần thực thi trước gặp gián đoạn" in seen_prompts["win-1"][1]
        # 4. Final synthesis & task state are green
        assert seen_prompts["synth"]
        assert "BUILT_EXE=AgentCommand-Setup-2.4.0.exe" in seen_prompts["synth"][0]
        tasks = rt.fleet_store.list_group_tasks(room["room_id"])
        assert all(t["status"] == "done" for t in tasks)
        assert any("[Đợt 2/2]" in (t.get("assigned_prompt") or "") for t in tasks)
    finally:
        await rt.shutdown()
