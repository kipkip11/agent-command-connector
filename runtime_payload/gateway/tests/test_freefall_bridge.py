from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from agent_gateway.freefall_bridge import (
    FreefallBridge,
    FreefallBridgeError,
    FreefallBusyError,
    normalize_freefall_tasks,
)


FAKE_FREEFALL_CLI = r'''
import json, sys, time

argv = sys.argv[1:]
if argv and argv[0] == "doctor":
    print("Freefall Doctor OK (fake)")
    sys.exit(0)

if argv and argv[0] == "run":
    is_live = "--live" in argv
    text = argv[argv.index("--text") + 1] if "--text" in argv else ""
    print(f"[  0.010] turn 1: mode={'live' if is_live else 'dry-run'} text={text}", flush=True)
    if "slow" in text:
        time.sleep(5)
    print(f'[  0.050] cmd 1.1  done "Đã xử lý: {text}"', flush=True)
    print(f"[  0.060] result: done after 1 turn(s), 1 command(s): Đã xử lý: {text}", flush=True)
    sys.exit(0)

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}
        print(json.dumps(resp), flush=True)
    elif method == "notifications/initialized":
        continue
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "freefall_observe":
            meta = {"mode": "dry-run", "label": "Finder", "seq": 1, "tasks": []}
            res = {
                "content": [
                    {"type": "text", "text": json.dumps(meta)},
                    {"type": "image", "data": "RkFLRV9KUEVH", "mimeType": "image/jpeg"},
                ]
            }
        elif name == "freefall_act":
            lines = args.get("lines") or []
            res = {"content": [{"type": "text", "text": json.dumps([f"ok:{x}" for x in lines])}]}
        elif name == "freefall_tasks":
            res = {"content": [{"type": "text", "text": json.dumps({"task_id": 9, "title": "Single MCP task", "state": "active", "notes": []})}]}
        elif name == "freefall_stop":
            res = {"content": [{"type": "text", "text": json.dumps({"stopped": True})}]}
        else:
            res = {"isError": True, "content": [{"type": "text", "text": f"unknown tool {name}"}]}
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": res}), flush=True)
'''


def test_normalize_freefall_tasks_handles_single_dict_and_list() -> None:
    single = normalize_freefall_tasks({"task_id": 1, "title": "mở word lên", "state": "done", "notes": ["OK"]})
    assert len(single) == 1
    assert single[0]["task_id"] == 1
    assert single[0]["id"] == 1
    assert single[0]["title"] == "mở word lên"
    assert single[0]["notes"] == ["OK"]

    many = normalize_freefall_tasks([
        {"task_id": 1, "title": "A", "state": "done"},
        {"id": 2, "text": "B", "state": "running", "notes": "step 1"},
    ])
    assert [t["task_id"] for t in many] == [1, 2]
    assert many[1]["notes"] == ["step 1"]


def test_freefall_bridge_uninstalled() -> None:
    async def _run() -> None:
        bridge = FreefallBridge(lambda: None)
        st = await bridge.get_status()
        assert st["ok"] is True
        assert st["installed"] is False
        assert st["active"] is False

        with pytest.raises(FreefallBridgeError):
            await bridge.observe()

        doc = await bridge.run_doctor()
        assert doc["ok"] is False
        assert doc["installed"] is False

    asyncio.run(_run())


