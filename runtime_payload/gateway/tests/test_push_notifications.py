from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from agent_gateway.app import GatewayRuntime, create_app
from agent_gateway.config import GatewayConfig
from agent_gateway.push_notifier import HubPushNotifier


def _make_runtime(tmp_path: Path) -> GatewayRuntime:
    cfg = GatewayConfig(
        api_token="test-secret-token",
        state_dir=tmp_path,
        workspace_roots=[tmp_path],
    )
    return GatewayRuntime(config=cfg)


def test_vapid_and_subscription_lifecycle(tmp_path: Path) -> None:
    notifier = HubPushNotifier(tmp_path)
    assert notifier.webpush_ready is True
    assert len(notifier.vapid_public_key) > 40

    # Reloading reuses the same VAPID key
    notifier2 = HubPushNotifier(tmp_path)
    assert notifier2.vapid_public_key == notifier.vapid_public_key

    sub = {
        "endpoint": "https://web.push.apple.com/QTestEndpoint123",
        "keys": {"p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM", "auth": "tBHItJI5svbpez7KI4CCXg"},
    }
    res = asyncio.run(notifier.upsert_subscription(sub, label="iPhone 16", modules=["agent", "it"]))
    assert res["ok"] is True
    assert res["subscription_count"] == 1

    with patch.object(notifier, "_deliver_webpush_sync") as mock_send:
        out = asyncio.run(
            notifier.notify(
                module="agent",
                title="AI Agent cần bạn đồng ý",
                body="Chạy lệnh git push",
                event_key="apr-1",
                deep_link="hqhub://open?module=agent&session=s1",
                urgency="high",
            )
        )
        assert out["sent"] == 1
        assert out["deduped"] is False
        assert mock_send.call_count == 1

        # Dedup check: same event_key must not resend
        out2 = asyncio.run(
            notifier.notify(
                module="agent",
                title="AI Agent cần bạn đồng ý",
                body="Chạy lệnh git push",
                event_key="apr-1",
            )
        )
        assert out2["deduped"] is True
        assert mock_send.call_count == 1

        # Module filtering check: ndms is not in ["agent", "it"]
        out3 = asyncio.run(
            notifier.notify(
                module="ndms",
                title="NOC Alert",
                body="Offline",
                event_key="ndms-1",
            )
        )
        assert out3["sent"] == 0
        assert mock_send.call_count == 1


def test_pwa_routes_and_bus_events_trigger_push_and_global_ws(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    app = create_app(rt)
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        r_html = client.get("/hub-push")
        assert r_html.status_code == 200
        assert "Hoàng Quốc Hub" in r_html.text

        r_manifest = client.get("/hub-push/manifest.webmanifest")
        assert r_manifest.status_code == 200
        assert r_manifest.json()["display"] == "standalone"

        r_sw = client.get("/hub-push/sw.js")
        assert r_sw.status_code == 200
        assert "showNotification" in r_sw.text

        r_icon = client.get("/hub-push/icon-192.png")
        assert r_icon.status_code == 200
        assert r_icon.headers["content-type"] == "image/png"

        r_status = client.get("/v1/notifications/status", headers=headers)
        assert r_status.status_code == 200
        assert r_status.json()["webpush_available"] is True

        # Subscribe & test endpoint
        sub_res = client.post(
            "/hub-push/api/subscribe",
            headers=headers,
            json={
                "subscription": {
                    "endpoint": "https://web.push.apple.com/QSub2",
                    "keys": {"p256dh": "k1", "auth": "a1"},
                },
                "label": "iPhone",
                "modules": ["agent", "it", "ndms", "trade", "knowledge"],
            },
        )
        assert sub_res.status_code == 200
        assert sub_res.json()["subscription_count"] == 1

        # Verify global WS receives approval.request and session.done + push feed records them
        with patch.object(rt.push_notifier, "_deliver_webpush_sync") as mock_send:
            with client.websocket_connect("/ws/events?token=test-secret-token") as ws:
                hello = ws.receive_json()
                assert hello["type"] == "hello"

                # Emit approval.request on bus
                async def _emit() -> None:
                    rt.store.upsert_session(
                        session_id="sess-99",
                        engine="antigravity",
                        title="Triển khai thông báo",
                        cwd=str(tmp_path),
                    )
                    await rt.bus.publish(
                        "sess-99",
                        "antigravity",
                        "approval.request",
                        {
                            "request_id": "req-42",
                            "session_id": "sess-99",
                            "engine": "antigravity",
                            "title": "Run shell command",
                            "command": "flutter test",
                        },
                    )
                    await rt.bus.publish(
                        "sess-99",
                        "antigravity",
                        "message.final",
                        {"text": "Đã hoàn tất kiểm thử thành công."},
                    )
                    await rt.bus.publish(
                        "sess-99",
                        "antigravity",
                        "done",
                        {"stop_reason": "end_turn"},
                    )
                    await asyncio.sleep(0.05)

                asyncio.run(_emit())
                ev1 = ws.receive_json()
                while ev1["type"] == "flow.activity":
                    ev1 = ws.receive_json()
                ev2 = ws.receive_json()
                while ev2["type"] == "flow.activity":
                    ev2 = ws.receive_json()
                assert ev1["type"] == "approval.request"
                assert ev1["data"]["request_id"] == "req-42"
                assert ev2["type"] == "session.done"
                assert ev2["data"]["session_id"] == "sess-99"
                assert "Đã hoàn tất" in ev2["data"]["preview"]

            assert mock_send.call_count == 2

            recent = client.get("/v1/notifications/recent", headers=headers).json()["notifications"]
            assert len(recent) >= 2
            titles = [n["title"] for n in recent]
            assert any("đồng ý" in t for t in titles)
            assert any("hoàn thành" in t for t in titles)
