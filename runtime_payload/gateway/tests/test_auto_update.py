from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.update_broker import is_newer_version, parse_semver


def test_semver_comparison():
    assert parse_semver("2.3.0") == (2, 3, 0)
    assert parse_semver("v1.7.0+10") == (1, 7, 0)
    assert is_newer_version("2.3.0", "2.2.1") is True
    assert is_newer_version("1.7.0", "1.7.0") is False
    assert is_newer_version("1.6.1", "1.7.0") is False


def test_updates_broker_endpoints_require_auth_and_allow_users_and_devices(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="hub-master-sec",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    rt = GatewayRuntime(cfg)

    class _FakeBroker:
        async def fetch_latest_manifest(self, *, force: bool = False) -> dict[str, Any]:
            return {
                "ok": True,
                "portal_url": "https://update.hoangquoc.click",
                "gateway": {
                    "available": True,
                    "version": "2.3.0",
                    "sha256": "abc123",
                    "download_path": "/v1/updates/download/gateway",
                },
                "desktop_macos": {
                    "available": True,
                    "version": "1.7.0",
                    "sha256": "def456",
                    "download_path": "/v1/updates/download/macos",
                },
                "desktop_windows": {
                    "available": True,
                    "version": "1.7.0",
                    "sha256": "ghi789",
                    "download_path": "/v1/updates/download/windows",
                },
                "ios": {
                    "available": True,
                    "version": "4.30.0",
                    "build_number": "103",
                    "ota_install_url": "itms-services://?action=download-manifest&url=https%3A%2F%2Fupdate.hoangquoc.click%2Fota%2F1%2Fmanifest.plist",
                },
            }

        async def open_download_stream(
            self, target: str
        ) -> tuple[dict[str, str], AsyncIterator[bytes]]:
            if target not in ("gateway", "macos", "windows"):
                raise ValueError("Invalid target")

            async def _gen() -> AsyncIterator[bytes]:
                yield b"fake-update-binary-bytes"

            return {
                "content-type": "application/octet-stream",
                "content-disposition": f'attachment; filename="{target}.bin"',
            }, _gen()

    rt.update_broker = _FakeBroker()  # type: ignore[assignment]
    app = create_app(rt)

    with TestClient(app) as client:
        # Unauthenticated must be blocked (401)
        assert client.get("/v1/updates/latest").status_code == 401
        assert client.get("/v1/updates/download/gateway").status_code == 401

        # Master admin succeeds
        admin_hdr = {"Authorization": "Bearer hub-master-sec"}
        r = client.get("/v1/updates/latest", headers=admin_hdr)
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["gateway"]["version"] == "2.3.0"
        assert body["ios"]["build_number"] == "103"

        # Enrolled spoke device (`dev_` token) can check & download Gateway updates!
        u = rt.auth_store.create_user(username="alice", password="Password123!", display_name="Alice")
        dev = rt.auth_store.enroll_device(
            owner_user_id=u["user_id"],
            machine_id="alice-pc-1234",
            display_name="Laptop Alice",
            os_label="Windows",
            hostname="ALICE-PC",
            arch="AMD64",
        )
        dev_hdr = {"Authorization": f"Bearer {dev['device_token']}"}
        r_dev = client.get("/v1/updates/latest", headers=dev_hdr)
        assert r_dev.status_code == 200
        dl = client.get("/v1/updates/download/gateway", headers=dev_hdr)
        assert dl.status_code == 200
        assert dl.content == b"fake-update-binary-bytes"

        # Invalid target -> 400
        assert client.get("/v1/updates/download/invalid", headers=dev_hdr).status_code == 400


def test_watchdog_zip_slip_guard_blocks_traversal(tmp_path: Path):
    import importlib.machinery
    import importlib.util

    pyw_path = Path(__file__).resolve().parents[2] / "scripts" / "gateway_watchdog.pyw"
    loader = importlib.machinery.SourceFileLoader("gw_watchdog_mod", str(pyw_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)

    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")

    dest = tmp_path / "extract"
    dest.mkdir()
    try:
        mod._safe_extract_zip(bad_zip, dest)
        assert False, "Expected Zip-Slip traversal to raise RuntimeError"
    except RuntimeError as exc:
        assert "unsafe zip entry" in str(exc).lower()

    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("pkg/gateway/__init__.py", "__version__ = '2.3.0'\n")
        zf.writestr("pkg/VERSION", "2.3.0\n")

    root = mod._safe_extract_zip(good_zip, tmp_path / "good_out")
    assert (root / "gateway" / "__init__.py").is_file()
    assert mod._sha256_file(good_zip) == hashlib.sha256(good_zip.read_bytes()).hexdigest()

    # Verify _sync_hq_agent_binary replaces existing binary cleanly (fresh inode on macOS/Linux)
    import os
    import platform as _plat

    pkg_root = tmp_path / "pkg_bin"
    (pkg_root / "bin").mkdir(parents=True)
    bin_name = (
        "hq-agent.exe"
        if os.name == "nt"
        else ("hq-agent-macos-arm64" if _plat.system().lower() == "darwin" else "hq-agent-linux-x64")
    )
    (pkg_root / "bin" / bin_name).write_bytes(b"NEW_HQ_AGENT_3_1_0")
    st_dir = tmp_path / "st"
    (st_dir / "bin").mkdir(parents=True)
    dst_name = "hq-agent.exe" if os.name == "nt" else "hq-agent"
    old_dst = st_dir / "bin" / dst_name
    old_dst.write_bytes(b"OLD_HQ_AGENT")
    assert mod._sync_hq_agent_binary(pkg_root, st_dir, tmp_path / "gw.log") is True
    assert old_dst.read_bytes() == b"NEW_HQ_AGENT_3_1_0"


def test_antigravity_start_login_parses_ansi_chunked_url_without_newline(tmp_path: Path) -> None:
    import asyncio
    import stat
    import sys

    from agent_gateway.antigravity_profiles import (
        AntigravityProfileManager,
        AntigravityRemoteLoginManager,
    )

    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "sys.stdout.write('\\x1b[32mOpen: https://accounts.google.com/o/oauth2/auth?state=')\n"
        "sys.stdout.flush()\n"
        "time.sleep(0.05)\n"
        "sys.stdout.write('ok123\\x1b[0m\\n')\n"
        "sys.stdout.flush()\n"
        "line = sys.stdin.readline()\n"
        "sys.exit(0 if line.strip() else 1)\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    mgr = AntigravityProfileManager(tmp_path / "state", real_home=tmp_path / "home")
    rec = mgr.create_profile("Test Account")
    login_mgr = AntigravityRemoteLoginManager(mgr)

    async def _run() -> dict:
        res = await login_mgr.start_login(rec.id, str(fake_agy))
        await login_mgr.cancel_flow(res["flow_id"])
        return res

    res = asyncio.run(_run())
    assert res["ok"] is True
    assert res["authorization_url"] == "https://accounts.google.com/o/oauth2/auth?state=ok123"


def test_create_session_cross_os_cwd_fallback_and_hermes_offline_message(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from agent_gateway.app import GatewayRuntime, create_app
    from agent_gateway.config import GatewayConfig

    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = GatewayConfig(
        api_token="tok-v231",
        state_dir=tmp_path / "state",
        workspace_roots=[ws],
        hermes_base_url="http://127.0.0.1:19999",
    )
    rt = GatewayRuntime(cfg)
    app = create_app(rt)
    headers = {"Authorization": "Bearer tok-v231"}

    with TestClient(app) as client:
        # Cross-OS Windows path on macOS must NOT throw 403; falls back to ws cleanly,
        # then hits offline Hermes and returns a clear Vietnamese explanation.
        r = client.post(
            "/v1/sessions",
            headers=headers,
            json={"engine": "hermes", "cwd": r"C:\Users\Admin\Desktop\MyApp"},
        )
        assert r.status_code == 502
        assert "Hermes API Server" in r.json()["detail"]
        assert "Antigravity" in r.json()["detail"]

