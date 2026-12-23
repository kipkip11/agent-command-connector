from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization

logger = logging.getLogger("agent_gateway.push")

try:
    from py_vapid import Vapid
    from pywebpush import WebPushException, webpush

    WEBPUSH_AVAILABLE = True
except Exception:  # pragma: no cover - optional runtime guard
    Vapid = None  # type: ignore[assignment]
    WebPushException = Exception  # type: ignore[assignment,misc]
    webpush = None  # type: ignore[assignment]
    WEBPUSH_AVAILABLE = False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _extract_uncompressed_public_key(vapid: Any) -> str:
    pub = vapid.public_key
    raw = pub.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url_encode(raw)


class HubPushNotifier:
    """Manages VAPID Web Push (iOS 16.4+ PWA) subscriptions, deduplication, and recent feed."""

    def __init__(
        self,
        state_dir: Path,
        *,
        vapid_subject: str = "mailto:admin@hoangquoc.click",
    ) -> None:
        self._state_dir = state_dir
        self._vapid_subject = vapid_subject
        self._keys_path = state_dir / "vapid_keys.json"
        self._subs_path = state_dir / "push_subscriptions.json"
        self._feed_path = state_dir / "push_recent.json"
        self._sources_path = state_dir / "push_sources.json"
        self._lock = asyncio.Lock()

        self._vapid_private_pem: str = ""
        self._vapid_public_b64: str = ""
        self._subscriptions: list[dict[str, Any]] = []
        self._recent: deque[dict[str, Any]] = deque(maxlen=120)
        self._seen_keys: deque[str] = deque(maxlen=500)
        self._seen_set: set[str] = set()
        self._sources: dict[str, dict[str, Any]] = {}

        self._load_state()

    @property
    def webpush_ready(self) -> bool:
        return WEBPUSH_AVAILABLE and bool(self._vapid_private_pem) and bool(self._vapid_public_b64)

    @property
    def vapid_public_key(self) -> str:
        return self._vapid_public_b64

    def _load_state(self) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_vapid_keys()
        if self._subs_path.is_file():
            with suppress(Exception):
                raw = json.loads(self._subs_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self._subscriptions = [s for s in raw if isinstance(s, dict) and s.get("endpoint")]
        if self._feed_path.is_file():
            with suppress(Exception):
                raw = json.loads(self._feed_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for item in raw[-120:]:
                        if isinstance(item, dict):
                            self._recent.append(item)
                            ek = str(item.get("event_key") or "")
                            if ek:
                                self._record_seen_unlocked(ek)
        if self._sources_path.is_file():
            with suppress(Exception):
                raw = json.loads(self._sources_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._sources = {str(k): v for k, v in raw.items() if isinstance(v, dict)}

    def _ensure_vapid_keys(self) -> None:
        if not WEBPUSH_AVAILABLE or Vapid is None:
            return
        if self._keys_path.is_file():
            try:
                data = json.loads(self._keys_path.read_text(encoding="utf-8"))
                priv = str(data.get("private_pem") or "")
                pub = str(data.get("public_key") or "")
                if priv and pub:
                    self._vapid_private_pem = priv
                    self._vapid_public_b64 = pub
                    return
            except Exception:
                pass

        vapid = Vapid()
        vapid.generate_keys()
        private_pem = vapid.private_pem().decode("utf-8")
        public_b64 = _extract_uncompressed_public_key(vapid)
        self._vapid_private_pem = private_pem
        self._vapid_public_b64 = public_b64
        self._keys_path.write_text(
            json.dumps(
                {
                    "private_pem": private_pem,
                    "public_key": public_b64,
                    "created_at": _utc_now_iso(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(self._keys_path, 0o600)

    def _save_subscriptions_unlocked(self) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._subs_path.write_text(
            json.dumps(self._subscriptions, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(self._subs_path, 0o600)

    def _save_recent_unlocked(self) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._feed_path.write_text(
            json.dumps(list(self._recent), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def _save_sources_unlocked(self) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._sources_path.write_text(
            json.dumps(self._sources, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(self._sources_path, 0o600)

    def _record_seen_unlocked(self, event_key: str) -> None:
        if not event_key:
            return
        if len(self._seen_keys) == self._seen_keys.maxlen:
            oldest = self._seen_keys.popleft()
            self._seen_set.discard(oldest)
        self._seen_keys.append(event_key)
        self._seen_set.add(event_key)

    async def upsert_subscription(
        self,
        subscription: dict[str, Any],
        *,
        label: str = "iPhone",
        modules: list[str] | None = None,
    ) -> dict[str, Any]:
        endpoint = str(subscription.get("endpoint") or "").strip()
        keys = subscription.get("keys")
        if not endpoint or not isinstance(keys, dict) or not keys.get("p256dh") or not keys.get("auth"):
            raise ValueError("Subscription thiếu endpoint hoặc keys (p256dh, auth)")

        entry = {
            "endpoint": endpoint,
            "keys": {
                "p256dh": str(keys["p256dh"]),
                "auth": str(keys["auth"]),
            },
            "label": (label or "iPhone").strip()[:60],
            "modules": modules if modules is not None else ["agent", "it", "ndms", "trade", "knowledge", "news"],
            "updated_at": _utc_now_iso(),
        }
        async with self._lock:
            replaced = False
            for idx, existing in enumerate(self._subscriptions):
                if existing.get("endpoint") == endpoint:
                    entry["created_at"] = existing.get("created_at", entry["updated_at"])
                    self._subscriptions[idx] = entry
                    replaced = True
                    break
            if not replaced:
                entry["created_at"] = entry["updated_at"]
                self._subscriptions.append(entry)
            self._save_subscriptions_unlocked()
            count = len(self._subscriptions)
        return {"ok": True, "subscription_count": count, "endpoint": endpoint}

    async def remove_subscription(self, endpoint: str) -> dict[str, Any]:
        target = endpoint.strip()
        async with self._lock:
            before = len(self._subscriptions)
            self._subscriptions = [s for s in self._subscriptions if s.get("endpoint") != target]
            if len(self._subscriptions) != before:
                self._save_subscriptions_unlocked()
            after = len(self._subscriptions)
        return {"ok": True, "removed": before - after, "subscription_count": after}

    async def update_subscription_modules(self, endpoint: str, modules: list[str]) -> dict[str, Any]:
        target = endpoint.strip()
        cleaned = [m.strip().lower() for m in modules if m and m.strip()]
        async with self._lock:
            updated = False
            for sub in self._subscriptions:
                if not target or sub.get("endpoint") == target:
                    sub["modules"] = cleaned
                    sub["updated_at"] = _utc_now_iso()
                    updated = True
            if updated:
                self._save_subscriptions_unlocked()
        return {"ok": True, "updated": updated, "modules": cleaned}

    async def upsert_source_config(self, source_id: str, config: dict[str, Any]) -> dict[str, Any]:
        key = source_id.strip().lower()
        if not key:
            raise ValueError("source_id is required")
        async with self._lock:
            current = dict(self._sources.get(key) or {})
            for k, v in config.items():
                if v is not None:
                    current[k] = v
            current["updated_at"] = _utc_now_iso()
            self._sources[key] = current
            self._save_sources_unlocked()
        return {"ok": True, "source": key}

    def get_sources_snapshot(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._sources.items()}

    def get_status(self) -> dict[str, Any]:
        return {
            "ok": True,
            "webpush_available": self.webpush_ready,
            "vapid_public_key": self._vapid_public_b64,
            "subscription_count": len(self._subscriptions),
            "subscriptions": [
                {
                    "label": s.get("label", "iPhone"),
                    "endpoint_hint": str(s.get("endpoint", ""))[:48] + "...",
                    "modules": s.get("modules", []),
                    "updated_at": s.get("updated_at"),
                }
                for s in self._subscriptions
            ],
            "sources": list(self._sources.keys()),
            "recent_count": len(self._recent),
        }

    def list_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._recent)
        items.reverse()
        return items[: max(1, min(limit, 120))]

    async def notify(
        self,
        *,
        module: str,
        title: str,
        body: str,
        event_key: str = "",
        deep_link: str = "",
        urgency: str = "normal",
        tag: str = "",
        extra: dict[str, Any] | None = None,
        skip_dedup: bool = False,
    ) -> dict[str, Any]:
        mod = (module or "hub").strip().lower()
        clean_title = (title or "Hoàng Quốc Hub").strip()[:120]
        clean_body = (body or "").strip()[:320]
        link = deep_link.strip() or f"hqhub://open?module={mod}"
        notif_tag = tag.strip() or f"hqhub-{mod}-{int(time.time())}"
        dedup_key = event_key.strip()

        item = {
            "id": f"{mod}-{int(time.time() * 1000)}",
            "module": mod,
            "title": clean_title,
            "body": clean_body,
            "deep_link": link,
            "urgency": "high" if urgency == "high" else "normal",
            "tag": notif_tag,
            "event_key": dedup_key,
            "timestamp": _utc_now_iso(),
            "extra": extra or {},
        }

        async with self._lock:
            if dedup_key and not skip_dedup and dedup_key in self._seen_set:
                return {"ok": True, "deduped": True, "sent": 0, "failed": 0}
            if dedup_key:
                self._record_seen_unlocked(dedup_key)
            self._recent.append(item)
            self._save_recent_unlocked()
            targets = [
                dict(s)
                for s in self._subscriptions
                if not s.get("modules") or mod in s.get("modules", []) or mod == "hub"
            ]

        if not targets or not self.webpush_ready:
            return {
                "ok": True,
                "deduped": False,
                "sent": 0,
                "failed": 0,
                "subscription_count": len(targets),
                "webpush_ready": self.webpush_ready,
            }

        payload_json = json.dumps(
            {
                "title": clean_title,
                "body": clean_body,
                "module": mod,
                "tag": notif_tag,
                "deep_link": link,
                "urgency": item["urgency"],
                "timestamp": item["timestamp"],
                "extra": extra or {},
            },
            ensure_ascii=False,
        )

        sent = 0
        failed = 0
        gone_endpoints: list[str] = []

        async def _send_one(sub: dict[str, Any]) -> None:
            nonlocal sent, failed
            try:
                await asyncio.to_thread(
                    self._deliver_webpush_sync,
                    sub,
                    payload_json,
                    item["urgency"],
                )
                sent += 1
            except Exception as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code in (404, 410):
                    gone_endpoints.append(str(sub.get("endpoint") or ""))
                    logger.info("Pruning expired Web Push subscription (%s)", status_code)
                else:
                    logger.warning("Web Push delivery failed: %s", exc)
                failed += 1

        await asyncio.gather(*(_send_one(sub) for sub in targets))

        if gone_endpoints:
            async with self._lock:
                self._subscriptions = [
                    s for s in self._subscriptions if s.get("endpoint") not in gone_endpoints
                ]
                self._save_subscriptions_unlocked()

        return {
            "ok": True,
            "deduped": False,
            "sent": sent,
            "failed": failed,
            "pruned": len(gone_endpoints),
        }

    def _deliver_webpush_sync(self, sub: dict[str, Any], payload_json: str, urgency: str) -> None:
        if webpush is None:
            raise RuntimeError("pywebpush is not installed")
        subscription_info = {
            "endpoint": sub["endpoint"],
            "keys": sub["keys"],
        }
        headers = {
            "Urgency": "high" if urgency == "high" else "normal",
        }
        webpush(
            subscription_info=subscription_info,
            data=payload_json,
            vapid_private_key=self._vapid_private_pem,
            vapid_claims={"sub": self._vapid_subject},
            ttl=3600,
            headers=headers,
        )


def build_pwa_html(*, default_token: str = "", vapid_public_key: str = "") -> str:
    """Apple HIG inspired mobile PWA for iOS 16.4+ Web Push notifications."""
    safe_token = json.dumps(default_token)
    safe_vapid = json.dumps(vapid_public_key)
    return f"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="default" />
  <meta name="apple-mobile-web-app-title" content="Hoàng Quốc Hub" />
  <meta name="theme-color" content="#F6F6F5" media="(prefers-color-scheme: light)" />
  <meta name="theme-color" content="#0B0D11" media="(prefers-color-scheme: dark)" />
  <link rel="manifest" href="/hub-push/manifest.webmanifest" />
  <link rel="apple-touch-icon" href="/hub-push/icon-192.png" />
  <title>Hoàng Quốc Hub — Thông báo tức thì</title>
  <style>
    :root {{
      --bg: #F6F6F5;
      --surface: #FFFFFF;
      --surface-subtle: #ECECEB;
      --ink: #171716;
      --ink-2: #52524E;
      --border: #E6E6E3;
      --accent: #0284C7;
      --success: #059669;
      --danger: #DC2626;
      --warning: #B45309;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0B0D11;
        --surface: #151820;
        --surface-subtle: #1D222D;
        --ink: #F5F5F4;
        --ink-2: #A8AEB8;
        --border: #262B36;
        --accent: #38BDF8;
        --success: #34D399;
        --danger: #F87171;
        --warning: #FBBF24;
      }}
    }}
    * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
    body {{
      margin: 0;
      padding: max(20px, env(safe-area-inset-top)) 16px max(28px, env(safe-area-inset-bottom));
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", sans-serif;
      font-size: 16px;
      line-height: 1.45;
      background: var(--bg);
      color: var(--ink);
    }}
    .wrap {{ max-width: 480px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }}
    .header {{ display: flex; align-items: center; gap: 12px; padding: 6px 2px; }}
    .app-icon {{ width: 52px; height: 52px; border-radius: 14px; box-shadow: 0 4px 12px rgba(0,0,0,0.12); }}
    h1 {{ font-size: 21px; margin: 0; font-weight: 700; letter-spacing: -0.3px; }}
    .sub {{ font-size: 14px; color: var(--ink-2); margin: 2px 0 0; }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 16px;
    }}
    .card h2 {{ font-size: 16px; margin: 0 0 8px; font-weight: 700; }}
    .status-pill {{
      display: inline-flex; align-items: center; gap: 8px;
      padding: 6px 12px; border-radius: 999px;
      font-size: 13px; font-weight: 600;
      background: var(--surface-subtle); color: var(--ink);
    }}
    .dot {{ width: 9px; height: 9px; border-radius: 50%; background: var(--warning); }}
    .dot.ok {{ background: var(--success); }}
    .dot.err {{ background: var(--danger); }}
    .btn {{
      display: flex; align-items: center; justify-content: center; gap: 8px;
      width: 100%; min-height: 48px; border-radius: 14px; border: none;
      font-size: 16px; font-weight: 600; cursor: pointer;
      background: var(--accent); color: #fff; text-decoration: none;
      margin-top: 10px;
    }}
    .btn.secondary {{
      background: var(--surface-subtle); color: var(--ink); border: 1px solid var(--border);
    }}
    .btn:disabled {{ opacity: 0.55; cursor: not-allowed; }}
    .steps {{ margin: 8px 0 0; padding-left: 20px; color: var(--ink-2); font-size: 15px; }}
    .steps li {{ margin-bottom: 6px; }}
    .toggles {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }}
    .chip {{
      display: flex; align-items: center; gap: 8px; min-height: 44px;
      padding: 8px 12px; border-radius: 12px;
      background: var(--surface-subtle); font-size: 14px; font-weight: 600;
      cursor: pointer; user-select: none;
    }}
    .chip input {{ width: 18px; height: 18px; accent-color: var(--accent); }}
    .log {{ font-size: 13px; color: var(--ink-2); margin-top: 10px; min-height: 20px; word-break: break-word; }}
    .input {{
      width: 100%; min-height: 44px; padding: 10px 12px; border-radius: 12px;
      border: 1px solid var(--border); background: var(--surface-subtle); color: var(--ink);
      font-size: 14px; margin-top: 6px;
    }}
    .hidden {{ display: none; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="header">
      <img class="app-icon" src="/hub-push/icon-192.png" alt="Hoàng Quốc Hub" />
      <div>
        <h1>Thông báo Hoàng Quốc Hub</h1>
        <p class="sub">Nhận thông báo tức thì như tin nhắn ngay cả khi đóng app</p>
      </div>
    </div>

    <div id="redirectCard" class="card hidden">
      <h2>Đang mở Hoàng Quốc Hub…</h2>
      <p class="sub">Nếu iOS hỏi mở ứng dụng, bấm <b>Mở</b> để vào đúng mục vừa thông báo.</p>
      <a id="redirectBtn" class="btn" href="hqhub://open">Mở Hoàng Quốc Hub ngay</a>
    </div>

    <div id="installGuide" class="card hidden">
      <h2>Bước 1: Thêm vào Màn hình chính iPhone</h2>
      <p class="sub">iOS yêu cầu mở trang này từ Màn hình chính để bật Push Notification thật (miễn phí, không cần app trung gian):</p>
      <ol class="steps">
        <li>Bấm nút <b>Chia sẻ (⬆)</b> ở thanh dưới Safari.</li>
        <li>Chọn <b>Thêm vào Màn hình chính (Add to Home Screen)</b> → bấm <b>Thêm</b>.</li>
        <li>Mở biểu tượng <b>Hoàng Quốc Hub</b> vừa tạo trên Màn hình chính rồi bấm <b>Bật thông báo tức thì</b>.</li>
      </ol>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <h2 style="margin:0;">Trạng thái Push iPhone</h2>
        <span class="status-pill"><span id="statusDot" class="dot"></span><span id="statusText">Đang kiểm tra…</span></span>
      </div>

      <div id="tokenBox" class="hidden" style="margin-top:12px;">
        <label style="font-size:13px;color:var(--ink-2);font-weight:600;">Gateway Token (tự điền khi mở từ app Hoàng Quốc Hub)</label>
        <input id="tokenInput" class="input" type="password" placeholder="Dán token máy chủ..." />
      </div>

      <button id="enableBtn" class="btn" type="button">Bật thông báo tức thì</button>
      <button id="testBtn" class="btn secondary" type="button">Gửi thử thông báo ngay</button>
      <a class="btn secondary" href="hqhub://open">Quay lại app Hoàng Quốc Hub</a>
      <div id="logMsg" class="log"></div>
    </div>

    <div class="card">
      <h2>Các ứng dụng được phép gửi thông báo</h2>
      <div class="toggles" id="moduleList">
        <label class="chip"><input type="checkbox" value="agent" checked /> AI Agent</label>
        <label class="chip"><input type="checkbox" value="it" checked /> Quản lý IT</label>
        <label class="chip"><input type="checkbox" value="ndms" checked /> NDMS NOC</label>
        <label class="chip"><input type="checkbox" value="trade" checked /> Trade Auto</label>
        <label class="chip"><input type="checkbox" value="knowledge" checked /> Kiến thức</label>
        <label class="chip"><input type="checkbox" value="news" checked /> Tin tức</label>
      </div>
    </div>
  </div>

  <script>
    const INITIAL_TOKEN = {safe_token};
    const VAPID_PUBLIC_KEY = {safe_vapid};
    const TOKEN_KEY = 'hqhub_push_token_v1';

    const params = new URLSearchParams(window.location.search);
    const openDeepLink = params.get('open');
    const urlToken = params.get('token') || INITIAL_TOKEN;
    if (urlToken) {{
      localStorage.setItem(TOKEN_KEY, urlToken);
      try {{
        const cleanUrl = new URL(window.location.href);
        cleanUrl.searchParams.delete('token');
        window.history.replaceState({{}}, '', cleanUrl.toString());
      }} catch (_) {{}}
    }}

    if (openDeepLink && openDeepLink.startsWith('hqhub://')) {{
      const rc = document.getElementById('redirectCard');
      const rb = document.getElementById('redirectBtn');
      rc.classList.remove('hidden');
      rb.href = openDeepLink;
      setTimeout(() => {{ window.location.href = openDeepLink; }}, 120);
    }}

    function getToken() {{
      const inputVal = (document.getElementById('tokenInput').value || '').trim();
      return inputVal || localStorage.getItem(TOKEN_KEY) || '';
    }}

    function setLog(msg) {{
      document.getElementById('logMsg').textContent = msg;
    }}

    function setStatus(state, text) {{
      const dot = document.getElementById('statusDot');
      dot.className = 'dot' + (state === 'ok' ? ' ok' : state === 'err' ? ' err' : '');
      document.getElementById('statusText').textContent = text;
    }}

    function urlBase64ToUint8Array(base64String) {{
      const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
      const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
      const rawData = window.atob(base64);
      const out = new Uint8Array(rawData.length);
      for (let i = 0; i < rawData.length; ++i) out[i] = rawData.charCodeAt(i);
      return out;
    }}

    function selectedModules() {{
      return Array.from(document.querySelectorAll('#moduleList input:checked')).map(el => el.value);
    }}

    const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent);
    const isStandalone = window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
    if (isIOS && !isStandalone) {{
      document.getElementById('installGuide').classList.remove('hidden');
    }}

    if (!getToken()) {{
      document.getElementById('tokenBox').classList.remove('hidden');
    }}

    let activeReg = null;
    let activeSub = null;

    async function initSw() {{
      if (!('serviceWorker' in navigator) || !('PushManager' in window)) {{
        setStatus('warn', isIOS && !isStandalone ? 'Cần Thêm vào Màn hình chính' : 'Trình duyệt chưa hỗ trợ Push');
        return;
      }}
      try {{
        activeReg = await navigator.serviceWorker.register('/hub-push/sw.js', {{ scope: '/hub-push' }});
        await navigator.serviceWorker.ready;
        activeSub = await activeReg.pushManager.getSubscription();
        if (activeSub && Notification.permission === 'granted') {{
          setStatus('ok', 'Đã bật thông báo tức thì');
          document.getElementById('enableBtn').textContent = 'Đồng bộ lại kết nối Push';
        }} else {{
          setStatus('warn', 'Chưa bật thông báo');
        }}
      }} catch (err) {{
        setStatus('err', 'Lỗi Service Worker');
        setLog(String(err));
      }}
    }}

    async function subscribeNow() {{
      const token = getToken();
      if (!token) {{
        document.getElementById('tokenBox').classList.remove('hidden');
        setLog('Vui lòng mở trang này từ nút trong Hoàng Quốc Hub hoặc nhập Gateway Token.');
        return;
      }}
      localStorage.setItem(TOKEN_KEY, token);

      if (!('Notification' in window) || !('PushManager' in window)) {{
        setLog('Hãy Thêm vào Màn hình chính trước rồi mở lại từ biểu tượng vừa thêm.');
        return;
      }}

      const btn = document.getElementById('enableBtn');
      btn.disabled = true;
      setLog('Đang xin quyền thông báo iOS…');
      try {{
        const perm = await Notification.requestPermission();
        if (perm !== 'granted') {{
          setStatus('err', 'Đã từ chối quyền thông báo');
          setLog('Hãy bật lại quyền Thông báo trong Cài đặt iPhone > Thông báo > Hoàng Quốc Hub.');
          return;
        }}
        if (!activeReg) {{
          activeReg = await navigator.serviceWorker.register('/hub-push/sw.js', {{ scope: '/hub-push' }});
          await navigator.serviceWorker.ready;
        }}
        let pubKey = VAPID_PUBLIC_KEY;
        if (!pubKey) {{
          const kr = await fetch('/hub-push/api/vapid-public-key', {{
            headers: {{ 'Authorization': 'Bearer ' + token }}
          }});
          const kd = await kr.json();
          pubKey = kd.public_key || '';
        }}
        let sub = await activeReg.pushManager.getSubscription();
        if (!sub) {{
          sub = await activeReg.pushManager.subscribe({{
            userVisibleOnly: true,
            applicationServerKey: urlBase64ToUint8Array(pubKey),
          }});
        }}
        activeSub = sub;
        const res = await fetch('/hub-push/api/subscribe', {{
          method: 'POST',
          headers: {{
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + token,
          }},
          body: JSON.stringify({{
            subscription: sub.toJSON(),
            label: isIOS ? 'iPhone (Hoàng Quốc Hub)' : 'Trình duyệt',
            modules: selectedModules(),
          }}),
        }});
        if (!res.ok) throw new Error('Server trả lỗi ' + res.status);
        setStatus('ok', 'Đã bật thông báo tức thì');
        setLog('Thành công! Bây giờ bạn có thể khóa màn hình và bấm "Gửi thử thông báo ngay".');
      }} catch (err) {{
        setStatus('err', 'Đăng ký thất bại');
        setLog(String(err));
      }} finally {{
        btn.disabled = false;
      }}
    }}

    async function sendTest() {{
      const token = getToken();
      if (!token) {{
        document.getElementById('tokenBox').classList.remove('hidden');
        setLog('Thiếu Gateway Token.');
        return;
      }}
      setLog('Đang gửi thông báo thử (sẽ đổ chuông trong 2 giây)…');
      try {{
        const res = await fetch('/hub-push/api/test', {{
          method: 'POST',
          headers: {{
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + token,
          }},
          body: JSON.stringify({{
            title: 'Hoàng Quốc Hub',
            body: 'Thông báo tức thì đã hoạt động giống tin nhắn! Chạm để mở app.',
            module: 'agent',
          }}),
        }});
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
        setLog('Đã gửi tới ' + (data.sent || 0) + ' thiết bị.');
      }} catch (err) {{
        setLog('Lỗi gửi thử: ' + err);
      }}
    }}

    async function syncModules() {{
      const token = getToken();
      if (!token || !activeSub) return;
      try {{
        await fetch('/hub-push/api/modules', {{
          method: 'PUT',
          headers: {{
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + token,
          }},
          body: JSON.stringify({{
            endpoint: activeSub.endpoint,
            modules: selectedModules(),
          }}),
        }});
        setLog('Đã lưu danh sách ứng dụng nhận thông báo.');
      }} catch (_) {{}}
    }}

    document.getElementById('enableBtn').addEventListener('click', subscribeNow);
    document.getElementById('testBtn').addEventListener('click', sendTest);
    document.querySelectorAll('#moduleList input').forEach(el => el.addEventListener('change', syncModules));
    initSw();
  </script>
</body>
</html>
"""


PWA_SERVICE_WORKER_JS = r"""
self.addEventListener('install', (event) => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  let payload = {
    title: 'Hoàng Quốc Hub',
    body: 'Bạn có thông báo mới.',
    module: 'hub',
    tag: 'hqhub-general',
    deep_link: 'hqhub://open',
  };
  try {
    if (event.data) {
      const parsed = event.data.json();
      payload = Object.assign(payload, parsed);
    }
  } catch (_) {
    try {
      payload.body = event.data ? event.data.text() : payload.body;
    } catch (_) {}
  }

  const options = {
    body: payload.body,
    icon: '/hub-push/icon-192.png',
    badge: '/hub-push/icon-192.png',
    tag: payload.tag || ('hqhub-' + payload.module),
    renotify: true,
    requireInteraction: payload.urgency === 'high',
    data: {
      deep_link: payload.deep_link || ('hqhub://open?module=' + payload.module),
      module: payload.module || 'hub',
    },
  };

  event.waitUntil(self.registration.showNotification(payload.title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const deepLink = data.deep_link || 'hqhub://open';
  const targetUrl = '/hub-push?open=' + encodeURIComponent(deepLink);

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientsList) => {
      for (const client of clientsList) {
        if ('focus' in client) {
          client.navigate(targetUrl).catch(() => {});
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});
"""
