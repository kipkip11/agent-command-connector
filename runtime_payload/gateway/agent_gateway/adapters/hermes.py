from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ..acp_client import AcpAdapterBase, rewrite_agent_artifacts
from ..config import GatewayConfig, _parse_env_file
from ..models import EngineQuotaSummary, EngineStatus, ModelOption, PendingApproval, ProfileOption

logger = logging.getLogger("agent_gateway.hermes")


class _HermesAcpFallback(AcpAdapterBase):
    """Headless ACP v1 stdio fallback using `hermes-acp` / `python -m acp_adapter.entry` when HTTP port 8642 is offline."""

    engine_id = "hermes"
    engine_name = "Hermes Agent"
    engine_subtitle = "ACP Headless (hermes-acp)"

    def __init__(
        self,
        config: GatewayConfig,
        bus: Any,
        *,
        context_seed_fn: Any = None,
    ) -> None:
        super().__init__(
            list(config.hermes_acp_cmd),
            bus,
            auth_method_id=None,
            env_overrides=dict(config.hermes_acp_env) if config.hermes_acp_env else None,
            approval_decider=config.should_auto_approve,
        )
        self._context_seed_fn = context_seed_fn

    async def _build_context_seed(self, session_id: str) -> str:
        if callable(self._context_seed_fn):
            try:
                return str(await self._context_seed_fn(session_id) or "")
            except Exception:
                return ""
        return ""

    async def resume_session(self, session_id: str, cwd: str) -> dict[str, Any]:
        # hermes-acp's `session/resume` silently creates a new UUID without returning it
        # in the JSON-RPC response when an old SQLite session ID isn't loaded in RAM, which
        # caused subsequent `session/prompt` calls with the old ID to fail with "session not found".
        # Raise AcpError so AcpAdapterBase cleanly creates a fresh `session/new` with a known
        # UUID, binds the alias, and injects the historical SQLite context seed.
        from ..acp_client import AcpError

        if session_id not in self._sessions:
            raise AcpError(f"Hermes ACP session {session_id} not loaded in RAM; bridging via session/new")
        return await super().resume_session(session_id, cwd)

    async def load_session(self, session_id: str, cwd: str) -> dict[str, Any]:
        from ..acp_client import AcpError

        if session_id not in self._sessions:
            raise AcpError(f"Hermes ACP session {session_id} not loaded in RAM; bridging via session/new")
        return await super().load_session(session_id, cwd)


