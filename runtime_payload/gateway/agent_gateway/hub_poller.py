from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from datetime import datetime
from typing import Any

import httpx

from .push_notifier import HubPushNotifier

logger = logging.getLogger("agent_gateway.hub_poller")

_HTML_TAG_RE = re.compile(r"<[^>]*>")


def _strip_html(text: str) -> str:
    return _HTML_TAG_RE.sub("", text or "").strip()


class HubBackgroundPoller:
    """Polls Hoàng Quốc Hub module backends from the always-on host and fires Web Push immediately."""

    def __init__(self, notifier: HubPushNotifier, *, interval_seconds: float = 60.0) -> None:
        self._notifier = notifier
        self._interval = max(20.0, interval_seconds)
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="hub-bg-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(8.0)
        while not self._stop_event.is_set():
            try:
                status = self._notifier.get_status()
                if status.get("subscription_count", 0) > 0:
                    await self.poll_once()
            except Exception as exc:
                logger.debug("Hub poll cycle warning: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                pass

    async def poll_once(self) -> None:
        sources = self._notifier.get_sources_snapshot()
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            tasks = []
            if "it" in sources and sources["it"].get("token"):
                tasks.append(self._poll_it(client, sources["it"]))
            if "ndms" in sources and sources["ndms"].get("token"):
                tasks.append(self._poll_ndms(client, sources["ndms"]))
            if "knowledge" in sources and sources["knowledge"].get("base_url"):
                tasks.append(self._poll_knowledge(client, sources["knowledge"]))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _poll_it(self, client: httpx.AsyncClient, cfg: dict[str, Any]) -> None:
        base_url = str(cfg.get("base_url") or "https://quanly.hoangquoc.click").rstrip("/")
        token = str(cfg.get("token") or "").strip()
        if not token:
            return
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        today = datetime.now().strftime("%Y-%m-%d")

        # 1. Backend unread notifications
        try:
            res = await client.get(f"{base_url}/api/notifications", headers=headers)
            if res.status_code == 200:
                items = res.json()
                if isinstance(items, list):
                    for n in items[:15]:
                        if not isinstance(n, dict) or n.get("is_read") is True:
                            continue
                        nid = str(n.get("id") or n.get("message") or "")
                        title = str(n.get("title") or n.get("subject") or "Thông báo Quản lý IT")
                        body = _strip_html(str(n.get("content") or n.get("message") or title))
                        await self._notifier.notify(
                            module="it",
                            title=title,
                            body=body,
                            event_key=f"it_notif_{nid}",
                            deep_link="hqhub://open?module=it",
                            urgency="high",
                            tag=f"it-{nid}",
                        )
        except Exception as exc:
            logger.debug("IT notifications poll skipped: %s", exc)

        # 2. Expiring services (once per day per service)
        try:
            res = await client.get(f"{base_url}/api/services", headers=headers)
            if res.status_code == 200:
                services = res.json()
                if isinstance(services, list):
                    now = datetime.now()
                    for srv in services:
                        if not isinstance(srv, dict):
                            continue
                        exp_raw = srv.get("expiry_date")
                        if not exp_raw:
                            continue
                        try:
                            exp_dt = datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00")).replace(tzinfo=None)
                        except ValueError:
                            continue
                        diff = (exp_dt - now).days
                        sid = str(srv.get("id") or srv.get("name") or "")
                        name = str(srv.get("name") or "Dịch vụ IT")
                        if diff < 0:
                            await self._notifier.notify(
                                module="it",
                                title=f"Dịch vụ đã hết hạn: {name}",
                                body=f'"{name}" đã hết hạn ngày {exp_dt.strftime("%d/%m/%Y")}. Cần xử lý ngay.',
                                event_key=f"it_srv_exp_{sid}_{today}",
                                deep_link="hqhub://open?module=it",
                                urgency="high",
                                tag=f"it-srv-{sid}",
                            )
                        elif diff <= 7:
                            await self._notifier.notify(
                                module="it",
                                title=f"Dịch vụ sắp hết hạn: {name}",
                                body=f'"{name}" còn {diff} ngày hết hạn ({exp_dt.strftime("%d/%m/%Y")}).',
                                event_key=f"it_srv_warn_{sid}_{today}",
                                deep_link="hqhub://open?module=it",
                                urgency="normal",
                                tag=f"it-srv-{sid}",
                            )
        except Exception as exc:
            logger.debug("IT services poll skipped: %s", exc)

    async def _poll_ndms(self, client: httpx.AsyncClient, cfg: dict[str, Any]) -> None:
        base_url = str(cfg.get("base_url") or "https://ndms.hoangquoc.click").rstrip("/")
        token = str(cfg.get("token") or "").strip()
        if not token:
            return
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        today = datetime.now().strftime("%Y-%m-%d")

        # 1. NOC notifications
        try:
            res = await client.get(f"{base_url}/api/notifications", headers=headers)
            if res.status_code == 200:
                data = res.json()
                items = data if isinstance(data, list) else (data.get("items") if isinstance(data, dict) else [])
                for notif in (items or [])[:15]:
                    if not isinstance(notif, dict):
                        continue
                    nid = str(notif.get("id") or notif.get("message") or "")
                    msg = str(notif.get("message") or notif.get("title") or "Cảnh báo hệ thống NOC")
                    await self._notifier.notify(
                        module="ndms",
                        title="Cảnh báo hệ thống NDMS NOC",
                        body=msg,
                        event_key=f"ndms_notif_{nid}",
                        deep_link="hqhub://open?module=ndms",
                        urgency="high",
                        tag=f"ndms-{nid}",
                    )
        except Exception as exc:
            logger.debug("NDMS notifications poll skipped: %s", exc)

        # 2. Offline devices
        try:
            res = await client.get(f"{base_url}/api/devices", headers=headers)
            if res.status_code == 200:
                data = res.json()
                devices = data if isinstance(data, list) else (data.get("items") if isinstance(data, dict) else [])
                for dev in devices or []:
                    if not isinstance(dev, dict):
                        continue
                    st = str(dev.get("status") or "").lower()
                    if st not in ("offline", "error", "down"):
                        continue
                    name = str(dev.get("name") or dev.get("ip_address") or "Thiết bị")
                    ip = str(dev.get("ip_address") or "")
                    await self._notifier.notify(
                        module="ndms",
                        title=f"Sự cố thiết bị: {name}",
                        body=f"Thiết bị {name} ({ip}) đang {st.upper()}. Vui lòng kiểm tra.",
                        event_key=f"ndms_dev_{ip}_{st}_{today}",
                        deep_link="hqhub://open?module=ndms",
                        urgency="high",
                        tag=f"ndms-dev-{ip}",
                    )
        except Exception as exc:
            logger.debug("NDMS devices poll skipped: %s", exc)

    async def _poll_knowledge(self, client: httpx.AsyncClient, cfg: dict[str, Any]) -> None:
        base_url = str(cfg.get("base_url") or "https://ghichu.hoangquoc.click").rstrip("/")
        api_key = str(cfg.get("api_key") or "").strip()
        headers = {"Accept": "application/json"}
        if api_key:
            headers["X-API-Key"] = api_key
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            res = await client.get(
                f"{base_url}/api/watch/events",
                params={"unread_only": "true", "limit": "5"},
                headers=headers,
            )
            if res.status_code != 200:
                return
            data = res.json()
            items = data if isinstance(data, list) else (data.get("events") or data.get("items") or [])
            if not isinstance(items, list) or not items:
                return
            newest = items[0]
            if not isinstance(newest, dict):
                return
            eid = str(newest.get("id") or "")
            if not eid:
                return
            title = str(newest.get("title") or "Cập nhật Kiến thức")
            body = str(newest.get("message_vi") or newest.get("message") or title)
            if len(items) > 1:
                body = f"{body} (+{len(items) - 1} cập nhật khác)"
            await self._notifier.notify(
                module="knowledge",
                title=title,
                body=body,
                event_key=f"knowledge_watch_{eid}",
                deep_link="hqhub://open?module=knowledge",
                urgency="normal",
                tag=f"knowledge-{eid}",
            )
        except Exception as exc:
            logger.debug("Knowledge poll skipped: %s", exc)
