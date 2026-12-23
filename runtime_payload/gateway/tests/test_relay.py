from __future__ import annotations

import asyncio
import json
import socket
import threading
from pathlib import Path

import httpx
import pytest
import uvicorn
import websockets
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig, ensure_relay_machine_id
from agent_gateway.relay import RelaySpokeClient


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_ensure_relay_machine_id_is_persistent(tmp_path: Path):
    id1 = ensure_relay_machine_id(tmp_path)
    id2 = ensure_relay_machine_id(tmp_path)
    assert id1 == id2
    assert (tmp_path / "gateway.env").is_file()


def test_relay_offline_returns_503_and_rejects_bad_spoke_token(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="hub-secret",
        state_dir=tmp_path / "hub",
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path / "hermes",
    )
    app = create_app(GatewayRuntime(cfg))
    client = TestClient(app)

    assert client.get("/v1/relay/machines").status_code == 401
    res = client.get("/v1/relay/machines", headers={"Authorization": "Bearer hub-secret"})
    assert res.status_code == 200
    assert res.json()["machines"] == []

    off = client.get("/relay/m/missing-pc/health")
    assert off.status_code == 503

    with pytest.raises(Exception):
        with client.websocket_connect("/relay/connect?token=wrong"):
            pass


@pytest.mark.asyncio
async def test_relay_end_to_end_http_and_websocket(tmp_path: Path):
    hub_dir = tmp_path / "hub"
    spoke_dir = tmp_path / "spoke"
    hub_dir.mkdir()
    spoke_dir.mkdir()

    hub_cfg = GatewayConfig(
        api_token="hub-token-999",
        state_dir=hub_dir,
        workspace_roots=[hub_dir],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=hub_dir,
    )
    hub_app = create_app(GatewayRuntime(hub_cfg))

    spoke_cfg = GatewayConfig(
        api_token="spoke-token-777",
        state_dir=spoke_dir,
        workspace_roots=[spoke_dir],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=spoke_dir,
    )
    spoke_rt = GatewayRuntime(spoke_cfg)
    spoke_app = create_app(spoke_rt)

    port = _free_port()
    config = uvicorn.Config(hub_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(40):
        try:
            async with httpx.AsyncClient() as c:
                r = await c.get(f"http://127.0.0.1:{port}/health")
                if r.status_code == 200:
                    break
        except Exception:
            await asyncio.sleep(0.05)

    # Build a spoke client reusing app's internal ASGI routing + stream bus
    async def _spoke_ws(path, query_str, headers, accept_cb, reject_cb, send_text_cb, inbound_q):
        from urllib.parse import parse_qs
        from fastapi import WebSocketDisconnect
        from agent_gateway.app import _run_session_ws_stream

        session_id = path[len("/ws/sessions/"):].strip("/")
        params = parse_qs(query_str)
        after_seq = int((params.get("after_seq") or ["0"])[0])
        auth_h = headers.get("authorization") or ""
        candidate = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else (params.get("token") or [""])[0]

        async def _recv():
            item = await inbound_q.get()
            if item == "__RELAY_CLOSE__":
                raise WebSocketDisconnect(code=1000)
            return item

        await _run_session_ws_stream(
            spoke_rt,
            session_id=session_id,
            after_seq=after_seq,
            candidate_token=candidate,
            accept_cb=accept_cb,
            reject_cb=reject_cb,
            send_text_cb=send_text_cb,
            recv_text_cb=_recv,
        )

    spoke = RelaySpokeClient(
        hub_url=f"http://127.0.0.1:{port}",
        hub_token="hub-token-999",
        machine_id="win-test-1",
        machine_name="Windows Test PC",
        app=spoke_app,
        ws_handler=_spoke_ws,
    )
    spoke.start()

    try:
        async with httpx.AsyncClient() as c:
            machines = []
            for _ in range(40):
                mr = await c.get(
                    f"http://127.0.0.1:{port}/v1/relay/machines",
                    headers={"Authorization": "Bearer hub-token-999"},
                )
                machines = mr.json().get("machines", [])
                if machines:
                    break
                await asyncio.sleep(0.05)

            assert len(machines) == 1
            assert machines[0]["machine_id"] == "win-test-1"
            assert machines[0]["relay_path"] == "/relay/m/win-test-1"

            # Health proxy works unauthenticated
            hr = await c.get(f"http://127.0.0.1:{port}/relay/m/win-test-1/health")
            assert hr.status_code == 200
            assert hr.json()["ok"] is True

            # Spoke enforces its own token through the relay
            unauth = await c.get(f"http://127.0.0.1:{port}/relay/m/win-test-1/v1/host")
            assert unauth.status_code == 401

            host_res = await c.get(
                f"http://127.0.0.1:{port}/relay/m/win-test-1/v1/host",
                headers={"Authorization": "Bearer spoke-token-777"},
            )
            assert host_res.status_code == 200
            assert host_res.json()["hostname"]

        # WebSocket session stream proxying
        await spoke_rt.bus.publish("sess-relay-1", "hermes", "assistant.delta", {"text": "Hello from Windows"})
        ws_uri = f"ws://127.0.0.1:{port}/relay/m/win-test-1/ws/sessions/sess-relay-1?after_seq=0&token=spoke-token-777"
        async with websockets.connect(ws_uri) as client_ws:
            first_raw = await asyncio.wait_for(client_ws.recv(), timeout=5.0)
            first_ev = json.loads(first_raw)
            assert first_ev["type"] == "assistant.delta"
            assert first_ev["data"]["text"] == "Hello from Windows"

            await client_ws.send(json.dumps({"type": "ping"}))
            pong_raw = await asyncio.wait_for(client_ws.recv(), timeout=5.0)
            assert json.loads(pong_raw)["type"] == "pong"
    finally:
        await spoke.stop()
        await spoke_rt.shutdown()
        server.should_exit = True
        thread.join(timeout=3.0)


def test_pairing_qr_generates_valid_svg_html(tmp_path: Path, monkeypatch):
    import sys
    scripts_dir = str(Path(__file__).resolve().parents[2] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import print_pairing_qr

    state_dir = tmp_path / "state"
    monkeypatch.setenv("AGENT_COMMAND_STATE_DIR", str(state_dir))
    monkeypatch.setenv("GATEWAY_API_TOKEN", "qr-test-tok")
    monkeypatch.setenv("RELAY_HUB_URL", "https://agent.hoangquoc.click")
    monkeypatch.setenv("RELAY_MACHINE_ID", "win-qr-1")
    monkeypatch.setattr(sys, "argv", ["print_pairing_qr.py"])

    print_pairing_qr.main()
    html_file = state_dir / "pairing_qr.html"
    assert html_file.is_file()
    content = html_file.read_text(encoding="utf-8")
    assert "<svg" in content
    assert "https://agent.hoangquoc.click/relay/m/win-qr-1" in content


def test_rename_host_and_relay_machine_aliases_persist(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "hub_state"
    state_dir.mkdir()
    monkeypatch.setenv("AGENT_COMMAND_STATE_DIR", str(state_dir))
    monkeypatch.setenv("GATEWAY_API_TOKEN", "rename-secret")

    cfg = GatewayConfig.from_env()
    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer rename-secret"}

    # 1. Rename Hub host display name & verify persistence across reload
    r_host = client.put("/v1/host/name", headers=hdr, json={"name": "Mac mini Nhà"})
    assert r_host.status_code == 200
    assert r_host.json()["display_name"] == "Mac mini Nhà"

    info = client.get("/v1/host", headers=hdr)
    assert info.status_code == 200
    assert info.json()["display_name"] == "Mac mini Nhà"

    reloaded = GatewayConfig.from_env()
    assert reloaded.host_display_name == "Mac mini Nhà"

    # Reset Hub host name
    r_reset = client.put("/v1/host/name", headers=hdr, json={"name": ""})
    assert r_reset.status_code == 200
    assert r_reset.json()["display_name"] == ""

    # 2. Rename relay machine alias (even before spoke connects) & persist in machine_names.json
    r_alias = client.put(
        "/v1/relay/machines/desktop-a1b2/name",
        headers=hdr,
        json={"name": "PC Văn phòng Tầng 2"},
    )
    assert r_alias.status_code == 200
    assert r_alias.json()["machine"]["name"] == "PC Văn phòng Tầng 2"
    assert r_alias.json()["machine"]["is_custom_name"] is True
    assert (state_dir / "machine_names.json").is_file()

    # 3. Reload RelayHubRegistry from same state_dir & verify alias survives restart
    from agent_gateway.relay import RelayHubRegistry, _RelayMachineConn

    reg = RelayHubRegistry(state_dir=state_dir)
    assert reg.get_machine_alias("desktop-a1b2") == "PC Văn phòng Tầng 2"

    # Simulate two connected spokes with the exact same original hostname/name
    class _DummyWs:
        pass

    reg._machines["desktop-a1b2"] = _RelayMachineConn(
        machine_id="desktop-a1b2",
        name="DESKTOP-PC",
        os="Windows",
        hostname="DESKTOP-PC",
        arch="AMD64",
        version="1.4.0",
        websocket=_DummyWs(),  # type: ignore[arg-type]
    )
    reg._machines["desktop-c3d4"] = _RelayMachineConn(
        machine_id="desktop-c3d4",
        name="DESKTOP-PC",
        os="Windows",
        hostname="DESKTOP-PC",
        arch="AMD64",
        version="1.4.0",
        websocket=_DummyWs(),  # type: ignore[arg-type]
    )

    listed = {m["machine_id"]: m for m in reg.list_machines()}
    assert listed["desktop-a1b2"]["name"] == "PC Văn phòng Tầng 2"
    assert listed["desktop-a1b2"]["original_name"] == "DESKTOP-PC"
    assert listed["desktop-a1b2"]["is_custom_name"] is True
    assert listed["desktop-c3d4"]["name"] == "DESKTOP-PC"
    assert listed["desktop-c3d4"]["is_custom_name"] is False

    # Clear alias reverts to original_name
    cleared = reg.set_machine_alias("desktop-a1b2", "")
    assert cleared["name"] == "DESKTOP-PC"
    assert cleared["is_custom_name"] is False


def test_windows_installer_includes_silent_pythonw_watchdog_and_unlimited_task():
    root = Path(__file__).resolve().parents[2] / "scripts"
    ps1 = (root / "install_windows.ps1").read_text(encoding="utf-8")
    pyw = (root / "gateway_watchdog.pyw").read_text(encoding="utf-8")
    assert "pythonw.exe" in ps1
    assert "gateway_watchdog.pyw" in ps1
    assert "ExecutionTimeLimit (New-TimeSpan -Seconds 0)" in ps1
    assert "-RestartCount 999" in ps1
    assert "CREATE_NO_WINDOW = 0x08000000" in pyw
    assert "/v1/updates/latest" in pyw
    assert "rolling back" in pyw



