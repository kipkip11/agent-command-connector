from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from agent_gateway.acp_client import _rewrite_vision_image_markers
from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig


def _make_app(tmp_path: Path):
    cfg = GatewayConfig(
        api_token="master-test-token",
        state_dir=tmp_path / "state",
        workspace_roots=[tmp_path],
        hermes_base_url="http://127.0.0.1:19999",
        hermes_home=tmp_path / "hermes",
    )
    app = create_app(GatewayRuntime(cfg))
    return app, cfg


def test_vision_image_marker_rewrite():
    raw = "Đã chụp xong.\n[HQ_VISION_IMAGE:/tmp/test shot.png]\nXong!"
    out = _rewrite_vision_image_markers(raw)
    assert "![Ảnh chụp từ Agent](/v1/media/file?path=" in out
    assert quote("/tmp/test shot.png", safe="") in out


def test_device_enroll_bearer_and_media_upload_download(tmp_path: Path):
    app, cfg = _make_app(tmp_path)
    with TestClient(app) as client:
        # Bootstrap user via admin
        r = client.post(
            "/v1/admin/users",
            headers={"Authorization": "Bearer master-test-token"},
            json={"username": "member1", "password": "password123", "role": "user"},
        )
        assert r.status_code == 200, r.text

        # Login as non-admin user
        login = client.post(
            "/v1/auth/login",
            json={"username": "member1", "password": "password123"},
        )
        assert login.status_code == 200, login.text
        user_tok = login.json()["token"]
        assert user_tok.startswith("usr_")

        # 1. device-enroll with Bearer usr_ token (NO username/password!) must succeed (no 422!)
        enroll = client.post(
            "/v1/auth/device-enroll",
            headers={"Authorization": f"Bearer {user_tok}"},
            json={"machine_name": "Mac Test", "os": "macOS", "hostname": "mac-test"},
        )
        assert enroll.status_code == 200, enroll.text
        assert enroll.json()["device"]["device_token"].startswith("dev_")

        # 2. device-enroll with neither token nor credentials returns 401 (not 422)
        enroll_empty = client.post("/v1/auth/device-enroll", json={"machine_name": "X"})
        assert enroll_empty.status_code == 401

        # 3. Non-admin user can upload PNG attachment
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        up = client.post(
            "/v1/sessions/hq/sess_img_1/attachments",
            headers={"Authorization": f"Bearer {user_tok}"},
            files={"file": ("Photo 1.PNG", png_bytes, "image/png")},
        )
        assert up.status_code == 200, up.text
        att = up.json()["attachment"]
        assert att["is_image"] is True
        assert att["url"].startswith("/v1/media/file?path=")

        # 4. Authenticated GET /v1/media/file serves the uploaded PNG
        dl = client.get(att["url"], headers={"Authorization": f"Bearer {user_tok}"})
        assert dl.status_code == 200
        assert dl.content == png_bytes

        # 5. Authenticated GET /v1/sessions/.../attachments/{att_id} also works
        dl2 = client.get(
            f"/v1/sessions/hq/sess_img_1/attachments/{att['attachment_id']}",
            headers={"Authorization": f"Bearer {user_tok}"},
        )
        assert dl2.status_code == 200
        assert dl2.content == png_bytes

        # 6. Path traversal / arbitrary file read is strictly blocked with 403
        blocked = client.get(
            "/v1/media/file?path=/etc/passwd",
            headers={"Authorization": f"Bearer {user_tok}"},
        )
        assert blocked.status_code == 403