def test_freefall_bridge_lifecycle_live_runner_and_busy(tmp_path: Path) -> None:
    fake_script = tmp_path / "fake_freefall.py"
    fake_script.write_text(FAKE_FREEFALL_CLI, encoding="utf-8")

    async def _run() -> None:
        bridge = FreefallBridge(
            lambda: (sys.executable, [str(fake_script), "mcp"]),
            state_dir=tmp_path / "state",
            freefall_toml_path=tmp_path / "freefall_config.toml",
        )
        try:
            st0 = await bridge.get_status()
            assert st0["installed"] is True
            assert st0["active"] is False
            assert st0["mode"] == "dry-run"

            # Doctor works without starting MCP
            doc = await bridge.run_doctor()
            assert doc["ok"] is True
            assert "Freefall Doctor OK" in doc["output"]

            # Observe wakes MCP and captures JPEG
            obs = await bridge.observe()
            assert obs["ok"] is True
            assert obs["app_label"] == "Finder"
            assert obs["image_base64"] == "RkFLRV9KUEVH"

            # Single-item MCP task is preserved (not dropped!)
            st_mcp = await bridge.get_status()
            assert len(st_mcp["tasks"]) == 1
            assert st_mcp["tasks"][0]["task_id"] == 9

            # Switch to real live drive mode cleanly without MCP rejection
            m = await bridge.set_mode("drive")
            assert m["ok"] is True
            assert m["mode"] == "drive"

            with pytest.raises(ValueError):
                await bridge.set_mode("invalid-mode")

            # Run task in live drive mode and verify streamed notes + completion
            r1 = await bridge.run_task(text="mở word lên", mode="drive")
            assert r1["ok"] is True
            assert r1["kind"] == "task"
            assert r1["result"]["live"] is True
            for _ in range(30):
                st = await bridge.get_status()
                if st["tasks"] and st["tasks"][-1]["state"] == "done":
                    break
                await asyncio.sleep(0.05)
            st_done = await bridge.get_status()
            assert st_done["tasks"][-1]["state"] == "done"
            assert st_done["tasks"][-1]["outcome"] == "completed"
            assert any("mở word lên" in n for n in st_done["tasks"][-1]["notes"])

            # Busy protection + replace_active override
            await bridge.run_task(text="slow task", mode="dry-run")
            with pytest.raises(FreefallBusyError):
                await bridge.run_task(text="second task", mode="dry-run", replace_active=False)

            r_rep = await bridge.run_task(text="fast replacement", mode="dry-run", replace_active=True)
            assert r_rep["ok"] is True
            assert r_rep["result"]["title"] == "fast replacement"

            # Direct act lines
            r_act = await bridge.run_task(lines=["clear"])
            assert r_act["ok"] is True
            assert r_act["result"] == ["ok:clear"]

            # Force stop terminates everything back to 0 MB idle
            s2 = await bridge.stop(force=True)
            assert s2["ok"] is True
            assert s2["active"] is False

            # Config save & sync to TOML without leaking secrets
            saved = bridge.save_config({
                "provider_source": "custom",
                "vendor": "openai-compatible",
                "base_url": "https://example.local/v1",
                "model": "vision-fast",
                "api_key": "sk-secret-never-in-toml",
                "max_turns": 8,
                "voice_locale": "vi-VN",
                "voice_auto_run": True,
                "disable_tap_on_macos": True,
            })
            assert saved["ok"] is True
            assert saved["config"]["provider_spec"] == "openai-compatible:vision-fast"
            assert saved["config"]["has_api_key"] is True
            assert "custom_api_key" not in saved["config"]
            toml_text = (tmp_path / "freefall_config.toml").read_text(encoding="utf-8")
            assert 'provider = "openai-compatible:vision-fast"' in toml_text
            assert "sk-secret-never-in-toml" not in toml_text

            # Test Vision provider runner
            t_res = await bridge.test_provider()
            assert t_res["ok"] is True
            assert t_res["provider_spec"] == "openai-compatible:vision-fast"
        finally:
            await bridge.shutdown()

    asyncio.run(_run())


def test_prune_stale_freefall_tasks(tmp_path):
    import sqlite3
    from agent_gateway.freefall_bridge import prune_stale_freefall_tasks

    db = tmp_path / "tasks.sqlite"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE tasks (id INTEGER PRIMARY KEY, text TEXT, status TEXT, created_at REAL, updated_at REAL)"
    )
    con.executemany(
        "INSERT INTO tasks (text, status, created_at, updated_at) VALUES (?, ?, 1.0, 1.0)",
        [
            ("test ping", "queued"),
            ("mở telegram", "active"),
            ("already finished", "done"),
        ],
    )
    con.commit()
    con.close()

    changed = prune_stale_freefall_tasks(db)
    assert changed == 2

    con = sqlite3.connect(str(db))
    statuses = [r[0] for r in con.execute("SELECT status FROM tasks ORDER BY id").fetchall()]
    con.close()
    assert statuses == ["done", "done", "done"]
    assert prune_stale_freefall_tasks(tmp_path / "missing.sqlite") == 0

    # Also verify real Freefall v0.4 schema where column is `updated` (not `updated_at`)
    db_v4 = tmp_path / "tasks_v4.sqlite"
    con2 = sqlite3.connect(str(db_v4))
    con2.execute(
        "CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT, status TEXT, created REAL, updated REAL)"
    )
    con2.execute("INSERT INTO tasks (title, status, created, updated) VALUES ('mở tiktok', 'queued', 1.0, 1.0)")
    con2.commit()
    con2.close()
    assert prune_stale_freefall_tasks(db_v4) == 1


