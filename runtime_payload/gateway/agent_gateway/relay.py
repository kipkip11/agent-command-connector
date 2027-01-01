from __future__ import annotations

import asyncio
import base64
import gzip
import json
import logging
import platform
import random
import secrets
import socket
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
import websockets
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from . import __version__
from .config import load_machine_name_aliases, save_machine_name_alias

logger = logging.getLogger("agent_gateway.relay")

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "content-encoding",
    }
)


def _filter_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in _HOP_BY_HOP_HEADERS
    }


def _os_display_label() -> str:
    sys_name = platform.system()
    return {"Darwin": "macOS", "Linux": "Ubuntu/Linux", "Windows": "Windows"}.get(sys_name, sys_name)


@dataclass
class _RelayMachineConn:
    machine_id: str
    name: str
    os: str
    hostname: str
    arch: str
    version: str
    websocket: WebSocket
    owner_user_id: str = "__master__"
    owner_username: str = "admin"
    spoke_token: str = ""
    connected_at: float = field(default_factory=time.time)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_http: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    ws_streams: dict[str, asyncio.Queue[dict[str, Any]]] = field(default_factory=dict)

    async def send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":"))
        async with self.send_lock:
            await self.websocket.send_text(raw)

    def metadata(self, alias: str | None = None) -> dict[str, Any]:
        cleaned_alias = (alias or "").strip()
        return {
            "machine_id": self.machine_id,
            "name": cleaned_alias or self.name,
            "original_name": self.name,
            "is_custom_name": bool(cleaned_alias),
            "os": self.os,
            "hostname": self.hostname,
            "arch": self.arch,
            "version": self.version,
            "owner_user_id": self.owner_user_id,
            "owner_username": self.owner_username,
            "connected": True,
            "connected_at": self.connected_at,
            "relay_path": f"/relay/m/{self.machine_id}",
        }


