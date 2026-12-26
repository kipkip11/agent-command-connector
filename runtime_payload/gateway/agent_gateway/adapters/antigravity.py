from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from ..acp_client import AcpAdapterBase
from ..antigravity_profiles import (
    AntigravityProfileManager,
    AntigravityRemoteLoginManager,
    DEFAULT_PROFILE_ID,
    extract_email_from_gemini_dir,
)
from ..config import GatewayConfig
from ..models import (
    EngineQuotaSummary,
    EngineStatus,
    ModelOption,
    ProfileOption,
    QuotaBucket,
    QuotaGroup,
)

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_META_TAG_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL)
_AUTH_EMAIL_RE = re.compile(r"Signed in as\s+([^\s(]+)", re.IGNORECASE)
_CLI_MODEL_LINE_RE = re.compile(r"^\s*([a-z0-9][a-z0-9._-]+)\s{2,}(.+?)\s*$")


def _infer_antigravity_group(model_id: str, name: str) -> str:
    low = f"{model_id} {name}".lower()
    if "orchestrator" in low:
        return "Google · Orchestrator"
    if "claude" in low:
        return "Anthropic · Claude 5.5"
    if "neon" in low:
        return "Google · Gemini 4 Neon"
    if "carbon" in low:
        return "Google · Gemini 4 Carbon"
    if "hydrogen" in low:
        return "Google · Gemini 4 Hydrogen"
    if "gemini" in low:
        return "Google · Gemini"
    return "Antigravity"


def _default_antigravity_models() -> list[ModelOption]:
    raw = [
        ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
        ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
        ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
        ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
        ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
        ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
        ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
        ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
        ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
        ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
        ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
        ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
        ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
        ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
        ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
        ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
        ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
        ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
        ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
        ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ]
    return [ModelOption(id=mid, name=label, group=_infer_antigravity_group(mid, label)) for mid, label in raw]


def _file_uri_to_path(uri: str) -> str:
    raw = uri.strip()
    if not raw:
        return ""
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        path = unquote(parsed.path or "")
        # Normalize Windows /C:/... URI path
        if len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return path
    return raw


_MAC_TMPDIR_RE = re.compile(r"^(?:/private)?/var/folders/[^/]+/[^/]+/T$", re.IGNORECASE)
_WIN_TMPDIR_RE = re.compile(r"^[a-zA-Z]:/Users/[^/]+/AppData/Local/Temp$", re.IGNORECASE)


def _is_ephemeral_proxy_path(raw_path: str) -> bool:
    norm = _file_uri_to_path(raw_path).replace("\\", "/").rstrip("/")
    if not norm:
        return False
    low = norm.lower()
    if "/.switch-google/agy-proxy" in low or "/.switch-google/agy-profiles" in low:
        return True
    if low in ("/tmp", "/private/tmp"):
        return True
    if _MAC_TMPDIR_RE.match(norm) or _WIN_TMPDIR_RE.match(norm):
        return True
    return False


def is_ephemeral_proxy_workspace(raw_uris_or_cwd: str) -> bool:
    """Returns True when a session workspace belongs solely to an ephemeral LLM proxy (e.g. switch-google)."""
    raw = (raw_uris_or_cwd or "").strip()
    if not raw:
        return False
    if raw.startswith("["):
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, list):
                items = [str(u).strip() for u in decoded if str(u).strip()]
                return bool(items) and all(_is_ephemeral_proxy_path(u) for u in items)
        except json.JSONDecodeError:
            pass
    return _is_ephemeral_proxy_path(raw)


def _pick_best_workspace(raw_uris: str, roots: list[Path]) -> str:
    if not raw_uris:
        return ""
    candidates: list[str] = []
    try:
        decoded = json.loads(raw_uris)
        if isinstance(decoded, list):
            candidates = [_file_uri_to_path(str(u)) for u in decoded]
    except json.JSONDecodeError:
        candidates = [_file_uri_to_path(raw_uris)]

    cleaned = [c.rstrip("/\\") for c in candidates if c]
    if not cleaned:
        return ""
    root_strs = {str(r).rstrip("/\\") for r in roots}
    # Prefer a specific project subfolder over generic root folders like ~/Development
    non_roots = [c for c in cleaned if c not in root_strs]
    pool = non_roots or cleaned
    pool.sort(key=lambda s: len(s), reverse=True)
    return pool[0]


def _clean_user_text(raw: str) -> str:
    m = _USER_REQ_RE.search(raw)
    if m:
        return m.group(1).strip()
    cleaned = _META_TAG_RE.sub("", raw).strip()
    return cleaned