def test_voice_normalizer_fast_path_and_memory(tmp_path: Path) -> None:
    from agent_gateway.freefall_bridge import is_accidental_voice_noise, normalize_voice_command

    norm1, corr1 = normalize_voice_command("Tóc đang mở đang tắt âm thanh bạn bật âm thanh lên")
    assert "TikTok" in norm1
    assert corr1

    norm2, _ = normalize_voice_command("Bởi lúc âm thanh của tóc nữa")
    assert "bật nút âm thanh" in norm2.lower()
    assert "TikTok" in norm2

    assert is_accidental_voice_noise("Đã bỏ") is True
    assert is_accidental_voice_noise("Mở TikTok lên") is False

    fake_script = tmp_path / "fake_freefall.py"
    fake_script.write_text(FAKE_FREEFALL_CLI, encoding="utf-8")

    async def fake_fp(kind: str, data: dict) -> str | None:
        if kind == "open_target":
            return f"Đã mở {data['spec']['label']} ngay lập tức."
        if kind == "audio_unmute":
            return "Đã bật âm thanh hệ thống và gửi phím M bật tiếng trình phát."
        return None

    async def _run() -> None:
        bridge = FreefallBridge(
            lambda: (sys.executable, [str(fake_script), "mcp"]),
            state_dir=tmp_path / "state",
            freefall_toml_path=tmp_path / "freefall_config.toml",
            freefall_data_dir=tmp_path / "freefall_data",
            fast_path_executor=fake_fp,
        )
        try:
            # Voice noise rejected cleanly when from_voice=True
            with pytest.raises(ValueError):
                await bridge.run_task(text="Đã bỏ", mode="drive", from_voice=True)

            # Fast-Path handles "Mở TikTok lên" instantly (< 1s, no LLM process)
            r_fp = await bridge.run_task(text="Mở tóc lên", mode="drive", from_voice=True)
            assert r_fp["ok"] is True
            assert r_fp["fast_path"] is True
            assert r_fp["normalized_text"] == "Mở TikTok lên"
            assert r_fp["result"]["state"] == "done"

            # Fast-Path handles unmute with TikTok correction
            r_aud = await bridge.run_task(
                text="Tóc đang mở đang tắt âm thanh bạn bật âm thanh lên",
                mode="drive",
                from_voice=True,
            )
            assert r_aud["ok"] is True
            assert r_aud["fast_path"] is True

            # Memory automatically learned both episodes!
            mem = bridge.get_memory()
            assert mem["counts"]["episodes"] >= 2

            # AppNotes CRUD writes valid Freefall app-notes.json
            mem2 = bridge.add_app_note("TikTok", "Bấm phím M để bật/tắt âm thanh video")
            assert mem2["counts"]["app_notes"] == 1
            assert "TikTok" in mem2["app_notes"]
            raw_notes = json.loads((tmp_path / "freefall_data" / "app-notes.json").read_text(encoding="utf-8"))
            assert raw_notes["version"] == 1
            assert raw_notes["apps"]["TikTok"] == ["Bấm phím M để bật/tắt âm thanh video"]

            mem3 = bridge.delete_app_note("TikTok", 0)
            assert mem3["counts"]["app_notes"] == 0

            ep_id = mem["episodes"][0]["id"]
            mem4 = bridge.delete_episode(ep_id)
            assert mem4["counts"]["episodes"] == mem["counts"]["episodes"] - 1
        finally:
            await bridge.shutdown()

    asyncio.run(_run())

