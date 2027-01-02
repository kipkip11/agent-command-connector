from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from ..acp_client import AcpAdapterBase, rewrite_agent_artifacts
from ..config import GatewayConfig
from ..models import EngineQuotaSummary, EngineStatus, ModelOption

DEFAULT_SWITCH_GOOGLE_LOCAL = "http://127.0.0.1:1909/v1"
DEFAULT_SWITCH_GOOGLE_REMOTE = "https://toke.hoangquoc.click/v1"
_PROBE_TTL_SECONDS = 60.0


def _read_switch_google_from_hq_config(state_dir: Path) -> tuple[str, str]:
    """Reads Switch Google (toke.hoangquoc.click / :1909) base_url & api_key from hq_agent.json if present."""
    cfg_path = state_dir / "hq_agent.json"
    if not cfg_path.is_file():
        return "", ""
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return "", ""
    if not isinstance(raw, dict):
        return "", ""
    for prov in raw.get("providers") or []:
        if not isinstance(prov, dict):
            continue
        url = str(prov.get("base_url") or "").strip().rstrip("/")
        key = str(prov.get("api_key") or "").strip()
        if ("toke.hoangquoc.click" in url or ":1909" in url) and key:
            return url, key
    return "", ""


def _read_switch_google_virtual_key() -> str:
    """Reads an active virtual key from local Switch Google SQLite if available."""
    db_path = Path.home() / ".switch-google" / "switch_google.sqlite"
    if not db_path.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute("SELECT key FROM virtual_keys LIMIT 1").fetchone()
            return str(row[0] or "").strip() if row else ""
        finally:
            conn.close()
    except Exception:
        return ""


def _normalize_muse_model(model: str | None, fallback: str = "muse_web::default") -> str:
    m = (model or "").strip()
    if m.startswith("muse_web::"):
        return m
    if "spark" in m.lower():
        return "muse_web::spark"
    return fallback if fallback.startswith("muse_web::") else "muse_web::default"


