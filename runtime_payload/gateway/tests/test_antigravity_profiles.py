from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.antigravity_profiles import (
    AntigravityProfileManager,
    DEFAULT_PROFILE_ID,
)
from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig


def test_profile_manager_isolation_and_customization_sync(tmp_path: Path, monkeypatch):
    real_home = tmp_path / "real_home"
    (real_home / ".gemini" / "config" / "skills").mkdir(parents=True)
    (real_home / ".gemini" / "AGENTS.md").write_text("# Global rules\n", encoding="utf-8")
    (real_home / ".gemini" / "config" / "mcp_config.json").write_text('{"mcpServers":{}}', encoding="utf-8")
    (real_home / ".gemini" / "config" / "skills.json").write_text('{"entries":[]}', encoding="utf-8")

    state_dir = tmp_path / "state"
    monkeypatch.setenv("GEMINI_API_KEY", "should-be-stripped")

    mgr = AntigravityProfileManager(state_dir=state_dir, real_home=real_home)
    assert mgr.active_profile_id == DEFAULT_PROFILE_ID
    assert len(mgr.list_profiles()) == 1

    rec = mgr.create_profile("Nick Công Ty")
    assert rec.id.startswith("agy_nick-c-ng-ty_") or rec.id.startswith("agy_")
    gem_dir = mgr.profile_gemini_dir(rec.id)
    assert (gem_dir / "AGENTS.md").read_text(encoding="utf-8") == "# Global rules\n"
    assert (gem_dir / "config" / "mcp_config.json").is_file()
    skills_cfg = json.loads((gem_dir / "config" / "skills.json").read_text(encoding="utf-8"))
    assert skills_cfg["inherits"][0]["path"].endswith("skills.json")
    assert any(e["path"].endswith("skills") for e in skills_cfg["entries"])

    overrides, removals = mgr.build_acp_env_overrides(rec.id)
    assert overrides["GEMINI_HOME"] == str(gem_dir)
    assert overrides["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert overrides["AGY_ACP_FORCE_FILE_STORAGE"] == "1"
    assert "GEMINI_API_KEY" in removals

    cli_env = mgr.build_cli_env(rec.id)
    assert "GEMINI_API_KEY" not in cli_env
    assert cli_env["HOME"] == str(mgr.profile_home_dir(rec.id))
    assert cli_env["GEMINI_HOME"] == str(gem_dir)

    mgr.set_active_profile(rec.id)
    reloaded = AntigravityProfileManager(state_dir=state_dir, real_home=real_home)
    assert reloaded.active_profile_id == rec.id
    assert len(reloaded.list_profiles()) == 2

    # Deleting active profile reverts to default cleanly
    assert reloaded.delete_profile(rec.id) is True
    assert reloaded.active_profile_id == DEFAULT_PROFILE_ID
    assert not (state_dir / "antigravity-profiles" / rec.id).exists()


def test_antigravity_profiles_api_and_remote_login_flow(tmp_path: Path):
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
gem = Path(os.environ.get("GEMINI_HOME") or (Path.home() / ".gemini"))
tok_file = gem / "antigravity-acp" / "acp_token.json"

if args[:2] == ["acp", "--login"]:
    print("Open this link in a browser to log in with Google:", flush=True)
    print("  https://accounts.google.com/o/oauth2/auth?client_id=test&state=abc123", flush=True)
    print("Then paste the authorization code:", flush=True)
    code = sys.stdin.readline().strip()
    if code != "valid-code-999":
        print("Invalid authorization code", file=sys.stderr, flush=True)
        sys.exit(1)
    tok_file.parent.mkdir(parents=True, exist_ok=True)
    tok_file.write_text(json.dumps({"email": "backup@example.com", "token": "ok"}), encoding="utf-8")
    print("Signed in successfully", flush=True)
    sys.exit(0)

if args[:2] == ["login", "--status"]:
    if tok_file.is_file():
        data = json.loads(tok_file.read_text(encoding="utf-8"))
        print(f"Signed in as {data['email']} (Google AI Pro)", flush=True)
        sys.exit(0)
    print("Error: not signed in", file=sys.stderr, flush=True)
    sys.exit(1)

if args[:1] == ["logout"]:
    tok_file.unlink(missing_ok=True)
    sys.exit(0)

if args[:2] == ["usage", "--json"]:
    print(json.dumps({"groups": [{"name": "Gemini", "buckets": [{"id": "5h", "name": "5h", "window": "5h", "remaining_fraction": 0.9}]}]}), flush=True)
    sys.exit(0)

sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    cfg = GatewayConfig(
        api_token="agy-prof-secret",
        state_dir=tmp_path / "gw_state",
        workspace_roots=[tmp_path],
        agy_bin=str(fake_agy),
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path / "hermes",
    )
    app = create_app(GatewayRuntime(cfg))
    hdr = {"Authorization": "Bearer agy-prof-secret"}

    with TestClient(app) as client:
        # 1. List default profile
        r0 = client.get("/v1/antigravity/profiles", headers=hdr)
        assert r0.status_code == 200
        assert r0.json()["active_profile_id"] == "default"
        assert len(r0.json()["profiles"]) == 1

        # 2. Create isolated second profile
        r1 = client.post("/v1/antigravity/profiles", headers=hdr, json={"name": "Nick Phụ 1"})
        assert r1.status_code == 200
        new_pid = r1.json()["profile"]["id"]
        assert new_pid != "default"

        # 3. Start remote OAuth login
        r_start = client.post(f"/v1/antigravity/profiles/{new_pid}/login/start", headers=hdr)
        assert r_start.status_code == 200
        flow_id = r_start.json()["flow_id"]
        assert r_start.json()["authorization_url"].startswith("https://accounts.google.com/o/oauth2/auth")

        # 4. Complete remote OAuth login with code
        r_done = client.post(
            f"/v1/antigravity/profiles/{new_pid}/login/complete",
            headers=hdr,
            json={"flow_id": flow_id, "code": "valid-code-999"},
        )
        assert r_done.status_code == 200, r_done.text
        assert r_done.json()["active_profile_id"] == new_pid
        profs_by_id = {p["id"]: p for p in r_done.json()["profiles"]}
        assert profs_by_id[new_pid]["signed_in"] is True
        assert profs_by_id[new_pid]["email"] == "backup@example.com"

        # 5. Switch back to default, then logout and delete custom profile
        r_act = client.post("/v1/antigravity/profiles/default/activate", headers=hdr)
        assert r_act.status_code == 200
        assert r_act.json()["active_profile_id"] == "default"

        r_out = client.post(f"/v1/antigravity/profiles/{new_pid}/logout", headers=hdr)
        assert r_out.status_code == 200
        profs_after_out = {p["id"]: p for p in r_out.json()["profiles"]}
        assert profs_after_out[new_pid]["signed_in"] is False

        r_del = client.delete(f"/v1/antigravity/profiles/{new_pid}", headers=hdr)
        assert r_del.status_code == 200
        assert len(r_del.json()["profiles"]) == 1

        # Cannot delete default profile
        r_del_def = client.delete("/v1/antigravity/profiles/default", headers=hdr)
        assert r_del_def.status_code == 400

        # 6. Login-first staged ACP flow: cancel leaves ZERO orphan profiles
        r_st_cancel = client.post("/v1/antigravity/profiles/login/start", headers=hdr)
        assert r_st_cancel.status_code == 200
        assert r_st_cancel.json()["is_staged"] is True
        assert r_st_cancel.json()["authorization_url"].startswith("https://accounts.google.com/o/oauth2/auth")
        # Profile list MUST still only have default while waiting
        assert len(client.get("/v1/antigravity/profiles", headers=hdr).json()["profiles"]) == 1
        r_cancel = client.post(
            "/v1/antigravity/profiles/login/cancel",
            headers=hdr,
            json={"flow_id": r_st_cancel.json()["flow_id"]},
        )
        assert r_cancel.status_code == 200
        assert len(client.get("/v1/antigravity/profiles", headers=hdr).json()["profiles"]) == 1

        # 7. Login-first staged ACP flow: complete succeeds -> auto-named by email -> optional rename
        r_st = client.post("/v1/antigravity/profiles/login/start", headers=hdr)
        assert r_st.status_code == 200
        st_flow = r_st.json()["flow_id"]
        r_st_done = client.post(
            "/v1/antigravity/profiles/login/complete",
            headers=hdr,
            json={"flow_id": st_flow, "code": "valid-code-999"},
        )
        assert r_st_done.status_code == 200, r_st_done.text
        staged_pid = r_st_done.json()["profile_id"]
        assert staged_pid and staged_pid != "default"
        profs_map = {p["id"]: p for p in r_st_done.json()["profiles"]}
        assert profs_map[staged_pid]["email"] == "backup@example.com"
        assert profs_map[staged_pid]["name"] == "backup@example.com"
        assert profs_map[staged_pid]["signed_in"] is True

        # Optional rename & reset back to email
        r_ren = client.patch(
            f"/v1/antigravity/profiles/{staged_pid}",
            headers=hdr,
            json={"name": "Nick Công Ty"},
        )
        assert r_ren.status_code == 200
        assert r_ren.json()["profile"]["name"] == "Nick Công Ty"

        r_reset = client.patch(
            f"/v1/antigravity/profiles/{staged_pid}",
            headers=hdr,
            json={"name": ""},
        )
        assert r_reset.status_code == 200
        assert r_reset.json()["profile"]["name"] == "backup@example.com"


def test_filter_ephemeral_proxy_workspaces(tmp_path: Path) -> None:
    import sqlite3
    from agent_gateway.adapters.antigravity import is_ephemeral_proxy_workspace

    # Ephemeral switch-google proxy & exact OS temp roots must be filtered
    assert is_ephemeral_proxy_workspace("/Users/demo/.switch-google/agy-proxy/workspace") is True
    assert is_ephemeral_proxy_workspace('["file:///Users/demo/.switch-google/agy-proxy/workspace"]') is True
    assert is_ephemeral_proxy_workspace("/Users/demo/.switch-google/agy-profiles/acc-1/workspace") is True
    assert is_ephemeral_proxy_workspace(
        '["file:///var/folders/s6/30n5v07s2bj72t42_tdm3bj00000gn/T","file:///private/var/folders/s6/30n5v07s2bj72t42_tdm3bj00000gn/T"]'
    ) is True
    assert is_ephemeral_proxy_workspace("/private/var/folders/s6/30n5v07s2bj72t42_tdm3bj00000gn/T") is True
    assert is_ephemeral_proxy_workspace("/tmp") is True
    assert is_ephemeral_proxy_workspace(r"C:\Users\demo\AppData\Local\Temp") is True

    # Real project paths and subdirs (e.g. pytest tmp_path) must remain visible
    assert is_ephemeral_proxy_workspace("/Users/demo/Development") is False
    assert is_ephemeral_proxy_workspace('["file:///Users/demo/Development/app"]') is False
    assert is_ephemeral_proxy_workspace("/private/var/folders/s6/30n5v07s2bj72t42_tdm3bj00000gn/T/pytest-of-u/test_0") is False

    # End-to-end check on GET /v1/sessions filtering
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir(parents=True)
    db = agy_home / "conversation_summaries.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT,
            title TEXT,
            preview TEXT,
            last_modified_time TEXT,
            workspace_uris TEXT,
            status TEXT,
            killed INTEGER DEFAULT 0
        )
        """
    )
    conn.executemany(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, 0)",
        [
            (
                "proxy-1",
                "Khả Năng Của Agent",
                "proxy leak",
                "2026-12-25 16:00:00+00:00",
                '["file:///var/folders/s6/30n5v07s2bj72t42_tdm3bj00000gn/T","file:///private/var/folders/s6/30n5v07s2bj72t42_tdm3bj00000gn/T"]',
                "CASCADE_RUN_STATUS_IDLE",
            ),
            (
                "proxy-2",
                "Hi",
                "proxy workspace",
                "2026-12-25 16:01:00+00:00",
                '["file:///Users/demo/.switch-google/agy-proxy/workspace"]',
                "CASCADE_RUN_STATUS_IDLE",
            ),
            (
                "real-1",
                "Real Dev Session",
                "ok",
                "2026-12-25 15:59:00+00:00",
                f'["file://{tmp_path}"]',
                "CASCADE_RUN_STATUS_IDLE",
            ),
        ],
    )
    conn.commit()
    conn.close()

    cfg = GatewayConfig(
        api_token="tok-filter",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        antigravity_home=agy_home,
        agy_bin="",
        hermes_acp_cmd=[],
        harness_cmd=[],
        hq_agent_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    hdr = {"Authorization": "Bearer tok-filter"}
    with TestClient(app) as client:
        res = client.get("/v1/sessions", headers=hdr)
        assert res.status_code == 200
        ids = [s["session_id"] for s in res.json()["sessions"]]
        assert "real-1" in ids
        assert "proxy-1" not in ids
        assert "proxy-2" not in ids

