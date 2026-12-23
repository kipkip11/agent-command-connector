from __future__ import annotations

import asyncio
import json
import socket
import threading
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.relay import RelaySpokeClient


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_app(tmp_path: Path, token: str = "master-secret-123"):
    cfg = GatewayConfig(
        api_token=token,
        state_dir=tmp_path,
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path / "hermes",
    )
    return create_app(GatewayRuntime(cfg))


def test_user_registration_login_admin_and_cross_device_sync(tmp_path: Path):
    app = _make_app(tmp_path)
    client = TestClient(app)

    # Initial status reports needs_setup=True
    st0 = client.get("/v1/auth/status").json()
    assert st0["needs_setup"] is True
    assert st0["allow_self_register"] is True

    # First registered user automatically becomes admin
    reg_admin = client.post(
        "/v1/auth/register",
        json={
            "username": "quocadmin",
            "password": "Password123!",
            "display_name": "Hoang Quoc",
            "device_name": "MacBook",
            "platform": "macos",
        },
    )
    assert reg_admin.status_code == 200
    admin_tok = reg_admin.json()["token"]
    assert admin_tok.startswith("usr_")
    assert reg_admin.json()["user"]["role"] == "admin"

    # Second registered user becomes normal 'user'
    reg_alice = client.post(
        "/v1/auth/register",
        json={
            "username": "alice",
            "password": "AlicePass99",
            "display_name": "Alice Dev",
            "device_name": "iPhone",
            "platform": "ios",
        },
    )
    assert reg_alice.status_code == 200
    alice_tok = reg_alice.json()["token"]
    assert reg_alice.json()["user"]["role"] == "user"

    # Normal user cannot call admin endpoints or mutate Hub-local host
    assert client.get("/v1/admin/users", headers={"Authorization": f"Bearer {alice_tok}"}).status_code == 403
    assert client.put(
        "/v1/host/name",
        headers={"Authorization": f"Bearer {alice_tok}"},
        json={"name": "Hijack"},
    ).status_code == 403

    # Admin can toggle self-registration off
    toggle = client.put(
        "/v1/admin/auth-settings",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"allow_self_register": False},
    )
    assert toggle.status_code == 200
    assert toggle.json()["allow_self_register"] is False

    # Self-register now blocked for anonymous callers
    blocked = client.post(
        "/v1/auth/register",
        json={"username": "bob", "password": "BobPassword1"},
    )
    assert blocked.status_code == 403

    # Admin can still create 'bob'
    created = client.post(
        "/v1/admin/users",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"username": "bob", "password": "BobPassword1", "display_name": "Bob", "role": "user"},
    )
    assert created.status_code == 200
    assert len(created.json()["users"]) == 3

    # Alice saves cross-device sync profile on iPhone -> reads back on Windows PC login
    put_sync = client.put(
        "/v1/sync/profile",
        headers={"Authorization": f"Bearer {alice_tok}"},
        json={
            "selected_engine": "hermes",
            "tts_voice_id": "vieneu:Ngọc Huyền",
            "theme_mode": "dark",
            "host_aliases": {"alice-pc": "Laptop Văn Phòng"},
        },
    )
    assert put_sync.status_code == 200

    win_login = client.post(
        "/v1/auth/login",
        json={"username": "alice", "password": "AlicePass99", "device_name": "PC", "platform": "windows"},
    )
    assert win_login.status_code == 200
    prefs = win_login.json()["sync_profile"]["preferences"]
    assert prefs["selected_engine"] == "hermes"
    assert prefs["tts_voice_id"] == "vieneu:Ngọc Huyền"
    assert prefs["host_aliases"]["alice-pc"] == "Laptop Văn Phòng"


