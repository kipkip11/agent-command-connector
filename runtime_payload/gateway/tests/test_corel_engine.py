from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.corel_engine import (
    CorelDrawEngine,
    build_icon_svg,
    build_qr_svg,
    parse_cmyk,
    parse_hex_rgb,
    resolve_page_size_mm,
    sanitize_filename,
    sanitize_text_for_font,
    top_left_to_corel_bottom,
)


def test_geometry_and_color_helpers() -> None:
    assert parse_hex_rgb("#0F172A") == (15, 23, 42)
    assert parse_hex_rgb("fff") == (255, 255, 255)
    assert parse_hex_rgb("xyz") is None
    assert parse_cmyk([100, 60, 0, 20]) == (100, 60, 0, 20)
    assert parse_cmyk([120, -5, 50, 0]) == (100, 0, 50, 0)
    assert parse_cmyk([1, 2]) is None

    w, h, bleed = resolve_page_size_mm({"preset": "namecard", "bleed_mm": 3})
    assert (w, h, bleed) == (90.0, 55.0, 3.0)
    assert top_left_to_corel_bottom(55.0, 10.0, 15.0) == 30.0
    assert sanitize_filename("Name Card HQ / 2027!") == "Name_Card_HQ_2027"

    icon = build_icon_svg("globe", color_hex="#E2B857")
    assert icon is not None and "<svg" in icon and "#E2B857" in icon
    assert build_icon_svg("nonexistent") is None

    qr_svg = build_qr_svg("https://hoangquoc.click", fill_hex="#0B1324")
    assert "<svg" in qr_svg and "<rect" in qr_svg and "#0B1324" in qr_svg and 'width="1.05"' in qr_svg
    assert sanitize_text_for_font("09:00 – 17:00 · HCM", "UTM Avo") == "09:00 - 17:00 | HCM"
    assert sanitize_text_for_font("09:00 – 17:00 · HCM", "Inter") == "09:00 – 17:00 · HCM"


def test_auto_routes_to_online_windows_machine_on_non_windows(tmp_path: Path, monkeypatch) -> None:
    called: list[tuple[str, str, str]] = []

    eng = CorelDrawEngine(
        state_dir=tmp_path,
        gateway_port=8765,
        api_token="tok_test",
        relay_machines_provider=lambda: [
            {"machine_id": "mac-mini", "os": "macOS", "online": True},
            {"machine_id": "win-off", "os": "Windows", "online": False},
            {"machine_id": "admin-pc-d102", "os": "Windows (AMD64)", "online": True},
        ],
    )
    monkeypatch.setattr(eng, "_is_windows", lambda: False)

    def _fake_proxy(*, machine_id: str, method: str, subpath: str, payload=None, timeout=90.0):
        called.append((machine_id, method, subpath))
        return {"ok": True, "routed_machine": machine_id, "installed": True}

    monkeypatch.setattr(eng, "_proxy_to_spoke", _fake_proxy)
    res = eng.status()
    assert res["ok"] is True
    assert res["routed_machine"] == "admin-pc-d102"
    assert called == [("admin-pc-d102", "GET", "v1/studio/corel/status")]


def test_mcp_rpc_and_sync_to_all_agents(tmp_path: Path, monkeypatch) -> None:
    eng = CorelDrawEngine(
        state_dir=tmp_path / "state",
        gateway_port=8765,
        api_token="secret_tok_123",
    )
    # 1. MCP initialize & tools/list
    init_res = asyncio.run(eng.handle_mcp_rpc_async({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
    assert init_res["result"]["serverInfo"]["name"] == "hq-studio-corel"

    list_res = asyncio.run(eng.handle_mcp_rpc_async({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
    names = {t["name"] for t in list_res["result"]["tools"]}
    assert {
        "corel_status",
        "corel_list_fonts",
        "corel_inspect",
        "corel_create_design",
        "corel_import_html",
        "corel_import_svg",
        "corel_export",
        "corel_freefall_control",
        "vector_status",
        "vector_detect_objects",
        "vector_extract_object",
    }.issubset(names)

    # 2. Sync MCP into HQ Agent, Hermes, Antigravity, DeepSeek Harness
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    dsh_home = tmp_path / "dsh"
    gem_cfg = tmp_path / "gemini_cfg"
    hq_cfg = tmp_path / "state" / "hq_agent.json"
    hq_cfg.parent.mkdir(parents=True, exist_ok=True)
    hq_cfg.write_text(json.dumps({"mcp_servers": [{"id": "existing-mcp", "url": "http://x"}]}), encoding="utf-8")

    sync = eng.sync_corel_mcp_to_all_agents(
        hermes_home=hermes_home,
        dsh_home=dsh_home,
        gemini_config_dir=gem_cfg,
    )
    assert sync["ok"] is True
    assert sync["results"]["hq"]["ok"] is True
    assert sync["results"]["hermes"]["ok"] is True
    assert sync["results"]["antigravity"]["ok"] is True
    assert sync["results"]["harness"]["ok"] is True

    hq_after = json.loads(hq_cfg.read_text(encoding="utf-8"))
    ids = [s["id"] for s in hq_after["mcp_servers"]]
    assert "existing-mcp" in ids and "hq-studio-corel" in ids

    agy_after = json.loads((gem_cfg / "mcp_config.json").read_text(encoding="utf-8"))
    assert agy_after["mcpServers"]["hq-studio-corel"]["serverUrl"] == "http://127.0.0.1:8765/v1/mcp/corel"


def test_corel_fastapi_endpoints_registered(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        api_token="test-token-corel",
        state_dir=tmp_path / "state",
        antigravity_home=tmp_path / "agy",
        hermes_home=tmp_path / "hermes",
        dsh_home=tmp_path / "dsh",
        workspace_roots=[tmp_path],
    )
    app = create_app(GatewayRuntime(cfg))
    client = TestClient(app)
    hdrs = {"Authorization": "Bearer test-token-corel"}

    r_list = client.post("/v1/mcp/corel", headers=hdrs, json={"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    assert r_list.status_code == 200
    assert len(r_list.json()["result"]["tools"]) == 11

    r_status = client.get("/v1/studio/corel/status", headers=hdrs)
    assert r_status.status_code == 200
    assert "ok" in r_status.json()