def _norm_iso(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    return text.replace(" ", "T", 1) if len(text) > 10 and text[10] == " " else text


class AntigravityAdapter(AcpAdapterBase):
    """Adapter for Antigravity IDE / CLI (`agy acp` + optional IDE ConversationService)."""

    engine_id = "antigravity"
    engine_name = "Antigravity IDE"
    engine_subtitle = "ACP v1 + IDE ConversationService"

    def __init__(self, config: GatewayConfig, bus: Any, memory_hub: Any | None = None) -> None:
        self.profiles = AntigravityProfileManager(config.state_dir)
        self.login_manager = AntigravityRemoteLoginManager(self.profiles)
        cmd = self.profiles.build_acp_command(config.agy_bin)
        super().__init__(
            cmd,
            bus,
            auth_method_id="oauth-personal",
            approval_decider=config.should_auto_approve,
            memory_hub=memory_hub,
        )
        self._config = config
        self._apply_active_profile_to_client()
        self._cached_models: list[ModelOption] = _default_antigravity_models()
        self._models_refreshed_at: float = 0.0
        self._models_refresh_task: asyncio.Task[None] | None = None
        active_rec = self.profiles.get_profile(self.profiles.active_profile_id)
        self._auth_email: str | None = (active_rec.email or None) if active_rec else None
        self._auth_tier: str | None = (active_rec.tier or None) if active_rec else None
        self._auth_checked_at: float = 0.0
        self._auth_refresh_task: asyncio.Task[None] | None = None
        self._quota_cache: EngineQuotaSummary | None = None
        self._quota_fetched_at: float = 0.0
        self._quota_task: asyncio.Task[EngineQuotaSummary | None] | None = None
        self._ide_summary_cache: tuple[tuple[int, int, str | None], list[dict[str, Any]]] | None = None
        self._acp_list_refresh_task: asyncio.Task[Any] | None = None
        self._prewarm_task: asyncio.Task[None] | None = None

    def _schedule_prewarm(self) -> None:
        """Warm up `agy acp` in background so the next prompt starts with zero cold-start wait."""
        if not self.is_configured:
            return
        if self._prewarm_task and not self._prewarm_task.done():
            self._prewarm_task.cancel()

        async def _warm() -> None:
            try:
                await self._client.ensure_started()
            except Exception:
                pass

        try:
            self._prewarm_task = asyncio.create_task(_warm())
        except RuntimeError:
            self._prewarm_task = None

    def _apply_active_profile_to_client(self) -> None:
        pid = self.profiles.active_profile_id
        cmd = self.profiles.build_acp_command(self._config.agy_bin, pid)
        overrides, removals = self.profiles.build_acp_env_overrides(pid)
        self._command = cmd
        self._client.reconfigure(
            command=cmd,
            auth_method_id="oauth-personal",
            env_overrides=overrides,
            env_removals=removals,
        )

    async def shutdown(self) -> None:
        for task in (self._models_refresh_task, self._auth_refresh_task, self._quota_task, self._prewarm_task):
            if task and not task.done():
                task.cancel()
        await self.login_manager.shutdown()
        await super().shutdown()

    def _spawn_agy(self, *args: str, profile_id: str | None = None):
        cmd = [self._config.agy_bin, *args]
        if sys.platform == "win32" and cmd[0].lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]
        env = self.profiles.build_cli_env(profile_id)
        sub_kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": env,
        }
        if sys.platform == "win32":
            sub_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return asyncio.create_subprocess_exec(*cmd, **sub_kwargs)

    async def _probe_auth_status(
        self,
        *,
        force: bool = False,
        profile_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        pid = (profile_id or self.profiles.active_profile_id).strip()
        is_active = pid == self.profiles.active_profile_id
        if is_active:
            tier = (
                ((self._client.auth_result.get("_meta") or {}).get("antigravity") or {}).get("tier") or {}
            ).get("name")
            if tier:
                self._auth_tier = str(tier)
                self.profiles.update_profile_metadata(pid, tier=self._auth_tier)

        if not self._config.agy_bin:
            rec = self.profiles.get_profile(pid)
            return ((rec.email or None) if rec else self._auth_email), ((rec.tier or None) if rec else self._auth_tier)

        now = time.monotonic()
        if is_active and not force and self._auth_checked_at > 0 and (now - self._auth_checked_at) < 20.0:
            return self._auth_email, self._auth_tier

        try:
            proc = await self._spawn_agy("login", "--status", profile_id=pid)
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            text = (stdout or b"").decode("utf-8", errors="replace") + "\n" + (stderr or b"").decode("utf-8", errors="replace")
            m = _AUTH_EMAIL_RE.search(text)
            new_email = m.group(1).strip() if m else None
            if proc.returncode == 0 and new_email:
                self.profiles.update_profile_metadata(pid, email=new_email, signed_in=True)
                if is_active:
                    if self._auth_email and new_email != self._auth_email and self._client.is_running:
                        await self.reconnect()
                    self._auth_email = new_email
            elif proc.returncode != 0:
                self.profiles.update_profile_metadata(pid, email="", signed_in=False)
                if is_active:
                    if self._auth_email is not None and self._client.is_running:
                        await self.reconnect()
                    self._auth_email = None
            if is_active:
                self._auth_checked_at = time.monotonic()
        except Exception:
            pass
        if is_active:
            return self._auth_email, self._auth_tier
        rec = self.profiles.get_profile(pid)
        return ((rec.email or None) if rec else None), ((rec.tier or None) if rec else None)

    def list_profiles(self) -> dict[str, Any]:
        return {
            "active_profile_id": self.profiles.active_profile_id,
            "profiles": self.profiles.list_profiles(),
        }

    async def create_profile(self, name: str) -> dict[str, Any]:
        rec = self.profiles.create_profile(name)
        return {
            "ok": True,
            "profile": {
                "id": rec.id,
                "name": rec.name,
                "email": rec.email or None,
                "tier": rec.tier or None,
                "signed_in": False,
                "is_active": rec.id == self.profiles.active_profile_id,
                "is_default": False,
            },
            **self.list_profiles(),
        }

    async def activate_profile(self, profile_id: str) -> dict[str, Any]:
        rec = self.profiles.set_active_profile(profile_id)
        if self._memory_hub is not None:
            account_lbl = rec.email or rec.name or rec.id
            self._memory_hub.note_account_switch("antigravity", account_lbl)
        self._apply_active_profile_to_client()
        await self.reconnect()
        self._auth_email = rec.email or None
        self._auth_tier = rec.tier or None
        self._auth_checked_at = 0.0
        self._quota_cache = None
        self._quota_fetched_at = 0.0
        if self._quota_task and not self._quota_task.done():
            self._quota_task.cancel()
            self._quota_task = None
        await self._probe_auth_status(force=True, profile_id=rec.id)
        self.trigger_quota_refresh()
        self._schedule_prewarm()
        status_obj = await self.get_status()
        return {
            "ok": True,
            "engine": status_obj.model_dump(),
            **self.list_profiles(),
        }

    async def delete_profile(self, profile_id: str) -> dict[str, Any]:
        pid = profile_id.strip()
        was_active = pid == self.profiles.active_profile_id
        await self.login_manager.cancel_profile_flows(pid)
        removed = self.profiles.delete_profile(pid)
        if was_active:
            self._apply_active_profile_to_client()
            await self.reconnect()
            default_rec = self.profiles.get_profile(DEFAULT_PROFILE_ID)
            self._auth_email = (default_rec.email or None) if default_rec else None
            self._auth_tier = (default_rec.tier or None) if default_rec else None
            self._auth_checked_at = 0.0
            self._quota_cache = None
            self._quota_fetched_at = 0.0
            await self._probe_auth_status(force=True, profile_id=DEFAULT_PROFILE_ID)
            self.trigger_quota_refresh()
        status_obj = await self.get_status()
        return {
            "ok": True,
            "removed": removed,
            "engine": status_obj.model_dump(),
            **self.list_profiles(),
        }

    async def rename_profile(self, profile_id: str, name: str) -> dict[str, Any]:
        rec = self.profiles.rename_profile(profile_id, name)
        status_obj = await self.get_status()
        return {
            "ok": True,
            "profile": {
                "id": rec.id,
                "name": rec.name,
                "email": rec.email or None,
                "tier": rec.tier or None,
                "signed_in": rec.signed_in or self.profiles.has_saved_token(rec.id),
                "is_active": rec.id == self.profiles.active_profile_id,
                "is_default": rec.is_default,
            },
            "engine": status_obj.model_dump(),
            **self.list_profiles(),
        }

    async def start_staged_remote_login(self) -> dict[str, Any]:
        return await self.login_manager.start_staged_login(self._config.agy_bin)

    async def complete_staged_remote_login(
        self,
        flow_id: str,
        code: str,
        *,
        auto_activate: bool = True,
    ) -> dict[str, Any]:
        res = await self.login_manager.complete_login(flow_id, code)
        staging_raw = str(res.pop("staging_root", "") or "").strip()
        if not staging_raw:
            raise RuntimeError("Không tìm thấy thư mục phiên đăng nhập tạm để hoàn tất.")
        staging_root = Path(staging_raw)
        staged_home = staging_root / "home"
        staged_gem = staged_home / ".gemini"

        # 1. Extract Google email from saved token JSONs immediately
        detected_email = extract_email_from_gemini_dir(staged_gem)

        # 2. Also probe `agy login --status` in staging env to get authoritative email
        if not detected_email and self._config.agy_bin:
            try:
                cmd = [self._config.agy_bin, "login", "--status"]
                if sys.platform == "win32" and cmd[0].lower().endswith((".cmd", ".bat")):
                    cmd = ["cmd.exe", "/d", "/c", *cmd]
                sub_kwargs: dict[str, Any] = {
                    "stdin": asyncio.subprocess.DEVNULL,
                    "stdout": asyncio.subprocess.PIPE,
                    "stderr": asyncio.subprocess.PIPE,
                    "env": self.profiles.build_cli_env_for_dir(staged_home, staged_gem),
                }
                if sys.platform == "win32":
                    sub_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                proc = await asyncio.create_subprocess_exec(*cmd, **sub_kwargs)
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=6.0)
                text = (stdout or b"").decode("utf-8", errors="replace") + "\n" + (stderr or b"").decode("utf-8", errors="replace")
                m = _AUTH_EMAIL_RE.search(text)
                if m:
                    detected_email = m.group(1).strip()
            except Exception:
                pass

        rec = self.profiles.commit_staged_profile(staging_root, email=detected_email)
        target_pid = rec.id
        res["profile_id"] = target_pid
        res["profile"] = {
            "id": rec.id,
            "name": rec.name,
            "email": rec.email or None,
            "tier": rec.tier or None,
            "signed_in": True,
            "is_active": True,
            "is_default": False,
        }

        await self._probe_auth_status(force=True, profile_id=target_pid)
        # If email was discovered during probe and name was still generic, default name to email
        refreshed_rec = self.profiles.get_profile(target_pid)
        if (
            refreshed_rec is not None
            and refreshed_rec.email
            and refreshed_rec.name == "Tài khoản Antigravity"
        ):
            self.profiles.rename_profile(target_pid, refreshed_rec.email)
            res["profile"]["name"] = refreshed_rec.email
            res["profile"]["email"] = refreshed_rec.email

        if auto_activate or target_pid == self.profiles.active_profile_id:
            activated = await self.activate_profile(target_pid)
            res["engine"] = activated["engine"]
            res["active_profile_id"] = activated["active_profile_id"]
            res["profiles"] = activated["profiles"]
        else:
            res.update(self.list_profiles())
        return res

    async def start_remote_login(self, profile_id: str) -> dict[str, Any]:
        return await self.login_manager.start_login(profile_id, self._config.agy_bin)

    async def complete_remote_login(
        self,
        profile_id: str,
        flow_id: str,
        code: str,
        *,
        auto_activate: bool = True,
    ) -> dict[str, Any]:
        res = await self.login_manager.complete_login(flow_id, code)
        target_pid = str(res.get("profile_id") or profile_id).strip()
        await self._probe_auth_status(force=True, profile_id=target_pid)
        if auto_activate or target_pid == self.profiles.active_profile_id:
            activated = await self.activate_profile(target_pid)
            res["engine"] = activated["engine"]
            res["active_profile_id"] = activated["active_profile_id"]
            res["profiles"] = activated["profiles"]
        else:
            res.update(self.list_profiles())
        return res

    async def cancel_remote_login(self, flow_id: str) -> dict[str, Any]:
        cancelled = await self.login_manager.cancel_flow(flow_id)
        return {"ok": True, "cancelled": cancelled}

    async def logout_profile(self, profile_id: str) -> dict[str, Any]:
        pid = profile_id.strip()
        if self.profiles.get_profile(pid) is None:
            raise KeyError(f"Không tìm thấy tài khoản: {pid}")
        await self.login_manager.cancel_profile_flows(pid)
        if self._config.agy_bin:
            try:
                proc = await self._spawn_agy("logout", profile_id=pid)
                await asyncio.wait_for(proc.communicate(), timeout=8.0)
            except Exception:
                pass
        self.profiles.clear_profile_credentials(pid)
        if pid == self.profiles.active_profile_id:
            await self.reconnect()
            self._auth_email = None
            self._auth_tier = None
            self._auth_checked_at = 0.0
            self._quota_cache = None
            self._quota_fetched_at = 0.0
        status_obj = await self.get_status()
        return {
            "ok": True,
            "engine": status_obj.model_dump(),
            **self.list_profiles(),
        }

    async def _refresh_models_from_cli(self) -> None:
        if not self._config.agy_bin:
            return
        try:
            proc = await self._spawn_agy("models")
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=12.0)
            if proc.returncode != 0:
                return
            parsed: list[ModelOption] = []
            seen: set[str] = set()
            for raw_line in (stdout or b"").decode("utf-8", errors="replace").splitlines():
                m = _CLI_MODEL_LINE_RE.match(raw_line)
                if not m:
                    continue
                mid, name = m.group(1).strip(), m.group(2).strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    parsed.append(ModelOption(id=mid, name=name, group=_infer_antigravity_group(mid, name)))
            if parsed:
                self._cached_models = parsed
                self._models_refreshed_at = time.monotonic()
        except Exception:
            pass

    def _schedule_background_metadata(self) -> None:
        now = time.monotonic()
        if (now - self._models_refreshed_at) >= 300.0 and (
            self._models_refresh_task is None or self._models_refresh_task.done()
        ):
            self._models_refresh_task = asyncio.create_task(self._refresh_models_from_cli())
        if (now - self._auth_checked_at) >= 20.0 and (
            self._auth_refresh_task is None or self._auth_refresh_task.done()
        ):
            self._auth_refresh_task = asyncio.create_task(self._probe_auth_status_void())

    async def _probe_auth_status_void(self) -> None:
        await self._probe_auth_status(force=False)

    async def get_status(self) -> EngineStatus:
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        if not self.is_configured:
            return EngineStatus(
                id="antigravity",
                name=self.engine_name,
                subtitle=self.engine_subtitle,
                available=False,
                protocol="acp",
                details="agy binary not found",
                models=self._cached_models,
            )

        self._schedule_background_metadata()
        details = "agy acp ready"
        if ls_addr:
            details += f" • IDE LS {ls_addr}"
        if self._client.is_running:
            info = self._client.server_info
            details = f"{info.get('name', 'Antigravity ACP')} v{info.get('version', '?')}"
            tier = (
                ((self._client.auth_result.get("_meta") or {}).get("antigravity") or {}).get("tier") or {}
            ).get("name")
            if tier:
                self._auth_tier = str(tier)
        if self._auth_email:
            details = f"{details} • {self._auth_email}"

        profile_options = [
            ProfileOption(id=str(p["id"]), name=str(p["name"]))
            for p in self.profiles.list_profiles()
        ]
        return EngineStatus(
            id="antigravity",
            name=self.engine_name,
            subtitle=self.engine_subtitle,
            available=True,
            protocol="acp",
            details=details,
            account_email=self._auth_email,
            account_tier=self._auth_tier,
            profiles=profile_options,
            models=self._cached_models,
        )

    async def _fetch_usage_cli_once(self) -> EngineQuotaSummary:
        email, tier = await self._probe_auth_status(force=False)
        if not self._config.agy_bin:
            return EngineQuotaSummary(
                engine="antigravity",
                available=False,
                account_email=email,
                account_tier=tier,
                error="agy binary not found",
            )
        try:
            proc = await self._spawn_agy("usage", "--json")
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            raw_out = (stdout or b"").decode("utf-8", errors="replace").strip()
            if proc.returncode != 0 or not raw_out:
                err = (stderr or b"").decode("utf-8", errors="replace").strip() or f"agy usage exited {proc.returncode}"
                return EngineQuotaSummary(
                    engine="antigravity",
                    available=False,
                    account_email=email,
                    account_tier=tier,
                    error=err[:240],
                )
            payload = json.loads(raw_out)
            groups_raw = (((payload.get("command") or {}).get("data") or {}).get("groups")) or payload.get("groups") or []
            groups: list[QuotaGroup] = []
            for grp in groups_raw:
                if not isinstance(grp, dict):
                    continue
                buckets: list[QuotaBucket] = []
                for b in grp.get("buckets") or []:
                    if not isinstance(b, dict):
                        continue
                    frac_raw = b.get("remaining_fraction")
                    if frac_raw is None:
                        frac_raw = b.get("remainingFraction")
                    frac = float(frac_raw) if frac_raw is not None else None
                    buckets.append(
                        QuotaBucket(
                            id=str(b.get("id") or b.get("name") or ""),
                            name=str(b.get("name") or b.get("id") or ""),
                            window=str(b.get("window") or ""),
                            remaining_fraction=frac,
                            reset_time=(b.get("reset_time") or b.get("resetTime") or None) or None,
                            description=str(b.get("description") or ""),
                        )
                    )
                groups.append(
                    QuotaGroup(
                        name=str(grp.get("name") or "Quota Pool"),
                        description=str(grp.get("description") or ""),
                        buckets=buckets,
                    )
                )
            summary = EngineQuotaSummary(
                engine="antigravity",
                available=True,
                account_email=email,
                account_tier=tier,
                groups=groups,
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
            self._quota_cache = summary
            self._quota_fetched_at = time.monotonic()
            return summary
        except Exception as exc:
            return EngineQuotaSummary(
                engine="antigravity",
                available=False,
                account_email=email,
                account_tier=tier,
                error=str(exc)[:240],
            )

    def trigger_quota_refresh(self) -> None:
        if not self._config.agy_bin:
            return
        if self._quota_task is None or self._quota_task.done():
            self._quota_task = asyncio.create_task(self._fetch_usage_cli_once())

    async def get_quota(self, *, force: bool = False) -> EngineQuotaSummary:
        now = time.monotonic()
        if not force and self._quota_cache is not None:
            if (now - self._quota_fetched_at) >= 90.0:
                self.trigger_quota_refresh()
            return self._quota_cache

        if force:
            if self._quota_task is not None and not self._quota_task.done():
                return await self._quota_task
            self._quota_task = asyncio.create_task(self._fetch_usage_cli_once())
            return await self._quota_task

        # Non-blocking cold warm: kick off background usage probe and return fast snapshot.
        self.trigger_quota_refresh()
        return EngineQuotaSummary(
            engine="antigravity",
            available=bool(self._config.agy_bin),
            account_email=self._auth_email,
            account_tier=self._auth_tier,
            groups=[],
        )

    async def _bg_refresh_acp_sessions(self) -> None:
        try:
            await super().list_sessions(cwd=None)
        except Exception:
            pass

    async def list_sessions(self, cwd: str | None = None, profile: str | None = None) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        ide_sessions = await asyncio.to_thread(self._read_ide_summaries, cwd, 80)

        acp_sessions: list[dict[str, Any]] = []
        if self._client.is_running:
            now = time.monotonic()
            if cwd is None and self._list_cache and (now - self._list_cache[0]) < 20.0:
                acp_sessions = [
                    {
                        "session_id": str(s.get("sessionId") or ""),
                        "engine": self.engine_id,
                        "title": str(s.get("title") or (self._sessions.get(str(s.get("sessionId") or "")) or {}).get("title") or f"{self.engine_name} Session"),
                        "cwd": str(s.get("cwd") or (self._sessions.get(str(s.get("sessionId") or "")) or {}).get("cwd") or ""),
                        "status": "running" if str(s.get("sessionId") or "") in self._active_tasks and not self._active_tasks[str(s.get("sessionId") or "")].done() else "idle",
                        "updated_at": str(s.get("updatedAt") or (self._sessions.get(str(s.get("sessionId") or "")) or {}).get("updated_at") or ""),
                        "model": (self._sessions.get(str(s.get("sessionId") or "")) or {}).get("model"),
                    }
                    for s in self._list_cache[1]
                    if s.get("sessionId")
                ]
            elif ide_sessions and cwd is None:
                # Non-blocking Stale-While-Revalidate: serve fresh IDE SQLite immediately, refresh ACP in background.
                if self._acp_list_refresh_task is None or self._acp_list_refresh_task.done():
                    self._acp_list_refresh_task = asyncio.create_task(self._bg_refresh_acp_sessions())
            else:
                try:
                    acp_sessions = await super().list_sessions(cwd=cwd)
                except Exception:
                    acp_sessions = []
        elif not ide_sessions:
            try:
                acp_sessions = await super().list_sessions(cwd=cwd)
            except Exception:
                acp_sessions = []

        for item in acp_sessions:
            sid = str(item.get("session_id") or "")
            if not sid:
                continue
            if is_ephemeral_proxy_workspace(str(item.get("cwd") or "")):
                continue
            merged[sid] = item

        for item in ide_sessions:
            sid = str(item.get("session_id") or "")
            if not sid:
                continue
            existing = merged.get(sid)
            if existing:
                if not existing.get("cwd") and item.get("cwd"):
                    existing["cwd"] = item["cwd"]
                if (not existing.get("title") or existing["title"].startswith(sid)) and item.get("title"):
                    existing["title"] = item["title"]
                if not existing.get("updated_at") and item.get("updated_at"):
                    existing["updated_at"] = item["updated_at"]
                if not existing.get("last_message_preview") and item.get("last_message_preview"):
                    existing["last_message_preview"] = item["last_message_preview"]
            else:
                merged[sid] = dict(item)

        if not merged:
            for item in await self._fallback_cli_conversations():
                sid = str(item.get("session_id") or "")
                if sid:
                    merged[sid] = item

        ordered = sorted(merged.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return ordered[:80]

    def _read_ide_summaries(self, cwd_filter: str | None = None, limit: int = 80) -> list[dict[str, Any]]:
        db_path = self._config.antigravity_home / "conversation_summaries.db"
        if not db_path.is_file():
            return []
        norm_filter = cwd_filter.rstrip("/\\") if cwd_filter else None
        wal_path = db_path.with_name(db_path.name + "-wal")
        try:
            sig = (
                db_path.stat().st_mtime_ns,
                wal_path.stat().st_mtime_ns if wal_path.is_file() else 0,
                norm_filter,
            )
        except OSError:
            sig = (0, 0, norm_filter)

        if self._ide_summary_cache and self._ide_summary_cache[0] == sig:
            cached_out: list[dict[str, Any]] = []
            for row in self._ide_summary_cache[1][:limit]:
                sid = str(row.get("session_id") or "")
                is_running = sid in self._active_tasks and not self._active_tasks[sid].done()
                cached_out.append({**row, "status": "running" if is_running else "idle"})
            return cached_out

        out: list[dict[str, Any]] = []
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT conversation_id, title, preview, last_modified_time, workspace_uris, status
                FROM conversation_summaries
                WHERE COALESCE(killed, 0) = 0
                ORDER BY last_modified_time DESC
                LIMIT ?
                """,
                (max(limit * 2, 120),),
            ).fetchall()
            for r in rows:
                sid = str(r["conversation_id"] or "").strip()
                if not sid:
                    continue
                raw_uris = str(r["workspace_uris"] or "")
                if is_ephemeral_proxy_workspace(raw_uris):
                    continue
                proj_cwd = _pick_best_workspace(raw_uris, self._config.workspace_roots)
                if norm_filter and proj_cwd != norm_filter:
                    continue
                title = str(r["title"] or r["preview"] or sid).strip()
                is_gateway_running = (
                    sid in self._active_tasks and not self._active_tasks[sid].done()
                )
                out.append(
                    {
                        "session_id": sid,
                        "engine": "antigravity",
                        "title": title[:140],
                        "cwd": proj_cwd,
                        "status": "running" if is_gateway_running else "idle",
                        "updated_at": _norm_iso(str(r["last_modified_time"] or "")),
                        "last_message_preview": str(r["preview"] or title)[:160],
                    }
                )
                if len(out) >= limit:
                    break
            self._ide_summary_cache = (sig, [dict(x) for x in out])
        except Exception:
            return []
        finally:
            if conn is not None:
                conn.close()
        return out

    async def get_session_messages(self, session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._read_session_messages_sync, session_id)

    async def _build_context_seed(self, session_id: str) -> str:
        fallback_msgs = await self.get_session_messages(session_id)
        # Priority: Gateway MemoryHub (merges 100% of multi-hop turns across Gmail A -> B -> C
        # in central SQLite SessionStore + IDE transcript fallback + cross-engine workspace episodes!)
        if self._memory_hub is not None:
            try:
                cwd = str((self._sessions.get(session_id) or {}).get("cwd") or "")
                seed = await asyncio.to_thread(
                    self._memory_hub.build_handoff_seed,
                    session_id,
                    cwd=cwd,
                    engine="antigravity",
                    fallback_messages=fallback_msgs,
                )
                if seed:
                    return seed
            except Exception:
                pass
        if not fallback_msgs:
            return ""
        lines: list[str] = []
        for m in fallback_msgs[-8:]:
            role = m.get("role")
            content = str(m.get("content") or "").strip()
            if role not in ("user", "assistant") or not content:
                continue
            tag = "User" if role == "user" else "Assistant"
            lines.append(f"{tag}: {content[:700]}")
        if not lines:
            return ""
        return "[Ngữ cảnh các lượt trao đổi trước đó trong Antigravity IDE:]\n" + "\n---\n".join(lines[-6:])

    def _find_transcript_path(self, session_id: str) -> Path | None:
        rel = Path("brain") / session_id / ".system_generated" / "logs" / "transcript.jsonl"
        candidates: list[Path] = [
            self._config.antigravity_home.parent / "antigravity-cli" / rel,
            self._config.antigravity_home / rel,
        ]
        # Also inspect isolated Antigravity ACP profile homes
        profiles_root = self._config.state_dir / "antigravity_profiles"
        if profiles_root.is_dir():
            for child in profiles_root.iterdir():
                home_dir = child / "home"
                if home_dir.is_dir():
                    candidates.append(home_dir / ".gemini" / "antigravity-cli" / rel)
                    candidates.append(home_dir / ".gemini" / "antigravity" / rel)

        existing = [p for p in candidates if p.is_file()]
        if not existing:
            return None
        existing.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
        return existing[0]

    def _read_session_messages_sync(self, session_id: str) -> list[dict[str, Any]]:
        transcript = self._find_transcript_path(session_id)
        if transcript is not None:
            turns: list[dict[str, Any]] = []
            try:
                for raw_line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    ev_type = str(entry.get("type") or "")
                    if ev_type == "USER_INPUT":
                        text = _clean_user_text(str(entry.get("content") or ""))
                        if text:
                            turns.append({"role": "user", "content": text[:12000]})
                    elif ev_type == "PLANNER_RESPONSE":
                        thought = str(entry.get("thinking") or "").strip()
                        content = str(entry.get("content") or "").strip()
                        tool_calls = entry.get("tool_calls") or []
                        if content or thought:
                            turns.append(
                                {
                                    "role": "assistant",
                                    "content": content[:12000],
                                    "thought": thought[:6000] if thought else "",
                                }
                            )
                        elif isinstance(tool_calls, list) and tool_calls:
                            names = [str(tc.get("name") or "tool") for tc in tool_calls if isinstance(tc, dict)]
                            if names:
                                turns.append(
                                    {
                                        "role": "tool",
                                        "title": ", ".join(names[:4]),
                                        "status": "completed",
                                        "content": "",
                                    }
                                )
                if turns:
                    return turns[-120:]
            except Exception:
                pass

        db_path = self._config.antigravity_home / "conversation_summaries.db"
        if not db_path.is_file():
            return []
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT user_body, agent_body
                FROM conversations_fts
                WHERE conversation_id = ? AND chunk_index >= 0
                ORDER BY chunk_index ASC
                LIMIT 30
                """,
                (session_id,),
            ).fetchall()
            turns = []
            for r in rows:
                u = _clean_user_text(str(r["user_body"] or ""))
                a = str(r["agent_body"] or "").strip()
                if u:
                    turns.append({"role": "user", "content": u[:10000]})
                if a:
                    turns.append({"role": "assistant", "content": a[:12000]})
            return turns[-60:]
        except Exception:
            return []
        finally:
            if conn is not None:
                conn.close()

    async def _fallback_cli_conversations(self) -> list[dict[str, Any]]:
        if not self._config.agy_bin:
            return []
        try:
            proc = await self._spawn_agy("conversations", "list", "--limit", "20")
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
            lines = stdout.decode("utf-8", errors="replace").splitlines()
            parsed: list[dict[str, Any]] = []
            for line in lines:
                parts = line.split()
                if len(parts) >= 6 and "-" in parts[0] and len(parts[0]) >= 32:
                    sid = parts[0]
                    status = parts[5] if len(parts) > 5 else "idle"
                    title = " ".join(parts[6:]) if len(parts) > 6 else sid
                    parsed.append(
                        {
                            "session_id": sid,
                            "engine": "antigravity",
                            "title": title,
                            "cwd": "",
                            "status": status,
                            "updated_at": f"{parts[3]} {parts[4]}",
                        }
                    )
            return parsed
        except Exception:
            return []

    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        await self._probe_auth_status(force=False)
        session_meta, models = await super().create_session(
            cwd, title=title, model=model, reasoning_effort=reasoning_effort
        )
        if models:
            self._cached_models = [
                ModelOption(
                    id=str(m["id"]),
                    name=str(m["name"]),
                    group=str(m.get("group") or _infer_antigravity_group(str(m["id"]), str(m["name"]))),
                    description=m.get("description"),
                )
                for m in models
            ]
        return {"session": session_meta, "models": models}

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
        self._quota_fetched_at = 0.0
        # Never block the hot prompt path with `agy login --status`; rely on ACP auth error recovery + background probe.
        self._schedule_background_metadata()
        run_id = await super().start_prompt(
            session_id, prompt, cwd=cwd, model=model, reasoning_effort=reasoning_effort
        )
        return {"run_id": run_id, "session_id": session_id}

    async def stop_session(self, session_id: str) -> bool:
        await self.cancel_session(session_id)
        return True

    async def list_ide_conversations(self) -> list[dict[str, Any]]:
        """Query Antigravity Language Server ConversationService when launched inside IDE env."""
        ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        if not ls_addr or not csrf:
            return []
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"http://{ls_addr}/product.v1.ConversationService/ListConversations",
                    headers={
                        "Content-Type": "application/json",
                        "Connect-Protocol-Version": "1",
                        "x-antigravity-csrf-token": csrf,
                    },
                    content=json.dumps({"pageSize": 20, "includeArchived": False}),
                )
                if resp.status_code == 200:
                    return (resp.json() or {}).get("conversations") or []
        except Exception:
            pass
        return []