class RelayHubRegistry:
    """In-memory registry of remote spoke Gateways connected outbound over WebSocket."""

    def __init__(
        self,
        on_change: Callable[[], None] | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self._machines: dict[str, _RelayMachineConn] = {}
        self._on_change = on_change
        self._state_dir = state_dir
        self._aliases: dict[str, str] = (
            load_machine_name_aliases(state_dir) if state_dir is not None else {}
        )

    def set_on_change(self, cb: Callable[[], None] | None) -> None:
        self._on_change = cb

    def _notify_change(self) -> None:
        if self._on_change is not None:
            with suppress(Exception):
                self._on_change()

    def get_machine_alias(self, machine_id: str) -> str:
        return self._aliases.get(machine_id.strip(), "")

    def set_machine_alias(self, machine_id: str, name: str) -> dict[str, Any]:
        mid = machine_id.strip()
        cleaned = name.strip()[:80]
        if cleaned:
            self._aliases[mid] = cleaned
        else:
            self._aliases.pop(mid, None)
        if self._state_dir is not None:
            save_machine_name_alias(self._state_dir, mid, cleaned)
        self._notify_change()
        conn = self._machines.get(mid)
        if conn is not None:
            return conn.metadata(alias=self._aliases.get(mid))
        return {
            "machine_id": mid,
            "name": cleaned,
            "original_name": "",
            "is_custom_name": bool(cleaned),
            "connected": False,
            "relay_path": f"/relay/m/{mid}",
        }

    def list_machines(
        self,
        *,
        owner_user_id: str | None = None,
        enrolled_devices: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        result_by_id: dict[str, dict[str, Any]] = {}
        # Include enrolled offline devices first so users see all machines bound to their account
        for dev in enrolled_devices or []:
            mid = str(dev.get("machine_id") or "").strip()
            if not mid:
                continue
            dev_owner = str(dev.get("owner_user_id") or "")
            if owner_user_id and dev_owner != owner_user_id:
                continue
            alias = self._aliases.get(mid, "")
            orig = str(dev.get("original_name") or dev.get("display_name") or mid)
            disp = alias or str(dev.get("display_name") or orig)
            result_by_id[mid] = {
                "machine_id": mid,
                "name": disp,
                "original_name": orig,
                "is_custom_name": bool(alias or (disp != orig)),
                "os": str(dev.get("os") or ""),
                "hostname": str(dev.get("hostname") or ""),
                "arch": str(dev.get("arch") or ""),
                "version": "",
                "owner_user_id": dev_owner,
                "owner_username": str(dev.get("owner_username") or ""),
                "connected": False,
                "last_seen_at": dev.get("last_seen_at"),
                "relay_path": f"/relay/m/{mid}",
            }

        for mid in sorted(self._machines.keys()):
            conn = self._machines[mid]
            if owner_user_id and conn.owner_user_id != owner_user_id:
                continue
            meta = conn.metadata(alias=self._aliases.get(mid))
            # Prefer persisted enrolled display_name when no global alias is set
            existing = result_by_id.get(mid)
            if existing and not self._aliases.get(mid) and existing.get("name"):
                meta["name"] = existing["name"]
                meta["is_custom_name"] = existing["name"] != meta["original_name"]
            result_by_id[mid] = meta

        return sorted(
            result_by_id.values(),
            key=lambda m: (0 if m.get("connected") else 1, str(m.get("name") or "").lower()),
        )

    def get(self, machine_id: str) -> _RelayMachineConn | None:
        return self._machines.get(machine_id)

    async def disconnect_machine(self, machine_id: str) -> None:
        conn = self._machines.get(machine_id.strip())
        if conn is not None:
            with suppress(Exception):
                await conn.websocket.close(code=4403)
            self._unregister(conn)

    def _unregister(self, conn: _RelayMachineConn) -> None:
        existing = self._machines.get(conn.machine_id)
        if existing is conn:
            self._machines.pop(conn.machine_id, None)
            self._notify_change()
        for fut in conn.pending_http.values():
            if not fut.done():
                fut.set_exception(HTTPException(status_code=503, detail=f"Relay machine '{conn.machine_id}' disconnected"))
        conn.pending_http.clear()
        for q in conn.ws_streams.values():
            q.put_nowait({"type": "ws_close", "code": 1001})
        conn.ws_streams.clear()

    async def handle_spoke_connection(
        self,
        websocket: WebSocket,
        expected_token: str,
        auth_store: Any | None = None,
    ) -> None:
        auth_header = websocket.headers.get("authorization", "")
        query_token = websocket.query_params.get("token", "")
        candidate = (
            auth_header[7:].strip()
            if auth_header.lower().startswith("bearer ")
            else query_token.strip()
        )
        enrolled_dev: dict[str, Any] | None = None
        is_master_spoke = bool(candidate and secrets.compare_digest(candidate, expected_token))
        if not is_master_spoke and candidate and auth_store is not None:
            enrolled_dev = auth_store.resolve_device_token(candidate)
        if not is_master_spoke and enrolled_dev is None:
            client_host = websocket.client.host if websocket.client else "unknown"
            logger.warning(
                "Rejected relay spoke connection from %s: invalid or expired token (prefix=%s)",
                client_host,
                candidate[:8] if candidate else "<empty>",
            )
            await websocket.close(code=4401)
            return

        await websocket.accept()
        conn: _RelayMachineConn | None = None
        ping_task: asyncio.Task[None] | None = None

        try:
            raw_hello = await asyncio.wait_for(websocket.receive_text(), timeout=15.0)
            hello = json.loads(raw_hello)
            if not isinstance(hello, dict) or hello.get("type") != "hello":
                await websocket.close(code=4400)
                return

            machine_id = (
                str(enrolled_dev["machine_id"]).strip()
                if enrolled_dev is not None
                else str(hello.get("machine_id") or "").strip()
            )
            if not machine_id:
                await websocket.close(code=4400)
                return

            owner_user_id = (
                str(enrolled_dev["owner_user_id"])
                if enrolled_dev is not None
                else "__master__"
            )
            owner_username = (
                str(enrolled_dev.get("owner_username") or "user")
                if enrolled_dev is not None
                else "admin"
            )
            default_name = (
                str(enrolled_dev.get("display_name") or "")
                if enrolled_dev is not None
                else ""
            )

            conn = _RelayMachineConn(
                machine_id=machine_id,
                name=default_name or str(hello.get("name") or hello.get("hostname") or machine_id),
                os=str(hello.get("os") or (enrolled_dev or {}).get("os") or "Unknown"),
                hostname=str(hello.get("hostname") or (enrolled_dev or {}).get("hostname") or ""),
                arch=str(hello.get("arch") or (enrolled_dev or {}).get("arch") or ""),
                version=str(hello.get("version") or "1.0.0"),
                websocket=websocket,
                owner_user_id=owner_user_id,
                owner_username=owner_username,
                spoke_token=candidate,
            )

            prev = self._machines.get(machine_id)
            if prev is not None and prev is not conn:
                with suppress(Exception):
                    await prev.websocket.close(code=4000)
                self._unregister(prev)

            self._machines[machine_id] = conn
            self._notify_change()
            print(
                f"[relay] spoke connected: id={machine_id} name={conn.name} os={conn.os} v={conn.version}",
                flush=True,
            )
            await conn.send_json({"type": "hello_ack", "machine_id": machine_id})
            last_spoke_activity = time.monotonic()

            async def _keepalive() -> None:
                while True:
                    await asyncio.sleep(25.0)
                    if conn is None:
                        return
                    if (time.monotonic() - last_spoke_activity) > 160.0:
                        print(
                            f"[relay] spoke '{machine_id}' heartbeat timeout (>160s); closing stale socket",
                            flush=True,
                        )
                        with suppress(Exception):
                            await asyncio.wait_for(websocket.close(code=1001), timeout=5.0)
                        return
                    try:
                        await conn.send_json({"type": "ping"})
                    except Exception as exc:
                        print(
                            f"[relay] spoke '{machine_id}' ping failed ({exc}); closing socket",
                            flush=True,
                        )
                        with suppress(Exception):
                            await asyncio.wait_for(websocket.close(code=1001), timeout=5.0)
                        return

            ping_task = asyncio.create_task(_keepalive())

            while True:
                raw = await websocket.receive_text()
                last_spoke_activity = time.monotonic()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "http_res":
                    req_id = str(msg.get("req_id") or "")
                    fut = conn.pending_http.get(req_id)
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif mtype in ("ws_opened", "ws_msg", "ws_close"):
                    sid = str(msg.get("stream_id") or "")
                    q = conn.ws_streams.get(sid)
                    if q is not None:
                        await q.put(msg)
                elif mtype == "ping":
                    await conn.send_json({"type": "pong"})
        except WebSocketDisconnect as exc:
            if conn is not None:
                print(
                    f"[relay] spoke disconnected: id={conn.machine_id} code={getattr(exc, 'code', '?')}",
                    flush=True,
                )
        except asyncio.TimeoutError:
            print("[relay] spoke hello timeout (15s)", flush=True)
        except Exception as exc:
            mid_label = conn.machine_id if conn is not None else "unknown"
            print(f"[relay] spoke '{mid_label}' error: {type(exc).__name__}: {exc}", flush=True)
        finally:
            if ping_task is not None:
                ping_task.cancel()
            if conn is not None:
                self._unregister(conn)

    async def forward_http(
        self,
        machine_id: str,
        *,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body: bytes,
        timeout: float = 90.0,
        override_bearer_token: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = self._machines.get(machine_id)
        if conn is None:
            # Wait briefly (up to 2.5s) in case the spoke is finishing a fast reconnect over Cloudflare/Wi-Fi.
            for _ in range(10):
                await asyncio.sleep(0.25)
                conn = self._machines.get(machine_id)
                if conn is not None:
                    break
        if conn is None:
            raise HTTPException(
                status_code=503,
                detail=f"Máy '{machine_id}' hiện chưa online qua Hub Relay.",
            )

        req_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        conn.pending_http[req_id] = fut

        fwd_headers = _filter_headers(headers)
        if override_bearer_token:
            for hk in [k for k in fwd_headers if k.lower() == "authorization"]:
                fwd_headers.pop(hk, None)
            fwd_headers["Authorization"] = f"Bearer {override_bearer_token}"

        try:
            await conn.send_json(
                {
                    "type": "http_req",
                    "req_id": req_id,
                    "method": method,
                    "path": path,
                    "query": query,
                    "headers": fwd_headers,
                    "body_b64": base64.b64encode(body).decode("ascii") if body else "",
                }
            )
            res = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=f"Máy '{machine_id}' không phản hồi trong {int(timeout)}s.",
            ) from exc
        except Exception as exc:
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(
                status_code=502,
                detail=f"Lỗi chuyển tiếp tới '{machine_id}': {exc}",
            ) from exc
        finally:
            conn.pending_http.pop(req_id, None)

        status_code = int(res.get("status") or 502)
        resp_headers = _filter_headers(
            {str(k): str(v) for k, v in (res.get("headers") or {}).items()}
        )
        raw_b64 = str(res.get("body_b64") or "")
        resp_body = base64.b64decode(raw_b64) if raw_b64 else b""
        if resp_body and res.get("body_encoding") == "gzip":
            with suppress(Exception):
                resp_body = gzip.decompress(resp_body)
        return status_code, resp_headers, resp_body

    async def bridge_client_websocket(
        self,
        machine_id: str,
        client_ws: WebSocket,
        *,
        path: str,
        query: str,
        headers: dict[str, str],
        override_bearer_token: str | None = None,
    ) -> None:
        conn = self._machines.get(machine_id)
        if conn is None:
            # Accept then close with explicit 4503 so Starlette doesn't return a misleading HTTP 403 Forbidden.
            with suppress(Exception):
                await client_ws.accept()
                await client_ws.close(code=4503, reason="Relay machine offline")
            return

        stream_id = secrets.token_hex(8)
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        conn.ws_streams[stream_id] = queue

        fwd_headers = _filter_headers(headers)
        if override_bearer_token:
            for hk in [k for k in fwd_headers if k.lower() == "authorization"]:
                fwd_headers.pop(hk, None)
            fwd_headers["Authorization"] = f"Bearer {override_bearer_token}"

        try:
            await conn.send_json(
                {
                    "type": "ws_open",
                    "stream_id": stream_id,
                    "path": path,
                    "query": query,
                    "headers": fwd_headers,
                }
            )
            opened = await asyncio.wait_for(queue.get(), timeout=15.0)
            if opened.get("type") != "ws_opened" or not opened.get("accepted"):
                await client_ws.close(code=int(opened.get("code") or 4401))
                return

            await client_ws.accept()

            async def _spoke_to_client() -> None:
                while True:
                    event = await queue.get()
                    etype = event.get("type")
                    if etype == "ws_msg":
                        await client_ws.send_text(str(event.get("text") or ""))
                    elif etype == "ws_close":
                        with suppress(Exception):
                            await client_ws.close(code=int(event.get("code") or 1000))
                        return

            async def _client_to_spoke() -> None:
                try:
                    while True:
                        text = await client_ws.receive_text()
                        await conn.send_json(
                            {
                                "type": "ws_msg",
                                "stream_id": stream_id,
                                "text": text,
                            }
                        )
                except WebSocketDisconnect:
                    pass

            t_out = asyncio.create_task(_spoke_to_client())
            t_in = asyncio.create_task(_client_to_spoke())
            done, pending = await asyncio.wait(
                {t_out, t_in},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
        except Exception:
            with suppress(Exception):
                await client_ws.close(code=1011)
        finally:
            conn.ws_streams.pop(stream_id, None)
            with suppress(Exception):
                await conn.send_json({"type": "ws_close", "stream_id": stream_id})


LocalWsHandler = Callable[
    [
        str,
        str,
        dict[str, str],
        Callable[[], Awaitable[None]],
        Callable[[int], Awaitable[None]],
        Callable[[str], Awaitable[None]],
        asyncio.Queue[str],
    ],
    Awaitable[None],
]


class RelaySpokeClient:
    """Outbound tunnel client running inside remote Gateways (Windows / Ubuntu)."""

    def __init__(
        self,
        *,
        hub_url: str,
        hub_token: str,
        machine_id: str,
        machine_name: str,
        app: FastAPI,
        ws_handler: LocalWsHandler,
    ) -> None:
        self.hub_url = hub_url.rstrip("/")
        self.hub_token = hub_token
        self.machine_id = machine_id
        self.machine_name = machine_name
        self.app = app
        self.ws_handler = ws_handler
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def build_hub_ws_url(self) -> str:
        ws_base = (
            f"wss://{self.hub_url[8:]}"
            if self.hub_url.startswith("https://")
            else f"ws://{self.hub_url[7:]}"
            if self.hub_url.startswith("http://")
            else f"wss://{self.hub_url}"
        )
        return f"{ws_base.rstrip('/')}/relay/connect"

    def start(self) -> None:
        if self._task is None and self.hub_url:
            self._task = asyncio.create_task(self.run_forever())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run_forever(self) -> None:
        delay = 0.5
        while not self._stop_event.is_set():
            try:
                await self.connect_once()
                delay = 0.5
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Relay connection to %s failed: %s", self.build_hub_ws_url(), exc)
            if self._stop_event.is_set():
                break
            jittered = max(0.3, delay * random.uniform(0.8, 1.25))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=jittered)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 1.5, 5.0)

    async def connect_once(self) -> None:
        ws_url = self.build_hub_ws_url()
        send_lock = asyncio.Lock()
        active_tasks: set[asyncio.Task[Any]] = set()
        ws_inbound_queues: dict[str, asyncio.Queue[str]] = {}

        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://spoke.local") as http_client:
            async with websockets.connect(
                ws_url,
                additional_headers={"Authorization": f"Bearer {self.hub_token}"},
                user_agent_header="AgentCommandSpoke/1.0",
                ping_interval=30,
                ping_timeout=90,
                max_size=40 * 1024 * 1024,
            ) as ws:
                async def _send_json(payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload, separators=(",", ":"))
                    async with send_lock:
                        await ws.send(raw)

                await _send_json(
                    {
                        "type": "hello",
                        "machine_id": self.machine_id,
                        "name": self.machine_name,
                        "os": _os_display_label(),
                        "hostname": socket.gethostname(),
                        "arch": platform.machine(),
                        "version": __version__,
                    }
                )

                async def _handle_http_req(msg: dict[str, Any]) -> None:
                    req_id = str(msg.get("req_id") or "")
                    method = str(msg.get("method") or "GET").upper()
                    path = str(msg.get("path") or "/")
                    if not path.startswith("/"):
                        path = f"/{path}"
                    query = str(msg.get("query") or "")
                    full_path = f"{path}?{query}" if query else path
                    headers = {
                        str(k): str(v)
                        for k, v in (msg.get("headers") or {}).items()
                    }
                    raw_b64 = str(msg.get("body_b64") or "")
                    body = base64.b64decode(raw_b64) if raw_b64 else b""

                    try:
                        resp = await http_client.request(
                            method,
                            full_path,
                            headers=headers,
                            content=body if body else None,
                            timeout=85.0,
                        )
                        raw_content = resp.content or b""
                        body_encoding = "raw"
                        payload_bytes = raw_content
                        if len(raw_content) > 1024:
                            compressed = gzip.compress(raw_content, compresslevel=3)
                            if len(compressed) < len(raw_content):
                                payload_bytes = compressed
                                body_encoding = "gzip"
                        await _send_json(
                            {
                                "type": "http_res",
                                "req_id": req_id,
                                "status": resp.status_code,
                                "headers": _filter_headers(dict(resp.headers)),
                                "body_encoding": body_encoding,
                                "body_b64": base64.b64encode(payload_bytes).decode("ascii")
                                if payload_bytes
                                else "",
                            }
                        )
                    except Exception as exc:
                        err_bytes = json.dumps({"detail": str(exc)}).encode("utf-8")
                        await _send_json(
                            {
                                "type": "http_res",
                                "req_id": req_id,
                                "status": 502,
                                "headers": {"content-type": "application/json"},
                                "body_b64": base64.b64encode(err_bytes).decode("ascii"),
                            }
                        )

                async def _handle_ws_open(msg: dict[str, Any]) -> None:
                    stream_id = str(msg.get("stream_id") or "")
                    path = str(msg.get("path") or "")
                    query_str = str(msg.get("query") or "")
                    headers = {
                        str(k): str(v)
                        for k, v in (msg.get("headers") or {}).items()
                    }
                    inbound_q: asyncio.Queue[str] = asyncio.Queue()
                    ws_inbound_queues[stream_id] = inbound_q

                    async def _accept() -> None:
                        await _send_json(
                            {"type": "ws_opened", "stream_id": stream_id, "accepted": True}
                        )

                    async def _reject(code: int) -> None:
                        await _send_json(
                            {
                                "type": "ws_opened",
                                "stream_id": stream_id,
                                "accepted": False,
                                "code": code,
                            }
                        )

                    async def _send_text(text: str) -> None:
                        await _send_json(
                            {"type": "ws_msg", "stream_id": stream_id, "text": text}
                        )

                    try:
                        await self.ws_handler(
                            path,
                            query_str,
                            headers,
                            _accept,
                            _reject,
                            _send_text,
                            inbound_q,
                        )
                    finally:
                        ws_inbound_queues.pop(stream_id, None)
                        with suppress(Exception):
                            await _send_json({"type": "ws_close", "stream_id": stream_id, "code": 1000})

                last_hub_activity = time.monotonic()

                async def _spoke_heartbeat() -> None:
                    while not self._stop_event.is_set():
                        await asyncio.sleep(20.0)
                        if (time.monotonic() - last_hub_activity) > 150.0:
                            logger.warning(
                                "Relay Hub heartbeat timeout (>150s) on spoke '%s'; forcing reconnect",
                                self.machine_id,
                            )
                            with suppress(Exception):
                                await asyncio.wait_for(ws.close(code=1001), timeout=5.0)
                            return
                        try:
                            await _send_json({"type": "ping"})
                        except Exception as exc:
                            logger.warning(
                                "Relay spoke '%s' heartbeat send failed (%s); closing socket to reconnect",
                                self.machine_id,
                                exc,
                            )
                            with suppress(Exception):
                                await asyncio.wait_for(ws.close(code=1001), timeout=5.0)
                            return

                hb_task = asyncio.create_task(_spoke_heartbeat())
                try:
                    async for raw in ws:
                        last_hub_activity = time.monotonic()
                        if self._stop_event.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(msg, dict):
                            continue
                        mtype = msg.get("type")
                        if mtype == "ping":
                            await _send_json({"type": "pong"})
                        elif mtype == "pong" or mtype == "hello_ack":
                            continue
                        elif mtype == "http_req":
                            t = asyncio.create_task(_handle_http_req(msg))
                            active_tasks.add(t)
                            t.add_done_callback(active_tasks.discard)
                        elif mtype == "ws_open":
                            t = asyncio.create_task(_handle_ws_open(msg))
                            active_tasks.add(t)
                            t.add_done_callback(active_tasks.discard)
                        elif mtype == "ws_msg":
                            sid = str(msg.get("stream_id") or "")
                            q = ws_inbound_queues.get(sid)
                            if q is not None:
                                await q.put(str(msg.get("text") or ""))
                        elif mtype == "ws_close":
                            sid = str(msg.get("stream_id") or "")
                            q = ws_inbound_queues.get(sid)
                            if q is not None:
                                await q.put("__RELAY_CLOSE__")
                finally:
                    hb_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await hb_task
                    for t in list(active_tasks):
                        t.cancel()
