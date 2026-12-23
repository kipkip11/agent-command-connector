from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig


def _make_runtime(tmp_path: Path, monkeypatch) -> GatewayRuntime:
    build_root = tmp_path / "AgentBuilds"
    monkeypatch.setenv("AGENT_BUILD_ROOT", str(build_root))
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GatewayConfig(
        api_token="admin-secret-token",
        state_dir=tmp_path / "state",
        workspace_roots=[ws],
        antigravity_home=tmp_path / ".gemini" / "antigravity",
        agy_bin="",
        harness_cmd=[],
    )
    return GatewayRuntime(cfg)


def test_remote_worker_capabilities_exec_and_chunked_files(tmp_path: Path, monkeypatch):
    rt = _make_runtime(tmp_path, monkeypatch)
    app = create_app(rt)
    admin_headers = {"Authorization": "Bearer admin-secret-token"}

    with TestClient(app) as client:
        # First registered user becomes admin; second user is non-admin and must be blocked (403)
        client.post(
            "/v1/auth/register",
            json={"username": "firstadmin", "password": "Password123!", "display_name": "Admin"},
        )
        reg = client.post(
            "/v1/auth/register",
            json={"username": "normaluser", "password": "Password123!", "display_name": "Normal"},
        )
        assert reg.status_code == 200
        assert reg.json()["user"]["role"] == "user"
        user_token = reg.json()["token"]
        user_headers = {"Authorization": f"Bearer {user_token}"}

        assert client.get("/v1/remote/capabilities").status_code == 401
        assert client.get("/v1/remote/capabilities", headers=user_headers).status_code == 403
        assert client.post("/v1/remote/exec", headers=user_headers, json={"command": "echo hi"}).status_code == 403

        # Admin capabilities probe works
        cap = client.get("/v1/remote/capabilities", headers=admin_headers)
        assert cap.status_code == 200
        cap_json = cap.json()
        assert cap_json["ok"] is True
        assert cap_json["build_root"].endswith("AgentBuilds")
        assert isinstance(cap_json["tools"], dict)

        # Destructive command is blocked
        bad_cmd = client.post(
            "/v1/remote/exec",
            headers=admin_headers,
            json={"command": "rm -rf /"},
        )
        assert bad_cmd.status_code == 403

        # Path traversal outside workspace/build_root is blocked
        bad_path = client.post(
            "/v1/remote/files/upload?path=../../etc/passwd&offset=0&finish=true",
            headers=admin_headers,
            content=b"nope",
        )
        assert bad_path.status_code == 403

        # Chunked upload + zip extract works
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("proj/hello.txt", "hello-from-mac-to-windows")
        zip_bytes = zbuf.getvalue()
        mid = len(zip_bytes) // 2

        u1 = client.post(
            "/v1/remote/files/upload?path=demo/src.zip&offset=0&finish=false",
            headers=admin_headers,
            content=zip_bytes[:mid],
        )
        assert u1.status_code == 200
        assert u1.json()["next_offset"] == mid

        u2 = client.post(
            f"/v1/remote/files/upload?path=demo/src.zip&offset={mid}&finish=true&extract_zip=true&extract_to=demo/src",
            headers=admin_headers,
            content=zip_bytes[mid:],
        )
        assert u2.status_code == 200
        u2_json = u2.json()
        assert u2_json["sha256"] == hashlib.sha256(zip_bytes).hexdigest()
        assert u2_json["extracted_files"] == 1

        # Remote exec reads extracted file and produces a build artifact
        ex = client.post(
            "/v1/remote/exec",
            headers=admin_headers,
            json={
                "command": "cat demo/src/proj/hello.txt && echo 'BUILT_EXE_BYTES' > demo/app.bin",
                "cwd": "",
                "wait_seconds": 10.0,
            },
        )
        assert ex.status_code == 200
        ex_json = ex.json()
        assert ex_json["status"] == "done"
        assert ex_json["exit_code"] == 0
        assert "hello-from-mac-to-windows" in ex_json["output"]

        # Chunked download returns exact artifact + SHA256
        dl = client.get(
            "/v1/remote/files/download?path=demo/app.bin&offset=0&chunk_size=65536",
            headers=admin_headers,
        )
        assert dl.status_code == 200
        assert dl.headers["X-File-EOF"] == "true"
        assert b"BUILT_EXE_BYTES" in dl.content
        assert dl.headers["X-File-SHA256"] == hashlib.sha256(dl.content).hexdigest()
