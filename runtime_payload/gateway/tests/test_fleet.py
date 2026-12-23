from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.fleet_store import FleetStore


def test_fleet_store_modes_standalone_group_and_mesh(tmp_path: Path):
    store = FleetStore(tmp_path / "fleet.db")
    try:
        # Default mode is mesh -> collaboration allowed
        ok, reason = store.can_collaborate("hub", "win-1", is_admin=True)
        assert ok is True
        assert reason == "mesh"

        # Standalone blocks both incoming and outgoing
        store.upsert_policy("win-iso", collab_mode="standalone")
        ok_iso, msg_iso = store.can_collaborate("hub", "win-iso", is_admin=True)
        assert ok_iso is False
        assert "Độc lập" in msg_iso

        # Group mode isolates machines unless they share a cluster or explicit peer pairing
        store.upsert_policy("mac-a", collab_mode="group")
        store.upsert_policy("win-b", collab_mode="group")
        store.upsert_policy("win-c", collab_mode="group")

        ok_before, _ = store.can_collaborate("mac-a", "win-b", is_admin=True)
        assert ok_before is False

        cls = store.create_cluster(
            name="Cụm Build App",
            member_machine_ids=["mac-a", "win-b"],
            owner_user_id="__master__",
        )
        ok_same, reason_same = store.can_collaborate("mac-a", "win-b", is_admin=True)
        assert ok_same is True
        assert reason_same == "cluster:Cụm Build App"

        # Machine outside the cluster remains strictly isolated
        ok_other, _ = store.can_collaborate("mac-a", "win-c", is_admin=True)
        assert ok_other is False

        # Smart target resolver picks preferred/cluster machine and reports blocked ones
        candidates = [
            {"machine_id": "win-iso", "name": "PC Isolated", "os": "Windows", "connected": True},
            {"machine_id": "win-c", "name": "PC Other", "os": "Windows", "connected": True},
            {"machine_id": "win-b", "name": "PC Build B", "os": "Windows", "connected": True},
        ]
        resolved = store.resolve_target("mac-a", candidates=candidates, target_os="windows", is_admin=True)
        assert resolved["ok"] is True
        assert resolved["selected"]["machine_id"] == "win-b"
        assert len(resolved["blocked"]) == 2

        # Deleting cluster re-isolates mac-a & win-b
        assert store.delete_cluster(cls["cluster_id"]) is True
        ok_after_del, _ = store.can_collaborate("mac-a", "win-b", is_admin=True)
        assert ok_after_del is False

        # Unified AI Group Room automatically authorizes collaboration for machines in 'group' mode
        grp = store.create_group_room(
            name="Nhóm Build Mac + Win",
            member_machine_ids=["mac-a", "win-b"],
            lead_machine_id="mac-a",
            owner_user_id="__master__",
        )
        ok_grp, reason_grp = store.can_collaborate("mac-a", "win-b", is_admin=True)
        assert ok_grp is True
        assert reason_grp == "group:Nhóm Build Mac + Win"

        resolved_grp = store.resolve_target("mac-a", candidates=candidates, target_os="windows", is_admin=True)
        assert resolved_grp["ok"] is True
        assert resolved_grp["selected"]["machine_id"] == "win-b"
        assert resolved_grp["selected"]["match_reason"] == "group:Nhóm Build Mac + Win"

        # Standalone machine remains strictly blocked even if added to a group
        ok_iso_grp, _ = store.can_collaborate("mac-a", "win-iso", is_admin=True)
        assert ok_iso_grp is False

        assert store.delete_group_room(grp["room_id"]) is True
        ok_after_grp_del, _ = store.can_collaborate("mac-a", "win-b", is_admin=True)
        assert ok_after_grp_del is False
    finally:
        store.close()


def test_fleet_http_api_cluster_crud_and_spoke_to_hub_policy(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGENT_BUILD_ROOT", str(tmp_path / "AgentBuilds"))
    cfg = GatewayConfig(
        api_token="hub-master-secret",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    admin_headers = {"Authorization": "Bearer hub-master-secret"}

    with TestClient(app) as client:
        # Register admin user and enroll a Windows spoke device
        reg_admin = client.post(
            "/v1/auth/register",
            json={"username": "boss", "password": "Password123!", "display_name": "Boss"},
        )
        assert reg_admin.status_code == 200
        boss_tok = reg_admin.json()["token"]
        boss_headers = {"Authorization": f"Bearer {boss_tok}"}

        enrolled = client.post(
            "/v1/auth/device-enroll",
            json={
                "username": "boss",
                "password": "Password123!",
                "machine_id": "win-build-1",
                "machine_name": "PC Build 01",
                "os": "Windows",
            },
        )
        assert enrolled.status_code == 200
        enrolled_json = enrolled.json()
        spoke_dev_tok = enrolled_json.get("device_token") or enrolled_json.get("relay_hub_token") or (enrolled_json.get("device") or {}).get("device_token")
        assert spoke_dev_tok
        spoke_headers = {"Authorization": f"Bearer {spoke_dev_tok}"}

        # Fleet overview lists Hub + enrolled Windows device
        ov = client.get("/v1/fleet/overview", headers=boss_headers)
        assert ov.status_code == 200
        mids = [m["machine_id"] for m in ov.json()["machines"]]
        assert "hub" in mids
        assert "win-build-1" in mids

        # Put Hub into standalone -> Spoke calling /v1/remote/capabilities on Hub MUST be blocked (403)
        p_iso = client.put(
            "/v1/fleet/machines/hub/policy",
            headers=boss_headers,
            json={"collab_mode": "standalone"},
        )
        assert p_iso.status_code == 200
        assert client.get("/v1/remote/capabilities", headers=spoke_headers).status_code == 403

        # Switch Hub & win-build-1 to 'group' and place them in a shared cluster -> Spoke CAN access Hub!
        client.put("/v1/fleet/machines/hub/policy", headers=boss_headers, json={"collab_mode": "group"})
        client.put("/v1/fleet/machines/win-build-1/policy", headers=boss_headers, json={"collab_mode": "group"})
        assert client.get("/v1/remote/capabilities", headers=spoke_headers).status_code == 403

        c_res = client.post(
            "/v1/fleet/clusters",
            headers=boss_headers,
            json={"name": "Dev Build", "member_machine_ids": ["hub", "win-build-1"]},
        )
        assert c_res.status_code == 200
        assert client.get("/v1/remote/capabilities", headers=spoke_headers).status_code == 200

        # Audit log captured the blocked attempts
        logs = client.get("/v1/fleet/logs", headers=admin_headers)
        assert logs.status_code == 200
        assert any(l["status"] == "blocked" for l in logs.json()["logs"])