def _epoch_to_iso(ts: Any) -> str:
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    if val > 1e12:
        val /= 1000.0
    try:
        return datetime.fromtimestamp(val, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


class HermesAdapter:
    """Adapter for Hermes Agent API Server (`http://127.0.0.1:8642`)."""

    engine_id = "hermes"
    engine_name = "Hermes Agent"
    engine_subtitle = "API Server REST + SSE (/v1/runs)"

    def __init__(
        self,
        config: GatewayConfig,
        bus: Any,
        http_client: httpx.AsyncClient | None = None,
        memory_hub: Any | None = None,
    ) -> None:
        self._config = config
        self._bus = bus
        self._memory_hub = memory_hub
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None))
        self.sse_idle_timeout_s: float = 150.0
        self.sse_heartbeat_interval_s: float = 20.0
        self._owns_client = http_client is None
        self._session_runs: dict[str, str] = {}
        self._session_profiles: dict[str, str | None] = {}
        self._session_aliases: dict[str, str] = {}
        self._fresh_http_sessions: set[str] = set()
        self._approval_runs: dict[str, tuple[str, str | None, str]] = {}
        self._stream_tasks: dict[str, asyncio.Task[None]] = {}
        self._profile_keys: dict[str, tuple[int, str]] = {}
        self._default_env_mtime: int = -1
        self._offline_until: float = 0.0
        self._offline_detail: str = ""
        self._status_cache: tuple[float, EngineStatus] | None = None
        self._status_refresh_task: asyncio.Task[Any] | None = None
        self._shutting_down: bool = False
        self._acp_fallback: _HermesAcpFallback | None = (
            _HermesAcpFallback(
                config,
                bus,
                context_seed_fn=lambda sid: self._build_context_seed(
                    sid, self._session_profiles.get(sid)
                ),
            )
            if config.hermes_acp_cmd
            else None
        )
        self._acp_sessions: set[str] = set()
        self._last_mode: str = "http"

    @property
    def has_acp_fallback(self) -> bool:
        return self._acp_fallback is not None and self._acp_fallback.is_configured

    @staticmethod
    def _probe_timeout() -> httpx.Timeout:
        # Fail fast (450ms connect) when Hermes is not running on Windows loopback (avoids 2s SYN stalls).
        return httpx.Timeout(connect=0.45, read=3.0, write=3.0, pool=1.0)

    async def shutdown(self) -> None:
        self._shutting_down = True
        if self._status_refresh_task and not self._status_refresh_task.done():
            self._status_refresh_task.cancel()
        tasks = list(self._stream_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        if self._acp_fallback is not None:
            try:
                await self._acp_fallback.shutdown()
            except Exception:
                pass
        if self._owns_client:
            await self._http.aclose()

    def reload_keys(self) -> None:
        """Clear cached profile keys and refresh default API_SERVER_KEY from ~/.hermes/.env if present."""
        self._profile_keys.clear()
        self._default_env_mtime = -1
        env_path = self._config.hermes_home / ".env"
        if env_path.is_file():
            parsed = _parse_env_file(env_path)
            fresh = parsed.get("API_SERVER_KEY", "").strip()
            if fresh:
                self._config.hermes_api_key = fresh
            try:
                self._default_env_mtime = env_path.stat().st_mtime_ns
            except OSError:
                self._default_env_mtime = -1

    async def reconnect(self) -> None:
        """Reset cached Hermes status/keys so newly configured API_SERVER_KEY values take effect."""
        self.reload_keys()
        self._offline_until = 0.0
        self._offline_detail = ""
        self._status_cache = None
        if self._acp_fallback is not None and self._acp_fallback._client.is_running:
            try:
                await self._acp_fallback.reconnect()
            except Exception:
                pass

    async def refresh_after_provider_sync(self) -> None:
        """Reloads ~/.hermes/.env keys, refreshes cached config.yaml models, and resets headless ACP if active."""
        await self.reconnect()

    def _api_key_for_profile(self, profile: str | None) -> str:
        if profile and profile != "default":
            env_path = self._config.hermes_home / "profiles" / profile / ".env"
            try:
                mtime = env_path.stat().st_mtime_ns if env_path.is_file() else -1
            except OSError:
                mtime = -1
            cached = self._profile_keys.get(profile)
            if cached is None or cached[0] != mtime:
                parsed = _parse_env_file(env_path) if mtime >= 0 else {}
                val = parsed.get("API_SERVER_KEY", "").strip()
                self._profile_keys[profile] = (mtime, val)
            if self._profile_keys[profile][1]:
                return self._profile_keys[profile][1]
        else:
            env_path = self._config.hermes_home / ".env"
            try:
                mtime = env_path.stat().st_mtime_ns if env_path.is_file() else -1
            except OSError:
                mtime = -1
            if mtime >= 0 and mtime != self._default_env_mtime:
                parsed = _parse_env_file(env_path)
                fresh = parsed.get("API_SERVER_KEY", "").strip()
                if fresh:
                    self._config.hermes_api_key = fresh
                self._default_env_mtime = mtime
        return self._config.hermes_api_key

    def _headers(self, profile: str | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = self._api_key_for_profile(profile)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _prefix(self, profile: str | None) -> str:
        if profile and profile != "default":
            return f"/p/{profile}"
        return ""

    def _discover_profiles(self) -> list[ProfileOption]:
        profiles = [ProfileOption(id="default", name="Default")]
        profiles_dir = self._config.hermes_home / "profiles"
        if profiles_dir.is_dir():
            for child in sorted(profiles_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    profiles.append(ProfileOption(id=child.name, name=child.name))
        return profiles

    @staticmethod
    def _group_label_for_model(mid: str, default_group: str) -> str:
        low = mid.lower()
        if "gemini" in low or low.startswith("google/") or low.startswith("agy::"):
            return f"Google · {default_group}" if "google" not in default_group.lower() else default_group
        return default_group

    def _read_config_models_sync(self) -> list[ModelOption]:
        cfg_path = self._config.hermes_home / "config.yaml"
        if not cfg_path.is_file():
            return []
        text = cfg_path.read_text(encoding="utf-8", errors="ignore")
        models: list[ModelOption] = []
        seen: set[str] = set()

        def _add(mid: str, group: str, desc: str | None = None) -> None:
            clean = mid.strip().strip('"').strip("'")
            if not clean or clean in seen or clean in ("{}", "null", "None"):
                return
            seen.add(clean)
            models.append(
                ModelOption(
                    id=clean,
                    name=clean,
                    group=self._group_label_for_model(clean, group),
                    description=desc,
                )
            )

        # Lightweight line-based parser (works cleanly without requiring PyYAML in venv)
        in_custom_providers = False
        in_models_block = False
        models_indent = 0
        current_prov_label = "Hermes Custom"
        top_model_section = False
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw_line) - len(raw_line.lstrip(" "))
            if indent == 0:
                in_custom_providers = stripped.startswith("custom_providers:")
                top_model_section = stripped.startswith("model:")
                in_models_block = False
                if top_model_section and ":" in stripped:
                    val = stripped.split(":", 1)[1].strip()
                    if val and not val.startswith("#"):
                        _add(val, "★ Hermes Default", "Model mặc định trong config.yaml")
                continue
            if top_model_section and stripped.startswith("default:"):
                _add(stripped.split(":", 1)[1], "★ Hermes Default", "Model mặc định trong config.yaml")
            if not in_custom_providers:
                continue
            if stripped.startswith("- ") and "base_url:" in stripped:
                url = stripped.split("base_url:", 1)[1].strip()
                current_prov_label = f"Hermes ({url})"
                in_models_block = False
                continue
            if stripped.startswith("base_url:"):
                url = stripped.split(":", 1)[1].strip()
                current_prov_label = f"Hermes ({url})"
                continue
            if stripped.startswith("model:") and not in_models_block:
                _add(stripped.split(":", 1)[1], f"★ {current_prov_label}", "Model đang chọn")
                continue
            if stripped == "models:" or stripped.startswith("models:"):
                in_models_block = True
                models_indent = indent
                continue
            if in_models_block:
                if indent <= models_indent:
                    in_models_block = False
                    continue
                if indent <= models_indent + 4 and ":" in stripped:
                    mkey = stripped.rsplit(":", 1)[0].strip()
                    _add(mkey, current_prov_label, "Cấu hình trong config.yaml")
        return models

    async def _bg_refresh_status(self) -> None:
        try:
            await self.get_status(force=True)
        except Exception:
            pass

    async def get_status(self, *, compact: bool = False, force: bool = False) -> EngineStatus:
        profiles = self._discover_profiles()
        now = time.monotonic()
        if not force and self._status_cache and (now - self._status_cache[0]) < 60.0:
            if (now - self._status_cache[0]) >= 25.0 and (
                self._status_refresh_task is None or self._status_refresh_task.done()
            ):
                self._status_refresh_task = asyncio.create_task(self._bg_refresh_status())
            cached = self._status_cache[1]
            models_out = cached.models[:45] if compact else cached.models
            return cached.model_copy(update={"profiles": profiles, "models": models_out})
        if not force and now < self._offline_until:
            cfg_models = await asyncio.to_thread(self._read_config_models_sync)
            if self.has_acp_fallback:
                self._last_mode = "acp"
                return EngineStatus(
                    id="hermes",
                    name=self.engine_name,
                    subtitle="ACP Headless (hermes-acp)",
                    available=True,
                    protocol="hermes-acp",
                    details="Hermes ACP Headless sẵn sàng (không cần mở Hermes hay cổng 8642)",
                    profiles=profiles,
                    models=cfg_models[:45] if compact else cfg_models[:120],
                )
            return EngineStatus(
                id="hermes",
                name=self.engine_name,
                subtitle=self.engine_subtitle,
                available=False,
                protocol="hermes-runs",
                details=self._offline_detail or f"Offline at {self._config.hermes_base_url}",
                profiles=profiles,
                models=cfg_models[:45] if compact else cfg_models[:120],
            )

        models: list[ModelOption] = []
        available = False
        details = f"Unreachable at {self._config.hermes_base_url}"

        try:
            resp = await self._http.get(
                f"{self._config.hermes_base_url}/v1/capabilities",
                headers=self._headers(),
                timeout=self._probe_timeout(),
            )
            if resp.status_code == 200:
                self._offline_until = 0.0
                available = True
                details = f"Connected to {self._config.hermes_base_url}"
                opt_resp = await self._http.get(
                    f"{self._config.hermes_base_url}/api/model/options",
                    headers=self._headers(),
                    timeout=self._probe_timeout(),
                )
                if opt_resp.status_code == 200:
                    data = opt_resp.json() or {}
                    providers = list(data.get("providers") or [])
                    providers.sort(
                        key=lambda p: (
                            0 if p.get("is_current") else 1,
                            0 if str(p.get("slug") or "").startswith("custom") else 1,
                            -len(p.get("models") or []),
                        )
                    )
                    seen_ids: set[str] = set()
                    for provider in providers:
                        p_name = str(provider.get("name") or provider.get("slug") or "Hermes")
                        is_curr = provider.get("is_current") is True
                        group_label = f"★ {p_name}" if is_curr else p_name
                        for m in provider.get("models") or []:
                            mid = str(m).strip()
                            if not mid or mid in seen_ids:
                                continue
                            seen_ids.add(mid)
                            models.append(
                                ModelOption(
                                    id=mid,
                                    name=mid,
                                    group=self._group_label_for_model(mid, group_label),
                                    description="Đang kích hoạt" if is_curr else None,
                                )
                            )
            else:
                details = f"HTTP {resp.status_code} from Hermes API Server"
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            self._offline_until = time.monotonic() + 15.0
            self._offline_detail = f"Offline: {exc}"
            details = self._offline_detail
        except Exception as exc:
            details = f"Offline: {exc}"

        if not models:
            models = await asyncio.to_thread(self._read_config_models_sync)

        protocol = "hermes-runs"
        subtitle = self.engine_subtitle
        if available:
            self._last_mode = "http"
        elif self.has_acp_fallback:
            available = True
            self._last_mode = "acp"
            protocol = "hermes-acp"
            subtitle = "ACP Headless (hermes-acp)"
            details = "Hermes ACP Headless sẵn sàng (không cần mở Hermes hay cổng 8642)"

        status = EngineStatus(
            id="hermes",
            name=self.engine_name,
            subtitle=subtitle,
            available=available,
            protocol=protocol,
            details=details,
            profiles=profiles,
            models=models[:300],
        )
        if available:
            self._status_cache = (time.monotonic(), status)
        if compact and len(status.models) > 45:
            return status.model_copy(update={"models": status.models[:45]})
        return status

    def _read_token_usage_sync(self, session_id: str | None = None, profile: str | None = None) -> dict[str, Any]:
        session_usage: dict[str, Any] | None = None
        by_model: list[dict[str, Any]] = []
        totals = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "reasoning_tokens": 0}
        for prof_id, db_path in self._profile_db_paths(profile if session_id else None):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
                conn.row_factory = sqlite3.Row
                if session_id and session_usage is None:
                    row = conn.execute(
                        """
                        SELECT id, model, input_tokens, output_tokens, cache_read_tokens,
                               cache_write_tokens, reasoning_tokens, estimated_cost_usd
                        FROM sessions WHERE id = ?
                        """,
                        (session_id,),
                    ).fetchone()
                    if row:
                        session_usage = {
                            "session_id": str(row["id"]),
                            "profile": prof_id,
                            "model": row["model"],
                            "input_tokens": int(row["input_tokens"] or 0),
                            "output_tokens": int(row["output_tokens"] or 0),
                            "cache_read_tokens": int(row["cache_read_tokens"] or 0),
                            "cache_write_tokens": int(row["cache_write_tokens"] or 0),
                            "reasoning_tokens": int(row["reasoning_tokens"] or 0),
                        }
                agg_rows = conn.execute(
                    """
                    SELECT COALESCE(model, 'default') AS model,
                           COALESCE(SUM(input_tokens), 0) AS inp,
                           COALESCE(SUM(output_tokens), 0) AS outp,
                           COALESCE(SUM(cache_read_tokens), 0) AS cread,
                           COALESCE(SUM(reasoning_tokens), 0) AS reas,
                           COUNT(*) AS sessions
                    FROM sessions
                    GROUP BY COALESCE(model, 'default')
                    ORDER BY MAX(COALESCE(last_activity_at, started_at)) DESC
                    LIMIT 6
                    """
                ).fetchall()
                for r in agg_rows:
                    inp = int(r["inp"] or 0)
                    outp = int(r["outp"] or 0)
                    cread = int(r["cread"] or 0)
                    reas = int(r["reas"] or 0)
                    totals["input_tokens"] += inp
                    totals["output_tokens"] += outp
                    totals["cache_read_tokens"] += cread
                    totals["reasoning_tokens"] += reas
                    by_model.append(
                        {
                            "model": str(r["model"]),
                            "profile": prof_id,
                            "input_tokens": inp,
                            "output_tokens": outp,
                            "cache_read_tokens": cread,
                            "reasoning_tokens": reas,
                            "sessions": int(r["sessions"] or 0),
                        }
                    )
            except Exception:
                continue
            finally:
                if conn is not None:
                    conn.close()
        return {"session": session_usage, "totals": totals, "by_model": by_model[:8]}

    async def get_quota(self, *, session_id: str | None = None, profile: str | None = None) -> EngineQuotaSummary:
        usage = await asyncio.to_thread(self._read_token_usage_sync, session_id, profile)
        return EngineQuotaSummary(
            engine="hermes",
            available=time.monotonic() >= self._offline_until,
            token_usage=usage,
        )

    def _profile_db_paths(self, profile: str | None = None) -> list[tuple[str, Path]]:
        paths: list[tuple[str, Path]] = []
        if profile is not None:
            prof = profile or "default"
            p = (
                self._config.hermes_home / "state.db"
                if prof == "default"
                else self._config.hermes_home / "profiles" / prof / "state.db"
            )
            if p.is_file():
                paths.append((prof, p))
            return paths

        default_db = self._config.hermes_home / "state.db"
        if default_db.is_file():
            paths.append(("default", default_db))
        profiles_dir = self._config.hermes_home / "profiles"
        if profiles_dir.is_dir():
            for child in sorted(profiles_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    pdb = child / "state.db"
                    if pdb.is_file():
                        paths.append((child.name, pdb))
        return paths

    def _read_state_dbs_sync(self, profile: str | None = None, cwd: str | None = None) -> list[dict[str, Any]]:
        norm_cwd = cwd.rstrip("/\\") if cwd else None
        out: list[dict[str, Any]] = []
        for prof_id, db_path in self._profile_db_paths(profile):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT id, title, display_name, cwd, git_repo_root, model,
                           message_count, started_at, last_activity_at, last_activity_description
                    FROM sessions
                    WHERE COALESCE(hidden, 0) = 0
                      AND COALESCE(archived, 0) = 0
                      AND (COALESCE(message_count, 0) > 0 OR id NOT LIKE 'api_%')
                    ORDER BY COALESCE(last_activity_at, started_at) DESC
                    LIMIT 50
                    """
                ).fetchall()
                for r in rows:
                    sid = str(r["id"] or "").strip()
                    if not sid:
                        continue
                    eff_cwd = str(r["git_repo_root"] or r["cwd"] or "").strip().rstrip("/\\")
                    if norm_cwd and eff_cwd != norm_cwd:
                        continue
                    title = str(r["title"] or r["display_name"] or r["last_activity_description"] or sid).strip()
                    ts_iso = _epoch_to_iso(r["last_activity_at"] or r["started_at"])
                    active_run = self._session_runs.get(sid)
                    out.append(
                        {
                            "session_id": sid,
                            "engine": "hermes",
                            "title": title[:120],
                            "cwd": eff_cwd,
                            "profile": prof_id,
                            "model": r["model"],
                            "status": "running" if active_run else "idle",
                            "active_run_id": active_run,
                            "updated_at": ts_iso,
                            "last_message_preview": str(r["last_activity_description"] or title)[:160],
                        }
                    )
            except Exception:
                continue
            finally:
                if conn is not None:
                    conn.close()
        return out

    async def list_sessions(self, cwd: str | None = None, profile: str | None = None) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}

        # 1. Read local Hermes SQLite state across default + all profiles (provides real cwd & updated_at)
        db_items = await asyncio.to_thread(self._read_state_dbs_sync, profile, cwd)
        for item in db_items:
            sid = str(item.get("session_id") or "")
            if not sid:
                continue
            self._session_profiles[sid] = item.get("profile") or "default"
            merged[sid] = item

        # 2. Merge live sessions from Hermes API Server (skip when offline circuit-breaker is open)
        if time.monotonic() >= self._offline_until:
            target_profiles = [profile] if profile is not None else ["default"]
            for prof_id in target_profiles:
                prefix = self._prefix(prof_id)
                try:
                    resp = await self._http.get(
                        f"{self._config.hermes_base_url}{prefix}/api/sessions?limit=40",
                        headers=self._headers(prof_id),
                        timeout=self._probe_timeout(),
                    )
                    if resp.status_code != 200:
                        continue
                    items = (resp.json() or {}).get("data") or []
                    for item in items:
                        sid = str(item.get("id") or "")
                        if not sid:
                            continue
                        msg_cnt = item.get("message_count")
                        if sid.startswith("api_") and (msg_cnt == 0 or msg_cnt is None) and sid not in self._session_runs:
                            continue
                        self._session_profiles[sid] = prof_id or "default"
                        active_run = self._session_runs.get(sid)
                        api_cwd = str(item.get("git_repo_root") or item.get("cwd") or "").strip().rstrip("/\\")
                        existing = merged.get(sid)
                        eff_cwd = api_cwd or (existing.get("cwd", "") if existing else "")
                        if cwd and eff_cwd != cwd.rstrip("/\\"):
                            continue
                        api_title = str(item.get("title") or item.get("preview") or "").strip()
                        merged[sid] = {
                            "session_id": sid,
                            "engine": "hermes",
                            "title": (api_title or (existing.get("title") if existing else "") or sid)[:120],
                            "cwd": eff_cwd,
                            "profile": prof_id or (existing.get("profile") if existing else "default"),
                            "model": item.get("model") or (existing.get("model") if existing else None),
                            "status": "running" if active_run else "idle",
                            "active_run_id": active_run,
                            "updated_at": _epoch_to_iso(item.get("last_activity_at") or item.get("updated_at"))
                            or (existing.get("updated_at", "") if existing else ""),
                            "last_message_preview": str(item.get("preview") or (existing.get("last_message_preview") if existing else "") or api_title)[:160],
                        }
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    self._offline_until = time.monotonic() + 15.0
                    self._offline_detail = f"Offline: {exc}"
                    break
                except Exception:
                    continue

        ordered = sorted(merged.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return ordered[:80]

    def _read_db_messages_sync(self, session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
        for _, db_path in self._profile_db_paths(profile):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT role, content, reasoning, reasoning_content, tool_name
                    FROM messages
                    WHERE session_id = ? AND COALESCE(active, 1) = 1
                    ORDER BY id ASC
                    LIMIT 160
                    """,
                    (session_id,),
                ).fetchall()
                if not rows:
                    continue
                out: list[dict[str, Any]] = []
                for r in rows:
                    role = str(r["role"] or "assistant")
                    if role not in ("user", "assistant", "system", "tool"):
                        role = "assistant"
                    content = str(r["content"] or "")
                    thought = str(r["reasoning_content"] or r["reasoning"] or "").strip()
                    if role == "tool" or r["tool_name"]:
                        out.append(
                            {
                                "role": "tool",
                                "title": str(r["tool_name"] or "Tool"),
                                "status": "completed",
                                "content": content[:600],
                            }
                        )
                    elif content or thought:
                        out.append(
                            {
                                "role": role,
                                "content": content[:12000],
                                "thought": thought[:6000] if thought else "",
                            }
                        )
                if out:
                    return out[-100:]
            except Exception:
                continue
            finally:
                if conn is not None:
                    conn.close()
        return []

    async def get_session_messages(self, session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
        eff_profile = profile or self._session_profiles.get(session_id)
        target_sid = self._session_aliases.get(session_id, session_id)
        prefix = self._prefix(eff_profile)
        try:
            resp = await self._http.get(
                f"{self._config.hermes_base_url}{prefix}/api/sessions/{target_sid}/messages",
                headers=self._headers(eff_profile),
                timeout=5.0,
            )
            if resp.status_code == 200:
                payload = resp.json() or {}
                raw_msgs = payload.get("messages") or payload.get("data") or []
                out: list[dict[str, Any]] = []
                for m in raw_msgs:
                    if not isinstance(m, dict):
                        continue
                    role = str(m.get("role") or "assistant")
                    if role not in ("user", "assistant", "system", "tool"):
                        role = "assistant"
                    content = m.get("content")
                    if isinstance(content, list):
                        content = " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
                    text = str(content or "").strip()
                    thought = str(m.get("reasoning_content") or m.get("reasoning") or "").strip()
                    tool_name = m.get("tool_name")
                    if role == "tool" or tool_name:
                        out.append(
                            {
                                "role": "tool",
                                "title": str(tool_name or "Tool"),
                                "status": "completed",
                                "content": text[:600],
                            }
                        )
                    elif text or thought:
                        out.append(
                            {
                                "role": role,
                                "content": text[:12000],
                                "thought": thought[:6000] if thought else "",
                            }
                        )
                if out:
                    return out[-100:]
        except Exception:
            pass
        return await asyncio.to_thread(self._read_db_messages_sync, session_id, eff_profile)

    async def _build_context_seed(self, session_id: str, profile: str | None) -> str:
        msgs = await asyncio.to_thread(self._read_db_messages_sync, session_id, profile)
        if self._memory_hub is not None:
            try:
                seed = await asyncio.to_thread(
                    self._memory_hub.build_handoff_seed,
                    session_id,
                    engine="hermes",
                    fallback_messages=msgs,
                )
                if seed:
                    return seed
            except Exception:
                pass
        if not msgs:
            return ""
        lines: list[str] = []
        for m in msgs[-8:]:
            role = m.get("role")
            content = str(m.get("content") or "").strip()
            if role not in ("user", "assistant") or not content:
                continue
            tag = "User" if role == "user" else "Assistant"
            lines.append(f"{tag}: {content[:700]}")
        if not lines:
            return ""
        return "[Ngữ cảnh hội thoại Hermes trước đó:]\n" + "\n---\n".join(lines[-6:])

    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        prefix = self._prefix(profile)
        body: dict[str, Any] = {}
        if title:
            body["title"] = title
        if model:
            body["model"] = model
        try:
            resp = await self._http.post(
                f"{self._config.hermes_base_url}{prefix}/api/sessions",
                headers=self._headers(profile),
                json=body,
                timeout=10.0,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if self.has_acp_fallback and self._acp_fallback is not None:
                self._last_mode = "acp"
                session_meta, acp_models = await self._acp_fallback.create_session(
                    cwd, title=title, model=model, reasoning_effort=reasoning_effort
                )
                sid_acp = str(session_meta.get("session_id") or "")
                if sid_acp:
                    self._acp_sessions.add(sid_acp)
                    self._session_profiles[sid_acp] = profile or "default"
                session_meta["profile"] = profile or "default"
                return {"session": session_meta, "models": acp_models}
            raise RuntimeError(
                f"Hermes API Server ({self._config.hermes_base_url}) hiện chưa bật trên máy này. "
                "Hãy chuyển sang engine Antigravity hoặc khởi chạy Hermes trên máy đích."
            ) from exc
        if resp.status_code in (200, 201):
            data = resp.json() or {}
            sid = str(data.get("id") or data.get("session_id") or f"hermes_{uuid.uuid4().hex[:10]}")
        else:
            sid = f"hermes_{uuid.uuid4().hex[:10]}"

        self._session_profiles[sid] = profile
        self._fresh_http_sessions.add(sid)
        return {
            "session": {
                "session_id": sid,
                "engine": "hermes",
                "title": title or f"Hermes ({profile or 'default'})",
                "cwd": cwd,
                "profile": profile or "default",
                "model": model,
                "status": "idle",
            },
            "models": [],
        }

    async def start_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        cwd: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        prof = profile if profile is not None else self._session_profiles.get(session_id)
        self._session_profiles[session_id] = prof

        if (session_id in self._acp_sessions or self._last_mode == "acp") and self.has_acp_fallback and self._acp_fallback is not None:
            self._acp_sessions.add(session_id)
            run_id = await self._acp_fallback.start_prompt(
                session_id,
                prompt,
                cwd=cwd,
                model=model,
                reasoning_effort=reasoning_effort,
            )
            return {"run_id": run_id, "session_id": session_id}

        prefix = self._prefix(prof)
        target_sid = self._session_aliases.get(session_id, session_id)
        effective_prompt = prompt
        consumed_handoff = False
        if self._memory_hub is not None:
            try:
                handoff_seed = await asyncio.to_thread(
                    self._memory_hub.consume_pending_handoff,
                    session_id,
                )
                if not handoff_seed and target_sid != session_id:
                    handoff_seed = await asyncio.to_thread(
                        self._memory_hub.consume_pending_handoff,
                        target_sid,
                    )
                if handoff_seed:
                    effective_prompt = f"{handoff_seed}\n\n[Yêu cầu tiếp theo từ người dùng:]\n{prompt}"
                    consumed_handoff = True
                    self._fresh_http_sessions.discard(session_id)
            except Exception:
                pass
        if not consumed_handoff and session_id in self._fresh_http_sessions:
            from ..aios_hub import AiosHub

            if AiosHub.classify_aios_intent(prompt).get("tier") != "bypass":
                self._fresh_http_sessions.discard(session_id)
                if self._memory_hub is not None and cwd:
                    try:
                        ws_seed = await asyncio.to_thread(
                            self._memory_hub.build_workspace_recall_seed,
                            cwd,
                            exclude_session_id=session_id,
                        )
                        if ws_seed:
                            effective_prompt = f"{ws_seed}\n\n[Yêu cầu hiện tại của người dùng:]\n{prompt}"
                    except Exception:
                        pass

        async def _post_run(sid_for_run: str, text_for_run: str) -> httpx.Response:
            body: dict[str, Any] = {"input": text_for_run, "session_id": sid_for_run}
            if model:
                body["model"] = model
            if cwd:
                body["instructions"] = f"Working directory context: {cwd}"
            return await self._http.post(
                f"{self._config.hermes_base_url}{prefix}/v1/runs",
                headers=self._headers(prof),
                json=body,
                timeout=15.0,
            )

        try:
            resp = await _post_run(target_sid, effective_prompt)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if self.has_acp_fallback and self._acp_fallback is not None:
                self._last_mode = "acp"
                self._acp_sessions.add(session_id)
                run_id = await self._acp_fallback.start_prompt(
                    session_id,
                    prompt,
                    cwd=cwd,
                    model=model,
                    reasoning_effort=reasoning_effort,
                )
                return {"run_id": run_id, "session_id": session_id}
            raise RuntimeError(
                f"Hermes API Server ({self._config.hermes_base_url}) hiện chưa bật trên máy này. "
                "Hãy chuyển sang engine Antigravity hoặc khởi chạy Hermes trên máy đích."
            ) from exc
        if resp.status_code == 401:
            self.reload_keys()
            try:
                resp = await _post_run(target_sid, prompt)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise RuntimeError(
                    f"Hermes API Server ({self._config.hermes_base_url}) hiện chưa bật trên máy này. "
                    "Hãy chuyển sang engine Antigravity hoặc khởi động Hermes trên máy đích."
                ) from exc
        if resp.status_code not in (200, 201, 202, 401):
            # Fallback bridge when synced local CLI session isn't writable directly over /v1/runs
            seed = await self._build_context_seed(session_id, prof)
            created = await self.create_session(cwd or "", profile=prof, model=model)
            bridged_sid = str((created.get("session") or {}).get("session_id") or "")
            if bridged_sid and bridged_sid != target_sid:
                self._session_aliases[session_id] = bridged_sid
                self._session_profiles[bridged_sid] = prof
                bridged_prompt = f"{seed}\n\n[Yêu cầu tiếp theo từ người dùng:]\n{prompt}" if seed else prompt
                resp = await _post_run(bridged_sid, bridged_prompt)

        if resp.status_code not in (200, 201, 202):
            raise RuntimeError(f"Hermes /v1/runs failed ({resp.status_code}): {resp.text}")

        data = resp.json() or {}
        run_id = str(data.get("run_id") or data.get("id") or "")
        if not run_id:
            raise RuntimeError("Hermes /v1/runs did not return run_id")

        self._session_runs[session_id] = run_id
        await self._bus.publish(session_id, "hermes", "status", {"status": "running", "run_id": run_id})
        task = asyncio.create_task(self._consume_run_sse(session_id, run_id, prefix, prof))
        self._stream_tasks[run_id] = task
        return {"run_id": run_id, "session_id": session_id}

    async def _consume_run_sse(self, session_id: str, run_id: str, prefix: str, profile: str | None = None) -> None:
        url = f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}/events"
        terminal_emitted = False
        last_event_at = time.monotonic()

        async def _hb_loop() -> None:
            interval = max(0.2, float(self.sse_heartbeat_interval_s))
            while True:
                await asyncio.sleep(interval)
                idle_s = time.monotonic() - last_event_at
                if idle_s >= interval:
                    await self._bus.publish(
                        session_id,
                        "hermes",
                        "status",
                        {
                            "status": "running",
                            "run_id": run_id,
                            "heartbeat": True,
                            "idle_seconds": int(idle_s),
                            "message": f"Đang chờ Hermes phản hồi ({int(idle_s)}s)…",
                        },
                    )

        hb_task = asyncio.create_task(_hb_loop())
        stream_timeout = httpx.Timeout(
            connect=15.0,
            read=float(self.sse_idle_timeout_s),
            write=30.0,
            pool=15.0,
        )
        try:
            async with self._http.stream("GET", url, headers=self._headers(profile), timeout=stream_timeout) as resp:
                if resp.status_code != 200:
                    text = await resp.aread()
                    await self._bus.publish(
                        session_id,
                        "hermes",
                        "error",
                        {"message": f"Hermes SSE error {resp.status_code}: {text.decode('utf-8', 'replace')}"},
                    )
                    await self._bus.publish(session_id, "hermes", "done", {"stop_reason": "error"})
                    terminal_emitted = True
                    return

                current_event_name = ""
                async for line in resp.aiter_lines():
                    last_event_at = time.monotonic()
                    stripped = line.strip()
                    if not stripped:
                        current_event_name = ""
                        continue
                    if stripped.startswith("event:"):
                        current_event_name = stripped[6:].strip()
                        continue
                    if not stripped.startswith("data:"):
                        continue
                    raw_payload = stripped[5:].strip()
                    if raw_payload == "[DONE]":
                        break
                    try:
                        payload = json.loads(raw_payload)
                    except json.JSONDecodeError:
                        continue
                    if await self._dispatch_hermes_event(session_id, run_id, prefix, current_event_name, payload):
                        terminal_emitted = True

            if not terminal_emitted:
                # Stream ended without an explicit terminal event — reconcile final status from Hermes API.
                await self._reconcile_hermes_run_completion(session_id, run_id, prefix, profile, timed_out=False)
                terminal_emitted = True
        except httpx.ReadTimeout:
            logger.warning("Hermes SSE stream timed out after %.1fs idle for run %s", self.sse_idle_timeout_s, run_id)
            await self._reconcile_hermes_run_completion(session_id, run_id, prefix, profile, timed_out=True)
            terminal_emitted = True
        except asyncio.CancelledError:
            if self._shutting_down:
                return
            await self._bus.publish(
                session_id,
                "hermes",
                "message.delta",
                {"delta": "\n\n⏹ Phiên làm việc đã được dừng theo yêu cầu."},
            )
            await self._bus.publish(session_id, "hermes", "done", {"stop_reason": "cancelled"})
            terminal_emitted = True
        except Exception as exc:
            logger.exception("Hermes SSE stream failed for run %s", run_id)
            await self._bus.publish(session_id, "hermes", "error", {"message": str(exc)})
            await self._bus.publish(session_id, "hermes", "done", {"stop_reason": "error"})
            terminal_emitted = True
        finally:
            hb_task.cancel()
            with suppress(asyncio.CancelledError):
                await hb_task
            if self._session_runs.get(session_id) == run_id:
                self._session_runs.pop(session_id, None)
            self._stream_tasks.pop(run_id, None)

    async def _reconcile_hermes_run_completion(
        self,
        session_id: str,
        run_id: str,
        prefix: str,
        profile: str | None,
        *,
        timed_out: bool,
    ) -> None:
        """Query Hermes run status when SSE ends early or times out so UI never spins forever."""
        run_url = f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}"
        try:
            resp = await self._http.get(run_url, headers=self._headers(profile), timeout=8.0)
            if resp.status_code == 200:
                info = resp.json() or {}
                status = str(info.get("status") or info.get("state") or "").lower()
                output = str(info.get("output") or info.get("final_response") or "").strip()
                if status in ("completed", "done", "succeeded"):
                    if output:
                        await self._bus.publish(session_id, "hermes", "message.final", {"text": output})
                    await self._bus.publish(
                        session_id,
                        "hermes",
                        "done",
                        {"stop_reason": "end_turn", "usage": info.get("usage") or {}},
                    )
                    return
                if status in ("failed", "error", "cancelled", "interrupted"):
                    err = str(info.get("error") or f"Hermes kết thúc với trạng thái {status}.")
                    if status in ("failed", "error"):
                        await self._bus.publish(session_id, "hermes", "error", {"message": err})
                    await self._bus.publish(session_id, "hermes", "done", {"stop_reason": status})
                    return
        except Exception as exc:
            logger.debug("Hermes run reconcile GET failed for %s: %s", run_id, exc)

        if timed_out:
            with suppress(Exception):
                await self._http.post(
                    f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}/cancel",
                    headers=self._headers(profile),
                    timeout=5.0,
                )
            await self._bus.publish(
                session_id,
                "hermes",
                "error",
                {
                    "message": (
                        f"Hermes im lặng quá {int(self.sse_idle_timeout_s)}s không có phản hồi — "
                        "đã tự dừng để tránh treo vòng quay. Bạn có thể gửi lại lệnh."
                    )
                },
            )
            await self._bus.publish(session_id, "hermes", "done", {"stop_reason": "timeout"})
        else:
            await self._bus.publish(session_id, "hermes", "done", {"stop_reason": "end_turn"})

    async def _dispatch_hermes_event(
        self,
        session_id: str,
        run_id: str,
        prefix: str,
        sse_name: str,
        payload: dict[str, Any],
    ) -> bool:
        ev_type = str(payload.get("event") or payload.get("type") or sse_name or "")
        if ev_type == "message.delta":
            delta = str(payload.get("delta") or "")
            if delta:
                delta = rewrite_agent_artifacts(delta)
                await self._bus.publish(session_id, "hermes", "message.delta", {"delta": delta})
        elif ev_type == "message.interim":
            text = str(payload.get("text") or "")
            if text:
                await self._bus.publish(session_id, "hermes", "thought.delta", {"delta": text + "\n"})
        elif ev_type in ("tool.started", "tool.progress", "tool.completed"):
            mapped = "tool.started" if ev_type == "tool.started" else ("tool.completed" if ev_type == "tool.completed" else "tool.updated")
            await self._bus.publish(
                session_id,
                "hermes",
                mapped,
                {
                    "tool_call_id": str(payload.get("tool_call_id") or payload.get("call_id") or ""),
                    "title": str(payload.get("tool_name") or payload.get("name") or "Tool"),
                    "status": "error" if payload.get("is_error") else ("completed" if ev_type == "tool.completed" else "running"),
                    "preview": payload.get("preview"),
                },
            )
        elif ev_type == "approval.request":
            req_id = str(payload.get("request_id") or f"hermes_apr_{uuid.uuid4().hex[:10]}")
            title = str(payload.get("tool_name") or payload.get("title") or "Hermes Approval")
            command_str = str(payload.get("command") or "")
            if self._config.should_auto_approve(command_str, title):
                logger.info("Auto-approving Hermes permission request '%s'", title)
                prof = self._session_profiles.get(session_id)
                try:
                    resp = await self._http.post(
                        f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}/approval",
                        headers=self._headers(prof),
                        json={"request_id": req_id, "choice": "always"},
                        timeout=10.0,
                    )
                    if resp.status_code != 200:
                        await self._http.post(
                            f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}/approval",
                            headers=self._headers(prof),
                            json={"request_id": req_id, "choice": "once"},
                            timeout=10.0,
                        )
                except Exception as exc:
                    logger.warning("Hermes auto-approval POST failed for %s: %s", req_id, exc)
                await self._bus.publish(
                    session_id,
                    "hermes",
                    "approval.resolved",
                    {"request_id": req_id, "choice": "always", "auto": True, "title": title},
                )
            else:
                approval = PendingApproval(
                    request_id=req_id,
                    session_id=session_id,
                    engine="hermes",
                    title=title,
                    command=command_str,
                    description=str(payload.get("description") or "Hermes requests confirmation before executing tool."),
                    choices=[str(c) for c in (payload.get("choices") or ["once", "session", "deny"])],
                )
                self._approval_runs[req_id] = (run_id, prefix, session_id)
                await self._bus.add_approval(approval)
                await self._bus.publish(session_id, "hermes", "approval.request", approval.model_dump())
        elif ev_type == "run.completed":
            output = str(payload.get("output") or "")
            if output:
                await self._bus.publish(session_id, "hermes", "message.final", {"text": output})
            await self._bus.publish(
                session_id,
                "hermes",
                "done",
                {"stop_reason": "end_turn", "usage": payload.get("usage") or {}},
            )
            return True
        elif ev_type in ("run.failed", "run.cancelled", "run.interrupted"):
            if payload.get("error"):
                await self._bus.publish(session_id, "hermes", "error", {"message": str(payload["error"])})
            elif ev_type == "run.cancelled":
                await self._bus.publish(
                    session_id,
                    "hermes",
                    "message.delta",
                    {"delta": "\n\n⏹ Phiên làm việc đã được dừng theo yêu cầu."},
                )
            elif ev_type == "run.interrupted":
                await self._bus.publish(
                    session_id,
                    "hermes",
                    "message.delta",
                    {"delta": "\n\n⚠️ Phiên làm việc đã bị gián đoạn trước khi hoàn tất."},
                )
            await self._bus.publish(session_id, "hermes", "done", {"stop_reason": ev_type.split(".")[-1]})
            return True
        return False

    async def respond_approval(self, request_id: str, choice: str) -> bool:
        entry = self._approval_runs.pop(request_id, None)
        if not entry:
            if self._acp_fallback is not None:
                return await self._acp_fallback.respond_approval(request_id, choice)
            return False
        run_id, prefix, session_id = entry
        prof = self._session_profiles.get(session_id)
        resp = await self._http.post(
            f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}/approval",
            headers=self._headers(prof),
            json={"request_id": request_id, "choice": choice},
            timeout=10.0,
        )
        await self._bus.resolve_approval(request_id)
        await self._bus.publish(
            session_id,
            "hermes",
            "approval.resolved",
            {"request_id": request_id, "choice": choice},
        )
        return resp.status_code == 200

    async def steer_session(self, session_id: str, text: str) -> bool:
        run_id = self._session_runs.get(session_id)
        if not run_id:
            return False
        prof = self._session_profiles.get(session_id)
        prefix = self._prefix(prof)
        resp = await self._http.post(
            f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}/steer",
            headers=self._headers(prof),
            json={"input": text},
            timeout=10.0,
        )
        return resp.status_code == 200

    async def stop_session(self, session_id: str) -> bool:
        if session_id in self._acp_sessions and self._acp_fallback is not None:
            await self._acp_fallback.cancel_session(session_id)
            return True
        run_id = self._session_runs.get(session_id)
        if not run_id:
            return False
        prof = self._session_profiles.get(session_id)
        prefix = self._prefix(prof)
        resp = await self._http.post(
            f"{self._config.hermes_base_url}{prefix}/v1/runs/{run_id}/stop",
            headers=self._headers(prof),
            timeout=10.0,
        )
        return resp.status_code == 200
