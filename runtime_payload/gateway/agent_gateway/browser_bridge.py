from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import websockets

logger = logging.getLogger("agent_gateway.browser_bridge")

DEFAULT_CDP_PORTS: tuple[int, ...] = (9229, 9222, 9333)


def _find_chrome_binary() -> str | None:
    if sys.platform == "darwin":
        cands = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/BrowserOS.app/Contents/MacOS/BrowserOS",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    elif sys.platform == "win32":
        cands = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ]
    else:
        cands = [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/microsoft-edge",
        ]
    for c in cands:
        if Path(c).is_file():
            return c
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _normalize_url(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return "about:blank"
    if "://" in s or s.startswith("about:") or s.startswith("data:"):
        return s
    if "." in s or s.startswith("localhost") or s.startswith("127.0.0.1"):
        scheme = "http://" if (s.startswith("localhost") or s.startswith("127.0.0.1")) else "https://"
        return scheme + s
    from urllib.parse import quote_plus

    return f"https://www.google.com/search?q={quote_plus(s)}"


class CdpBrowserBridge:
    """Lightweight Chrome DevTools Protocol Bridge for HQ AI Studio's Live Browser & Agent View.

    Connects to whichever Chrome/BrowserOS instance HQ/Hermes/Harness is driving (CDP 9229/9222/9333),
    or launches a lightweight local Chromium session on demand. Streams `Page.startScreencast` frames
    ONLY while the Desktop Browser Tab is open (0% CPU when hidden) and supports interactive Take-Over.
    """

    def __init__(self, state_dir: Path, *, preferred_ports: tuple[int, ...] = DEFAULT_CDP_PORTS) -> None:
        self._state_dir = Path(state_dir)
        self._ports = preferred_ports
        self._proc: subprocess.Popen[Any] | None = None
        self._active_tab_id: str | None = None
        self._cmd_seq = 1

    def _next_id(self) -> int:
        self._cmd_seq += 1
        return self._cmd_seq

    async def _discover_cdp_base(self) -> tuple[str | None, dict[str, Any]]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(1.2)) as client:
            for port in self._ports:
                base = f"http://127.0.0.1:{port}"
                try:
                    resp = await client.get(f"{base}/json/version")
                    if resp.status_code == 200:
                        return base, resp.json()
                except Exception:
                    continue
        return None, {}

    async def _list_targets(self, base: str) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
            resp = await client.get(f"{base}/json/list")
            if resp.status_code != 200:
                return []
            raw = resp.json()
            if not isinstance(raw, list):
                return []
            tabs: list[dict[str, Any]] = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                if item.get("type") != "page":
                    continue
                ws_url = str(item.get("webSocketDebuggerUrl") or "")
                if not ws_url:
                    continue
                tabs.append(
                    {
                        "id": str(item.get("id") or ""),
                        "title": str(item.get("title") or "New Tab"),
                        "url": str(item.get("url") or "about:blank"),
                        "ws_url": ws_url,
                    }
                )
            return tabs

    async def get_status(self) -> dict[str, Any]:
        base, ver = await self._discover_cdp_base()
        if not base:
            return {
                "ok": True,
                "connected": False,
                "cdp_url": None,
                "browser": None,
                "tabs": [],
                "active_tab_id": None,
                "chrome_available": _find_chrome_binary() is not None,
            }
        tabs = await self._list_targets(base)
        if self._active_tab_id and not any(t["id"] == self._active_tab_id for t in tabs):
            self._active_tab_id = None
        if not self._active_tab_id and tabs:
            self._active_tab_id = tabs[0]["id"]
        return {
            "ok": True,
            "connected": True,
            "cdp_url": base,
            "browser": str(ver.get("Browser") or "Chromium"),
            "tabs": tabs,
            "active_tab_id": self._active_tab_id,
            "chrome_available": True,
        }

    async def ensure_browser_running(self, *, initial_url: str = "https://www.google.com", headless: bool = True) -> dict[str, Any]:
        st = await self.get_status()
        if st["connected"]:
            return st
        chrome = _find_chrome_binary()
        if not chrome:
            raise RuntimeError("Không tìm thấy Google Chrome / Chromium / BrowserOS trên máy.")

        port = self._ports[0]
        profile_dir = self._state_dir / "hq_browser_profiles" / "studio"
        profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            chrome,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1280,820",
        ]
        if headless:
            args.append("--headless=new")
        args.append(_normalize_url(initial_url))

        creationflags = 0x08000000 if sys.platform == "win32" else 0
        self._proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        for _ in range(25):
            await asyncio.sleep(0.25)
            st = await self.get_status()
            if st["connected"] and st["tabs"]:
                return st
        return await self.get_status()

    async def _resolve_tab(self, tab_id: str | None = None) -> tuple[str, dict[str, Any]]:
        st = await self.get_status()
        if not st["connected"] or not st["cdp_url"]:
            st = await self.ensure_browser_running()
        if not st["connected"] or not st["cdp_url"]:
            raise RuntimeError("Trình duyệt CDP chưa sẵn sàng.")
        tabs = st["tabs"]
        if not tabs:
            raise RuntimeError("Trình duyệt chưa có tab nào mở.")
        target_id = tab_id or self._active_tab_id
        for t in tabs:
            if t["id"] == target_id:
                self._active_tab_id = t["id"]
                return str(st["cdp_url"]), t
        self._active_tab_id = tabs[0]["id"]
        return str(st["cdp_url"]), tabs[0]

    async def _cdp_call(self, ws_url: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cid = self._next_id()
        async with websockets.connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=4.0) as ws:
            await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
            deadline = asyncio.get_running_loop().time() + 6.0
            while asyncio.get_running_loop().time() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                msg = json.loads(raw)
                if msg.get("id") == cid:
                    return msg
        return {}

    async def navigate(
        self,
        *,
        action: str = "goto",
        url: str = "",
        tab_id: str | None = None,
        headless: bool = True,
    ) -> dict[str, Any]:
        act = (action or "goto").strip().lower()
        if act == "launch":
            return await self.ensure_browser_running(initial_url=url or "https://www.google.com", headless=headless)

        base, tab = await self._resolve_tab(tab_id)
        ws_url = tab["ws_url"]

        if act == "activate_tab" and tab_id:
            self._active_tab_id = tab_id
            async with httpx.AsyncClient(timeout=httpx.Timeout(2.0)) as client:
                try:
                    await client.get(f"{base}/json/activate/{tab_id}")
                except Exception:
                    pass
            return await self.get_status()

        if act == "new_tab":
            target_url = _normalize_url(url or "https://www.google.com")
            async with httpx.AsyncClient(timeout=httpx.Timeout(3.0)) as client:
                resp = await client.put(f"{base}/json/new?{target_url}")
                if resp.status_code == 200:
                    created = resp.json()
                    if isinstance(created, dict) and created.get("id"):
                        self._active_tab_id = str(created["id"])
            return await self.get_status()

        if act == "goto":
            target_url = _normalize_url(url)
            await self._cdp_call(ws_url, "Page.navigate", {"url": target_url})
        elif act == "reload":
            await self._cdp_call(ws_url, "Page.reload", {"ignoreCache": False})
        elif act == "back":
            await self._cdp_call(ws_url, "Runtime.evaluate", {"expression": "window.history.back()"})
        elif act == "forward":
            await self._cdp_call(ws_url, "Runtime.evaluate", {"expression": "window.history.forward()"})
        else:
            raise ValueError(f"Unsupported browser action: {act}")

        await asyncio.sleep(0.15)
        return await self.get_status()

    async def send_input(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Forward interactive Take-Over mouse/scroll/keyboard events directly to the active CDP page."""
        _, tab = await self._resolve_tab(payload.get("tab_id"))
        ws_url = tab["ws_url"]
        kind = str(payload.get("kind") or "").strip().lower()
        x = float(payload.get("x") or 0)
        y = float(payload.get("y") or 0)

        async with websockets.connect(ws_url, max_size=4 * 1024 * 1024, open_timeout=4.0) as ws:
            async def _send(method: str, params: dict[str, Any]) -> None:
                cid = self._next_id()
                await ws.send(json.dumps({"id": cid, "method": method, "params": params}))

            if kind == "click":
                button = str(payload.get("button") or "left")
                clicks = int(payload.get("click_count") or 1)
                await _send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
                await _send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": button, "clickCount": clicks})
                await _send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": button, "clickCount": clicks})
            elif kind == "scroll":
                dx = float(payload.get("delta_x") or 0)
                dy = float(payload.get("delta_y") or 180)
                await _send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy})
            elif kind == "type":
                text = str(payload.get("text") or "")
                if text:
                    await _send("Input.insertText", {"text": text})
            elif kind == "key":
                key = str(payload.get("key") or "Enter")
                key_codes = {
                    "Enter": 13,
                    "Backspace": 8,
                    "Tab": 9,
                    "Escape": 27,
                    "ArrowUp": 38,
                    "ArrowDown": 40,
                    "ArrowLeft": 37,
                    "ArrowRight": 39,
                }
                vk = key_codes.get(key, 0)
                base_p: dict[str, Any] = {"key": key, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
                if key == "Enter":
                    base_p["text"] = "\r"
                await _send("Input.dispatchKeyEvent", {"type": "keyDown", **base_p})
                await _send("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "windowsVirtualKeyCode": vk})
            else:
                raise ValueError(f"Unsupported input kind: {kind}")
            await asyncio.sleep(0.05)

        return {"ok": True, "kind": kind}

    async def stream_to_websocket(
        self,
        client_ws: Any,
        *,
        tab_id: str | None = None,
        quality: int = 72,
        max_width: int = 1280,
        max_height: int = 820,
    ) -> None:
        """Relay live CDP `Page.startScreencast` JPEG frames to a Desktop WebSocket client."""
        try:
            _, tab = await self._resolve_tab(tab_id)
        except Exception as exc:
            await client_ws.send_json({"type": "status", "connected": False, "error": str(exc)})
            return

        ws_url = tab["ws_url"]
        await client_ws.send_json(
            {
                "type": "status",
                "connected": True,
                "tab_id": tab["id"],
                "url": tab["url"],
                "title": tab["title"],
            }
        )

        try:
            async with websockets.connect(ws_url, max_size=12 * 1024 * 1024, open_timeout=5.0) as cdp_ws:
                await cdp_ws.send(json.dumps({"id": self._next_id(), "method": "Page.enable"}))
                await cdp_ws.send(
                    json.dumps(
                        {
                            "id": self._next_id(),
                            "method": "Page.startScreencast",
                            "params": {
                                "format": "jpeg",
                                "quality": max(30, min(95, int(quality))),
                                "maxWidth": max(480, min(1920, int(max_width))),
                                "maxHeight": max(320, min(1200, int(max_height))),
                                "everyNthFrame": 2,
                            },
                        }
                    )
                )

                # Also capture one immediate screenshot so static pages appear instantaneously
                shot_id = self._next_id()
                await cdp_ws.send(
                    json.dumps(
                        {
                            "id": shot_id,
                            "method": "Page.captureScreenshot",
                            "params": {"format": "jpeg", "quality": max(40, min(90, int(quality)))},
                        }
                    )
                )

                try:
                    while True:
                        raw = await asyncio.wait_for(cdp_ws.recv(), timeout=30.0)
                        msg = json.loads(raw)
                        if msg.get("id") == shot_id and isinstance(msg.get("result"), dict):
                            b64 = msg["result"].get("data")
                            if b64:
                                await client_ws.send_json(
                                    {
                                        "type": "frame",
                                        "data": b64,
                                        "width": max_width,
                                        "height": max_height,
                                    }
                                )
                        elif msg.get("method") == "Page.screencastFrame":
                            params = msg.get("params") or {}
                            sid = params.get("sessionId")
                            meta = params.get("metadata") or {}
                            b64 = params.get("data") or ""
                            if sid is not None:
                                await cdp_ws.send(
                                    json.dumps(
                                        {
                                            "id": self._next_id(),
                                            "method": "Page.screencastFrameAck",
                                            "params": {"sessionId": sid},
                                        }
                                    )
                                )
                            if b64:
                                await client_ws.send_json(
                                    {
                                        "type": "frame",
                                        "data": b64,
                                        "width": meta.get("deviceWidth") or max_width,
                                        "height": meta.get("deviceHeight") or max_height,
                                    }
                                )
                        elif msg.get("method") == "Page.frameNavigated":
                            frame = (msg.get("params") or {}).get("frame") or {}
                            if not frame.get("parentId") and frame.get("url"):
                                await client_ws.send_json(
                                    {
                                        "type": "navigated",
                                        "url": str(frame.get("url") or ""),
                                    }
                                )
                finally:
                    try:
                        await cdp_ws.send(json.dumps({"id": self._next_id(), "method": "Page.stopScreencast"}))
                    except Exception:
                        pass
        except Exception as exc:
            logger.debug("CDP screencast stream ended: %s", exc)
            try:
                await client_ws.send_json({"type": "status", "connected": False, "error": str(exc)})
            except Exception:
                pass

    def shutdown(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None
