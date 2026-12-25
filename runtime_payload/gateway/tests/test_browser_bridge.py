from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.browser_bridge import _normalize_url
from agent_gateway.config import GatewayConfig


def test_browser_bridge_url_normalization_and_status_api(tmp_path: Path):
    assert _normalize_url("example.com") == "https://example.com"
    assert _normalize_url("localhost:3000/app") == "http://localhost:3000/app"
    assert _normalize_url("https://github.com/openai") == "https://github.com/openai"
    assert "google.com/search?q=" in _normalize_url("flutter desktop cdp")

    cfg = GatewayConfig(
        api_token="browser-test-tok",
        workspace_roots=[tmp_path],
        state_dir=tmp_path / "state",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)
    # Point to an unused port so status returns cleanly without touching user's real Chrome
    rt.browser_bridge._ports = (59997,)
    app = create_app(rt)
    client = TestClient(app)

    r = client.get("/v1/browser/status", headers={"Authorization": "Bearer browser-test-tok"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["connected"] is False
    assert body["tabs"] == []

    rt.memory_hub.close()
    rt.store.close()
    rt.auth_store.close()
    rt.fleet_store.close()