class MuseAdapter(AcpAdapterBase):
    """Hybrid adapter for Muse AI: Switch Google REST/SSE (`muse_web::*`) + optional ACP v1 CLI (`muse acp`)."""

    engine_id = "muse"
    engine_name = "Muse AI"
    engine_subtitle = "Switch Google · muse.ai Web Agent"

    def __init__(
        self,
        config: GatewayConfig,
        bus: Any,
        memory_hub: Any | None = None,
        store: Any | None = None,
    ) -> None:
        super().__init__(
            list(config.muse_cmd),
            bus,
            auth_method_id=None,
            approval_decider=config.should_auto_approve,
            memory_hub=memory_hub,
        )
        self._config = config
        self._store = store
        self._default_models: list[ModelOption] = [
            ModelOption(id="muse_web::default", name="Muse AI (Default)", group="Muse AI Web"),
            ModelOption(id="muse_web::spark", name="Muse AI Spark", group="Muse AI Web"),
        ]
        self._cached_models: list[ModelOption] = list(self._default_models)
        self._has_live_models = False

        # Switch Google HTTP state
        self._http_base_url: str = ""
        self._http_api_key: str = ""
        self._http_available: bool = False
        self._last_probe_ts: float = 0.0
        self._last_probe_error: str = ""
        self._http_sessions: dict[str, dict[str, Any]] = {}
        self._http_tasks: dict[str, asyncio.Task[None]] = {}

    @property
    def http_available(self) -> bool:
        return self._http_available

    @property
    def http_base_url(self) -> str:
        return self._http_base_url

    def _candidate_endpoints(self) -> tuple[list[str], str]:
        env_url = os.environ.get("MUSE_BASE_URL", "").strip().rstrip("/")
        env_key = os.environ.get("MUSE_API_KEY", "").strip()
        hq_url, hq_key = _read_switch_google_from_hq_config(self._config.state_dir)
        local_vk = _read_switch_google_virtual_key()

        api_key = env_key or hq_key or local_vk
        candidates: list[str] = []
        for u in (env_url, DEFAULT_SWITCH_GOOGLE_LOCAL, hq_url, DEFAULT_SWITCH_GOOGLE_REMOTE):
            norm = (u or "").strip().rstrip("/")
            if norm and norm not in candidates:
                candidates.append(norm)
        return candidates, api_key

    async def _probe_switch_google(self, *, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and self._last_probe_ts > 0 and (now - self._last_probe_ts) < _PROBE_TTL_SECONDS:
            return self._http_available

        candidates, api_key = self._candidate_endpoints()
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        for base_url in candidates:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(connect=1.5, read=3.0, write=3.0, pool=1.5)) as client:
                    resp = await client.get(f"{base_url}/models", headers=headers)
                    if resp.status_code != 200:
                        continue
                    data = resp.json()
                    models_raw = data.get("data") if isinstance(data, dict) else []
                    muse_models: list[ModelOption] = []
                    for item in models_raw or []:
                        if not isinstance(item, dict):
                            continue
                        mid = str(item.get("id") or "").strip()
                        if mid.startswith("muse_web::"):
                            label = "Muse AI (Default)" if mid == "muse_web::default" else f"Muse AI ({mid.split('::', 1)[1].title()})"
                            muse_models.append(ModelOption(id=mid, name=label, group="Muse AI Web"))
                    if muse_models:
                        self._cached_models = muse_models
                        self._has_live_models = True
                        self._http_base_url = base_url
                        self._http_api_key = api_key
                        self._http_available = True
                        self._last_probe_ts = time.monotonic()
                        self._last_probe_error = ""
                        return True
            except Exception as exc:
                self._last_probe_error = str(exc)[:180]
                continue

        self._http_available = False
        self._last_probe_ts = time.monotonic()
        return False

    async def reconnect(self) -> None:
        if self.is_configured:
            with suppress(Exception):
                await self._client.close()
            await self._client.ensure_started()
            return
        await self._probe_switch_google(force=True)

    async def get_status(self) -> EngineStatus:
        if self.is_configured:
            details = f"{' '.join(self._command)} ready"
            if self._client.is_running:
                info = self._client.server_info
                details = f"{info.get('name', 'muse-acp')} v{info.get('version', '?')}"
            return EngineStatus(
                id="muse",
                name=self.engine_name,
                subtitle="ACP v1 stdio · Autonomous Agent",
                available=True,
                protocol="acp",
                details=details,
                models=self._cached_models,
            )

        ok = await self._probe_switch_google()
        if ok:
            auth_note = "" if self._http_api_key else " (thiếu API key sk-switch-... trong hq_agent.json)"
            return EngineStatus(
                id="muse",
                name=self.engine_name,
                subtitle=self.engine_subtitle,
                available=True,
                protocol="rest+sse",
                details=f"Switch Google ({self._http_base_url}){auth_note}",
                models=self._cached_models,
            )

        return EngineStatus(
            id="muse",
            name=self.engine_name,
            subtitle=self.engine_subtitle,
            available=False,
            protocol="rest+sse",
            details=(
                "Chưa kết nối được Switch Google (muse_web::*) hoặc Muse CLI. "
                "Hãy đảm bảo Switch Google đang chạy hoặc cấu hình MUSE_BASE_URL / MUSE_BIN."
            ),
            models=self._cached_models,
        )

    async def get_quota(self, *, session_id: str | None = None) -> EngineQuotaSummary:
        return EngineQuotaSummary(
            engine="muse",
            available=self.is_configured or self._http_available,
        )

    async def list_sessions(
        self, *, cwd: str | None = None, profile: str | None = None
    ) -> list[dict[str, Any]]:
        if self.is_configured:
            return await super().list_sessions(cwd=cwd)
        return []

    def is_session_running(self, session_id: str) -> bool:
        task = self._http_tasks.get(session_id)
        if task is not None and not task.done():
            return True
        return super().is_session_running(session_id)

    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        if self.is_configured:
            session_meta, models = await super().create_session(
                cwd, title=title, model=model, reasoning_effort=reasoning_effort
            )
            if models:
                self._cached_models = [ModelOption(**m) for m in models]
                self._has_live_models = True
            return {"session": session_meta, "models": models}

        if not await self._probe_switch_google():
            raise RuntimeError(
                "Không thể kết nối Switch Google cho Muse AI. Kiểm tra http://127.0.0.1:1909 hoặc https://toke.hoangquoc.click."
            )

        sid = f"muse-{uuid4().hex[:12]}"
        default_id = self._cached_models[0].id if self._cached_models else "muse_web::default"
        chosen_model = _normalize_muse_model(model, fallback=default_id)
        session_meta = {
            "session_id": sid,
            "engine": "muse",
            "title": (title or "Muse AI").strip() or "Muse AI",
            "cwd": cwd,
            "model": chosen_model,
            "status": "idle",
        }
        self._http_sessions[sid] = {**session_meta, "messages": []}
        return {
            "session": session_meta,
            "models": [m.model_dump() for m in self._cached_models],
        }

    def _build_chat_messages(self, session_id: str, prompt: str) -> list[dict[str, str]]:
        sess = self._http_sessions.get(session_id)
        history: list[dict[str, str]] = list(sess.get("messages") or []) if sess else []
        if not history and self._store is not None:
            with suppress(Exception):
                events = self._store.load_recent_events(session_id, limit=120)
                assistant_buf: list[str] = []
                for ev in events:
                    if ev.type == "user.message":
                        if assistant_buf:
                            history.append({"role": "assistant", "content": "".join(assistant_buf)})
                            assistant_buf.clear()
                        txt = str((ev.data or {}).get("text") or "").strip()
                        if txt:
                            history.append({"role": "user", "content": txt})
                    elif ev.type == "message.delta":
                        assistant_buf.append(str((ev.data or {}).get("text") or ""))
                    elif ev.type == "turn.done":
                        if assistant_buf:
                            history.append({"role": "assistant", "content": "".join(assistant_buf)})
                            assistant_buf.clear()
                if assistant_buf:
                    history.append({"role": "assistant", "content": "".join(assistant_buf)})
        history.append({"role": "user", "content": prompt})
        if sess is not None:
            sess["messages"] = history[-40:]
        return history[-24:]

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
        if self.is_configured:
            run_id = await super().start_prompt(
                session_id, prompt, cwd=cwd, model=model, reasoning_effort=reasoning_effort
            )
            return {"run_id": run_id, "session_id": session_id}

        if not await self._probe_switch_google():
            raise RuntimeError("Muse AI (Switch Google) hiện không khả dụng.")

        prev_task = self._http_tasks.get(session_id)
        if prev_task is not None and not prev_task.done():
            raise RuntimeError("Phiên Muse AI đang xử lý lượt trước, vui lòng đợi hoặc bấm Dừng.")

        run_id = f"run-{uuid4().hex[:10]}"
        sess = self._http_sessions.setdefault(
            session_id,
            {"session_id": session_id, "engine": "muse", "cwd": cwd or "", "messages": []},
        )
        chosen_model = _normalize_muse_model(model or str(sess.get("model") or ""))
        sess["model"] = chosen_model
        messages = self._build_chat_messages(session_id, prompt)

        task = asyncio.create_task(
            self._run_http_turn(session_id=session_id, run_id=run_id, model=chosen_model, messages=messages)
        )
        self._http_tasks[session_id] = task
        return {"run_id": run_id, "session_id": session_id}

    async def _run_http_turn(
        self,
        *,
        session_id: str,
        run_id: str,
        model: str,
        messages: list[dict[str, str]],
    ) -> None:
        base_url = self._http_base_url or DEFAULT_SWITCH_GOOGLE_REMOTE
        headers = {"Content-Type": "application/json"}
        if self._http_api_key:
            headers["Authorization"] = f"Bearer {self._http_api_key}"

        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        full_parts: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=180.0, write=15.0, pool=5.0)) as client:
                async with client.stream("POST", f"{base_url}/chat/completions", json=payload, headers=headers) as resp:
                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", errors="ignore")[:300]
                        raise RuntimeError(f"Switch Google HTTP {resp.status_code}: {body}")

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = (choices[0].get("delta") or {}).get("content")
                        if delta:
                            text_piece = rewrite_agent_artifacts(str(delta))
                            full_parts.append(text_piece)
                            await self._bus.publish(
                                session_id,
                                "muse",
                                "message.delta",
                                {"text": text_piece, "run_id": run_id},
                            )

            full_text = "".join(full_parts)
            sess = self._http_sessions.get(session_id)
            if sess is not None and full_text:
                sess.setdefault("messages", []).append({"role": "assistant", "content": full_text})
            await self._bus.publish(
                session_id,
                "muse",
                "turn.done",
                {"run_id": run_id, "session_id": session_id, "text": full_text},
            )
        except asyncio.CancelledError:
            await self._bus.publish(
                session_id,
                "muse",
                "turn.done",
                {"run_id": run_id, "session_id": session_id, "cancelled": True},
            )
            raise
        except Exception as exc:
            await self._bus.publish(
                session_id,
                "muse",
                "error",
                {"message": str(exc), "run_id": run_id},
            )
        finally:
            self._http_tasks.pop(session_id, None)

    async def stop_session(self, session_id: str) -> bool:
        task = self._http_tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
            return True
        if self.is_configured:
            await self.cancel_session(session_id)
            return True
        return False

    async def shutdown(self) -> None:
        for task in list(self._http_tasks.values()):
            if not task.done():
                task.cancel()
        self._http_tasks.clear()
        await super().shutdown()
