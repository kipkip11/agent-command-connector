from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..acp_client import AcpAdapterBase
from ..config import GatewayConfig
from ..models import EngineQuotaSummary, EngineStatus, ModelOption
from ..provider_sync import load_harness_provider_env


def _ms_to_iso(raw: Any) -> str:
    try:
        val = float(raw)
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


def _clean_harness_title(rows: dict[str, Any], sid: str) -> str:
    raw_title = ((rows.get("title") or {}).get("val") or "") if isinstance(rows.get("title"), dict) else ""
    title = str(raw_title).strip()
    if title and not title.startswith("<system-reminder>"):
        return title[:120]
    ti = rows.get("titleInput")
    if isinstance(ti, dict):
        val = ti.get("val")
        if isinstance(val, dict):
            first = val.get("first")
            if isinstance(first, dict) and first.get("text"):
                txt = str(first["text"]).strip()
                if txt and not txt.startswith("<system-reminder>"):
                    return txt[:120]
    turns = ((rows.get("turnOutline") or {}).get("val") or {}).get("turns") or []
    if isinstance(turns, list) and turns:
        first_prompt = str((turns[0] or {}).get("prompt") or "").strip()
        if first_prompt:
            return first_prompt[:120]
    return f"Harness {sid[:8]}"


class HarnessAdapter(AcpAdapterBase):
    """Adapter for DeepSeek Harness (`dsh --profile acp` + ~/.dsh workspace/projcache sync)."""

    engine_id = "harness"
    engine_name = "DeepSeek Harness"
    engine_subtitle = "ACP v1 stdio + DSH Workspace Sync"

    def __init__(self, config: GatewayConfig, bus: Any, memory_hub: Any | None = None) -> None:
        super().__init__(
            config.harness_cmd,
            bus,
            auth_method_id="default",
            env_overrides=load_harness_provider_env(config.state_dir, config.hermes_home),
            approval_decider=config.should_auto_approve,
            memory_hub=memory_hub,
        )
        self._config = config
        self._projcache_mem: tuple[tuple[int, int, int, str | None], dict[str, dict[str, Any]]] | None = None
        self._has_live_models: bool = False
        self._default_models: list[ModelOption] = [
            ModelOption(id='["deepseek-official","deepseek-v4-flash"]', name="DeepSeek V4 Flash", group="DeepSeek"),
            ModelOption(id='["deepseek-official","deepseek-flash"]', name="DeepSeek V4.1 Flash", group="DeepSeek"),
            ModelOption(id='["deepseek-official","deepseek-v4-pro"]', name="DeepSeek V4 Pro", group="DeepSeek"),
            ModelOption(id='["deepseek-account","deepseek-flash"]', name="DeepSeek V4.1 Flash (Account)", group="DeepSeek Account"),
            ModelOption(id='["deepseek-account","deepseek-v4-pro"]', name="DeepSeek V4 Pro (Account)", group="DeepSeek Account"),
        ]
        self._cached_models: list[ModelOption] = self._merge_patch_models()

    def _read_patch_models_sync(self) -> list[ModelOption]:
        patch_path = self._config.dsh_home / "profiles" / "acp" / "cordis.patch.yml"
        if not patch_path.is_file():
            return []
        try:
            text = patch_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return []

        custom: list[ModelOption] = []
        seen: set[str] = set()
        in_pi_ai = False
        in_providers = False
        providers_indent = -1
        current_prov = ""
        current_prov_indent = -1
        current_display = ""
        in_models = False
        models_indent = -1

        for raw in text.splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            if indent == 0 and stripped.startswith("- id:"):
                entry_id = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                in_pi_ai = entry_id == "llm-pi-ai"
                in_providers = False
                current_prov = ""
                in_models = False
                continue
            if not in_pi_ai:
                continue
            if stripped == "providers:":
                in_providers = True
                providers_indent = indent
                current_prov = ""
                in_models = False
                continue
            if not in_providers:
                continue
            if indent <= providers_indent:
                in_providers = False
                in_models = False
                continue
            if not current_prov or indent <= current_prov_indent:
                if stripped.endswith(":") and not stripped.startswith("- "):
                    current_prov = stripped[:-1].strip().strip('"').strip("'")
                    current_prov_indent = indent
                    current_display = current_prov.upper()
                    in_models = False
                continue
            if in_models and indent <= models_indent:
                in_models = False
            if stripped.startswith("displayName:"):
                val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                if val:
                    current_display = val
                continue
            if stripped == "models:":
                in_models = True
                models_indent = indent
                continue
            if in_models and stripped.startswith("- id:"):
                mid = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                if mid and current_prov:
                    full_id = json.dumps([current_prov, mid], separators=(",", ":"))
                    if full_id not in seen:
                        seen.add(full_id)
                        custom.append(
                            ModelOption(
                                id=full_id,
                                name=mid,
                                group=current_display or current_prov,
                            )
                        )
        return custom

    def _merge_patch_models(self) -> list[ModelOption]:
        custom = self._read_patch_models_sync()
        seen = {m.id for m in custom}
        merged = list(custom)
        for m in self._default_models:
            if m.id not in seen:
                merged.append(m)
        return merged

    async def refresh_after_provider_sync(self) -> None:
        """Reloads synced provider env vars + cordis.patch.yml models and restarts Harness ACP cleanly."""
        fresh_env = await asyncio.to_thread(
            load_harness_provider_env, self._config.state_dir, self._config.hermes_home
        )
        self._client._env_overrides = dict(fresh_env)
        self._has_live_models = False
        self._cached_models = await asyncio.to_thread(self._merge_patch_models)
        if self._client.is_running:
            await self.reconnect()

    async def reconnect(self) -> None:
        fresh_env = await asyncio.to_thread(
            load_harness_provider_env, self._config.state_dir, self._config.hermes_home
        )
        self._client._env_overrides = dict(fresh_env)
        self._has_live_models = False
        self._cached_models = await asyncio.to_thread(self._merge_patch_models)
        await super().reconnect()

    async def get_status(self) -> EngineStatus:
        if not self._has_live_models:
            self._cached_models = await asyncio.to_thread(self._merge_patch_models)
        if not self.is_configured:
            return EngineStatus(
                id="harness",
                name=self.engine_name,
                subtitle=self.engine_subtitle,
                available=False,
                protocol="acp",
                details="DeepSeek Harness CLI entrypoint not found",
                models=self._cached_models,
            )
        details = "dsh --profile acp ready"
        if self._client.is_running:
            info = self._client.server_info
            details = f"{info.get('name', 'deepseek-harness-acp')} v{info.get('version', '?')}"
        return EngineStatus(
            id="harness",
            name=self.engine_name,
            subtitle=self.engine_subtitle,
            available=True,
            protocol="acp",
            details=details,
            models=self._cached_models,
        )

    def _read_projcache_sync(self, cwd_filter: str | None = None) -> dict[str, dict[str, Any]]:
        dsh_home = self._config.dsh_home
        if not dsh_home.is_dir():
            return {}
        norm_filter = cwd_filter.rstrip("/\\") if cwd_filter else None

        proj_dir = dsh_home / "storages" / "session_projcache" / "sessions"
        if not proj_dir.is_dir():
            return {}

        json_files = list(proj_dir.glob("*.json"))
        try:
            dir_mtime = proj_dir.stat().st_mtime_ns
            max_file_mtime = max((p.stat().st_mtime_ns for p in json_files), default=0)
            sig = (dir_mtime, max_file_mtime, len(json_files), norm_filter)
        except OSError:
            sig = (0, 0, len(json_files), norm_filter)

        if self._projcache_mem and self._projcache_mem[0] == sig:
            cached: dict[str, dict[str, Any]] = {}
            for sid, item in self._projcache_mem[1].items():
                is_running = sid in self._active_tasks and not self._active_tasks[sid].done()
                cached[sid] = {**item, "status": "running" if is_running else "idle"}
            return cached

        ws_by_sid: dict[str, str] = {}
        ws_file = dsh_home / "storages" / "workspace.json"
        if ws_file.is_file():
            try:
                ws_data = json.loads(ws_file.read_text(encoding="utf-8", errors="replace"))
                tables = (ws_data.get("tables") or {}).get("workspaces") or {}
                if isinstance(tables, dict):
                    for ws_obj in tables.values():
                        if not isinstance(ws_obj, dict):
                            continue
                        wpath = str(ws_obj.get("path") or "").strip().rstrip("/\\")
                        for sid in ws_obj.get("sessionIds") or []:
                            s = str(sid).removeprefix("session-").strip()
                            if s and wpath:
                                ws_by_sid[s] = wpath
            except Exception:
                pass

        out: dict[str, dict[str, Any]] = {}
        for json_file in json_files:
            try:
                data = json.loads(json_file.read_text(encoding="utf-8", errors="replace"))
                rec = data.get("record") or {}
                identity = rec.get("identity") or {}
                rows = rec.get("rows") or {}
                raw_stem = json_file.stem
                sid = raw_stem.removeprefix("session-").strip()
                eff_cwd = str(identity.get("cwd") or ws_by_sid.get(sid) or "").strip().rstrip("/\\")
                if norm_filter and eff_cwd != norm_filter:
                    continue
                meta_ts = ((rows.get("sessionListMetadata") or {}).get("val") or {}).get("lastPromptAt")
                updated_at = _ms_to_iso(meta_ts or identity.get("createdAt"))
                title = _clean_harness_title(rows, sid)
                turns = ((rows.get("turnOutline") or {}).get("val") or {}).get("turns") or []
                preview = ""
                if isinstance(turns, list) and turns:
                    last_t = turns[-1] or {}
                    preview = str(last_t.get("response") or last_t.get("prompt") or "")[:160]
                is_gateway_running = (
                    sid in self._active_tasks and not self._active_tasks[sid].done()
                )
                out[sid] = {
                    "session_id": sid,
                    "engine": "harness",
                    "title": title,
                    "cwd": eff_cwd,
                    "status": "running" if is_gateway_running else "idle",
                    "updated_at": updated_at,
                    "last_message_preview": preview or title,
                    "_json_path": str(json_file),
                }
            except Exception:
                continue
        self._projcache_mem = (sig, {k: dict(v) for k, v in out.items()})
        return out

    async def list_sessions(self, cwd: str | None = None, profile: str | None = None) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        cache_map = await asyncio.to_thread(self._read_projcache_sync, cwd)

        acp_sessions: list[dict[str, Any]] = []
        if self._client.is_running or not cache_map:
            try:
                acp_sessions = await super().list_sessions(cwd=cwd)
            except Exception:
                acp_sessions = []

        seen_clean: set[str] = set()
        for s in acp_sessions:
            sid = str(s.get("session_id") or "")
            if not sid:
                continue
            clean_sid = sid.removeprefix("session-")
            rich = cache_map.get(sid) or cache_map.get(clean_sid)
            if rich:
                if (not s.get("title") or s["title"] == "DeepSeek Harness Session" or s["title"].startswith(sid)) and rich.get("title"):
                    s["title"] = rich["title"]
                if not s.get("cwd") and rich.get("cwd"):
                    s["cwd"] = rich["cwd"]
                if not s.get("updated_at") and rich.get("updated_at"):
                    s["updated_at"] = rich["updated_at"]
                if not s.get("last_message_preview") and rich.get("last_message_preview"):
                    s["last_message_preview"] = rich["last_message_preview"]
            if clean_sid not in seen_clean:
                seen_clean.add(clean_sid)
                merged[clean_sid] = s

        for sid, item in cache_map.items():
            clean_sid = sid.removeprefix("session-")
            if clean_sid not in seen_clean and sid not in merged:
                clean_item = {k: v for k, v in item.items() if not k.startswith("_")}
                seen_clean.add(clean_sid)
                merged[clean_sid] = clean_item

        ordered = sorted(merged.values(), key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return ordered[:60]

    async def get_session_messages(self, session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._read_session_messages_sync, session_id)

    async def _build_context_seed(self, session_id: str) -> str:
        msgs = await self.get_session_messages(session_id)
        if self._memory_hub is not None:
            try:
                cwd = str((self._sessions.get(session_id) or {}).get("cwd") or "")
                seed = await asyncio.to_thread(
                    self._memory_hub.build_handoff_seed,
                    session_id,
                    cwd=cwd,
                    engine="harness",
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
        return "[Ngữ cảnh các lượt trao đổi trước đó trong DeepSeek Harness:]\n" + "\n---\n".join(lines[-6:])

    def _read_session_messages_sync(self, session_id: str) -> list[dict[str, Any]]:
        proj_dir = self._config.dsh_home / "storages" / "session_projcache" / "sessions"
        clean_id = session_id.removeprefix("session-")
        candidates = [
            proj_dir / f"session-{clean_id}.json",
            proj_dir / f"{session_id}.json",
        ]
        target = next((p for p in candidates if p.is_file()), None)
        if not target:
            return []
        try:
            data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            rows = (data.get("record") or {}).get("rows") or {}
            turns = ((rows.get("turnOutline") or {}).get("val") or {}).get("turns") or []
            out: list[dict[str, Any]] = []
            for t in turns:
                if not isinstance(t, dict):
                    continue
                prompt = str(t.get("prompt") or "").strip()
                response = str(t.get("response") or "").strip()
                if prompt:
                    out.append({"role": "user", "content": prompt[:12000]})
                if response:
                    out.append({"role": "assistant", "content": response[:12000]})
            return out[-80:]
        except Exception:
            return []

    def _read_token_usage_sync(self, session_id: str | None = None) -> dict[str, Any]:
        proj_dir = self._config.dsh_home / "storages" / "session_projcache" / "sessions"
        if not proj_dir.is_dir():
            return {}
        target_files: list[Path] = []
        if session_id:
            clean_id = session_id.removeprefix("session-")
            for p in (proj_dir / f"session-{clean_id}.json", proj_dir / f"{session_id}.json"):
                if p.is_file():
                    target_files.append(p)
                    break
        if not target_files:
            files = sorted(proj_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            target_files = files[:1]
        if not target_files:
            return {}
        try:
            data = json.loads(target_files[0].read_text(encoding="utf-8", errors="replace"))
            rec = data.get("record") or {}
            rows = rec.get("rows") or {}
            totals = (((rows.get("tokenUsage") or {}).get("val") or {}).get("totals")) or {}
            surface = (((rows.get("contextPressure") or {}).get("val") or {}).get("surfaceTokens")) or 0
            breakdown = (((rows.get("contextBreakdown") or {}).get("val") or {}).get("breakdown")) or {}
            sid = target_files[0].stem.removeprefix("session-")
            return {
                "session": {
                    "session_id": sid,
                    "input_tokens": int(totals.get("uncachedInputTokens") or 0),
                    "output_tokens": int(totals.get("outputTokens") or 0),
                    "cache_read_tokens": int(totals.get("cacheReadTokens") or 0),
                    "cache_write_tokens": int(totals.get("cacheWriteTokens") or 0),
                    "surface_tokens": int(surface or 0),
                    "breakdown": breakdown,
                }
            }
        except Exception:
            return {}

    async def get_quota(self, *, session_id: str | None = None) -> EngineQuotaSummary:
        usage = await asyncio.to_thread(self._read_token_usage_sync, session_id)
        return EngineQuotaSummary(
            engine="harness",
            available=self.is_configured,
            token_usage=usage,
        )

    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        session_meta, models = await super().create_session(
            cwd, title=title, model=model, reasoning_effort=reasoning_effort
        )
        if models:
            self._cached_models = [ModelOption(**m) for m in models]
            self._has_live_models = True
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
        run_id = await super().start_prompt(
            session_id, prompt, cwd=cwd, model=model, reasoning_effort=reasoning_effort
        )
        return {"run_id": run_id, "session_id": session_id}

    async def stop_session(self, session_id: str) -> bool:
        await self.cancel_session(session_id)
        return True
