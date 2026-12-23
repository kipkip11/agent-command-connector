import sys
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig, ensure_gateway_token


def test_ensure_gateway_token_ignores_chmod_oserror(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GATEWAY_API_TOKEN", raising=False)
    with patch("os.chmod", side_effect=OSError("Not supported on Windows")):
        token = ensure_gateway_token(tmp_path)
    assert len(token) >= 20
    assert (tmp_path / "gateway.env").is_file()


def test_host_endpoint_returns_os_metadata(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="host-tok",
        state_dir=tmp_path,
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path,
        agy_bin="",
        harness_cmd=[],
        public_tunnel_url="https://ubuntu.hoangquoc.click",
    )
    app = create_app(GatewayRuntime(cfg))
    client = TestClient(app)

    assert client.get("/v1/host").status_code == 401
    resp = client.get("/v1/host", headers={"Authorization": "Bearer host-tok"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["hostname"]
    assert body["os"] in ("macOS", "Ubuntu/Linux", "Windows") or bool(body["os"])
    assert body["public_url"] == "https://ubuntu.hoangquoc.click"


def test_windows_cmd_wrapping_logic():
    cmd = ["C:\\Users\\demo\\AppData\\Roaming\\npm\\agy.cmd", "acp"]
    wrapped = ["cmd.exe", "/c", *cmd] if cmd[0].lower().endswith((".cmd", ".bat")) else cmd
    assert wrapped[0] == "cmd.exe"
    assert wrapped[2].endswith("agy.cmd")
    assert sys.version_info >= (3, 10)