@pytest.mark.asyncio
async def test_per_user_device_enroll_and_tenant_relay_isolation(tmp_path: Path):
    hub_dir = tmp_path / "hub"
    spoke_dir = tmp_path / "spoke"
    hub_dir.mkdir()
    spoke_dir.mkdir()

    hub_app = _make_app(hub_dir, token="hub-master-tok")

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(hub_app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(40):
        try:
            async with httpx.AsyncClient() as c:
                if (await c.get(f"http://127.0.0.1:{port}/health")).status_code == 200:
                    break
        except Exception:
            await asyncio.sleep(0.05)

    async with httpx.AsyncClient() as c:
        # Register admin, alice, bob
        r_admin = await c.post(f"http://127.0.0.1:{port}/v1/auth/register", json={"username": "admin1", "password": "Password1"})
        admin_tok = r_admin.json()["token"]

        r_alice = await c.post(f"http://127.0.0.1:{port}/v1/auth/register", json={"username": "alice", "password": "Password1"})
        alice_tok = r_alice.json()["token"]

        r_bob = await c.post(f"http://127.0.0.1:{port}/v1/auth/register", json={"username": "bob", "password": "Password1"})
        bob_tok = r_bob.json()["token"]

        # Alice runs 1-Click Installer and enrolls her Windows PC
        enroll = await c.post(
            f"http://127.0.0.1:{port}/v1/auth/device-enroll",
            json={
                "username": "alice",
                "password": "Password1",
                "machine_id": "alice-win-pc",
                "machine_name": "PC Của Alice",
                "os": "Windows",
                "hostname": "ALICE-PC",
                "arch": "AMD64",
            },
        )
        assert enroll.status_code == 200
        dev = enroll.json()["device"]
        dev_token = dev["device_token"]
        assert dev_token.startswith("dev_")
        assert dev["machine_id"] == "alice-win-pc"

        # Spoke runs with its dedicated device_token as BOTH RELAY_HUB_TOKEN & GATEWAY_API_TOKEN
        spoke_cfg = GatewayConfig(
            api_token=dev_token,
            state_dir=spoke_dir,
            workspace_roots=[spoke_dir],
            hermes_base_url="http://127.0.0.1:19999",
            hermes_home=spoke_dir,
        )
        spoke_app = create_app(GatewayRuntime(spoke_cfg))

        async def _noop_ws(*args, **kwargs):
            pass

        spoke = RelaySpokeClient(
            hub_url=f"http://127.0.0.1:{port}",
            hub_token=dev_token,
            machine_id="alice-win-pc",
            machine_name="PC Của Alice",
            app=spoke_app,
            ws_handler=_noop_ws,
        )
        spoke.start()

        try:
            # Wait for Alice's PC to appear online
            alice_machines = []
            for _ in range(40):
                mr = await c.get(
                    f"http://127.0.0.1:{port}/v1/relay/machines",
                    headers={"Authorization": f"Bearer {alice_tok}"},
                )
                alice_machines = mr.json().get("machines", [])
                if alice_machines and alice_machines[0].get("connected"):
                    break
                await asyncio.sleep(0.05)

            assert len(alice_machines) == 1
            assert alice_machines[0]["machine_id"] == "alice-win-pc"
            assert alice_machines[0]["owner_username"] == "alice"

            # Bob sees 0 machines (strict per-user isolation!)
            bob_machines = (
                await c.get(
                    f"http://127.0.0.1:{port}/v1/relay/machines",
                    headers={"Authorization": f"Bearer {bob_tok}"},
                )
            ).json()["machines"]
            assert bob_machines == []

            # Alice accesses her own machine seamlessly using her User Session Token (Hub injects dev_token!)
            alice_host = await c.get(
                f"http://127.0.0.1:{port}/relay/m/alice-win-pc/v1/host",
                headers={"Authorization": f"Bearer {alice_tok}"},
            )
            assert alice_host.status_code == 200

            # Bob is BLOCKED (403 Forbidden) from accessing Alice's machine!
            bob_attack = await c.get(
                f"http://127.0.0.1:{port}/relay/m/alice-win-pc/v1/host",
                headers={"Authorization": f"Bearer {bob_tok}"},
            )
            assert bob_attack.status_code == 403

            # Admin can see Alice's machine in fleet view
            admin_machines = (
                await c.get(
                    f"http://127.0.0.1:{port}/v1/relay/machines",
                    headers={"Authorization": f"Bearer {admin_tok}"},
                )
            ).json()["machines"]
            assert any(m["machine_id"] == "alice-win-pc" for m in admin_machines)
        finally:
            await spoke.stop()
            server.should_exit = True
            thread.join(timeout=3)
