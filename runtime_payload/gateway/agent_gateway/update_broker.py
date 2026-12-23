from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, AsyncIterator

import httpx


def _read_env_file_value(path: Path, key: str) -> str:
    try:
        if not path.is_file():
            return ""
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def parse_semver(version: str) -> tuple[int, ...]:
    cleaned = (version or "").strip().lstrip("vV")
    if "+" in cleaned:
        cleaned = cleaned.split("+", 1)[0]
    if "-" in cleaned:
        cleaned = cleaned.split("-", 1)[0]
    parts: list[int] = []
    for seg in cleaned.split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer_version(remote_version: str, current_version: str) -> bool:
    return parse_semver(remote_version) > parse_semver(current_version)


class UpdateBroker:
    """Authenticated server-side update broker bridging Hub Gateway to local ios_ota_server."""

    TARGET_PATHS: dict[str, str] = {
        "gateway": "/api/agent-installer/download",
        "macos": "/api/desktop-apps/macos/download",
        "windows": "/api/desktop-apps/windows/download",
        "linux": "/api/desktop-apps/linux/download",
        "connector-macos": "/api/connector-setup/macos/download",
        "connector-windows": "/api/connector-setup/windows/download",
        "connector-ubuntu": "/api/connector-setup/ubuntu/download",
    }

    def __init__(
        self,
        *,
        ota_base_url: str | None = None,
        ota_api_key: str | None = None,
        ota_env_path: Path | None = None,
    ) -> None:
        self._ota_base_url = (
            ota_base_url
            or os.environ.get("OTA_SERVER_URL")
            or "http://127.0.0.1:8989"
        ).rstrip("/")
        self._ota_env_path = ota_env_path or Path(
            os.environ.get(
                "OTA_SERVER_ENV_PATH",
                "/Users/hoangquoc/Development/ios_ota_server/data/.env",
            )
        )
        self._explicit_api_key = (ota_api_key or "").strip()
        self._cached_manifest: dict[str, Any] | None = None
        self._cached_at: float = 0.0

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key:
            return self._explicit_api_key
        env_key = os.environ.get("OTA_API_KEY", "").strip()
        if env_key:
            return env_key
        return _read_env_file_value(self._ota_env_path, "OTA_API_KEY")

    def _headers(self) -> dict[str, str]:
        key = self._resolve_api_key()
        return {"X-API-Key": key} if key else {}

    async def fetch_latest_manifest(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._cached_manifest is not None and (now - self._cached_at) < 20.0:
            return dict(self._cached_manifest)

        headers = self._headers()
        if not headers:
            return {
                "ok": False,
                "detail": "Chưa cấu hình kết nối tới máy chủ cập nhật OTA.",
                "gateway": {"available": False},
                "desktop_macos": {"available": False},
                "desktop_windows": {"available": False},
                "desktop_linux": {"available": False},
                "connector_macos": {"available": False},
                "connector_windows": {"available": False},
                "connector_ubuntu": {"available": False},
                "ios": {"available": False},
            }

        url = f"{self._ota_base_url}/api/admin/updates-manifest"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            raw = resp.json()

        def _rewrite(entry: Any, target: str) -> dict[str, Any]:
            if not isinstance(entry, dict) or not entry.get("available"):
                return {"available": False}
            out = dict(entry)
            out["download_path"] = f"/v1/updates/download/{target}"
            return out

        manifest = {
            "ok": True,
            "portal_url": str(raw.get("portal_url") or "https://update.hoangquoc.click"),
            "gateway": _rewrite(raw.get("gateway"), "gateway"),
            "desktop_macos": _rewrite(raw.get("desktop_macos"), "macos"),
            "desktop_windows": _rewrite(raw.get("desktop_windows"), "windows"),
            "desktop_linux": _rewrite(raw.get("desktop_linux"), "linux"),
            "connector_macos": _rewrite(raw.get("connector_macos"), "connector-macos"),
            "connector_windows": _rewrite(raw.get("connector_windows"), "connector-windows"),
            "connector_ubuntu": _rewrite(raw.get("connector_ubuntu"), "connector-ubuntu"),
            "ios": dict(raw.get("ios") or {"available": False}),
        }
        self._cached_manifest = manifest
        self._cached_at = now
        return dict(manifest)

    async def open_download_stream(
        self,
        target: str,
    ) -> tuple[dict[str, str], AsyncIterator[bytes]]:
        key = target.strip().lower()
        upstream_path = self.TARGET_PATHS.get(key)
        if not upstream_path:
            raise ValueError(f"Mục tiêu cập nhật không hợp lệ: {target}")
        headers = self._headers()
        if not headers:
            raise RuntimeError("Thiếu cấu hình OTA_API_KEY trên Hub Gateway.")

        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0))
        req = client.build_request("GET", f"{self._ota_base_url}{upstream_path}", headers=headers)
        resp = await client.send(req, stream=True)
        if resp.status_code != 200:
            detail = (await resp.aread()).decode("utf-8", errors="ignore")[:240]
            await resp.aclose()
            await client.aclose()
            raise RuntimeError(f"OTA server trả về {resp.status_code}: {detail}")

        out_headers: dict[str, str] = {"Cache-Control": "no-store"}
        for hk in ("content-type", "content-length", "content-disposition"):
            val = resp.headers.get(hk)
            if val:
                out_headers[hk] = val

        async def _gen() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes(chunk_size=131072):
                    if chunk:
                        yield chunk
            finally:
                await resp.aclose()
                await client.aclose()

        return out_headers, _gen()
