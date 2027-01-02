from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import platform
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import zipfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, quote

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse

from . import __version__
from .acp_client import AcpSessionBusyError, is_acp_auth_or_connection_error, rewrite_agent_artifacts
from .adapters.antigravity import AntigravityAdapter, is_ephemeral_proxy_workspace
from .adapters.harness import HarnessAdapter
from .adapters.hermes import HermesAdapter
from .adapters.hq import HqAgentAdapter
from .adapters.muse import MuseAdapter
from .auth_store import AuthError, AuthPrincipal, UserAuthStore
from .config import GatewayConfig
from .fleet_store import FleetStore
from .group_orchestrator import GroupOrchestrator
from .models import (
    AdminCreateUserRequest,
    AdminUpdateUserRequest,
    ApprovalReplyRequest,
    ApprovalSettingsRequest,
    AttachmentRef,
    AuthSettingsRequest,
    CancelAntigravityLoginRequest,
    ChangePasswordRequest,
    CompleteAntigravityLoginRequest,
    CreateAntigravityProfileRequest,
    CreateSessionRequest,
    DeviceEnrollRequest,
    EngineId,
    HandoffSessionRequest,
    IdeHandoffRequest,
    RenameAntigravityProfileRequest,
    RenameMachineRequest,
    SendPromptRequest,
    SteerRequest,
    SyncProfileRequest,
    UserLoginRequest,
    UserRegisterRequest,
    WorkspaceInfo,
)
from .session_store import SessionStore
from .memory_hub import MemoryHub, is_quota_exhausted_error
from .second_brain import SecondBrainService
from .telemetry import TelemetryTracker
from .browser_bridge import CdpBrowserBridge
from .studio_vault import StudioVault, REPO_CATEGORIES
from .aios_hub import AiosHub
from .corel_engine import CorelDrawEngine
from .vector_engine import VectorExtractionEngine
from .agent_roster import AgentRosterManager
from .studio_ops import StudioOpsHub
from .freefall_bridge import FreefallBridge, FreefallBridgeError, FreefallBusyError
from .stream_bus import SessionStreamBus
from .relay import RelayHubRegistry, RelaySpokeClient
from .agent_supervisor import HeadlessAgentSupervisor
from .push_notifier import HubPushNotifier, PWA_SERVICE_WORKER_JS, build_pwa_html
from .hub_poller import HubBackgroundPoller
from .remote_worker import RemoteWorkerService
from .stt_service import GatewaySttService
from .tts_service import GatewayTtsService
from .flow_tracker import FlowTracker, resolve_engine_node
from .update_broker import UpdateBroker


class GatewayRuntime:
    def __init__(self, config: GatewayConfig | None = None) -> None:
        self.config = config or GatewayConfig.from_env()
        self.store = SessionStore(self.config.state_dir / "sessions.db")
        self._interrupted_sessions: list[dict[str, Any]] = self.store.claim_interrupted_running_sessions()
        self.auth_store = UserAuthStore(self.config.state_dir / "auth.db")
        self.fleet_store = FleetStore(self.config.state_dir / "fleet.db")
        self.fleet_store.reset_stale_running_groups()
        self.group_orchestrator = GroupOrchestrator(self)
        self.bus = SessionStreamBus(store=self.store)
        self.flow_tracker = FlowTracker(on_emit=lambda ev: self.broadcast_global("flow.activity", ev))
        self.memory_hub = MemoryHub(
            self.store,
            on_flow_event=lambda p: self.flow_tracker.emit(**p),
        )
        self.second_brain = SecondBrainService(
            self.config.state_dir,
            memory_hub=self.memory_hub,
            machine_id=self.config.relay_machine_id or socket.gethostname(),
            on_flow_event=lambda p: self.flow_tracker.emit(**p),
        )
        self.telemetry = TelemetryTracker(self.config.state_dir / "telemetry.db")
        self.browser_bridge = CdpBrowserBridge(self.config.state_dir)
        self.studio_vault = StudioVault(
            self.config.state_dir,
            hermes_skills_dir=self.config.hermes_home / "skills",
            on_flow_event=lambda p: self.flow_tracker.emit(**p),
        )
        self.aios_hub = AiosHub(
            self.config.state_dir,
            on_flow_event=lambda p: self.flow_tracker.emit(**p),
        )
        self.agent_roster = AgentRosterManager(
            self.config.state_dir,
            hermes_home=self.config.hermes_home,
        )
        self.studio_ops = StudioOpsHub(
            self.config.state_dir,
            hermes_home=self.config.hermes_home,
        )
        self.freefall = FreefallBridge(
            self.studio_ops.resolve_freefall_mcp_command,
            state_dir=self.config.state_dir,
        )
        self.antigravity = AntigravityAdapter(self.config, self.bus, memory_hub=self.memory_hub)
        self.hermes = HermesAdapter(self.config, self.bus, memory_hub=self.memory_hub)
        self.harness = HarnessAdapter(self.config, self.bus, memory_hub=self.memory_hub)
        self.hq = HqAgentAdapter(
            self.config,
            self.bus,
            memory_hub=self.memory_hub,
            studio_vault=self.studio_vault,
        )
        self.muse = MuseAdapter(self.config, self.bus, memory_hub=self.memory_hub, store=self.store)
        self.supervisor = HeadlessAgentSupervisor(self)
        self.push_notifier = HubPushNotifier(self.config.state_dir)
        self.hub_poller = HubBackgroundPoller(self.push_notifier)
        self.tts_service = GatewayTtsService()
        self.stt_service = GatewaySttService()
        self.remote_worker = RemoteWorkerService(self.config)
        self.update_broker = UpdateBroker()
        self.relay_hub = RelayHubRegistry(
            on_change=self.notify_machines_changed,
            state_dir=self.config.state_dir,
        )
        self.corel = CorelDrawEngine(
            state_dir=self.config.state_dir,
            gateway_port=self.config.port,
            api_token=self.config.api_token,
            relay_machines_provider=self.relay_hub.list_machines,
            freefall_bridge=self.freefall,
        )
        self.vector = VectorExtractionEngine(
            state_dir=self.config.state_dir,
            corel_engine=self.corel,
        )
        self.corel.set_vector_engine(self.vector)
        self.relay_spoke: RelaySpokeClient | None = None
        self._global_subs: set[asyncio.Queue[dict[str, Any]]] = set()
        self._watch_task: asyncio.Task[None] | None = None
        self._autoscan_task: asyncio.Task[None] | None = None
        self._second_brain_task: asyncio.Task[None] | None = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._last_disk_sig: tuple[int, ...] = ()
        self.bus.add_listener(self._on_bus_event)

    async def _on_bus_event(self, event: Any) -> None:
        ev_type = getattr(event, "type", "")
        if ev_type in ("metrics.delta", "turn.metrics"):
            return
        session_id = getattr(event, "session_id", "")
        engine = getattr(event, "engine", "antigravity")
        data = getattr(event, "data", {}) or {}
        engine_label = {
            "antigravity": "Antigravity",
            "hermes": "Hermes",
            "harness": "Harness",
            "hq": "HQ Agent",
            "muse": "Muse AI",
        }.get(engine, engine)

        if ev_type == "user.message":
            session_meta = self.store.get_session(session_id) or {}
            self.telemetry.on_user_message(
                session_id,
                engine,
                str(data.get("text") or ""),
                model=str(session_meta.get("model") or ""),
            )
            self.flow_tracker.emit(
                source="user",
                via="gateway",
                target=resolve_engine_node(engine),
                kind="run",
                engine=engine,
                action="user.message",
                label=f"Gửi yêu cầu → {engine_label}",
                detail=str(data.get("text") or "")[:90],
            )
            return
        elif ev_type == "tool.call":
            tname = str(data.get("name") or data.get("tool") or "tool")
            lower_t = tname.lower()
            if "memory" in lower_t:
                self.flow_tracker.emit(
                    source=resolve_engine_node(engine),
                    via="mcp_memory",
                    target="memory_facts" if ("fact" in lower_t or "recall" in lower_t) else "memory_state",
                    kind="write" if "save" in lower_t else "read",
                    engine=engine,
                    action="tool.call",
                    label=f"{engine_label}: {tname}",
                )
            elif "vault" in lower_t or "repo" in lower_t:
                self.flow_tracker.emit(
                    source=resolve_engine_node(engine),
                    via="mcp_vault",
                    target="vault_skills" if "plugin" in lower_t else "vault_repos",
                    kind="read" if ("search" in lower_t or "read" in lower_t or "list" in lower_t) else "run",
                    engine=engine,
                    action="tool.call",
                    label=f"{engine_label}: {tname}",
                )
            elif "aios" in lower_t:
                self.flow_tracker.emit(
                    source=resolve_engine_node(engine),
                    via="mcp_aios",
                    target="aios_store",
                    kind="write" if any(k in lower_t for k in ("create", "transition", "record", "log", "propose")) else "read",
                    engine=engine,
                    action="tool.call",
                    label=f"{engine_label}: {tname}",
                )
            return
        elif ev_type in ("message.delta", "thought.delta"):
            delta_txt = str(data.get("delta") or "")
            if delta_txt:
                live = self.telemetry.on_delta(
                    session_id,
                    engine,
                    delta_txt,
                    is_thought=(ev_type == "thought.delta"),
                )
                if live is not None:
                    await self.bus.publish(session_id, engine, "metrics.delta", live)
            return

        if ev_type == "approval.request":
            payload = dict(data)
            payload.setdefault("session_id", session_id)
            payload.setdefault("engine", engine)
            self.broadcast_global("approval.request", payload)
            req_id = str(payload.get("request_id") or getattr(event, "event_id", ""))
            title_raw = str(payload.get("title") or "Yêu cầu thực thi lệnh").strip()
            cmd = str(payload.get("command") or payload.get("description") or "").strip()
            body = f"{engine_label}: {title_raw}"
            if cmd:
                body = f"{body} — {cmd[:140]}"
            await self.push_notifier.notify(
                module="agent",
                title="AI Agent cần bạn đồng ý",
                body=body,
                event_key=f"agent_approval_{req_id}",
                deep_link=f"hqhub://open?module=agent&session={session_id}&approval={req_id}",
                urgency="high",
                tag=f"agent-approval-{session_id}",
                extra={"session_id": session_id, "engine": engine, "request_id": req_id, "kind": "approval"},
            )
        elif ev_type == "approval.resolved":
            self.broadcast_global(
                "approval.resolved",
                {
                    "request_id": str(data.get("request_id") or ""),
                    "session_id": session_id,
                    "engine": engine,
                    "choice": str(data.get("choice") or ""),
                },
            )
        elif ev_type == "error":
            self.store.update_session_status(session_id, "idle")
            err_detail = str(data.get("message") or data.get("error") or "")
            try:
                self.aios_hub.note_session_error(session_id, err_detail)
            except Exception:
                pass
            self.flow_tracker.emit(
                source=resolve_engine_node(engine),
                target="gateway",
                kind="error",
                engine=engine,
                action="error",
                label=f"Lỗi phiên ({engine_label})",
                detail=err_detail[:100],
            )
        elif ev_type == "done":
            self.store.update_session_status(session_id, "idle")
            stop_reason = str(data.get("stop_reason") or "completed").strip().lower()
            session_meta = self.store.get_session(session_id)
            turn_metrics_summary: dict[str, Any] | None = None
            try:
                turn_metrics_summary = await asyncio.to_thread(
                    self.telemetry.on_turn_done,
                    session_id,
                    engine,
                    model=str((session_meta or {}).get("model") or ""),
                    raw_usage=data.get("usage"),
                    stop_reason=stop_reason,
                )
                await self.bus.publish(session_id, engine, "turn.metrics", turn_metrics_summary)
                tps_val = float((turn_metrics_summary or {}).get("tokens_per_sec") or 0.0)
                self.flow_tracker.emit(
                    source=resolve_engine_node(engine),
                    via="gateway",
                    target="telemetry",
                    kind="write",
                    engine=engine,
                    action="turn.metrics",
                    label=f"Ghi Telemetry ({engine_label})",
                    detail=f"{tps_val:.1f} tok/s" if tps_val > 0 else stop_reason,
                )
            except Exception:
                pass
            try:
                profile_lbl = ""
                if engine == "antigravity":
                    profile_lbl = self.antigravity._auth_email or self.antigravity.profiles.active_profile_id
                await asyncio.to_thread(
                    self.memory_hub.record_turn_from_session_store,
                    session_id,
                    engine,
                    profile=profile_lbl,
                )
                self.flow_tracker.emit(
                    source=resolve_engine_node(engine),
                    via="gateway",
                    target="memory_state",
                    kind="write",
                    engine=engine,
                    action="record_episode",
                    label=f"Lưu Episode ({engine_label})",
                    detail=session_id[:40],
                )
            except Exception:
                pass
            try:
                if self.aios_hub.is_auto_sessions_enabled():
                    await asyncio.to_thread(
                        self.aios_hub.finalize_session_turn,
                        engine=engine,
                        session_id=session_id,
                        stop_reason=stop_reason,
                        turn_metrics=turn_metrics_summary,
                        model=str((session_meta or {}).get("model") or ""),
                    )
            except Exception:
                pass
            if stop_reason == "cancelled":
                self.broadcast_global(
                    "sessions.updated",
                    {
                        "reason": "session_cancelled",
                        "session_id": session_id,
                        "engine": engine,
                        "status": "idle",
                        "stop_reason": stop_reason,
                    },
                )
                return
            preview = self.bus.get_last_assistant_preview(session_id, max_len=160)
            session_title = str((session_meta or {}).get("title") or "").strip()
            done_payload = {
                "session_id": session_id,
                "engine": engine,
                "stop_reason": stop_reason,
                "title": session_title,
                "preview": preview,
                "event_id": getattr(event, "event_id", ""),
                "metrics": turn_metrics_summary,
            }
            self.broadcast_global("session.done", done_payload)
            is_error = stop_reason in ("error", "empty_turn", "interrupted")
            if stop_reason == "empty_turn":
                notif_title = f"AI Agent dừng giữa chừng ({engine_label})"
            elif stop_reason == "interrupted":
                notif_title = f"AI Agent bị gián đoạn ({engine_label})"
            elif is_error:
                notif_title = f"AI Agent gặp lỗi ({engine_label})"
            else:
                notif_title = f"AI Agent đã hoàn thành ({engine_label})"
            if preview:
                notif_body = preview
            elif stop_reason == "empty_turn":
                notif_body = "AI dừng trước khi xuất phản hồi. Mở phiên và gửi 'tiếp tục' để chạy nốt."
            elif stop_reason == "interrupted":
                notif_body = "Gateway vừa khởi động lại trong lúc phiên đang chạy. Chạm để xem trạng thái."
            elif session_title:
                notif_body = f'Phiên "{session_title}" đã xong. Chạm để xem kết quả.'
            else:
                notif_body = "Tác vụ đã hoàn tất. Chạm để mở kết quả trong Hoàng Quốc Hub."
            await self.push_notifier.notify(
                module="agent",
                title=notif_title,
                body=notif_body,
                event_key=f"agent_done_{getattr(event, 'event_id', session_id)}",
                deep_link=f"hqhub://open?module=agent&session={session_id}",
                urgency="high" if is_error else "normal",
                tag=f"agent-done-{session_id}",
                extra={"session_id": session_id, "engine": engine, "stop_reason": stop_reason, "kind": "done"},
            )

    def _compute_disk_signature(self) -> tuple[int, ...]:
        """Ultra-fast stat()-only fingerprint (<0.2ms) of Antigravity, Hermes, Harness stores."""
        def _mtime(p: Path) -> int:
            try:
                return p.stat().st_mtime_ns
            except OSError:
                return 0

        agy_db = self.config.antigravity_home / "conversation_summaries.db"
        agy_wal = agy_db.with_name(agy_db.name + "-wal")
        hermes_db = self.config.hermes_home / "state.db"
        hermes_wal = hermes_db.with_name(hermes_db.name + "-wal")
        dsh_dir = self.config.dsh_home / "storages" / "session_projcache" / "sessions"
        hq_db = self.config.state_dir / "hq_agent.db"
        hq_wal = hq_db.with_name(hq_db.name + "-wal")
        return (
            _mtime(agy_db),
            _mtime(agy_wal),
            _mtime(hermes_db),
            _mtime(hermes_wal),
            _mtime(dsh_dir),
            _mtime(hq_db),
            _mtime(hq_wal),
        )

    def broadcast_global(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        if not self._global_subs:
            return
        payload = {"type": event_type, "data": data or {}}
        for q in list(self._global_subs):
            if q.full():
                with suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with suppress(asyncio.QueueFull):
                q.put_nowait(payload)

    def _enrich_machines_with_fleet(self, machines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        policies = self.fleet_store.list_policies()
        clusters = self.fleet_store.list_clusters(include_all=True)
        groups = self.fleet_store.list_group_rooms(include_all=True)
        out: list[dict[str, Any]] = []
        for m in machines:
            mid = str(m.get("machine_id") or "")
            pol = policies.get(mid) or self.fleet_store.get_policy(mid)
            c_list = self.fleet_store.clusters_for_machine(mid, clusters)
            g_list = self.fleet_store.groups_for_machine(mid, groups)
            merged_names: list[str] = []
            for item in g_list + c_list:
                nm = item["name"]
                if nm and nm not in merged_names:
                    merged_names.append(nm)
            enriched = dict(m)
            enriched["collab_mode"] = pol["collab_mode"]
            enriched["allow_incoming"] = bool(pol["allow_incoming"])
            enriched["allow_outgoing"] = bool(pol["allow_outgoing"])
            enriched["cluster_ids"] = [c["cluster_id"] for c in c_list]
            enriched["group_ids"] = [g["room_id"] for g in g_list]
            enriched["group_names"] = [g["name"] for g in g_list]
            enriched["cluster_names"] = merged_names
            out.append(enriched)
        return out

    def notify_machines_changed(self) -> None:
        self.broadcast_global(
            "machines.updated",
            {"machines": self._enrich_machines_with_fleet(self.relay_hub.list_machines())},
        )

    def notify_fleet_changed(self) -> None:
        self.broadcast_global("fleet.updated", {"updated_at": secrets.token_hex(4)})
        self.notify_machines_changed()

    def start_watchers(self) -> None:
        if self._watch_task is not None and not self._watch_task.done():
            return
        self._last_disk_sig = self._compute_disk_signature()

        async def _loop() -> None:
            while True:
                await asyncio.sleep(6.0)
                if not self._global_subs:
                    continue
                sig = self._compute_disk_signature()
                if sig != self._last_disk_sig:
                    self._last_disk_sig = sig
                    self.broadcast_global("sessions.updated", {"reason": "disk_change"})

        self._watch_task = asyncio.create_task(_loop())

        if self._autoscan_task is None or self._autoscan_task.done():
            async def _autoscan_loop() -> None:
                # Initial startup sync: ensure all 4 agents are wired to `/v1/mcp/vault`
                # and all real Skills are auto-compiled into Universal Plugins!
                await asyncio.sleep(3.0)
                try:
                    await asyncio.to_thread(
                        self.studio_vault.sync_vault_mcp_to_all_agents,
                        gateway_port=self.config.port,
                        api_token=self.config.api_token,
                        hermes_home=self.config.hermes_home,
                        dsh_home=self.config.dsh_home,
                    )
                    await asyncio.to_thread(
                        self.aios_hub.sync_aios_mcp_to_all_agents,
                        gateway_port=self.config.port,
                        api_token=self.config.api_token,
                        hermes_home=self.config.hermes_home,
                        dsh_home=self.config.dsh_home,
                    )
                    await asyncio.to_thread(
                        self.corel.sync_corel_mcp_to_all_agents,
                        gateway_port=self.config.port,
                        api_token=self.config.api_token,
                        hermes_home=self.config.hermes_home,
                        dsh_home=self.config.dsh_home,
                    )
                    await asyncio.to_thread(
                        self.second_brain.sync_mcp_to_all_agents,
                        gateway_port=self.config.port,
                        api_token=self.config.api_token,
                        hermes_home=self.config.hermes_home,
                        dsh_home=self.config.dsh_home,
                    )
                    if self.studio_vault.is_auto_compile_enabled():
                        await asyncio.to_thread(self.studio_vault.sync_auto_compile_skills)
                except Exception:
                    pass
                while True:
                    await asyncio.sleep(600.0)
                    try:
                        if self.studio_vault.is_auto_compile_enabled():
                            await asyncio.to_thread(self.studio_vault.sync_auto_compile_skills)
                        if self.config.relay_hub_url:
                            await asyncio.to_thread(
                                self.studio_vault.sync_with_hub_blocking,
                                hub_url=self.config.relay_hub_url,
                                hub_token=self.config.relay_hub_token or self.config.api_token,
                            )
                        due = await asyncio.to_thread(self.studio_vault.is_autoscan_due)
                        if due:
                            res = await asyncio.to_thread(self.studio_vault.run_auto_scan, mode="scheduled")
                            if res.get("added_count", 0) > 0:
                                self.broadcast_global(
                                    "vault.repos_updated",
                                    {"reason": "autoscan", "added_count": res["added_count"], "message": res.get("message", "")},
                                )
                    except Exception:
                        pass

            self._autoscan_task = asyncio.create_task(_autoscan_loop())

        if self._second_brain_task is None or self._second_brain_task.done():
            async def _second_brain_loop() -> None:
                await asyncio.sleep(15.0)
                while True:
                    try:
                        if self.config.relay_hub_url:
                            await asyncio.to_thread(
                                self.second_brain.sync_with_hub_blocking,
                                hub_url=self.config.relay_hub_url,
                                hub_token=self.config.relay_hub_token or self.config.api_token,
                            )
                        else:
                            await asyncio.to_thread(self.second_brain.compile_wiki, ingest_local_memory=True)
                        # Account-scoped GitHub Second Brain auto-sync (if enabled)
                        for gh_cfg in self._load_auto_github_brain_configs():
                            if gh_cfg.get("auto_sync") and gh_cfg.get("repo"):
                                await asyncio.to_thread(
                                    self.second_brain.sync_github,
                                    repo=str(gh_cfg["repo"]),
                                    branch=str(gh_cfg.get("branch") or "main"),
                                    token=str(gh_cfg.get("token") or ""),
                                    mode="sync",
                                    actor=str(gh_cfg.get("actor") or "auto-sync"),
                                )
                    except Exception:
                        pass
                    await asyncio.sleep(300.0)

            self._second_brain_task = asyncio.create_task(_second_brain_loop())

    def _load_auto_github_brain_configs(self) -> list[dict[str, Any]]:
        configs: list[dict[str, Any]] = []
        local_file = self.config.state_dir / "second_brain_github.json"
        if local_file.is_file():
            try:
                data = json.loads(local_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("auto_sync") and data.get("repo"):
                    configs.append({**data, "actor": "auto-sync"})
            except Exception:
                pass
        for u in self.auth_store.list_users():
            cfg = self.auth_store.get_second_brain_github_config(str(u["user_id"]), include_token=True)
            if cfg.get("auto_sync") and cfg.get("repo"):
                configs.append({**cfg, "actor": f"auto-sync:{u['username']}"})
        return configs

    def _load_auto_github_brain_config(self) -> dict[str, Any] | None:
        configs = self._load_auto_github_brain_configs()
        return configs[0] if configs else None

    def adapter_for(self, engine: EngineId) -> Any:
        if engine == "antigravity":
            return self.antigravity
        if engine == "hermes":
            return self.hermes
        if engine == "harness":
            return self.harness
        if engine == "hq":
            return self.hq
        if engine == "muse":
            return self.muse
        raise HTTPException(status_code=404, detail=f"Unknown engine: {engine}")

    async def recover_interrupted_sessions(self, *, delay_seconds: float = 2.0) -> list[str]:
        """Auto-resume sessions that were interrupted mid-turn by a Gateway restart so they always report back."""
        if not self._interrupted_sessions:
            return []
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        pending = list(self._interrupted_sessions)
        self._interrupted_sessions.clear()
        resumed_ids: list[str] = []
        logger = logging.getLogger(__name__)

        for sess in pending:
            session_id = str(sess.get("session_id") or "")
            raw_engine = str(sess.get("engine") or "antigravity")
            if not session_id or raw_engine not in ("antigravity", "hermes", "harness", "hq", "muse"):
                continue
            engine: EngineId = raw_engine  # type: ignore[assignment]
            cwd = str(sess.get("cwd") or "") or None
            profile = sess.get("profile")
            model = sess.get("model")
            already_attempted = int(sess.get("recovery_attempted") or 0) > 0

            if already_attempted:
                await self.bus.publish(
                    session_id,
                    engine,
                    "message.delta",
                    {
                        "delta": (
                            "\n\n⚠️ Gateway vừa khởi động lại nhiều lần trong lúc phiên đang chạy nên đã dừng tự động nối tiếp. "
                            "Hãy kiểm tra trạng thái hoặc gửi 'tiếp tục'."
                        )
                    },
                )
                await self.bus.publish(session_id, engine, "done", {"stop_reason": "interrupted"})
                continue

            adapter = self.adapter_for(engine)
            if hasattr(adapter, "is_configured") and not adapter.is_configured:
                await self.bus.publish(
                    session_id,
                    engine,
                    "message.delta",
                    {
                        "delta": (
                            "\n\n⚠️ Gateway vừa khởi động lại trong lúc phiên đang chạy. "
                            "Engine hiện chưa sẵn sàng để tự động nối tiếp — hãy gửi 'tiếp tục' khi sẵn sàng."
                        )
                    },
                )
                await self.bus.publish(session_id, engine, "done", {"stop_reason": "interrupted"})
                continue

            if hasattr(adapter, "is_session_running") and adapter.is_session_running(session_id):
                continue

            logger.info("Auto-resuming interrupted %s session %s after Gateway restart", engine, session_id)
            self.store.upsert_session(
                session_id=session_id,
                engine=engine,
                title="",
                cwd=cwd or "",
                profile=profile,
                model=model,
                status="running",
                recovery_attempted=1,
            )
            self.broadcast_global(
                "sessions.updated",
                {
                    "reason": "auto_resume",
                    "session_id": session_id,
                    "engine": engine,
                    "status": "running",
                },
            )
            await self.bus.publish(
                session_id,
                engine,
                "status",
                {
                    "status": "running",
                    "message": "🔄 Gateway vừa khởi động lại — đang tự động nối tiếp và báo cáo kết quả…",
                },
            )
            recovery_prompt = (
                "[Hệ thống thông báo tự động] Agent Gateway vừa khởi động lại trong lúc bạn đang thực thi tác vụ trước đó "
                "nên phiên làm việc bị gián đoạn trước khi kịp xuất báo cáo cuối cùng. "
                "Hãy kiểm tra lại trạng thái hiện tại, hoàn tất nốt phần việc còn dang dở (nếu có) "
                "và viết báo cáo kết quả rõ ràng, đầy đủ cho người dùng (KHÔNG khởi động lại Gateway thêm lần nữa)."
            )
            try:
                await adapter.start_prompt(
                    session_id,
                    recovery_prompt,
                    cwd=cwd,
                    profile=profile,
                    model=model,
                )
                resumed_ids.append(session_id)
            except Exception as exc:
                logger.warning("Failed to auto-resume interrupted session %s: %s", session_id, exc)
                self.store.update_session_status(session_id, "idle")
                await self.bus.publish(
                    session_id,
                    engine,
                    "message.delta",
                    {
                        "delta": (
                            f"\n\n⚠️ Gateway vừa khởi động lại trong lúc phiên đang chạy nhưng không thể tự động nối tiếp ({exc}). "
                            "Hãy gửi 'tiếp tục' để kiểm tra kết quả."
                        )
                    },
                )
                await self.bus.publish(session_id, engine, "error", {"message": str(exc)})
                await self.bus.publish(session_id, engine, "done", {"stop_reason": "error"})

        return resumed_ids

    async def shutdown(self) -> None:
        await self.hub_poller.stop()
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._recovery_task
            self._recovery_task = None
        if self._watch_task is not None:
            self._watch_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._watch_task
            self._watch_task = None
        if self._second_brain_task is not None:
            self._second_brain_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._second_brain_task
            self._second_brain_task = None
        await asyncio.gather(
            self.supervisor.shutdown(),
            self.antigravity.shutdown(),
            self.hermes.shutdown(),
            self.harness.shutdown(),
            self.hq.shutdown(),
            self.muse.shutdown(),
            self.remote_worker.shutdown(),
            self.group_orchestrator.shutdown(),
            self.freefall.shutdown(),
            self.tts_service.shutdown(),
            return_exceptions=True,
        )
        self.store.close()
        self.auth_store.close()
        with suppress(Exception):
            self.second_brain.close()
        self.fleet_store.close()


async def _run_session_ws_stream(
    rt: GatewayRuntime,
    *,
    session_id: str,
    after_seq: int,
    candidate_token: str,
    accept_cb: Callable[[], Awaitable[None]],
    reject_cb: Callable[[int], Awaitable[None]],
    send_text_cb: Callable[[str], Awaitable[None]],
    recv_text_cb: Callable[[], Awaitable[str]],
) -> None:
    is_valid = bool(candidate_token and secrets.compare_digest(candidate_token, rt.config.api_token))
    if not is_valid and candidate_token:
        principal = rt.auth_store.resolve_session(candidate_token)
        is_valid = bool(principal and principal.is_admin)
    if not is_valid:
        await reject_cb(4401)
        return

    await accept_cb()

    async def sender() -> None:
        async for ev in rt.bus.subscribe(session_id, after_seq=after_seq):
            await send_text_cb(ev.model_dump_json())

    send_task = asyncio.create_task(sender())
    try:
        while True:
            raw = await recv_text_cb()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "ping":
                await send_text_cb(json.dumps({"type": "pong"}))
            elif msg.get("type") == "approval":
                req_id = str(msg.get("request_id") or "")
                choice = str(msg.get("choice") or "deny")
                approval = await rt.bus.get_approval(req_id)
                if approval:
                    await rt.adapter_for(approval.engine).respond_approval(req_id, choice)
    except WebSocketDisconnect:
        pass
    finally:
        send_task.cancel()
        with suppress(asyncio.CancelledError):
            await send_task


def create_app(runtime: GatewayRuntime | None = None) -> FastAPI:
    rt = runtime or GatewayRuntime()

    async def _run_global_ws_stream(
        candidate_token: str,
        accept_cb: Callable[[], Awaitable[None]],
        reject_cb: Callable[[int], Awaitable[None]],
        send_text_cb: Callable[[str], Awaitable[None]],
        recv_text_cb: Callable[[], Awaitable[str]],
    ) -> None:
        is_master = bool(candidate_token and secrets.compare_digest(candidate_token, rt.config.api_token))
        principal = None if is_master else (rt.auth_store.resolve_session(candidate_token) if candidate_token else None)
        if not is_master and principal is None:
            await reject_cb(4401)
            return
        await accept_cb()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        rt._global_subs.add(q)
        if is_master or (principal and principal.is_admin):
            init_machines = rt.relay_hub.list_machines(enrolled_devices=rt.auth_store.list_devices())
        else:
            assert principal is not None
            init_machines = rt.relay_hub.list_machines(
                owner_user_id=principal.user_id,
                enrolled_devices=rt.auth_store.list_devices(owner_user_id=principal.user_id),
            )
        await send_text_cb(
            json.dumps(
                {
                    "type": "hello",
                    "version": __version__,
                    "approval_mode": rt.config.approval_mode,
                    "machines": init_machines,
                },
                separators=(",", ":"),
            )
        )

        async def _sender() -> None:
            while True:
                item = await q.get()
                ev_type = item.get("type")
                if ev_type == "sync.updated":
                    target_uid = str((item.get("data") or {}).get("user_id") or "")
                    if is_master or principal is None or target_uid != principal.user_id:
                        continue
                elif ev_type == "vault.updated":
                    target_uid = str((item.get("data") or {}).get("user_id") or "")
                    if target_uid and target_uid != "__master__" and not is_master:
                        if principal is None or (not principal.is_admin and target_uid != principal.user_id):
                            continue
                elif (
                    not is_master
                    and principal is not None
                    and not principal.is_admin
                    and ev_type == "machines.updated"
                ):
                    filtered = rt.relay_hub.list_machines(
                        owner_user_id=principal.user_id,
                        enrolled_devices=rt.auth_store.list_devices(owner_user_id=principal.user_id),
                    )
                    item = {"type": "machines.updated", "data": {"machines": filtered}}
                await send_text_cb(json.dumps(item, separators=(",", ":")))

        send_task = asyncio.create_task(_sender())
        try:
            while True:
                raw = await recv_text_cb()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if msg.get("type") == "ping":
                    await send_text_cb('{"type":"pong"}')
        except WebSocketDisconnect:
            pass
        finally:
            rt._global_subs.discard(q)
            send_task.cancel()
            with suppress(asyncio.CancelledError):
                await send_task

    async def _spoke_ws_handler(
        path: str,
        query_str: str,
        headers: dict[str, str],
        accept_cb: Callable[[], Awaitable[None]],
        reject_cb: Callable[[int], Awaitable[None]],
        send_text_cb: Callable[[str], Awaitable[None]],
        inbound_q: asyncio.Queue[str],
    ) -> None:
        params = parse_qs(query_str)
        auth_header = headers.get("authorization") or headers.get("Authorization") or ""
        query_token = (params.get("token") or [""])[0]
        candidate = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else query_token.strip()

        async def _recv_from_queue() -> str:
            item = await inbound_q.get()
            if item == "__RELAY_CLOSE__":
                raise WebSocketDisconnect(code=1000)
            return item

        if path.rstrip("/") == "/ws/events":
            await _run_global_ws_stream(
                candidate_token=candidate,
                accept_cb=accept_cb,
                reject_cb=reject_cb,
                send_text_cb=send_text_cb,
                recv_text_cb=_recv_from_queue,
            )
            return

        if not path.startswith("/ws/sessions/"):
            await reject_cb(4404)
            return
        session_id = path[len("/ws/sessions/"):].strip("/")
        try:
            after_seq = int((params.get("after_seq") or ["0"])[0])
        except ValueError:
            after_seq = 0

        await _run_session_ws_stream(
            rt,
            session_id=session_id,
            after_seq=after_seq,
            candidate_token=candidate,
            accept_cb=accept_cb,
            reject_cb=reject_cb,
            send_text_cb=send_text_cb,
            recv_text_cb=_recv_from_queue,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.runtime = rt
        # Auto-heal & sync Unified Multi-LLM Providers across HQ + Hermes + Harness on startup (best-effort)
        try:
            await asyncio.to_thread(rt.hq.sync_providers_to_all_agents)
            await rt.harness.refresh_after_provider_sync()
        except Exception:
            pass
        rt.start_watchers()
        rt.hub_poller.start()
        rt.antigravity._schedule_prewarm()
        rt.supervisor.start()
        if (
            rt._interrupted_sessions
            and os.environ.get("AUTO_RESUME_INTERRUPTED_SESSIONS", "true").strip().lower()
            not in ("0", "false", "no")
        ):
            rt._recovery_task = asyncio.create_task(rt.recover_interrupted_sessions())
        if rt.config.relay_hub_url:
            rt.relay_spoke = RelaySpokeClient(
                hub_url=rt.config.relay_hub_url,
                hub_token=rt.config.relay_hub_token or rt.config.api_token,
                machine_id=rt.config.relay_machine_id or socket.gethostname(),
                machine_name=rt.config.relay_machine_name or socket.gethostname(),
                app=app,
                ws_handler=_spoke_ws_handler,
            )
            rt.relay_spoke.start()
        yield
        if rt.relay_spoke is not None:
            await rt.relay_spoke.stop()
        await rt.shutdown()

    app = FastAPI(
        title="Agent Command Gateway",
        version=__version__,
        description="Unified remote gateway for Antigravity IDE, Hermes Agent, and DeepSeek Harness",
        lifespan=lifespan,
    )
    app.state.runtime = rt

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=800)

    def _resolve_principal(candidate: str) -> AuthPrincipal | None:
        tok = candidate.strip()
        if not tok:
            return None
        if secrets.compare_digest(tok, rt.config.api_token) or (
            rt.config.relay_hub_token
            and secrets.compare_digest(tok, rt.config.relay_hub_token)
        ):
            return AuthPrincipal(
                kind="master",
                user_id="__master__",
                username="admin",
                display_name="Admin",
                role="admin",
            )
        return rt.auth_store.resolve_session(tok)

    def _extract_bearer(authorization: str | None, query_token: str | None) -> str:
        if authorization and authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        if query_token:
            return query_token.strip()
        return ""

    def _client_ip(request: Request) -> str:
        cf = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for") or ""
        if cf:
            return cf.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def require_auth(
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> AuthPrincipal:
        candidate = _extract_bearer(authorization, token)
        principal = _resolve_principal(candidate)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing Bearer token",
            )
        return principal

    def require_sync_auth(
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """Allow master/admin/user sessions OR enrolled relay spoke device tokens."""
        candidate = _extract_bearer(authorization, token)
        principal = _resolve_principal(candidate)
        if principal is not None:
            owner_uid = principal.user_id if principal.kind == "user" else "__master__"
            return {"kind": principal.kind, "machine_id": "", "owner_user_id": owner_uid}
        if candidate:
            enrolled = rt.auth_store.resolve_device_token(candidate)
            if enrolled is not None:
                return {
                    "kind": "device",
                    "machine_id": str(enrolled.get("machine_id") or ""),
                    "owner_user_id": str(enrolled.get("owner_user_id") or "__master__"),
                }
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing Bearer token",
        )

    def require_admin(
        principal: AuthPrincipal = Depends(require_auth),
    ) -> AuthPrincipal:
        if not principal.is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Chỉ quản trị viên (admin) mới có quyền thao tác trên máy Hub chính hoặc quản lý người dùng.",
            )
        return principal

    def _list_machines_for_principal(principal: AuthPrincipal) -> list[dict[str, Any]]:
        if principal.is_admin:
            enrolled = rt.auth_store.list_devices()
            raw = rt.relay_hub.list_machines(enrolled_devices=enrolled)
        else:
            enrolled = rt.auth_store.list_devices(owner_user_id=principal.user_id)
            raw = rt.relay_hub.list_machines(
                owner_user_id=principal.user_id,
                enrolled_devices=enrolled,
            )
        return rt._enrich_machines_with_fleet(raw)

    def _hub_machine_entry() -> dict[str, Any]:
        sys_name = platform.system()
        os_label = {"Darwin": "macOS", "Linux": "Ubuntu/Linux", "Windows": "Windows"}.get(sys_name, sys_name)
        pol = rt.fleet_store.get_policy("hub")
        c_list = rt.fleet_store.clusters_for_machine("hub")
        g_list = rt.fleet_store.groups_for_machine("hub")
        merged_names: list[str] = []
        for item in g_list + c_list:
            nm = item["name"]
            if nm and nm not in merged_names:
                merged_names.append(nm)
        return {
            "machine_id": "hub",
            "name": rt.config.relay_machine_name or socket.gethostname() or "Hub chính",
            "original_name": socket.gethostname() or "Hub chính",
            "is_custom_name": False,
            "is_hub": True,
            "os": os_label,
            "hostname": socket.gethostname(),
            "arch": platform.machine(),
            "version": __version__,
            "owner_user_id": "__master__",
            "owner_username": "admin",
            "connected": True,
            "relay_path": "",
            "collab_mode": pol["collab_mode"],
            "allow_incoming": bool(pol["allow_incoming"]),
            "allow_outgoing": bool(pol["allow_outgoing"]),
            "peer_machine_ids": list(pol["peer_machine_ids"]),
            "preferred_targets": dict(pol["preferred_targets"]),
            "notes": pol["notes"],
            "cluster_ids": [c["cluster_id"] for c in c_list],
            "group_ids": [g["room_id"] for g in g_list],
            "group_names": [g["name"] for g in g_list],
            "cluster_names": merged_names,
        }

    def _resolve_caller_for_fleet(
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> tuple[AuthPrincipal | None, dict[str, Any] | None]:
        candidate = _extract_bearer(authorization, token)
        principal = _resolve_principal(candidate)
        if principal is not None:
            return principal, None
        if candidate.startswith("dev_"):
            dev = rt.auth_store.resolve_device_token(candidate)
            if dev is not None:
                return None, dev
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing Bearer token",
        )

    def require_remote_worker_access(
        request: Request,
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> str:
        """Allows Hub Admin (master/admin usr_) OR a permitted Spoke (dev_...) to invoke `/v1/remote/*` on Hub."""
        principal, dev = _resolve_caller_for_fleet(authorization, token)
        source_header = (request.headers.get("x-source-machine-id") or "").strip()
        if principal is not None:
            if not principal.is_admin:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Chỉ quản trị viên (admin) mới có quyền gọi Remote Build Worker trực tiếp trên Hub.",
                )
            if source_header and source_header != "hub":
                allowed, reason = rt.fleet_store.can_collaborate(
                    source_header,
                    "hub",
                    source_owner="__master__",
                    target_owner="__master__",
                    is_admin=True,
                )
                if not allowed:
                    rt.fleet_store.record_dispatch_log(
                        source_machine_id=source_header,
                        target_machine_id="hub",
                        action="remote_hub",
                        summary=f"Bị chặn: {reason}",
                        status="blocked",
                    )
                    raise HTTPException(status_code=403, detail=reason)
            return source_header or "hub"

        assert dev is not None
        src_id = str(dev["machine_id"])
        src_owner = str(dev.get("owner_user_id") or "__master__")
        owner_user = rt.auth_store.get_user(src_owner) if src_owner != "__master__" else None
        is_owner_admin = src_owner == "__master__" or bool(owner_user and owner_user.get("role") == "admin")
        allowed, reason = rt.fleet_store.can_collaborate(
            src_id,
            "hub",
            source_owner=src_owner,
            target_owner="__master__",
            is_admin=is_owner_admin,
        )
        if not allowed:
            rt.fleet_store.record_dispatch_log(
                source_machine_id=src_id,
                target_machine_id="hub",
                action="remote_hub",
                summary=f"Bị chặn: {reason}",
                status="blocked",
            )
            raise HTTPException(status_code=403, detail=reason)
        return src_id

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "agent-command-gateway",
            "version": __version__,
        }

    # =========================================================================
    # Multi-User Authentication, Device Enrollment & Cross-Device Sync API
    # =========================================================================

    @app.get("/v1/auth/status")
    async def auth_status() -> dict[str, Any]:
        user_count = rt.auth_store.count_users()
        return {
            "ok": True,
            "version": __version__,
            "needs_setup": user_count == 0,
            "user_count": user_count,
            "allow_self_register": True if user_count == 0 else rt.auth_store.get_allow_self_register(),
            "host_display_name": rt.config.host_display_name,
        }

    @app.post("/v1/auth/register")
    async def auth_register(req: UserRegisterRequest) -> dict[str, Any]:
        try:
            user = rt.auth_store.create_user(
                username=req.username,
                password=req.password,
                display_name=req.display_name,
                is_self_register=True,
            )
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        session_token, expires_at = rt.auth_store.create_session(
            user_id=user["user_id"],
            device_name=req.device_name,
            platform=req.platform,
        )
        principal = AuthPrincipal(
            kind="user",
            user_id=user["user_id"],
            username=user["username"],
            display_name=user["display_name"],
            role=user["role"],
        )
        sync = rt.auth_store.get_sync_profile(user["user_id"])
        return {
            "ok": True,
            "token": session_token,
            "expires_at": expires_at,
            "user": user,
            "sync_profile": sync,
            "machines": _list_machines_for_principal(principal),
        }

    @app.post("/v1/auth/login")
    async def auth_login(req: UserLoginRequest, request: Request) -> dict[str, Any]:
        try:
            user = rt.auth_store.authenticate(
                username=req.username,
                password=req.password,
                rate_key=_client_ip(request),
            )
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

        session_token, expires_at = rt.auth_store.create_session(
            user_id=user["user_id"],
            device_name=req.device_name,
            platform=req.platform,
        )
        principal = AuthPrincipal(
            kind="user",
            user_id=user["user_id"],
            username=user["username"],
            display_name=user["display_name"],
            role=user["role"],
        )
        sync = rt.auth_store.get_sync_profile(user["user_id"])
        return {
            "ok": True,
            "token": session_token,
            "expires_at": expires_at,
            "user": user,
            "sync_profile": sync,
            "machines": _list_machines_for_principal(principal),
        }

    @app.get("/v1/auth/me")
    async def auth_me(principal: AuthPrincipal = Depends(require_auth)) -> dict[str, Any]:
        sync = (
            rt.auth_store.get_sync_profile(principal.user_id)
            if principal.kind == "user"
            else {"preferences": {}, "updated_at": ""}
        )
        return {
            "ok": True,
            "user": principal.to_public_dict(),
            "allow_self_register": rt.auth_store.get_allow_self_register(),
            "sync_profile": sync,
            "machines": _list_machines_for_principal(principal),
        }

    @app.post("/v1/auth/logout")
    async def auth_logout(
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> dict[str, Any]:
        raw_tok = _extract_bearer(authorization, token)
        if raw_tok.startswith("usr_"):
            rt.auth_store.revoke_session(raw_tok)
        return {"ok": True}

    @app.post("/v1/auth/change-password")
    async def auth_change_password(
        req: ChangePasswordRequest,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        if principal.kind != "user":
            raise HTTPException(
                status_code=400,
                detail="Đang dùng Master Token của Gateway. Hãy đăng nhập bằng tài khoản User để đổi mật khẩu.",
            )
        try:
            rt.auth_store.change_password(
                user_id=principal.user_id,
                current_password=req.current_password,
                new_password=req.new_password,
                keep_token_hash=principal.session_token_hash,
            )
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return {"ok": True}

    @app.post("/v1/auth/device-enroll")
    async def auth_device_enroll(
        req: DeviceEnrollRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            user: dict[str, Any] | None = None
            raw_tok = _extract_bearer(authorization, None)
            if raw_tok.startswith("usr_"):
                principal = rt.auth_store.resolve_session(raw_tok)
                if principal is not None:
                    user = rt.auth_store.get_user(principal.user_id)
            if user is None:
                if not req.username.strip() or not req.password:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Cần đăng nhập Bearer token hợp lệ hoặc cung cấp username & password.",
                    )
                user = rt.auth_store.authenticate(
                    username=req.username,
                    password=req.password,
                    rate_key=_client_ip(request),
                )
            enrolled = rt.auth_store.enroll_device(
                owner_user_id=user["user_id"],
                machine_id=req.machine_id or req.hostname or req.machine_name,
                display_name=req.machine_name or req.hostname,
                os_label=req.os,
                hostname=req.hostname,
                arch=req.arch,
            )
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        rt.notify_machines_changed()
        return {
            "ok": True,
            "device": enrolled,
            "device_token": str(enrolled.get("device_token") or ""),
            "machine_id": str(enrolled.get("machine_id") or ""),
            "user": {
                "user_id": user["user_id"],
                "username": user["username"],
                "display_name": user["display_name"],
                "role": user["role"],
            },
        }

    @app.get("/v1/sync/profile")
    async def get_sync_profile(principal: AuthPrincipal = Depends(require_auth)) -> dict[str, Any]:
        sync = (
            rt.auth_store.get_sync_profile(principal.user_id)
            if principal.kind == "user"
            else {"preferences": {}, "updated_at": ""}
        )
        return {
            "ok": True,
            "user": principal.to_public_dict(),
            "sync_profile": sync,
            "machines": _list_machines_for_principal(principal),
        }

    @app.put("/v1/sync/profile")
    async def put_sync_profile(
        req: SyncProfileRequest,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        if principal.kind != "user":
            return {"ok": True, "sync_profile": {"preferences": {}, "updated_at": ""}}
        updates = req.model_dump(exclude_none=True)
        try:
            sync = rt.auth_store.update_sync_profile(principal.user_id, updates)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        rt.broadcast_global(
            "sync.updated",
            {
                "user_id": principal.user_id,
                "sync_profile": sync,
                "machines": _list_machines_for_principal(principal),
            },
        )
        return {"ok": True, "sync_profile": sync}

    @app.get("/v1/admin/users")
    async def admin_list_users(_: AuthPrincipal = Depends(require_admin)) -> dict[str, Any]:
        return {
            "ok": True,
            "allow_self_register": rt.auth_store.get_allow_self_register(),
            "users": rt.auth_store.list_users_with_device_counts(),
        }

    @app.post("/v1/admin/users")
    async def admin_create_user(
        req: AdminCreateUserRequest,
        _: AuthPrincipal = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            user = rt.auth_store.create_user(
                username=req.username,
                password=req.password,
                display_name=req.display_name,
                role=req.role,
                is_self_register=False,
            )
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return {
            "ok": True,
            "user": user,
            "users": rt.auth_store.list_users_with_device_counts(),
        }

    @app.patch("/v1/admin/users/{user_id}")
    async def admin_update_user(
        user_id: str,
        req: AdminUpdateUserRequest,
        _: AuthPrincipal = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            user = rt.auth_store.update_user(
                user_id,
                display_name=req.display_name,
                role=req.role,
                is_active=req.is_active,
                new_password=req.new_password,
            )
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return {
            "ok": True,
            "user": user,
            "users": rt.auth_store.list_users_with_device_counts(),
        }

    @app.delete("/v1/admin/users/{user_id}")
    async def admin_delete_user(
        user_id: str,
        principal: AuthPrincipal = Depends(require_admin),
    ) -> dict[str, Any]:
        if principal.kind == "user" and principal.user_id == user_id:
            raise HTTPException(status_code=400, detail="Không thể tự xóa tài khoản đang đăng nhập.")
        try:
            revoked_machines = rt.auth_store.delete_user(user_id)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        for mid in revoked_machines:
            await rt.relay_hub.disconnect_machine(mid)
        rt.notify_machines_changed()
        return {
            "ok": True,
            "users": rt.auth_store.list_users_with_device_counts(),
        }

    @app.put("/v1/admin/auth-settings")
    async def admin_update_auth_settings(
        req: AuthSettingsRequest,
        _: AuthPrincipal = Depends(require_admin),
    ) -> dict[str, Any]:
        enabled = rt.auth_store.set_allow_self_register(req.allow_self_register)
        return {"ok": True, "allow_self_register": enabled}

    @app.get("/v1/host")
    async def host_info(principal: AuthPrincipal = Depends(require_auth)) -> dict[str, Any]:
        sys_name = platform.system()
        os_label = {"Darwin": "macOS", "Linux": "Ubuntu/Linux", "Windows": "Windows"}.get(sys_name, sys_name)
        return {
            "hostname": socket.gethostname(),
            "display_name": rt.config.host_display_name,
            "os": os_label,
            "arch": platform.machine(),
            "version": __version__,
            "public_url": rt.config.public_tunnel_url,
            "approval_mode": rt.config.approval_mode,
            "can_control_local_host": principal.is_admin,
            "user": principal.to_public_dict(),
        }

    @app.put("/v1/host/name", dependencies=[Depends(require_admin)])
    async def rename_host(req: RenameMachineRequest) -> dict[str, Any]:
        display_name = rt.config.set_host_display_name(req.name)
        rt.notify_machines_changed()
        return {
            "ok": True,
            "hostname": socket.gethostname(),
            "display_name": display_name,
        }

    @app.get("/v1/settings/approval", dependencies=[Depends(require_auth)])
    async def get_approval_settings() -> dict[str, Any]:
        return {
            "ok": True,
            "mode": rt.config.approval_mode,
            "auto_approve": rt.config.approval_mode != "manual",
        }

    @app.put("/v1/settings/approval", dependencies=[Depends(require_admin)])
    async def update_approval_settings(req: ApprovalSettingsRequest) -> dict[str, Any]:
        mode = rt.config.set_approval_mode(req.mode)
        auto_resolved = 0
        if mode != "manual":
            pending = await rt.bus.list_approvals()
            for item in pending:
                if rt.config.should_auto_approve(item.command, item.title):
                    adapter = rt.adapter_for(item.engine)
                    ok = await adapter.respond_approval(item.request_id, "always")
                    if not ok:
                        await rt.bus.resolve_approval(item.request_id)
                    auto_resolved += 1
        return {
            "ok": True,
            "mode": mode,
            "auto_approve": mode != "manual",
            "auto_resolved": auto_resolved,
        }

    @app.get("/v1/engines", dependencies=[Depends(require_auth)])
    async def list_engines(compact: bool = Query(default=False)) -> dict[str, Any]:
        engines = await asyncio.gather(
            rt.hq.get_status(),
            rt.antigravity.get_status(),
            rt.hermes.get_status(),
            rt.harness.get_status(),
            rt.muse.get_status(),
        )
        dumped = []
        for e in engines:
            item = e.model_dump()
            if compact and item.get("id") == "hermes" and len(item.get("models") or []) > 45:
                item["models"] = item["models"][:45]
            dumped.append(item)
        return {"engines": dumped}

    @app.post("/v1/engines/{engine}/reconnect", dependencies=[Depends(require_admin)])
    async def reconnect_engine(engine: EngineId) -> dict[str, Any]:
        adapter = rt.adapter_for(engine)
        if hasattr(adapter, "reconnect"):
            await adapter.reconnect()
        if engine == "antigravity":
            await rt.antigravity._probe_auth_status(force=True)
            rt.antigravity.trigger_quota_refresh()
        status_obj = await adapter.get_status()
        return {"ok": True, "engine": status_obj.model_dump()}

    @app.get("/v1/antigravity/profiles", dependencies=[Depends(require_admin)])
    async def list_antigravity_profiles() -> dict[str, Any]:
        return {"ok": True, **rt.antigravity.list_profiles()}

    @app.post("/v1/antigravity/profiles", dependencies=[Depends(require_admin)])
    async def create_antigravity_profile(req: CreateAntigravityProfileRequest) -> dict[str, Any]:
        try:
            return await rt.antigravity.create_profile(req.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/antigravity/profiles/login/start", dependencies=[Depends(require_admin)])
    async def start_staged_antigravity_login() -> dict[str, Any]:
        try:
            return await rt.antigravity.start_staged_remote_login()
        except RuntimeError as exc:
            print(f"[antigravity] staged login/start failed: {exc}", flush=True)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/v1/antigravity/profiles/login/complete", dependencies=[Depends(require_admin)])
    async def complete_staged_antigravity_login(req: CompleteAntigravityLoginRequest) -> dict[str, Any]:
        try:
            return await rt.antigravity.complete_staged_remote_login(req.flow_id, req.code)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            print(f"[antigravity] staged login/complete failed: {exc}", flush=True)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.patch("/v1/antigravity/profiles/{profile_id}", dependencies=[Depends(require_admin)])
    async def rename_antigravity_profile(
        profile_id: str,
        req: RenameAntigravityProfileRequest,
    ) -> dict[str, Any]:
        try:
            return await rt.antigravity.rename_profile(profile_id, req.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/v1/antigravity/profiles/{profile_id}", dependencies=[Depends(require_admin)])
    async def delete_antigravity_profile(profile_id: str) -> dict[str, Any]:
        try:
            return await rt.antigravity.delete_profile(profile_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/antigravity/profiles/{profile_id}/activate", dependencies=[Depends(require_admin)])
    async def activate_antigravity_profile(profile_id: str) -> dict[str, Any]:
        try:
            return await rt.antigravity.activate_profile(profile_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/antigravity/profiles/{profile_id}/login/start", dependencies=[Depends(require_admin)])
    async def start_antigravity_profile_login(profile_id: str) -> dict[str, Any]:
        try:
            return await rt.antigravity.start_remote_login(profile_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            print(f"[antigravity] login/start failed ({profile_id}): {exc}", flush=True)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/v1/antigravity/profiles/{profile_id}/login/complete", dependencies=[Depends(require_admin)])
    async def complete_antigravity_profile_login(
        profile_id: str,
        req: CompleteAntigravityLoginRequest,
    ) -> dict[str, Any]:
        try:
            return await rt.antigravity.complete_remote_login(profile_id, req.flow_id, req.code)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            print(f"[antigravity] login/complete failed ({profile_id}): {exc}", flush=True)
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/v1/antigravity/profiles/login/cancel", dependencies=[Depends(require_admin)])
    async def cancel_antigravity_profile_login(req: CancelAntigravityLoginRequest) -> dict[str, Any]:
        return await rt.antigravity.cancel_remote_login(req.flow_id)

    @app.post("/v1/antigravity/profiles/{profile_id}/logout", dependencies=[Depends(require_admin)])
    async def logout_antigravity_profile(profile_id: str) -> dict[str, Any]:
        try:
            return await rt.antigravity.logout_profile(profile_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/v1/hq-agent/config", dependencies=[Depends(require_auth)])
    async def get_hq_agent_config() -> dict[str, Any]:
        return await asyncio.to_thread(rt.hq.get_public_config)

    @app.put("/v1/hq-agent/config", dependencies=[Depends(require_admin)])
    async def update_hq_agent_config(payload: dict[str, Any]) -> dict[str, Any]:
        updated = await asyncio.to_thread(rt.hq.update_config, payload)
        await rt.hermes.refresh_after_provider_sync()
        await rt.harness.refresh_after_provider_sync()
        for eng in ("hq", "hermes", "harness"):
            rt.broadcast_global("engines.updated", {"engine": eng})
        return updated

    @app.post("/v1/hq-agent/import-hermes", dependencies=[Depends(require_admin)])
    async def import_hq_agent_from_hermes() -> dict[str, Any]:
        res = await asyncio.to_thread(rt.hq.import_from_hermes)
        await rt.hermes.refresh_after_provider_sync()
        await rt.harness.refresh_after_provider_sync()
        for eng in ("hq", "hermes", "harness"):
            rt.broadcast_global("engines.updated", {"engine": eng})
        return res

    @app.post("/v1/providers/sync-all", dependencies=[Depends(require_admin)])
    async def sync_all_agent_providers() -> dict[str, Any]:
        report = await asyncio.to_thread(rt.hq.sync_providers_to_all_agents)
        await rt.hermes.refresh_after_provider_sync()
        await rt.harness.refresh_after_provider_sync()
        for eng in ("hq", "hermes", "harness"):
            rt.broadcast_global("engines.updated", {"engine": eng})
        return {"ok": True, "sync": report}

    @app.post("/v1/hq-agent/providers/test", dependencies=[Depends(require_admin)])
    async def test_hq_agent_provider(payload: dict[str, Any]) -> dict[str, Any]:
        return await rt.hq.test_provider(payload)

    @app.post("/v1/hq-agent/providers/models", dependencies=[Depends(require_admin)])
    async def list_hq_agent_provider_models(payload: dict[str, Any]) -> dict[str, Any]:
        return await rt.hq.fetch_provider_models(payload)

    @app.get("/v1/hq-agent/extensions", dependencies=[Depends(require_auth)])
    async def get_hq_agent_extensions() -> dict[str, Any]:
        return await asyncio.to_thread(rt.hq.get_extensions_summary)

    @app.get("/v1/hq-agent/skills/{slug}", dependencies=[Depends(require_auth)])
    async def read_hq_agent_skill(slug: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.hq.read_skill, slug)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/hq-agent/skills", dependencies=[Depends(require_admin)])
    async def save_hq_agent_skill(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.hq.save_skill, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/hq-agent/skills/{slug}", dependencies=[Depends(require_admin)])
    async def delete_hq_agent_skill(slug: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.hq.delete_skill, slug)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/v1/hq-agent/soul", dependencies=[Depends(require_admin)])
    async def save_hq_agent_soul(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.hq.save_soul, str(payload.get("content") or ""))

    @app.post("/v1/hq-agent/memory", dependencies=[Depends(require_admin)])
    async def upsert_hq_agent_memory(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rt.hq.upsert_memory,
                str(payload.get("key") or ""),
                str(payload.get("value") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/hq-agent/memory/{key:path}", dependencies=[Depends(require_admin)])
    async def delete_hq_agent_memory(key: str) -> dict[str, Any]:
        return await asyncio.to_thread(rt.hq.delete_memory, key)

    @app.post("/v1/hq-agent/plugins", dependencies=[Depends(require_admin)])
    async def save_hq_agent_plugin(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.hq.save_plugin, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/hq-agent/plugins/{plugin_id}", dependencies=[Depends(require_admin)])
    async def delete_hq_agent_plugin(plugin_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.hq.delete_plugin, plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/hq-agent/schedules", dependencies=[Depends(require_admin)])
    async def save_hq_agent_schedule(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.hq.save_schedule, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/hq-agent/schedules/{job_id}", dependencies=[Depends(require_admin)])
    async def delete_hq_agent_schedule(job_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(rt.hq.delete_schedule, job_id)

    @app.get("/v1/hq-agent/security/audit", dependencies=[Depends(require_auth)])
    async def audit_hq_agent_security() -> dict[str, Any]:
        return await asyncio.to_thread(rt.hq.audit_extensions)

    @app.get("/v1/hq-agent/decisions", dependencies=[Depends(require_auth)])
    async def list_hq_agent_decisions(
        session_id: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(rt.hq.list_decisions, session_id, limit)

    @app.get("/v1/quota", dependencies=[Depends(require_auth)])
    async def get_quota(
        engine: EngineId | None = Query(default=None),
        session_id: str | None = Query(default=None),
        profile: str | None = Query(default=None),
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        targets: list[EngineId] = [engine] if engine else ["hq", "antigravity", "hermes", "harness", "muse"]

        async def _one(eid: EngineId) -> Any:
            if eid == "hq":
                return await rt.hq.get_quota(session_id=session_id)
            if eid == "antigravity":
                return await rt.antigravity.get_quota(force=refresh)
            if eid == "hermes":
                return await rt.hermes.get_quota(session_id=session_id, profile=profile)
            if eid == "muse":
                return await rt.muse.get_quota(session_id=session_id)
            return await rt.harness.get_quota(session_id=session_id)

        results = await asyncio.gather(*(_one(eid) for eid in targets), return_exceptions=True)
        items = [r.model_dump() for r in results if not isinstance(r, Exception)]
        return {"quotas": items}

    @app.get("/v1/bootstrap")
    async def bootstrap(
        limit: int = Query(default=40, ge=1, le=200),
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        host_obj = await host_info(principal=principal)
        machines = _list_machines_for_principal(principal)
        if not principal.is_admin:
            return {
                "ok": True,
                "host": host_obj,
                "approval_mode": rt.config.approval_mode,
                "engines": [],
                "workspaces": [],
                "approvals": [],
                "sessions": [],
                "machines": machines,
                "quotas": [],
                "antigravity_profiles": {"active_profile_id": "default", "profiles": []},
            }
        engines_res, ws_res, apr_res, sess_res, quota_res = await asyncio.gather(
            list_engines(compact=True),
            list_workspaces(),
            list_approvals(),
            list_sessions(engine=None, profile=None, cwd=None, limit=limit),
            get_quota(engine=None, session_id=None, profile=None, refresh=False),
        )
        return {
            "ok": True,
            "host": host_obj,
            "approval_mode": rt.config.approval_mode,
            "engines": engines_res.get("engines") or [],
            "workspaces": ws_res.get("workspaces") or [],
            "approvals": apr_res.get("approvals") or [],
            "sessions": sess_res.get("sessions") or [],
            "machines": machines,
            "quotas": quota_res.get("quotas") or [],
            "antigravity_profiles": rt.antigravity.list_profiles(),
        }

    @app.get("/v1/workspaces", dependencies=[Depends(require_auth)])
    async def list_workspaces() -> dict[str, Any]:
        items: list[WorkspaceInfo] = []
        seen: set[str] = set()
        for root in rt.config.workspace_roots:
            if not root.exists() or not root.is_dir():
                continue
            r_str = str(root)
            if r_str not in seen:
                seen.add(r_str)
                items.append(WorkspaceInfo(name=root.name or r_str, path=r_str, has_git=(root / ".git").exists(), kind="root"))
            try:
                children = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for child in children:
                if not child.is_dir() or child.name.startswith("."):
                    continue
                c_str = str(child.resolve())
                if c_str in seen:
                    continue
                seen.add(c_str)
                items.append(
                    WorkspaceInfo(
                        name=child.name,
                        path=c_str,
                        has_git=(child / ".git").exists(),
                        kind="project",
                    )
                )
        return {"workspaces": [w.model_dump() for w in items[:80]]}

    @app.get("/v1/workspaces/git", dependencies=[Depends(require_auth)])
    async def workspace_git_status(cwd: str = Query(...)) -> dict[str, Any]:
        candidate = Path(cwd).expanduser().resolve()
        if candidate == Path.home().resolve():
            return {"is_git": False, "branch": "", "changed_count": 0, "files": []}
        try:
            target = rt.config.resolve_workspace(cwd)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not (target / ".git").exists():
            return {"is_git": False, "branch": "", "changed_count": 0, "files": []}

        async def _run_git(*args: str) -> tuple[int, str]:
            git_kwargs: dict[str, Any] = {
                "stdin": asyncio.subprocess.DEVNULL,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if sys.platform == "win32":
                git_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(target),
                *args,
                **git_kwargs,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            except asyncio.TimeoutError:
                proc.kill()
                return 1, ""
            return proc.returncode or 0, out.decode("utf-8", errors="replace")

        rc_b, branch_out = await _run_git("rev-parse", "--abbrev-ref", "HEAD")
        rc_s, status_out = await _run_git("status", "--short")
        branch = branch_out.strip() if rc_b == 0 else ""
        files = []
        if rc_s == 0:
            for line in status_out.splitlines():
                if len(line) >= 4:
                    files.append({"status": line[:2].strip() or "?", "path": line[3:].strip()})
        return {
            "is_git": True,
            "branch": branch,
            "changed_count": len(files),
            "files": files[:60],
        }

    @app.get("/v1/ide/conversations", dependencies=[Depends(require_auth)])
    async def list_ide_conversations() -> dict[str, Any]:
        convs = await rt.antigravity.list_ide_conversations()
        return {"conversations": convs}

    def _resolve_existing_cwd(cwd: str | None, *, fallback_to_default: bool) -> str | None:
        if not cwd:
            return None
        try:
            return str(rt.config.resolve_workspace(cwd))
        except (PermissionError, ValueError):
            return str(rt.config.resolve_workspace(None)) if fallback_to_default else None

    @app.get("/v1/sessions", dependencies=[Depends(require_auth)])
    async def list_sessions(
        engine: EngineId | None = Query(default=None),
        profile: str | None = Query(default=None),
        cwd: str | None = Query(default=None),
        limit: int = Query(default=150, ge=1, le=300),
        include_internal: bool = Query(default=False),
    ) -> dict[str, Any]:
        resolved_cwd = _resolve_existing_cwd(cwd, fallback_to_default=False)
        stored = rt.store.list_sessions(
            engine=engine,
            profile=profile,
            cwd=resolved_cwd,
            limit=limit,
            include_hidden=include_internal,
        )
        merged: dict[str, dict[str, Any]] = {s["session_id"]: s for s in stored}
        hidden_ids = set() if include_internal else rt.store.hidden_session_ids()

        def _is_internal_junk_session(item: dict[str, Any]) -> bool:
            if include_internal:
                return False
            sid = str(item.get("session_id") or "")
            if sid in hidden_ids or bool(item.get("hidden")):
                return True
            src = str(item.get("source") or "").lower()
            if src in ("group", "internal", "cron", "oneshot"):
                return True
            title = str(item.get("title") or "").strip()
            if (
                title.startswith("[Group] ")
                or title.startswith("Group grp_")
                or title.startswith("Group ag_")
                or title.startswith('{"title":')
                or title.startswith("<sg_tool_calls>")
            ):
                return True
            if (
                str(item.get("engine") or "") == "antigravity"
                and is_ephemeral_proxy_workspace(str(item.get("cwd") or ""))
            ):
                return True
            return False

        target_engines: list[EngineId] = [engine] if engine else ["hq", "antigravity", "hermes", "harness", "muse"]
        live_lists = await asyncio.gather(
            *(rt.adapter_for(eng).list_sessions(cwd=resolved_cwd, profile=profile) for eng in target_engines),
            return_exceptions=True,
        )
        for live in live_lists:
            if not isinstance(live, list):
                continue
            for item in live:
                sid = str(item.get("session_id") or "")
                if not sid:
                    continue
                if _is_internal_junk_session(item):
                    continue
                prev = merged.get(sid)
                if prev:
                    if not item.get("cwd") and prev.get("cwd"):
                        item["cwd"] = prev["cwd"]
                    if (
                        not item.get("title")
                        or item["title"].startswith(sid)
                        or item["title"] == "DeepSeek Harness Session"
                    ) and prev.get("title"):
                        item["title"] = prev["title"]
                    if not item.get("updated_at") and prev.get("updated_at"):
                        item["updated_at"] = prev["updated_at"]
                    if not item.get("last_message_preview") and prev.get("last_message_preview"):
                        item["last_message_preview"] = prev["last_message_preview"]
                merged[sid] = item

        visible = [s for s in merged.values() if not _is_internal_junk_session(s)]
        ordered = sorted(visible, key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return {"sessions": ordered[:limit]}

    @app.post("/v1/sync", dependencies=[Depends(require_auth)])
    async def sync_all_engines(
        cwd: str | None = Query(default=None),
    ) -> dict[str, Any]:
        res = await list_sessions(engine=None, profile=None, cwd=cwd, limit=200)
        sessions = res.get("sessions") or []
        counts = {"hq": 0, "antigravity": 0, "hermes": 0, "harness": 0, "muse": 0}
        for s in sessions:
            eng = str(s.get("engine") or "")
            if eng in counts:
                counts[eng] += 1
        return {
            "ok": True,
            "total": len(sessions),
            "counts": counts,
            "sessions": sessions,
        }

    @app.post("/v1/sessions", dependencies=[Depends(require_admin)])
    async def create_session(req: CreateSessionRequest) -> dict[str, Any]:
        raw_cwd = (req.cwd or "").strip()
        is_cross_os_cwd = False
        if raw_cwd:
            looks_win = len(raw_cwd) >= 2 and raw_cwd[1] == ":" and raw_cwd[0].isalpha()
            looks_posix_home = raw_cwd.startswith(("/Users/", "/home/"))
            is_cross_os_cwd = (sys.platform == "win32" and looks_posix_home) or (
                sys.platform != "win32" and looks_win
            )
        try:
            cwd = str(rt.config.resolve_workspace(None if is_cross_os_cwd else req.cwd))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        adapter = rt.adapter_for(req.engine)
        try:
            res = await adapter.create_session(
                cwd,
                title=req.title,
                profile=req.profile,
                model=req.model,
                reasoning_effort=req.reasoning_effort,
            )
            sess = res.get("session") or {}
            if sess.get("session_id"):
                rt.store.upsert_session(
                    session_id=str(sess["session_id"]),
                    engine=req.engine,
                    title=str(sess.get("title") or req.title or "Session"),
                    cwd=str(sess.get("cwd") or cwd),
                    profile=req.profile,
                    model=req.model,
                    status=str(sess.get("status") or "idle"),
                )
                rt.broadcast_global(
                    "sessions.updated",
                    {
                        "reason": "created",
                        "session_id": str(sess["session_id"]),
                        "engine": req.engine,
                    },
                )
            return res
        except AcpSessionBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.delete("/v1/sessions/{engine}/{session_id}", dependencies=[Depends(require_admin)])
    async def delete_session(engine: EngineId, session_id: str) -> dict[str, Any]:
        removed = rt.store.delete_session(session_id)
        rt.broadcast_global(
            "sessions.updated",
            {"reason": "deleted", "session_id": session_id, "engine": engine},
        )
        return {"ok": True, "removed": removed, "session_id": session_id}

    @app.get("/v1/sessions/{engine}/{session_id}/messages", dependencies=[Depends(require_auth)])
    async def get_session_messages(
        engine: EngineId,
        session_id: str,
        profile: str | None = Query(default=None),
        after_seq: int = Query(default=0),
        include_history: bool = Query(default=True),
    ) -> dict[str, Any]:
        adapter = rt.adapter_for(engine)
        history: list[dict[str, Any]] = []
        if after_seq == 0 and include_history and hasattr(adapter, "get_session_messages"):
            try:
                history = await adapter.get_session_messages(session_id, profile=profile)
            except Exception:
                history = []
        latest_seq = await rt.bus.latest_seq(session_id)
        is_running_now = bool(
            hasattr(adapter, "is_session_running") and adapter.is_session_running(session_id)
        )
        is_bridged = session_id in (getattr(adapter, "_session_aliases", None) or {})
        if after_seq == 0 and history:
            if is_running_now or is_bridged:
                events_raw = await rt.bus.replay_recent_tail(session_id, max_events=600)
            else:
                events_raw = []
        else:
            events_raw = await rt.bus.replay_since(session_id, after_seq=after_seq)
        events = [ev.model_dump() for ev in events_raw]
        sess_meta = rt.store.get_session(session_id) or {}
        sess_cwd = str(sess_meta.get("cwd") or "") or None
        for msg in history:
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                msg["content"] = rewrite_agent_artifacts(msg["content"], cwd=sess_cwd)
        return {"history": history, "events": events, "latest_seq": latest_seq}

    _SAFE_MEDIA_EXTS = {
        # Images
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".bmp", ".svg", ".ico", ".tiff", ".tif",
        # Video
        ".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v",
        # Audio
        ".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus",
        # Presentations & Documents & Spreadsheets
        ".pdf", ".pptx", ".ppt", ".key", ".odp",
        ".docx", ".doc", ".xlsx", ".xls", ".csv", ".txt", ".md", ".json", ".html", ".htm", ".xml", ".rtf",
        # Design & Archives
        ".zip", ".tar", ".gz", ".7z", ".cdr", ".ai", ".eps", ".fig", ".psd",
    }
    _BLOCKED_MEDIA_PARTS = {".ssh", ".gnupg", ".aws", ".kube", ".docker"}
    _BLOCKED_MEDIA_NAMES = {
        "master.key", "auth.db", "auth.db-wal", "auth.db-shm",
        "desktop_tokens.json", "vapid_keys.json", ".env",
        "id_rsa", "id_ed25519", ".npmrc", ".netrc", ".git-credentials",
    }

    def _is_allowed_media_path(target: Path) -> bool:
        try:
            resolved = target.resolve(strict=True)
        except OSError:
            return False
        if not resolved.is_file():
            return False
        if resolved.suffix.lower() not in _SAFE_MEDIA_EXTS:
            return False
        if any(part in _BLOCKED_MEDIA_PARTS for part in resolved.parts):
            return False
        if resolved.name.lower() in _BLOCKED_MEDIA_NAMES:
            return False
        state_root = rt.config.state_dir.resolve()
        home = Path.home().resolve()
        safe_roots: list[Path] = [
            *rt.config.workspace_roots,
            state_root,
            home / "Development",
            home / "Desktop",
            home / "Documents",
            home / "Downloads",
            home / "Pictures",
            home / "Movies",
            home / "Music",
            home / ".hq_agent",
            home / ".hermes",
            home / ".dsh",
            home / ".muse",
            Path(tempfile.gettempdir()),
            Path("/tmp"),
            Path("/private/tmp"),
        ]
        if ".agent-attachments" in resolved.parts:
            return True
        for root in safe_roots:
            try:
                if root.exists():
                    resolved.relative_to(root.resolve())
                    return True
            except ValueError:
                pass
        return False

    @app.get("/v1/media/file", dependencies=[Depends(require_auth)])
    async def get_media_file(
        request: Request,
        path: str = Query(..., min_length=1),
        download: bool = Query(default=False),
    ) -> Response:
        target = Path(path.strip())
        if not target.is_absolute():
            raise HTTPException(status_code=400, detail="Đường dẫn tệp không hợp lệ.")
        if not _is_allowed_media_path(target):
            raise HTTPException(status_code=403, detail="Không có quyền truy cập tệp này hoặc tệp không tồn tại.")
        resolved = target.resolve(strict=True)
        mime = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        file_size = resolved.stat().st_size
        range_header = request.headers.get("range", "").strip()
        if range_header.startswith("bytes=") and not download and file_size > 0:
            spec = range_header[6:].split(",")[0].strip()
            parts = spec.split("-", 1)
            try:
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
            except ValueError:
                raise HTTPException(status_code=416, detail="Invalid Range header")
            if start < 0 or start >= file_size or end < start:
                raise HTTPException(status_code=416, detail="Requested Range Not Satisfiable")
            end = min(end, file_size - 1)
            length = end - start + 1

            def _iter_range() -> Any:
                with resolved.open("rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            return StreamingResponse(
                _iter_range(),
                status_code=206,
                media_type=mime,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(length),
                },
            )
        disposition = "attachment" if download else "inline"
        return FileResponse(
            resolved,
            media_type=mime,
            filename=resolved.name,
            content_disposition_type=disposition,
            headers={"Accept-Ranges": "bytes"},
        )

    @app.get("/v1/sessions/{engine}/{session_id}/attachments/{att_id}", dependencies=[Depends(require_auth)])
    async def get_session_attachment(
        engine: EngineId,
        session_id: str,
        att_id: str,
        cwd: str | None = Query(default=None),
    ) -> FileResponse:
        rt.adapter_for(engine)
        safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id).strip("._-") or "session"
        safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", att_id)
        if not safe_id:
            raise HTTPException(status_code=400, detail="Mã tệp không hợp lệ.")
        candidates: list[Path] = []
        resolved_cwd = _resolve_existing_cwd(cwd, fallback_to_default=True)
        if resolved_cwd and Path(resolved_cwd).is_dir():
            candidates.append(Path(resolved_cwd) / ".agent-attachments" / safe_sid)
        candidates.append(rt.config.state_dir / "attachments" / safe_sid)
        for base_dir in candidates:
            if not base_dir.is_dir():
                continue
            for f in base_dir.iterdir():
                if f.is_file() and f.name.startswith(f"{safe_id}_"):
                    mime = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                    return FileResponse(f, media_type=mime, filename=f.name[len(safe_id) + 1:])
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp đính kèm.")

    @app.post("/v1/sessions/{engine}/{session_id}/attachments", dependencies=[Depends(require_auth)])
    async def upload_attachment(
        engine: EngineId,
        session_id: str,
        file: UploadFile = File(...),
        cwd: str | None = Query(default=None),
    ) -> dict[str, Any]:
        rt.adapter_for(engine)
        resolved_cwd = _resolve_existing_cwd(cwd, fallback_to_default=True)
        safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id).strip("._-") or "session"
        raw_name = Path(file.filename or "upload.bin").name
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._-") or "upload.bin"

        base_dir = (
            Path(resolved_cwd) / ".agent-attachments" / safe_sid
            if resolved_cwd and Path(resolved_cwd).is_dir()
            else rt.config.state_dir / "attachments" / safe_sid
        )
        base_dir.mkdir(parents=True, exist_ok=True)
        att_id = secrets.token_hex(6)
        dest = base_dir / f"{att_id}_{safe_name}"

        max_bytes = 25 * 1024 * 1024
        total = 0
        with dest.open("wb") as out_f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    dest.unlink(missing_ok=True)
                    raise HTTPException(status_code=413, detail="Tệp đính kèm vượt quá 25 MB.")
                out_f.write(chunk)

        guessed_mime = mimetypes.guess_type(safe_name)[0]
        mime = guessed_mime or file.content_type or "application/octet-stream"
        ext = dest.suffix.lower()
        is_image = mime.startswith("image/") or ext in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".bmp"}
        att = AttachmentRef(
            attachment_id=att_id,
            filename=safe_name,
            path=str(dest),
            mime_type=mime,
            size_bytes=total,
            is_image=is_image,
            url=f"/v1/media/file?path={quote(str(dest), safe='')}",
        )
        return {"ok": True, "attachment": att.model_dump()}

    @app.post("/v1/sessions/{engine}/{session_id}/prompt", dependencies=[Depends(require_auth)])
    async def send_prompt(
        engine: EngineId,
        session_id: str,
        req: SendPromptRequest,
        cwd: str | None = Query(default=None),
        profile: str | None = Query(default=None),
    ) -> dict[str, Any]:
        raw_prompt = req.prompt.strip()
        if not raw_prompt and not req.attachments:
            raise HTTPException(status_code=400, detail="Cần nhập nội dung hoặc đính kèm tệp/ảnh.")

        resolved_cwd = _resolve_existing_cwd(cwd, fallback_to_default=True)
        adapter = rt.adapter_for(engine)
        if hasattr(adapter, "is_session_running") and adapter.is_session_running(session_id):
            raise HTTPException(
                status_code=409,
                detail="Phiên AI đang xử lý tác vụ trước đó. Hãy chờ xong hoặc bấm Dừng trước khi gửi lệnh mới.",
            )
        display_text = raw_prompt or f"[Đã gửi {len(req.attachments)} tệp đính kèm]"
        effective_prompt = raw_prompt
        if req.attachments:
            att_lines = [
                f"- {a.filename} ({a.mime_type}, {a.size_bytes} bytes): {a.path}"
                for a in req.attachments
            ]
            instruction = raw_prompt or "Hãy kiểm tra, đọc nội dung hoặc phân tích các tệp/ảnh đính kèm sau và phản hồi chi tiết."
            effective_prompt = (
                f"{instruction}\n\n"
                f"[Tệp / Ảnh đính kèm đã được lưu sẵn trên máy tại:]\n"
                + "\n".join(att_lines)
            )

        rt.store.upsert_session(
            session_id=session_id,
            engine=engine,
            title="",
            cwd=resolved_cwd or "",
            profile=profile,
            model=req.model,
            status="running",
        )
        rt.broadcast_global(
            "sessions.updated",
            {
                "reason": "prompt_started",
                "session_id": session_id,
                "engine": engine,
                "status": "running",
            },
        )
        await rt.bus.publish(
            session_id,
            engine,
            "user.message",
            {
                "text": display_text,
                "attachments": [a.model_dump() for a in req.attachments],
            },
        )
        aios_intent = rt.aios_hub.classify_aios_intent(
            raw_prompt,
            has_attachments=bool(req.attachments),
            has_active_task=rt.aios_hub.has_session_task(engine, session_id),
        )
        aios_tier = str(aios_intent.get("tier") or "light")
        cleaned_raw_prompt = str(aios_intent.get("clean_prompt") or raw_prompt)
        if aios_intent.get("forced") and cleaned_raw_prompt != raw_prompt:
            if req.attachments and effective_prompt.startswith(raw_prompt):
                effective_prompt = cleaned_raw_prompt + effective_prompt[len(raw_prompt):]
            else:
                effective_prompt = cleaned_raw_prompt

        prompt_for_agent = effective_prompt
        try:
            if rt.aios_hub.is_auto_sessions_enabled() and aios_tier == "full":
                aios_ctx = await asyncio.to_thread(
                    rt.aios_hub.ensure_session_task,
                    engine=engine,
                    session_id=session_id,
                    cwd=resolved_cwd or "",
                    title=cleaned_raw_prompt[:110],
                )
                if aios_ctx.get("ok"):
                    if aios_ctx.get("budget_blocked"):
                        reason = str(aios_ctx.get("budget_reason") or "Vượt ngân sách AI-OS PRO của phiên.")
                        rt.store.update_session_status(session_id, "idle")
                        raise HTTPException(status_code=429, detail=f"AI-OS PRO Budget Gate chặn: {reason}")
                    header = str(aios_ctx.get("header") or "").strip()
                    if header:
                        prompt_for_agent = f"{header}\n\n{effective_prompt}"
        except HTTPException:
            raise
        except Exception:
            pass
        if not (aios_intent.get("forced") and aios_tier == "bypass"):
            try:
                vault_hint = await asyncio.to_thread(
                    rt.studio_vault.build_capability_prompt_hint,
                    cleaned_raw_prompt,
                    agent_id=engine,
                )
                if vault_hint:
                    prompt_for_agent = f"{vault_hint}\n\n{prompt_for_agent}"
            except Exception:
                pass
        try:
            return await adapter.start_prompt(
                session_id,
                prompt_for_agent,
                cwd=resolved_cwd,
                profile=profile,
                model=req.model,
                reasoning_effort=req.reasoning_effort,
            )
        except AcpSessionBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            msg = str(exc)
            if engine in ("antigravity", "harness", "hq", "muse") and is_acp_auth_or_connection_error(exc):
                msg = (
                    f"Lỗi kết nối/xác thực ACP ({msg}). "
                    "Nếu bạn vừa đổi tài khoản, hãy bấm 'Làm mới kết nối ACP' hoặc chạy 'agy login' trên máy chủ."
                )
            await rt.bus.publish(
                session_id,
                engine,
                "error",
                {
                    "message": msg,
                    "quota_exhausted": is_quota_exhausted_error(msg),
                    "handoff_suggested": is_quota_exhausted_error(msg),
                },
            )
            await rt.bus.publish(session_id, engine, "done", {"stop_reason": "error"})
            raise HTTPException(status_code=502, detail=msg) from exc

    async def _execute_cross_agent_handoff(
        *,
        source_engine: EngineId,
        source_session_id: str,
        target_engine: EngineId,
        cwd: str | None,
        source_profile: str | None,
        target_model: str | None,
        target_profile: str | None,
        reason: str,
        auto_continue: bool,
        initial_prompt: str | None,
        fallback_messages_override: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        src_meta = rt.store.get_session(source_session_id) or {}
        eff_cwd = _resolve_existing_cwd(
            cwd or str(src_meta.get("cwd") or ""),
            fallback_to_default=True,
        ) or str(rt.config.resolve_workspace(None))

        src_adapter = rt.adapter_for(source_engine)
        fallback_msgs: list[dict[str, Any]] = list(fallback_messages_override or [])
        if not fallback_msgs and hasattr(src_adapter, "get_session_messages"):
            try:
                fallback_msgs = await src_adapter.get_session_messages(
                    source_session_id,
                    profile=source_profile or src_meta.get("profile"),
                )
            except Exception:
                fallback_msgs = []

        extra_brain_roots: list[Path] = []
        if getattr(rt.config, "antigravity_home", None):
            extra_brain_roots.append(Path(rt.config.antigravity_home) / "brain")

        packet = await asyncio.to_thread(
            rt.memory_hub.build_cross_engine_handoff,
            source_engine=source_engine,
            source_session_id=source_session_id,
            target_engine=target_engine,
            cwd=eff_cwd,
            reason=reason,
            fallback_messages=fallback_msgs,
            extra_brain_roots=extra_brain_roots,
        )
        seed_text = str(packet["seed_text"])
        orig_title = str(src_meta.get("title") or "").strip()
        base_title = orig_title or Path(eff_cwd).name or "Dự án"
        new_title = f"{base_title} (→ {target_engine.upper()})"

        dst_adapter = rt.adapter_for(target_engine)
        created = await dst_adapter.create_session(
            eff_cwd,
            title=new_title,
            profile=target_profile,
            model=target_model,
        )
        dst_sess = created.get("session") or {}
        target_sid = str(dst_sess.get("session_id") or "")
        if not target_sid:
            raise HTTPException(status_code=502, detail=f"Không tạo được phiên mới trên {target_engine}.")

        rt.store.upsert_session(
            session_id=target_sid,
            engine=target_engine,
            title=str(dst_sess.get("title") or new_title),
            cwd=str(dst_sess.get("cwd") or eff_cwd),
            profile=target_profile or dst_sess.get("profile"),
            model=target_model or dst_sess.get("model"),
            status="running" if (auto_continue or (initial_prompt or "").strip()) else "idle",
        )
        rt.memory_hub.save_pending_handoff(
            target_session_id=target_sid,
            source_engine=source_engine,
            source_session_id=source_session_id,
            target_engine=target_engine,
            workspace_cwd=eff_cwd,
            seed_text=seed_text,
            reason=reason,
        )

        banner_parts = [
            f"🔄 Đã bàn giao ngữ cảnh dự án từ **{source_engine.upper()}** sang **{target_engine.upper()}**",
            f"Workspace: `{eff_cwd}`",
        ]
        if packet.get("git_branch"):
            banner_parts.append(
                f"Git: `{packet['git_branch']}` ({packet['git_changed_count']} file đang thay đổi)"
            )
        if packet.get("artifacts_count"):
            banner_parts.append(f"Kế hoạch/Artifacts: {packet['artifacts_count']}")
        capsule_tok = int(packet.get("capsule_tokens_est") or max(1, len(seed_text) // 4))
        saved_tok = int(packet.get("saved_tokens_est") or 0)
        mem_note = (
            f"Bộ nhớ chung: ~{capsule_tok} tok (tiết kiệm ~{saved_tok} tok)"
            if saved_tok > 0
            else f"Bộ nhớ chung: ~{capsule_tok} tok"
        )
        banner_parts.append(mem_note)

        await rt.bus.publish(
            target_sid,
            target_engine,
            "system.handoff",
            {
                "source_engine": source_engine,
                "source_session_id": source_session_id,
                "target_engine": target_engine,
                "workspace_cwd": eff_cwd,
                "reason": reason,
                "summary": " · ".join(banner_parts),
                "handoff_chars": len(seed_text),
            },
        )
        rt.broadcast_global(
            "sessions.updated",
            {
                "reason": "handoff",
                "session_id": target_sid,
                "engine": target_engine,
                "source_engine": source_engine,
                "source_session_id": source_session_id,
            },
        )

        auto_started = False
        run_id: str | None = None
        follow_up = (initial_prompt or "").strip()
        if auto_continue and not follow_up:
            follow_up = "Hãy tiếp tục trực tiếp công việc đang làm dở từ phiên bàn giao trên."
        if follow_up:
            await rt.bus.publish(
                target_sid,
                target_engine,
                "user.message",
                {"text": follow_up, "attachments": []},
            )
            run_res = await dst_adapter.start_prompt(
                target_sid,
                follow_up,
                cwd=eff_cwd,
                profile=target_profile,
                model=target_model,
            )
            auto_started = True
            run_id = str(run_res.get("run_id") or "") if isinstance(run_res, dict) else None

        return {
            "ok": True,
            "source_engine": source_engine,
            "source_session_id": source_session_id,
            "target_engine": target_engine,
            "session": dst_sess,
            "models": created.get("models") or [],
            "handoff_chars": len(seed_text),
            "git_branch": packet["git_branch"],
            "git_changed_count": packet["git_changed_count"],
            "artifacts_count": packet["artifacts_count"],
            "turns_count": packet["turns_count"],
            "auto_started": auto_started,
            "run_id": run_id,
        }

    @app.post("/v1/sessions/{engine}/{session_id}/handoff", dependencies=[Depends(require_admin)])
    async def handoff_session(
        engine: EngineId,
        session_id: str,
        req: HandoffSessionRequest,
    ) -> dict[str, Any]:
        """Seamlessly hand off an active or quota-exhausted session to another engine
        (e.g. Antigravity -> HQ Agent / Hermes / DeepSeek Harness) preserving full project context."""
        if req.target_engine == engine:
            raise HTTPException(
                status_code=400,
                detail="Agent đích phải khác agent nguồn khi bàn giao xuyên agent.",
            )
        try:
            return await _execute_cross_agent_handoff(
                source_engine=engine,
                source_session_id=session_id,
                target_engine=req.target_engine,
                cwd=req.cwd,
                source_profile=req.source_profile,
                target_model=req.target_model,
                target_profile=req.target_profile,
                reason=req.reason,
                auto_continue=req.auto_continue,
                initial_prompt=req.initial_prompt,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Bàn giao sang {req.target_engine} thất bại: {exc}") from exc

    @app.post("/v1/handoff/from-ide", dependencies=[Depends(require_admin)])
    async def handoff_from_antigravity_ide(req: IdeHandoffRequest) -> dict[str, Any]:
        """Auto-discover the latest Antigravity IDE conversation on this machine and hand it off
        seamlessly to HQ Agent, Hermes Agent, or DeepSeek Harness."""
        extra_roots: list[Path] = []
        if getattr(rt.config, "antigravity_home", None):
            extra_roots.append(Path(rt.config.antigravity_home) / "brain")
        found = await asyncio.to_thread(
            MemoryHub.find_latest_antigravity_session,
            req.cwd or "",
            source_session_id=req.source_session_id,
            extra_roots=extra_roots,
        )
        if not found:
            raise HTTPException(
                status_code=404,
                detail="Không tìm thấy phiên hội thoại Antigravity IDE nào trên máy này để bàn giao.",
            )
        eff_cwd = req.cwd or found.get("workspace_cwd") or ""
        try:
            res = await _execute_cross_agent_handoff(
                source_engine="antigravity",
                source_session_id=str(found["session_id"]),
                target_engine=req.target_engine,
                cwd=eff_cwd,
                source_profile=None,
                target_model=req.target_model,
                target_profile=req.target_profile,
                reason=req.reason,
                auto_continue=req.auto_continue,
                initial_prompt=req.initial_prompt,
                fallback_messages_override=found.get("messages") or [],
            )
            res["ide_transcript_path"] = found.get("transcript_path")
            return res
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Bàn giao từ Antigravity IDE thất bại: {exc}") from exc

    @app.post("/v1/sessions/{engine}/{session_id}/steer", dependencies=[Depends(require_admin)])
    async def steer_session(engine: EngineId, session_id: str, req: SteerRequest) -> dict[str, Any]:
        if engine != "hermes":
            raise HTTPException(status_code=400, detail="Live steer is supported on Hermes sessions")
        ok = await rt.hermes.steer_session(session_id, req.text)
        if not ok:
            raise HTTPException(status_code=409, detail="Session has no active steerable run")
        await rt.bus.publish(session_id, engine, "user.steer", {"text": req.text})
        return {"ok": True}

    @app.post("/v1/sessions/{engine}/{session_id}/stop", dependencies=[Depends(require_admin)])
    async def stop_session(engine: EngineId, session_id: str) -> dict[str, Any]:
        adapter = rt.adapter_for(engine)
        was_running_in_adapter = hasattr(adapter, "is_session_running") and adapter.is_session_running(session_id)
        was_running_in_store = (rt.store.get_session(session_id) or {}).get("status") == "running"
        ok = await adapter.stop_session(session_id)
        if not was_running_in_adapter and was_running_in_store:
            rt.store.update_session_status(session_id, "idle")
            await rt.bus.publish(
                session_id,
                engine,
                "message.delta",
                {"delta": "\n\n⏹ Phiên làm việc đã được dừng theo yêu cầu."},
            )
            await rt.bus.publish(session_id, engine, "done", {"stop_reason": "cancelled"})
        rt.broadcast_global(
            "sessions.updated",
            {
                "reason": "session_stopped",
                "session_id": session_id,
                "engine": engine,
                "status": "idle",
            },
        )
        return {"ok": ok}

    @app.get("/v1/approvals", dependencies=[Depends(require_auth)])
    async def list_approvals(session_id: str | None = Query(default=None)) -> dict[str, Any]:
        items = await rt.bus.list_approvals(session_id=session_id)
        return {"approvals": [a.model_dump() for a in items]}

    @app.post("/v1/approvals/{request_id}/respond", dependencies=[Depends(require_admin)])
    async def respond_approval(request_id: str, req: ApprovalReplyRequest) -> dict[str, Any]:
        approval = await rt.bus.get_approval(request_id)
        if not approval:
            # Idempotent cleanup: never throw noisy 404 popups on mobile if already resolved/timed out.
            return {
                "ok": True,
                "request_id": request_id,
                "choice": req.choice,
                "already_resolved": True,
            }
        adapter = rt.adapter_for(approval.engine)
        ok = await adapter.respond_approval(request_id, req.choice)
        if not ok:
            await rt.bus.resolve_approval(request_id)
            return {
                "ok": True,
                "request_id": request_id,
                "choice": req.choice,
                "already_resolved": True,
            }
        return {"ok": True, "request_id": request_id, "choice": req.choice, "already_resolved": False}

    @app.get("/v1/sessions/{session_id}/events", dependencies=[Depends(require_auth)])
    async def stream_session_sse(session_id: str, after_seq: int = Query(default=0)) -> StreamingResponse:
        async def event_gen():
            async for ev in rt.bus.subscribe(session_id, after_seq=after_seq):
                yield f"id: {ev.seq}\nevent: {ev.type}\ndata: {ev.model_dump_json()}\n\n"

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.websocket("/ws/events")
    async def global_events_ws(websocket: WebSocket) -> None:
        auth_header = websocket.headers.get("authorization", "")
        query_token = websocket.query_params.get("token", "")
        candidate = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else query_token.strip()
        await _run_global_ws_stream(
            candidate_token=candidate,
            accept_cb=websocket.accept,
            reject_cb=lambda code: websocket.close(code=code),
            send_text_cb=websocket.send_text,
            recv_text_cb=websocket.receive_text,
        )

    @app.websocket("/ws/sessions/{session_id}")
    async def stream_session_ws(websocket: WebSocket, session_id: str, after_seq: int = Query(default=0)) -> None:
        auth_header = websocket.headers.get("authorization", "")
        query_token = websocket.query_params.get("token", "")
        candidate = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else query_token.strip()
        await _run_session_ws_stream(
            rt,
            session_id=session_id,
            after_seq=after_seq,
            candidate_token=candidate,
            accept_cb=websocket.accept,
            reject_cb=lambda code: websocket.close(code=code),
            send_text_cb=websocket.send_text,
            recv_text_cb=websocket.receive_text,
        )

    @app.websocket("/relay/connect")
    async def relay_spoke_connect(websocket: WebSocket) -> None:
        await rt.relay_hub.handle_spoke_connection(
            websocket,
            expected_token=rt.config.api_token,
            auth_store=rt.auth_store,
        )

    @app.get("/v1/relay/machines")
    async def list_relay_machines(principal: AuthPrincipal = Depends(require_auth)) -> dict[str, Any]:
        return {"machines": _list_machines_for_principal(principal)}

    @app.put("/v1/relay/machines/{machine_id}/name")
    async def rename_relay_machine(
        machine_id: str,
        req: RenameMachineRequest,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        cleaned_id = machine_id.strip()
        if not cleaned_id:
            raise HTTPException(status_code=400, detail="machine_id is required")
        live_conn = rt.relay_hub.get(cleaned_id)
        if not rt.auth_store.can_access_machine(
            principal,
            cleaned_id,
            live_owner_user_id=live_conn.owner_user_id if live_conn else None,
        ):
            raise HTTPException(status_code=403, detail="Bạn không có quyền đổi tên máy này.")
        rt.auth_store.update_device_name(cleaned_id, req.name)
        updated = rt.relay_hub.set_machine_alias(cleaned_id, req.name)
        machines = _list_machines_for_principal(principal)
        if principal.kind == "user":
            try:
                sync = rt.auth_store.update_sync_profile(
                    principal.user_id,
                    {"host_aliases": {cleaned_id: req.name.strip()}},
                )
                rt.broadcast_global(
                    "sync.updated",
                    {
                        "user_id": principal.user_id,
                        "sync_profile": sync,
                        "machines": machines,
                    },
                )
            except AuthError:
                pass
        return {
            "ok": True,
            "machine": updated,
            "machines": machines,
        }

    @app.delete("/v1/relay/machines/{machine_id}")
    async def delete_relay_machine(
        machine_id: str,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        cleaned_id = machine_id.strip()
        if not cleaned_id:
            raise HTTPException(status_code=400, detail="machine_id is required")
        try:
            removed = rt.auth_store.delete_device(cleaned_id, caller=principal)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        live_conn = rt.relay_hub.get(cleaned_id)
        disconnected_live = False
        if live_conn is not None and (removed or principal.is_admin):
            await rt.relay_hub.disconnect_machine(cleaned_id)
            disconnected_live = True
        if removed or disconnected_live:
            rt.notify_machines_changed()
        return {
            "ok": True,
            "removed": bool(removed or disconnected_live),
            "machines": _list_machines_for_principal(principal),
        }

    def _authorize_relay_forward(
        machine_id: str,
        *,
        candidate_token: str,
        is_health_check: bool = False,
    ) -> str | None:
        """Authorizes a client request to `/relay/m/{machine_id}/*` and returns an optional
        spoke bearer token to inject when forwarding."""
        conn = rt.relay_hub.get(machine_id)
        enrolled = rt.auth_store.get_device(machine_id)
        owner_id = (
            conn.owner_user_id
            if conn is not None
            else (str(enrolled["owner_user_id"]) if enrolled else None)
        )
        is_enrolled_device = bool(owner_id and owner_id != "__master__")

        if is_health_check:
            return None

        if candidate_token.startswith("usr_"):
            principal = rt.auth_store.resolve_session(candidate_token)
            if principal is None:
                raise HTTPException(status_code=401, detail="Phiên đăng nhập không hợp lệ hoặc đã hết hạn.")
            if not rt.auth_store.can_access_machine(
                principal,
                machine_id,
                live_owner_user_id=owner_id,
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Bạn không có quyền truy cập thiết bị của người dùng khác.",
                )
            if conn is not None and conn.spoke_token:
                return conn.spoke_token
            if enrolled and enrolled.get("device_token"):
                return str(enrolled["device_token"])
            return rt.config.api_token

        if candidate_token.startswith("dev_"):
            src_dev = rt.auth_store.resolve_device_token(candidate_token)
            if src_dev is None:
                raise HTTPException(status_code=401, detail="Device token không hợp lệ.")
            src_mid = str(src_dev["machine_id"])
            src_owner = str(src_dev.get("owner_user_id") or "__master__")
            owner_user = rt.auth_store.get_user(src_owner) if src_owner != "__master__" else None
            is_owner_admin = src_owner == "__master__" or bool(owner_user and owner_user.get("role") == "admin")
            allowed, reason = rt.fleet_store.can_collaborate(
                src_mid,
                machine_id,
                source_owner=src_owner,
                target_owner=owner_id or "__master__",
                is_admin=is_owner_admin,
            )
            if not allowed:
                rt.fleet_store.record_dispatch_log(
                    source_machine_id=src_mid,
                    target_machine_id=machine_id,
                    action="relay_dispatch",
                    summary=f"Bị chặn: {reason}",
                    status="blocked",
                )
                raise HTTPException(status_code=403, detail=reason)
            if conn is not None and conn.spoke_token:
                return conn.spoke_token
            if enrolled and enrolled.get("device_token"):
                return str(enrolled["device_token"])
            return rt.config.api_token

        if is_enrolled_device:
            # Master Hub token can administer any enrolled machine; spoke's own token also works
            if candidate_token and secrets.compare_digest(candidate_token, rt.config.api_token):
                if conn is not None and conn.spoke_token:
                    return conn.spoke_token
                if enrolled and enrolled.get("device_token"):
                    return str(enrolled["device_token"])
            expected_spoke = (
                conn.spoke_token
                if (conn is not None and conn.spoke_token)
                else str((enrolled or {}).get("device_token") or "")
            )
            if candidate_token and expected_spoke and secrets.compare_digest(candidate_token, expected_spoke):
                return expected_spoke
            raise HTTPException(status_code=401, detail="Cần đăng nhập tài khoản chủ sở hữu thiết bị này.")

        # Legacy master-connected spoke: pass client headers straight through untouched
        return None

    @app.websocket("/relay/m/{machine_id}/ws/{ws_path:path}")
    async def relay_client_ws(websocket: WebSocket, machine_id: str, ws_path: str) -> None:
        auth_h = websocket.headers.get("authorization", "")
        q_tok = websocket.query_params.get("token", "")
        candidate = auth_h[7:].strip() if auth_h.lower().startswith("bearer ") else q_tok.strip()
        try:
            override_tok = _authorize_relay_forward(machine_id, candidate_token=candidate)
        except HTTPException as exc:
            await websocket.close(code=4403 if exc.status_code == 403 else 4401)
            return
        await rt.relay_hub.bridge_client_websocket(
            machine_id,
            websocket,
            path=f"/ws/{ws_path}",
            query=websocket.url.query,
            headers=dict(websocket.headers),
            override_bearer_token=override_tok,
        )

    @app.api_route(
        "/relay/m/{machine_id}/{subpath:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    async def relay_http_proxy(machine_id: str, subpath: str, request: Request) -> Response:
        clean_sub = subpath.lstrip("/")
        is_health = request.method == "OPTIONS" or clean_sub == "health"
        candidate = _extract_bearer(
            request.headers.get("authorization"),
            request.query_params.get("token"),
        )
        override_tok = _authorize_relay_forward(
            machine_id,
            candidate_token=candidate,
            is_health_check=is_health,
        )

        # Enforce Fleet collaboration policy whenever a cross-machine dispatch header is provided
        source_machine_id = (request.headers.get("x-source-machine-id") or "").strip()
        is_cross_dispatch = bool(source_machine_id and source_machine_id != machine_id)
        is_controlled_op = clean_sub.startswith("v1/remote/") or (
            clean_sub.startswith("v1/sessions/") and clean_sub.endswith("/prompt")
        )
        if is_cross_dispatch and is_controlled_op:
            target_conn = rt.relay_hub.get(machine_id)
            target_enrolled = rt.auth_store.get_device(machine_id)
            target_owner = (
                target_conn.owner_user_id
                if target_conn is not None
                else (str(target_enrolled["owner_user_id"]) if target_enrolled else "__master__")
            )
            src_enrolled = rt.auth_store.get_device(source_machine_id)
            src_owner = (
                str(src_enrolled["owner_user_id"])
                if src_enrolled
                else "__master__"
            )
            principal = _resolve_principal(candidate)
            is_admin_caller = bool(principal and principal.is_admin)
            allowed, reason = rt.fleet_store.can_collaborate(
                source_machine_id,
                machine_id,
                source_owner=src_owner,
                target_owner=target_owner,
                is_admin=is_admin_caller,
            )
            if not allowed:
                rt.fleet_store.record_dispatch_log(
                    source_machine_id=source_machine_id,
                    target_machine_id=machine_id,
                    action=clean_sub.split("/")[-1] or "remote",
                    summary=f"Bị chặn: {reason}",
                    status="blocked",
                )
                raise HTTPException(status_code=403, detail=reason)

        body = await request.body()
        t0 = asyncio.get_running_loop().time()
        status_code, resp_headers, resp_body = await rt.relay_hub.forward_http(
            machine_id,
            method=request.method,
            path=f"/{subpath}",
            query=request.url.query,
            headers=dict(request.headers),
            body=body,
            override_bearer_token=override_tok,
        )
        if is_cross_dispatch and is_controlled_op:
            should_log = (
                clean_sub == "v1/remote/exec"
                or clean_sub.endswith("/prompt")
                or (clean_sub == "v1/remote/files/upload" and request.query_params.get("finish") == "true")
                or (clean_sub == "v1/remote/files/download" and request.query_params.get("offset", "0") == "0")
            )
            if should_log:
                elapsed_ms = int((asyncio.get_running_loop().time() - t0) * 1000)
                summary = clean_sub
                if clean_sub == "v1/remote/exec" and body:
                    with suppress(Exception):
                        summary = str(json.loads(body.decode("utf-8")).get("command") or clean_sub)[:180]
                elif clean_sub.startswith("v1/remote/files/"):
                    summary = f"{clean_sub.split('/')[-1]} {request.query_params.get('path', '')}"[:180]
                elif clean_sub.endswith("/prompt") and body:
                    with suppress(Exception):
                        summary = f"delegate: {str(json.loads(body.decode('utf-8')).get('prompt') or '')[:160]}"
                rt.fleet_store.record_dispatch_log(
                    source_machine_id=source_machine_id,
                    target_machine_id=machine_id,
                    action=clean_sub.split("/")[-1] or "remote",
                    summary=summary,
                    status="ok" if status_code < 400 else f"http_{status_code}",
                    elapsed_ms=elapsed_ms,
                )
        return Response(content=resp_body, status_code=status_code, headers=resp_headers)

    # =========================================================================
    # iOS Web Push PWA (/hub-push) & Unified Hub Notifications API
    # =========================================================================

    def _find_hub_icon_bytes() -> bytes:
        candidates = [
            Path("/Users/hoangquoc/Development/hoangquoc_hub_app/ios/Runner/Assets.xcassets/AppIcon.appiconset/Icon-App-60x60@3x.png"),
            Path("/Users/hoangquoc/Development/hoangquoc_hub_app/ios/Runner/Assets.xcassets/AppIcon.appiconset/Icon-App-1024x1024@1x.png"),
            Path.home() / "Development" / "hoangquoc_hub_app" / "ios" / "Runner" / "Assets.xcassets" / "AppIcon.appiconset" / "Icon-App-60x60@3x.png",
        ]
        for cand in candidates:
            if cand.is_file():
                with suppress(OSError):
                    return cand.read_bytes()
        # 1x1 transparent PNG fallback
        return (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )

    @app.get("/hub-push", response_class=HTMLResponse)
    @app.get("/hub-push/", response_class=HTMLResponse)
    async def hub_push_pwa(token: str = Query(default="")) -> HTMLResponse:
        html = build_pwa_html(
            default_token=token.strip(),
            vapid_public_key=rt.push_notifier.vapid_public_key,
        )
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    @app.get("/hub-push/manifest.webmanifest")
    async def hub_push_manifest() -> JSONResponse:
        return JSONResponse(
            content={
                "name": "Hoàng Quốc Hub",
                "short_name": "HQ Hub",
                "description": "Thông báo tức thì cho Hoàng Quốc Hub & AI Agent",
                "start_url": "/hub-push",
                "scope": "/hub-push",
                "display": "standalone",
                "background_color": "#F6F6F5",
                "theme_color": "#141414",
                "icons": [
                    {"src": "/hub-push/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                    {"src": "/hub-push/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                ],
            },
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/hub-push/sw.js")
    async def hub_push_sw() -> Response:
        return Response(
            content=PWA_SERVICE_WORKER_JS,
            media_type="application/javascript",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Service-Worker-Allowed": "/hub-push",
            },
        )

    @app.get("/hub-push/icon-192.png")
    @app.get("/hub-push/icon-512.png")
    async def hub_push_icon() -> Response:
        return Response(
            content=_find_hub_icon_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/hub-push/api/vapid-public-key", dependencies=[Depends(require_auth)])
    async def hub_push_vapid_key() -> dict[str, Any]:
        return {
            "ok": rt.push_notifier.webpush_ready,
            "public_key": rt.push_notifier.vapid_public_key,
        }

    @app.get("/hub-push/api/status", dependencies=[Depends(require_auth)])
    @app.get("/v1/notifications/status", dependencies=[Depends(require_auth)])
    async def hub_push_status() -> dict[str, Any]:
        return rt.push_notifier.get_status()

    @app.post("/hub-push/api/subscribe", dependencies=[Depends(require_auth)])
    async def hub_push_subscribe(payload: dict[str, Any]) -> dict[str, Any]:
        sub = payload.get("subscription") if isinstance(payload.get("subscription"), dict) else payload
        label = str(payload.get("label") or "iPhone")
        modules_raw = payload.get("modules")
        modules = [str(m) for m in modules_raw] if isinstance(modules_raw, list) else None
        try:
            return await rt.push_notifier.upsert_subscription(sub, label=label, modules=modules)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/hub-push/api/unsubscribe", dependencies=[Depends(require_auth)])
    async def hub_push_unsubscribe(payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = str(payload.get("endpoint") or "")
        return await rt.push_notifier.remove_subscription(endpoint)

    @app.put("/hub-push/api/modules", dependencies=[Depends(require_auth)])
    async def hub_push_modules(payload: dict[str, Any]) -> dict[str, Any]:
        endpoint = str(payload.get("endpoint") or "")
        modules_raw = payload.get("modules")
        modules = [str(m) for m in modules_raw] if isinstance(modules_raw, list) else []
        return await rt.push_notifier.update_subscription_modules(endpoint, modules)

    @app.post("/hub-push/api/test", dependencies=[Depends(require_auth)])
    @app.post("/v1/notifications/test", dependencies=[Depends(require_auth)])
    async def hub_push_test(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body_data = payload or {}
        return await rt.push_notifier.notify(
            module=str(body_data.get("module") or "agent"),
            title=str(body_data.get("title") or "Hoàng Quốc Hub"),
            body=str(body_data.get("body") or "Thông báo tức thì đang hoạt động! Chạm để mở Hoàng Quốc Hub."),
            deep_link=str(body_data.get("deep_link") or "hqhub://open?module=agent"),
            urgency="high",
            skip_dedup=True,
        )

    @app.get("/v1/notifications/recent", dependencies=[Depends(require_auth)])
    async def notifications_recent(limit: int = Query(default=50, ge=1, le=120)) -> dict[str, Any]:
        return {"notifications": rt.push_notifier.list_recent(limit=limit)}

    @app.post("/v1/notifications/send", dependencies=[Depends(require_auth)])
    async def notifications_send(payload: dict[str, Any]) -> dict[str, Any]:
        title = str(payload.get("title") or "").strip()
        body = str(payload.get("body") or "").strip()
        if not title and not body:
            raise HTTPException(status_code=400, detail="title or body is required")
        return await rt.push_notifier.notify(
            module=str(payload.get("module") or "hub"),
            title=title or "Hoàng Quốc Hub",
            body=body,
            event_key=str(payload.get("event_key") or ""),
            deep_link=str(payload.get("deep_link") or ""),
            urgency=str(payload.get("urgency") or "normal"),
            tag=str(payload.get("tag") or ""),
            extra=payload.get("extra") if isinstance(payload.get("extra"), dict) else None,
            skip_dedup=bool(payload.get("skip_dedup", False)),
        )

    @app.get("/v1/tts/voices", dependencies=[Depends(require_auth)])
    async def tts_list_voices() -> dict[str, Any]:
        return {
            "default_voice": rt.tts_service.default_voice,
            "voices": rt.tts_service.list_voices(),
            "engine": rt.tts_service.engine_info(),
        }

    @app.post("/v1/tts", dependencies=[Depends(require_auth)])
    async def tts_synthesize(request: Request) -> Response:
        raw_body = await request.body()
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except AcpSessionBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail="invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="JSON object body is required")
        text = str(payload.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        voice = payload.get("voice")
        voice_id = str(voice).strip() if voice is not None else None
        locale = str(payload.get("locale") or "vi-VN").strip() or "vi-VN"
        raw_temp = payload.get("temperature")
        try:
            temperature = float(raw_temp) if raw_temp is not None else 0.82
        except (TypeError, ValueError):
            temperature = 0.82
        try:
            result = await rt.tts_service.synthesize(
                text,
                voice_id=voice_id,
                locale=locale,
                temperature=temperature,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except AcpSessionBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"TTS synthesis failed: {exc}") from exc

        return Response(
            content=result.audio_bytes,
            media_type=result.media_type,
            headers={
                "X-TTS-Provider": result.provider,
                "X-TTS-Voice": quote(result.voice_id, safe=":-_"),
                "X-TTS-Elapsed-Ms": str(result.elapsed_ms),
                "Content-Encoding": "identity",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/v1/stt/status", dependencies=[Depends(require_auth)])
    async def stt_status() -> dict[str, Any]:
        return {
            "ok": True,
            "available": rt.stt_service.is_available(),
            "model": rt.stt_service.model_name,
        }

    @app.post("/v1/stt", dependencies=[Depends(require_auth)])
    async def stt_transcribe(
        request: Request,
        locale: str = Query(default="vi-VN"),
    ) -> dict[str, Any]:
        content_type = (request.headers.get("content-type") or "").lower()
        audio_bytes = b""
        filename = "audio.wav"
        effective_locale = locale

        if "multipart/form-data" in content_type:
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(status_code=400, detail="file field is required")
            audio_bytes = await upload.read()
            filename = str(getattr(upload, "filename", "") or "audio.wav")
            form_locale = form.get("locale")
            if isinstance(form_locale, str) and form_locale.strip():
                effective_locale = form_locale.strip()
        else:
            audio_bytes = await request.body()
            if "mpeg" in content_type or "mp3" in content_type:
                filename = "audio.mp3"
            elif "m4a" in content_type or "mp4" in content_type:
                filename = "audio.m4a"

        try:
            result = await rt.stt_service.transcribe(
                audio_bytes,
                locale=effective_locale,
                filename=filename,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"STT transcription failed: {exc}") from exc

        return {
            "ok": True,
            "text": result.text,
            "locale": result.locale,
            "language": result.language,
            "provider": result.provider,
            "elapsed_ms": result.elapsed_ms,
        }

    # --- Cross-Machine Fleet Policies, Clusters & Smart Routing APIs ---

    @app.get("/v1/fleet/overview")
    async def fleet_overview(principal: AuthPrincipal = Depends(require_auth)) -> dict[str, Any]:
        spokes = _list_machines_for_principal(principal)
        policies = rt.fleet_store.list_policies()
        machines: list[dict[str, Any]] = []
        if principal.is_admin:
            machines.append(_hub_machine_entry())
        for m in spokes:
            mid = str(m.get("machine_id") or "")
            pol = policies.get(mid) or rt.fleet_store.get_policy(mid)
            entry = dict(m)
            entry["is_hub"] = False
            entry["peer_machine_ids"] = list(pol["peer_machine_ids"])
            entry["preferred_targets"] = dict(pol["preferred_targets"])
            entry["notes"] = pol["notes"]
            machines.append(entry)

        clusters = rt.fleet_store.list_clusters(
            owner_user_id=None if principal.is_admin else principal.user_id,
            include_all=principal.is_admin,
        )
        allowed_mids = None if principal.is_admin else {str(m["machine_id"]) for m in machines}
        logs = rt.fleet_store.list_dispatch_logs(limit=40, allowed_machine_ids=allowed_mids)
        return {
            "ok": True,
            "machines": machines,
            "clusters": clusters,
            "logs": logs,
        }

    @app.put("/v1/fleet/machines/{machine_id}/policy")
    async def fleet_update_machine_policy(
        machine_id: str,
        payload: dict[str, Any],
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        mid = machine_id.strip()
        if not mid:
            raise HTTPException(status_code=400, detail="machine_id is required")
        if mid == "hub":
            if not principal.is_admin:
                raise HTTPException(status_code=403, detail="Chỉ admin mới được chỉnh cấu hình máy Hub chính.")
        elif not principal.is_admin:
            conn = rt.relay_hub.get(mid)
            live_owner = conn.owner_user_id if conn is not None else None
            if not rt.auth_store.can_access_machine(principal, mid, live_owner_user_id=live_owner):
                raise HTTPException(status_code=403, detail="Bạn không có quyền cấu hình máy này.")
        try:
            updated = rt.fleet_store.upsert_policy(
                mid,
                collab_mode=payload.get("collab_mode"),
                allow_incoming=payload.get("allow_incoming"),
                allow_outgoing=payload.get("allow_outgoing"),
                peer_machine_ids=payload.get("peer_machine_ids"),
                preferred_targets=payload.get("preferred_targets"),
                notes=payload.get("notes"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rt.notify_fleet_changed()
        return {"ok": True, "policy": updated}

    @app.post("/v1/fleet/clusters")
    async def fleet_create_cluster(
        payload: dict[str, Any],
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        members = payload.get("member_machine_ids") if isinstance(payload.get("member_machine_ids"), list) else []
        if not principal.is_admin:
            owned_ids = {str(m["machine_id"]) for m in _list_machines_for_principal(principal)}
            for mid in members:
                if str(mid).strip() not in owned_ids:
                    raise HTTPException(status_code=403, detail=f"Bạn không có quyền thêm máy '{mid}' vào cụm.")
        try:
            cluster = rt.fleet_store.create_cluster(
                name=str(payload.get("name") or ""),
                description=str(payload.get("description") or ""),
                owner_user_id="__master__" if principal.is_admin else principal.user_id,
                member_machine_ids=[str(m) for m in members],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rt.notify_fleet_changed()
        return {"ok": True, "cluster": cluster}

    @app.put("/v1/fleet/clusters/{cluster_id}")
    async def fleet_update_cluster(
        cluster_id: str,
        payload: dict[str, Any],
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        existing = rt.fleet_store.get_cluster(cluster_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy cụm máy.")
        if not principal.is_admin and existing.get("owner_user_id") != principal.user_id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền chỉnh sửa cụm máy này.")
        members = payload.get("member_machine_ids")
        if members is not None and not principal.is_admin:
            owned_ids = {str(m["machine_id"]) for m in _list_machines_for_principal(principal)}
            for mid in members:
                if str(mid).strip() not in owned_ids:
                    raise HTTPException(status_code=403, detail=f"Bạn không có quyền thêm máy '{mid}' vào cụm.")
        try:
            updated = rt.fleet_store.update_cluster(
                cluster_id,
                name=payload.get("name"),
                description=payload.get("description"),
                member_machine_ids=[str(m) for m in members] if isinstance(members, list) else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rt.notify_fleet_changed()
        return {"ok": True, "cluster": updated}

    @app.delete("/v1/fleet/clusters/{cluster_id}")
    async def fleet_delete_cluster(
        cluster_id: str,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        existing = rt.fleet_store.get_cluster(cluster_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy cụm máy.")
        if not principal.is_admin and existing.get("owner_user_id") != principal.user_id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền xóa cụm máy này.")
        deleted = rt.fleet_store.delete_cluster(cluster_id)
        rt.notify_fleet_changed()
        return {"ok": True, "deleted": deleted}

    @app.post("/v1/fleet/resolve-target")
    async def fleet_resolve_target(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> dict[str, Any]:
        principal, dev = _resolve_caller_for_fleet(authorization, token)
        if principal is not None:
            source_id = str(payload.get("source_machine_id") or "hub").strip() or "hub"
            source_owner = "__master__" if principal.is_admin else principal.user_id
            is_admin_caller = principal.is_admin
            spokes = _list_machines_for_principal(principal)
        else:
            assert dev is not None
            source_id = str(dev["machine_id"])
            source_owner = str(dev.get("owner_user_id") or "__master__")
            owner_user = rt.auth_store.get_user(source_owner) if source_owner != "__master__" else None
            is_admin_caller = source_owner == "__master__" or bool(owner_user and owner_user.get("role") == "admin")
            enrolled = (
                rt.auth_store.list_devices()
                if is_admin_caller
                else rt.auth_store.list_devices(owner_user_id=source_owner)
            )
            spokes = rt._enrich_machines_with_fleet(
                rt.relay_hub.list_machines(
                    owner_user_id=None if is_admin_caller else source_owner,
                    enrolled_devices=enrolled,
                )
            )

        candidates = list(spokes)
        if is_admin_caller:
            candidates.insert(0, _hub_machine_entry())

        target_os = str(payload.get("target_os") or "")
        return rt.fleet_store.resolve_target(
            source_id,
            candidates=candidates,
            target_os=target_os,
            source_owner=source_owner,
            is_admin=is_admin_caller,
        )

    @app.get("/v1/fleet/logs")
    async def fleet_dispatch_logs(
        limit: int = Query(default=40, ge=1, le=200),
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        allowed_mids = (
            None
            if principal.is_admin
            else {str(m["machine_id"]) for m in _list_machines_for_principal(principal)}
        )
        return {
            "ok": True,
            "logs": rt.fleet_store.list_dispatch_logs(limit=limit, allowed_machine_ids=allowed_mids),
        }

    # --- Multi-Machine Group War Room APIs ---

    def _visible_fleet_machines(principal: AuthPrincipal) -> list[dict[str, Any]]:
        spokes = _list_machines_for_principal(principal)
        out: list[dict[str, Any]] = []
        if principal.is_admin:
            out.append(_hub_machine_entry())
        for m in spokes:
            entry = dict(m)
            entry["is_hub"] = False
            out.append(entry)
        return out

    @app.get("/v1/groups")
    async def list_group_rooms(principal: AuthPrincipal = Depends(require_auth)) -> dict[str, Any]:
        rooms = rt.fleet_store.list_group_rooms(
            owner_user_id=None if principal.is_admin else principal.user_id,
            include_all=principal.is_admin,
        )
        return {"ok": True, "rooms": rooms}

    @app.post("/v1/groups")
    async def create_group_room(
        payload: dict[str, Any],
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        members = payload.get("member_machine_ids") if isinstance(payload.get("member_machine_ids"), list) else []
        cluster_id = str(payload.get("cluster_id") or "").strip()
        if cluster_id and not members:
            cls = rt.fleet_store.get_cluster(cluster_id)
            if cls is not None:
                members = list(cls.get("member_machine_ids") or [])
        if not principal.is_admin:
            owned_ids = {str(m["machine_id"]) for m in _list_machines_for_principal(principal)}
            for mid in members:
                if str(mid).strip() not in owned_ids:
                    raise HTTPException(status_code=403, detail=f"Bạn không có quyền thêm máy '{mid}' vào Group.")
        try:
            room = rt.fleet_store.create_group_room(
                name=str(payload.get("name") or ""),
                owner_user_id="__master__" if principal.is_admin else principal.user_id,
                member_machine_ids=[str(m) for m in members],
                lead_machine_id=str(payload.get("lead_machine_id") or ""),
                cluster_id=cluster_id,
                dispatch_mode=str(payload.get("dispatch_mode") or "lead_auto"),
                engine=str(payload.get("engine") or "antigravity"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rt.broadcast_global("group.updated", {"room_id": room["room_id"], "reason": "created"})
        return {"ok": True, "room": room}

    @app.get("/v1/groups/{room_id}")
    async def get_group_room_detail(
        room_id: str,
        after_seq: int = Query(default=0, ge=0),
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        room = rt.fleet_store.get_group_room(room_id)
        if room is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy phòng nhóm.")
        if not principal.is_admin and room.get("owner_user_id") != principal.user_id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập phòng nhóm này.")
        messages = rt.fleet_store.list_group_messages(room_id, after_seq=after_seq, limit=150)
        tasks = rt.fleet_store.list_group_tasks(room_id, limit=24)
        all_machines = _visible_fleet_machines(principal)
        machine_map = {str(m["machine_id"]): m for m in all_machines}
        members = [machine_map[mid] for mid in room["member_machine_ids"] if mid in machine_map]
        return {
            "ok": True,
            "room": room,
            "members": members,
            "messages": messages,
            "tasks": tasks,
        }

    @app.put("/v1/groups/{room_id}")
    async def update_group_room(
        room_id: str,
        payload: dict[str, Any],
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        existing = rt.fleet_store.get_group_room(room_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy phòng nhóm.")
        if not principal.is_admin and existing.get("owner_user_id") != principal.user_id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền chỉnh sửa phòng nhóm này.")
        members = payload.get("member_machine_ids")
        if members is not None and not principal.is_admin:
            owned_ids = {str(m["machine_id"]) for m in _list_machines_for_principal(principal)}
            for mid in members:
                if str(mid).strip() not in owned_ids:
                    raise HTTPException(status_code=403, detail=f"Bạn không có quyền thêm máy '{mid}' vào Group.")
        try:
            updated = rt.fleet_store.update_group_room(
                room_id,
                name=payload.get("name"),
                member_machine_ids=[str(m) for m in members] if isinstance(members, list) else None,
                lead_machine_id=payload.get("lead_machine_id"),
                dispatch_mode=payload.get("dispatch_mode"),
                engine=payload.get("engine"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rt.broadcast_global("group.updated", {"room_id": room_id, "reason": "updated"})
        return {"ok": True, "room": updated}

    @app.delete("/v1/groups/{room_id}")
    async def delete_group_room(
        room_id: str,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        existing = rt.fleet_store.get_group_room(room_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy phòng nhóm.")
        if not principal.is_admin and existing.get("owner_user_id") != principal.user_id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền xóa phòng nhóm này.")
        await rt.group_orchestrator.stop_room(room_id)
        deleted = rt.fleet_store.delete_group_room(room_id)
        rt.broadcast_global("group.updated", {"room_id": room_id, "reason": "deleted"})
        return {"ok": True, "deleted": deleted}

    @app.post("/v1/groups/{room_id}/messages")
    async def post_group_message(
        room_id: str,
        payload: dict[str, Any],
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        existing = rt.fleet_store.get_group_room(room_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy phòng nhóm.")
        if not principal.is_admin and existing.get("owner_user_id") != principal.user_id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền gửi lệnh vào phòng nhóm này.")
        all_machines = _visible_fleet_machines(principal)
        try:
            msg = await rt.group_orchestrator.start_message(
                room_id,
                text=str(payload.get("text") or ""),
                sender_name=principal.display_name or principal.username or "Bạn",
                all_machines=all_machines,
                is_admin=principal.is_admin,
                caller_owner_id="__master__" if principal.is_admin else principal.user_id,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "message": msg}

    @app.post("/v1/groups/{room_id}/stop")
    async def stop_group_room(
        room_id: str,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        existing = rt.fleet_store.get_group_room(room_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy phòng nhóm.")
        if not principal.is_admin and existing.get("owner_user_id") != principal.user_id:
            raise HTTPException(status_code=403, detail="Bạn không có quyền dừng phòng nhóm này.")
        stopped = await rt.group_orchestrator.stop_room(room_id)
        return {"ok": True, "stopped": stopped}

    # --- Authenticated Auto-Update Broker (Gateway + Desktop macOS/Windows + iOS OTA) ---

    def require_update_access(
        authorization: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> None:
        principal, device = _resolve_caller_for_fleet(authorization=authorization, token=token)
        if principal is None and device is None:
            raise HTTPException(status_code=401, detail="Cần xác thực để kiểm tra hoặc tải bản cập nhật.")

    @app.get("/v1/updates/latest", dependencies=[Depends(require_update_access)])
    async def updates_latest(force: bool = Query(default=False)) -> dict[str, Any]:
        try:
            manifest = await rt.update_broker.fetch_latest_manifest(force=force)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Không kiểm tra được bản cập nhật: {exc}") from exc
        manifest["hub_gateway_version"] = __version__
        return manifest

    @app.get("/v1/updates/download/{target}", dependencies=[Depends(require_update_access)])
    async def updates_download(target: str) -> StreamingResponse:
        try:
            headers, stream = await rt.update_broker.open_download_stream(target)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Lỗi tải gói cập nhật '{target}': {exc}") from exc
        media_type = headers.pop("content-type", "application/octet-stream")
        return StreamingResponse(stream, media_type=media_type, headers=headers)

    # --- Admin/Cluster-authorized Cross-Machine Remote Build & Chunked File Transfer APIs ---

    @app.get("/v1/remote/capabilities", dependencies=[Depends(require_remote_worker_access)])
    async def remote_capabilities() -> dict[str, Any]:
        # Run PATH probing off the event loop so slow Windows network drives never block Relay pings
        return await asyncio.to_thread(rt.remote_worker.probe_capabilities)

    @app.post("/v1/remote/exec")
    async def remote_exec(
        payload: dict[str, Any],
        source_machine_id: str = Depends(require_remote_worker_access),
    ) -> dict[str, Any]:
        command = str(payload.get("command") or "").strip()
        cwd = str(payload.get("cwd") or "")
        shell = str(payload.get("shell") or "auto")
        raw_timeout = payload.get("timeout_seconds", 900)
        raw_wait = payload.get("wait_seconds", 2.0)
        env_extra = payload.get("env") if isinstance(payload.get("env"), dict) else None
        try:
            res = await rt.remote_worker.start_exec(
                command,
                cwd=cwd,
                shell=shell,
                timeout_seconds=int(raw_timeout),
                wait_seconds=float(raw_wait),
                env_extra=env_extra,
            )
            if source_machine_id and source_machine_id != "hub":
                rt.fleet_store.record_dispatch_log(
                    source_machine_id=source_machine_id,
                    target_machine_id="hub",
                    action="exec",
                    summary=command[:180],
                    status=str(res.get("status") or "ok"),
                    elapsed_ms=int(res.get("elapsed_ms") or 0),
                )
            return res
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc

    @app.get("/v1/remote/exec/{job_id}", dependencies=[Depends(require_remote_worker_access)])
    async def remote_exec_status(
        job_id: str,
        offset: int = Query(default=0, ge=0),
        max_bytes: int = Query(default=262144, ge=1024, le=1048576),
    ) -> dict[str, Any]:
        try:
            return rt.remote_worker.get_job(job_id, offset=offset, max_bytes=max_bytes)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/remote/exec/{job_id}/stop", dependencies=[Depends(require_remote_worker_access)])
    async def remote_exec_stop(job_id: str) -> dict[str, Any]:
        try:
            return await rt.remote_worker.stop_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/v1/remote/files/upload", dependencies=[Depends(require_remote_worker_access)])
    async def remote_file_upload(
        request: Request,
        path: str = Query(...),
        offset: int = Query(default=0, ge=0),
        finish: bool = Query(default=False),
        extract_zip: bool = Query(default=False),
        extract_to: str | None = Query(default=None),
    ) -> dict[str, Any]:
        body = await request.body()
        try:
            return rt.remote_worker.upload_chunk(
                path,
                body,
                offset=offset,
                finish=finish,
                extract_zip=extract_zip,
                extract_to=extract_to,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, zipfile.BadZipFile) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/remote/files/download", dependencies=[Depends(require_remote_worker_access)])
    async def remote_file_download(
        path: str = Query(...),
        offset: int = Query(default=0, ge=0),
        chunk_size: int = Query(default=4194304, ge=65536, le=6291456),
    ) -> Response:
        try:
            data, meta = rt.remote_worker.download_chunk(
                path,
                offset=offset,
                chunk_size=chunk_size,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        headers = {
            "X-File-Total-Size": str(meta["total_size"]),
            "X-File-Offset": str(meta["offset"]),
            "X-File-Next-Offset": str(meta["next_offset"]),
            "X-File-EOF": "true" if meta["eof"] else "false",
            "X-File-Name": quote(str(meta["filename"]), safe=".-_"),
            "Cache-Control": "no-store",
        }
        if meta.get("sha256"):
            headers["X-File-SHA256"] = str(meta["sha256"])
        return Response(content=data, media_type="application/octet-stream", headers=headers)

    # --- Headless 3-Agent Supervisor APIs (Antigravity ACP, Hermes Daemon, DeepSeek Harness ACP) ---

    @app.get("/v1/supervisor/status", dependencies=[Depends(require_auth)])
    async def supervisor_status() -> dict[str, Any]:
        return await rt.supervisor.get_status()

    @app.put("/v1/supervisor/config", dependencies=[Depends(require_auth)])
    async def supervisor_update_config(payload: dict[str, Any]) -> dict[str, Any]:
        auto_start = payload.get("auto_start") if isinstance(payload.get("auto_start"), dict) else None
        overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else None
        return await rt.supervisor.update_config(auto_start=auto_start, overrides=overrides)

    @app.post("/v1/supervisor/{engine}/{action}", dependencies=[Depends(require_auth)])
    async def supervisor_engine_action(engine: str, action: str) -> dict[str, Any]:
        act = action.strip().lower()
        try:
            if act == "start":
                res = await rt.supervisor.start_engine(engine, manual=True)
            elif act == "stop":
                res = await rt.supervisor.stop_engine(engine)
            elif act == "restart":
                res = await rt.supervisor.restart_engine(engine)
            else:
                raise HTTPException(status_code=400, detail="action phải là start, stop hoặc restart")
            return {"ok": True, "engine": res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/supervisor/logs", dependencies=[Depends(require_auth)])
    async def supervisor_logs(
        source: str = Query(default="gateway"),
        tail: int = Query(default=120, ge=10, le=500),
    ) -> dict[str, Any]:
        try:
            return rt.supervisor.read_logs(source=source, tail=tail)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/notifications/sources", dependencies=[Depends(require_auth)])
    async def notifications_upsert_source(payload: dict[str, Any]) -> dict[str, Any]:
        source = str(payload.get("source") or "").strip().lower()
        if source not in ("it", "ndms", "knowledge", "trade"):
            raise HTTPException(status_code=400, detail="source must be one of it, ndms, knowledge, trade")
        cfg = {
            "base_url": payload.get("base_url"),
            "token": payload.get("token"),
            "api_key": payload.get("api_key"),
        }
        return await rt.push_notifier.upsert_source_config(source, cfg)

    # --- HQ AI Studio Shared Memory Fabric (Tier 1 Working State + Tier 2 FTS5 Facts + Tier 3 MCP) ---

    @app.get("/v1/memory/state", dependencies=[Depends(require_auth)])
    async def memory_get_state(
        session_id: str = Query(default=""),
        workspace_cwd: str = Query(default=""),
    ) -> dict[str, Any]:
        state = await asyncio.to_thread(
            rt.memory_hub.get_working_state,
            session_id=session_id,
            workspace_cwd=workspace_cwd,
        )
        capsule = await asyncio.to_thread(
            rt.memory_hub.render_working_state_capsule,
            session_id=session_id,
            workspace_cwd=workspace_cwd,
        )
        return {
            "ok": True,
            "state": state,
            "capsule": capsule,
            "capsule_tokens_est": max(0, len(capsule) // 4),
        }

    @app.put("/v1/memory/state", dependencies=[Depends(require_auth)])
    async def memory_put_state(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            saved = await asyncio.to_thread(
                rt.memory_hub.upsert_working_state,
                session_id=str(payload.get("session_id") or ""),
                workspace_cwd=str(payload.get("workspace_cwd") or ""),
                goal=payload.get("goal"),
                current_step=payload.get("current_step"),
                next_step=payload.get("next_step"),
                decisions=payload.get("decisions"),
                files_touched=payload.get("files_touched"),
                open_blockers=payload.get("open_blockers"),
                last_engine=str(payload.get("last_engine") or "studio"),
                last_model=str(payload.get("last_model") or ""),
            )
            return {"ok": True, "state": saved}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/memory/facts", dependencies=[Depends(require_auth)])
    async def memory_list_or_recall_facts(
        query: str = Query(default=""),
        scope: str | None = Query(default=None),
        workspace_cwd: str = Query(default=""),
        session_id: str = Query(default=""),
        limit: int = Query(default=12, ge=1, le=50),
    ) -> dict[str, Any]:
        facts = await asyncio.to_thread(
            rt.memory_hub.recall_facts,
            query=query,
            scope=scope,
            workspace_cwd=workspace_cwd,
            session_id=session_id,
            limit=limit,
        )
        rt.flow_tracker.emit(
            source="user",
            via="mcp_memory",
            target="memory_facts",
            kind="read",
            action="rest_recall_facts",
            label=f"Tra cứu {len(facts)} fact",
            detail=query[:80] or "danh sách",
        )
        return {"ok": True, "facts": facts, "count": len(facts)}

    @app.post("/v1/memory/facts", dependencies=[Depends(require_auth)])
    async def memory_create_fact(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            author_eng = str(payload.get("author_engine") or "studio")
            saved = await asyncio.to_thread(
                rt.memory_hub.save_fact,
                topic=str(payload.get("topic") or "general"),
                fact=str(payload.get("fact") or ""),
                scope=str(payload.get("scope") or "workspace"),
                workspace_cwd=str(payload.get("workspace_cwd") or ""),
                session_id=str(payload.get("session_id") or ""),
                author_engine=author_eng,
                author_session_id=str(payload.get("author_session_id") or ""),
                confidence=float(payload.get("confidence", 1.0)),
                supersede_topic=bool(payload.get("supersede_topic", True)),
            )
            rt.flow_tracker.emit(
                source=resolve_engine_node(author_eng),
                via="mcp_memory",
                target="memory_facts",
                kind="write",
                engine=author_eng,
                action="rest_save_fact",
                label=f"Lưu fact: {saved.get('topic', 'general')}",
                detail=str(saved.get("fact") or "")[:90],
            )
            return {"ok": True, "fact": saved}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/memory/facts/{fact_id}", dependencies=[Depends(require_auth)])
    async def memory_delete_fact(fact_id: int) -> dict[str, Any]:
        deleted = await asyncio.to_thread(rt.memory_hub.delete_fact, fact_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy fact.")
        return {"ok": True, "deleted": fact_id}

    @app.post("/v1/mcp/memory", dependencies=[Depends(require_auth)])
    async def memory_mcp_rpc(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.memory_hub.handle_mcp_rpc, payload)

    # --- Central Second Brain (Obsidian Wiki + Cross-Agent & Multi-Device Sync) ---

    @app.post("/v1/mcp/second-brain", dependencies=[Depends(require_auth)])
    async def second_brain_mcp_rpc(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.second_brain.handle_mcp_rpc, payload)

    @app.get("/v1/second-brain/status", dependencies=[Depends(require_auth)])
    async def second_brain_status() -> dict[str, Any]:
        return await asyncio.to_thread(rt.second_brain.get_status)

    @app.get("/v1/second-brain/search", dependencies=[Depends(require_auth)])
    async def second_brain_search(
        q: str = Query(default=""),
        scope: str = Query(default=""),
        limit: int = Query(default=12, ge=1, le=50),
    ) -> dict[str, Any]:
        results = await asyncio.to_thread(rt.second_brain.search, q, limit=limit, scope=scope)
        return {"ok": True, "query": q, "scope": scope, "results": results}

    @app.get("/v1/second-brain/notes", dependencies=[Depends(require_auth)])
    async def second_brain_list_notes(
        kind: str = Query(default=""),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        notes = await asyncio.to_thread(rt.second_brain.list_notes, kind=kind, limit=limit)
        return {"ok": True, "notes": notes}

    @app.get("/v1/second-brain/notes/{note_path:path}", dependencies=[Depends(require_auth)])
    async def second_brain_read_note(note_path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.second_brain.read_note, note_path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/v1/second-brain/notes", dependencies=[Depends(require_auth)])
    async def second_brain_write_note(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rt.second_brain.write_note,
                str(payload.get("path") or ""),
                str(payload.get("content") or ""),
                title=str(payload.get("title") or ""),
                tags=payload.get("tags") if isinstance(payload.get("tags"), list) else None,
                project=str(payload.get("project") or ""),
                engine=str(payload.get("engine") or "studio"),
                machine_id=str(payload.get("machine_id") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/second-brain/raw", dependencies=[Depends(require_auth)])
    async def second_brain_capture_raw(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rt.second_brain.capture_raw,
                str(payload.get("title") or ""),
                str(payload.get("content") or ""),
                machine_id=str(payload.get("machine_id") or ""),
                engine=str(payload.get("engine") or "studio"),
                project=str(payload.get("project") or ""),
                workspace_cwd=str(payload.get("workspace_cwd") or ""),
                tags=payload.get("tags") if isinstance(payload.get("tags"), list) else None,
                source_id=str(payload.get("source_id") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/second-brain/graph", dependencies=[Depends(require_auth)])
    async def second_brain_graph(limit_nodes: int = Query(default=200, ge=10, le=1000)) -> dict[str, Any]:
        return await asyncio.to_thread(rt.second_brain.get_graph, limit_nodes=limit_nodes)

    @app.post("/v1/second-brain/compile", dependencies=[Depends(require_auth)])
    async def second_brain_compile(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        ingest_local = bool(body.get("ingest_local_memory", True))
        return await asyncio.to_thread(rt.second_brain.compile_wiki, ingest_local_memory=ingest_local)

    @app.post("/v1/second-brain/lint", dependencies=[Depends(require_auth)])
    async def second_brain_lint() -> dict[str, Any]:
        return await asyncio.to_thread(rt.second_brain.lint)

    def _local_sb_github_path() -> Path:
        return rt.config.state_dir / "second_brain_github.json"

    def _read_sb_github_cfg(principal: AuthPrincipal, *, include_token: bool = False) -> dict[str, Any]:
        if principal.kind == "user":
            return rt.auth_store.get_second_brain_github_config(
                principal.user_id,
                include_token=include_token,
            )
        p = _local_sb_github_path()
        raw: dict[str, Any] = {}
        if p.is_file():
            try:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    raw = parsed
            except Exception:
                raw = {}
        tok = str(raw.get("token") or "").strip()
        out = {
            "repo": str(raw.get("repo") or "").strip(),
            "branch": str(raw.get("branch") or "main").strip() or "main",
            "auto_sync": bool(raw.get("auto_sync", False)),
            "has_token": bool(tok),
            "token_masked": rt.auth_store._mask_token_preview(tok),
        }
        if include_token:
            out["token"] = tok
        return out

    @app.get("/v1/second-brain/github/status")
    async def second_brain_github_status(principal: AuthPrincipal = Depends(require_auth)) -> dict[str, Any]:
        cfg = _read_sb_github_cfg(principal, include_token=False)
        git_st = await asyncio.to_thread(rt.second_brain.get_github_status)
        return {"ok": True, "config": cfg, "status": git_st}

    @app.put("/v1/second-brain/github/config")
    async def second_brain_github_config(
        payload: dict[str, Any],
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        body = payload or {}
        repo = str(body["repo"]).strip() if "repo" in body and body["repo"] is not None else None
        branch = str(body["branch"]).strip() if "branch" in body and body["branch"] is not None else None
        token = str(body["token"]).strip() if "token" in body and body["token"] is not None else None
        clear_token = bool(body.get("clear_token", False))
        auto_sync = bool(body["auto_sync"]) if "auto_sync" in body else None
        if principal.kind == "user":
            cfg = rt.auth_store.set_second_brain_github_config(
                principal.user_id,
                repo=repo,
                branch=branch,
                token=token,
                auto_sync=auto_sync,
                clear_token=clear_token,
            )
        else:
            cur = _read_sb_github_cfg(principal, include_token=True)
            new_tok = "" if clear_token else (token if (token is not None and token) else cur.get("token", ""))
            doc = {
                "repo": repo if repo is not None else cur.get("repo", ""),
                "branch": (branch or "main") if branch is not None else cur.get("branch", "main"),
                "token": new_tok,
                "auto_sync": auto_sync if auto_sync is not None else cur.get("auto_sync", False),
            }
            p = _local_sb_github_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            with contextlib.suppress(OSError):
                os.chmod(p, 0o600)
            cfg = _read_sb_github_cfg(principal, include_token=False)
        git_st = await asyncio.to_thread(rt.second_brain.get_github_status)
        return {"ok": True, "config": cfg, "status": git_st}

    @app.post("/v1/second-brain/github/sync")
    async def second_brain_github_sync(
        payload: dict[str, Any] | None = None,
        principal: AuthPrincipal = Depends(require_auth),
    ) -> dict[str, Any]:
        body = payload or {}
        cfg = _read_sb_github_cfg(principal, include_token=True)
        repo = str(body.get("repo") or cfg.get("repo") or "").strip()
        branch = str(body.get("branch") or cfg.get("branch") or "main").strip() or "main"
        token = str(body.get("token") or cfg.get("token") or "").strip()
        mode = str(body.get("mode") or "sync").strip().lower()
        try:
            res = await asyncio.to_thread(
                rt.second_brain.sync_github,
                repo=repo,
                branch=branch,
                token=token,
                mode=mode,
                actor=principal.username,
            )
            git_st = await asyncio.to_thread(rt.second_brain.get_github_status)
            return {"ok": True, "result": res, "status": git_st}
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/second-brain/sync/push")
    async def second_brain_sync_push(
        payload: dict[str, Any],
        sync_caller: dict[str, Any] = Depends(require_sync_auth),
    ) -> dict[str, Any]:
        try:
            body = dict(payload or {})
            bound_mid = str(sync_caller.get("machine_id") or "").strip()
            if bound_mid:
                body["machine_id"] = bound_mid
                fixed_items = []
                for it in (body.get("items") or []):
                    if isinstance(it, dict):
                        ni = dict(it)
                        ni["source_machine"] = bound_mid
                        fixed_items.append(ni)
                body["items"] = fixed_items
            return await asyncio.to_thread(
                rt.second_brain.push_delta,
                body,
                auto_compile=bool(body.get("auto_compile", True)),
                owner_user_id=str(sync_caller.get("owner_user_id") or "__master__"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/second-brain/sync/pull")
    async def second_brain_sync_pull(
        since_cursor: int = Query(default=0, ge=0),
        machine_id: str = Query(default=""),
        exclude_machine: str = Query(default=""),
        limit: int = Query(default=200, ge=1, le=1000),
        sync_caller: dict[str, Any] = Depends(require_sync_auth),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            rt.second_brain.pull_delta,
            since_cursor=since_cursor,
            machine_id=machine_id,
            exclude_machine=exclude_machine,
            owner_user_id=str(sync_caller.get("owner_user_id") or "__master__"),
            limit=limit,
        )

    @app.post("/v1/second-brain/sync-now", dependencies=[Depends(require_auth)])
    async def second_brain_sync_now() -> dict[str, Any]:
        if rt.config.relay_hub_url:
            try:
                return await asyncio.to_thread(
                    rt.second_brain.sync_with_hub_blocking,
                    hub_url=rt.config.relay_hub_url,
                    hub_token=rt.config.relay_hub_token or rt.config.api_token,
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"Đồng bộ lên Hub thất bại: {exc}") from exc
        return await asyncio.to_thread(rt.second_brain.compile_wiki, ingest_local_memory=True)

    @app.post("/v1/second-brain/sync-mcp", dependencies=[Depends(require_auth)])
    async def second_brain_sync_mcp() -> dict[str, Any]:
        return await asyncio.to_thread(
            rt.second_brain.sync_mcp_to_all_agents,
            gateway_port=rt.config.port,
            api_token=rt.config.api_token,
            hermes_home=rt.config.hermes_home,
            dsh_home=rt.config.dsh_home,
        )

    # --- Token & Speed Telemetry APIs ---

    @app.get("/v1/sessions/{engine}/{session_id}/metrics", dependencies=[Depends(require_auth)])
    async def session_metrics(
        engine: EngineId,
        session_id: str,
        model: str | None = Query(default=None),
    ) -> dict[str, Any]:
        meta = rt.store.get_session(session_id) or {}
        eff_model = model or str(meta.get("model") or "")
        metrics = await asyncio.to_thread(
            rt.telemetry.get_session_metrics,
            session_id,
            model=eff_model,
            engine=engine,
        )
        return {"ok": True, "metrics": metrics}

    @app.get("/v1/telemetry/system", dependencies=[Depends(require_auth)])
    async def system_telemetry() -> dict[str, Any]:
        avg_tps = await asyncio.to_thread(rt.telemetry.get_system_avg_tps)
        return {"ok": True, "system_avg_tps": avg_tps}

    # --- Live Browser & Agent CDP Screencast APIs (HQ AI Studio Right Tab) ---

    @app.get("/v1/browser/status", dependencies=[Depends(require_auth)])
    async def browser_status() -> dict[str, Any]:
        return await rt.browser_bridge.get_status()

    @app.post("/v1/browser/navigate", dependencies=[Depends(require_auth)])
    async def browser_navigate(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await rt.browser_bridge.navigate(
                action=str(payload.get("action") or "goto"),
                url=str(payload.get("url") or ""),
                tab_id=payload.get("tab_id"),
                headless=bool(payload.get("headless", True)),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/v1/browser/input", dependencies=[Depends(require_auth)])
    async def browser_input(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await rt.browser_bridge.send_input(payload)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.websocket("/v1/ws/browser/screencast")
    async def ws_browser_screencast(websocket: WebSocket) -> None:
        token = websocket.query_params.get("token", "").strip()
        if not token:
            auth = websocket.headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
        if _resolve_principal(token) is None:
            await websocket.close(code=4401)
            return
        await websocket.accept()
        tab_id = websocket.query_params.get("tab_id") or None
        quality = int(websocket.query_params.get("quality") or 72)
        try:
            await rt.browser_bridge.stream_to_websocket(
                websocket,
                tab_id=tab_id,
                quality=quality,
            )
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    # --- Studio Vault APIs: Skills, Plugins, Skill->Plugin Compiler & GitHub Repos (#2, #3, #4, #5) ---

    @app.get("/v1/vault/skills", dependencies=[Depends(require_auth)])
    async def vault_list_skills() -> dict[str, Any]:
        skills = await asyncio.to_thread(rt.studio_vault.list_skills)
        return {"ok": True, "skills": skills, "count": len(skills)}

    @app.post("/v1/vault/skills", dependencies=[Depends(require_auth)])
    async def vault_save_skill(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rt.studio_vault.save_skill,
                slug=str(payload.get("slug") or payload.get("name") or ""),
                content=str(payload.get("content") or ""),
                name=str(payload.get("name") or ""),
                description=str(payload.get("description") or ""),
                assigned_agents=payload.get("assigned_agents"),
                script_name=str(payload.get("script_name") or ""),
                script_content=str(payload.get("script_content") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/v1/vault/skills/{slug}/agents", dependencies=[Depends(require_auth)])
    async def vault_set_skill_agents(slug: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            agents = payload.get("agents") if isinstance(payload.get("agents"), list) else []
            return await asyncio.to_thread(rt.studio_vault.set_skill_agents, slug, agents)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.post("/v1/vault/skills/{slug}/compile-plugin", dependencies=[Depends(require_auth)])
    async def vault_compile_skill_to_plugin(slug: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        try:
            return await asyncio.to_thread(
                rt.studio_vault.compile_skill_to_plugin,
                slug,
                plugin_id=str(body.get("plugin_id") or ""),
                assigned_agents=body.get("assigned_agents"),
                export_harness=bool(body.get("export_harness", True)),
            )
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.get("/v1/vault/plugins", dependencies=[Depends(require_auth)])
    async def vault_list_plugins() -> dict[str, Any]:
        plugins = await asyncio.to_thread(rt.studio_vault.list_plugins)
        return {"ok": True, "plugins": plugins, "count": len(plugins)}

    @app.post("/v1/vault/plugins", dependencies=[Depends(require_auth)])
    async def vault_save_plugin(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rt.studio_vault.save_plugin,
                plugin_id=str(payload.get("id") or payload.get("plugin_id") or payload.get("name") or ""),
                name=str(payload.get("name") or ""),
                description=str(payload.get("description") or ""),
                tools=payload.get("tools"),
                hooks=payload.get("hooks"),
                enabled=bool(payload.get("enabled", True)),
                derived_from_skill=str(payload.get("derived_from_skill") or ""),
                script_name=str(payload.get("script_name") or ""),
                script_content=str(payload.get("script_content") or ""),
                assigned_agents=payload.get("assigned_agents"),
                export_harness=bool(payload.get("export_harness", False)),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/v1/vault/plugins/{plugin_id}/agents", dependencies=[Depends(require_auth)])
    async def vault_set_plugin_agents(plugin_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            agents = payload.get("agents") if isinstance(payload.get("agents"), list) else []
            return await asyncio.to_thread(rt.studio_vault.set_plugin_agents, plugin_id, agents)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.get("/v1/vault/repos", dependencies=[Depends(require_auth)])
    async def vault_list_repos(
        category: str | None = Query(default=None),
        agent_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        repos = await asyncio.to_thread(rt.studio_vault.list_repos, category=category, agent_id=agent_id)
        return {"ok": True, "repos": repos, "categories": list(REPO_CATEGORIES), "count": len(repos)}

    @app.post("/v1/vault/repos", dependencies=[Depends(require_auth)])
    async def vault_add_repo(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rt.studio_vault.add_github_repo,
                url=str(payload.get("url") or ""),
                category=str(payload.get("category") or ""),
                assigned_agents=payload.get("assigned_agents"),
                local_source_path=payload.get("local_source_path"),
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/vault/repos/autoscan", dependencies=[Depends(require_auth)])
    async def vault_get_autoscan() -> dict[str, Any]:
        return {"ok": True, **(await asyncio.to_thread(rt.studio_vault.get_autoscan_config))}

    @app.put("/v1/vault/repos/autoscan", dependencies=[Depends(require_auth)])
    async def vault_save_autoscan(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(
            rt.studio_vault.save_autoscan_config,
            enabled=payload.get("enabled"),
            interval_hours=payload.get("interval_hours"),
            categories=payload.get("categories") if isinstance(payload.get("categories"), list) else None,
            min_stars=payload.get("min_stars"),
            max_size_mb=payload.get("max_size_mb"),
            max_new_per_scan=payload.get("max_new_per_scan"),
            max_total_repos=payload.get("max_total_repos"),
            assigned_agents=payload.get("assigned_agents") if isinstance(payload.get("assigned_agents"), list) else None,
        )
        return {"ok": True, **res}

    @app.post("/v1/vault/repos/discover", dependencies=[Depends(require_auth)])
    async def vault_discover_repos(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        items = await asyncio.to_thread(
            rt.studio_vault.discover_github_repos,
            categories=body.get("categories") if isinstance(body.get("categories"), list) else None,
            min_stars=body.get("min_stars"),
            max_size_mb=body.get("max_size_mb"),
            limit=int(body.get("limit") or 20),
            custom_query=str(body.get("query") or ""),
        )
        return {"ok": True, "candidates": items, "count": len(items)}

    @app.post("/v1/vault/repos/autoscan/run", dependencies=[Depends(require_auth)])
    async def vault_run_autoscan(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        res = await asyncio.to_thread(
            rt.studio_vault.run_auto_scan,
            categories=body.get("categories") if isinstance(body.get("categories"), list) else None,
            max_new=body.get("max_new"),
            assigned_agents=body.get("assigned_agents") if isinstance(body.get("assigned_agents"), list) else None,
            custom_query=str(body.get("query") or ""),
            mode="manual",
        )
        if res.get("added_count", 0) > 0:
            rt.broadcast_global("vault.repos_updated", {"reason": "manual_autoscan", "added_count": res["added_count"]})
        return res

    @app.put("/v1/vault/repos/{slug}/agents", dependencies=[Depends(require_auth)])
    async def vault_set_repo_agents(slug: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            agents = payload.get("agents") if isinstance(payload.get("agents"), list) else []
            return await asyncio.to_thread(rt.studio_vault.set_repo_agents, slug, agents)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.get("/v1/vault/repos/{slug}/search", dependencies=[Depends(require_auth)])
    async def vault_search_repo(slug: str, query: str = Query(default=""), limit: int = Query(default=8, ge=1, le=30)) -> dict[str, Any]:
        hits = await asyncio.to_thread(rt.studio_vault.search_repo, slug, query, limit)
        rt.flow_tracker.emit(
            source="gateway",
            via="mcp_vault",
            target="vault_repos",
            kind="read",
            action="rest_repo_search",
            label=f"Tìm repo: {slug}",
            detail=f"'{query[:60]}' → {len(hits)} kết quả",
        )
        return {"ok": True, "hits": hits}

    @app.delete("/v1/vault/repos/{slug}", dependencies=[Depends(require_auth)])
    async def vault_delete_repo(slug: str) -> dict[str, Any]:
        deleted = await asyncio.to_thread(rt.studio_vault.delete_repo, slug)
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy repo.")
        return {"ok": True, "deleted": slug}

    @app.get("/v1/vault/settings", dependencies=[Depends(require_auth)])
    async def vault_get_settings() -> dict[str, Any]:
        return {"ok": True, **(await asyncio.to_thread(rt.studio_vault.get_vault_settings))}

    @app.put("/v1/vault/settings", dependencies=[Depends(require_auth)])
    async def vault_put_settings(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(
            rt.studio_vault.set_vault_settings,
            auto_compile_skills_to_plugins=payload.get("auto_compile_skills_to_plugins"),
        )
        return {"ok": True, **res}

    @app.post("/v1/vault/skills/auto-compile-all", dependencies=[Depends(require_auth)])
    async def vault_auto_compile_all(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        return await asyncio.to_thread(
            rt.studio_vault.sync_auto_compile_skills,
            force=bool(body.get("force", False)),
        )

    @app.get("/v1/vault/sync/pull")
    async def vault_sync_pull(
        since_cursor: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=1000),
        sync_caller: dict[str, Any] = Depends(require_sync_auth),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            rt.studio_vault.pull_sync_delta,
            owner_user_id=str(sync_caller.get("owner_user_id") or "__master__"),
            since_cursor=since_cursor,
            limit=limit,
        )

    @app.post("/v1/vault/sync/push")
    async def vault_sync_push(
        payload: dict[str, Any],
        sync_caller: dict[str, Any] = Depends(require_sync_auth),
    ) -> dict[str, Any]:
        body = payload or {}
        items = body.get("items") if isinstance(body.get("items"), list) else []
        owner_uid = str(sync_caller.get("owner_user_id") or "__master__")
        res = await asyncio.to_thread(
            rt.studio_vault.push_sync_delta,
            owner_user_id=owner_uid,
            items=items,
            apply_local=bool(body.get("apply_local", True)),
            clone_repos=bool(body.get("clone_repos", False)),
        )
        if res.get("accepted", 0) > 0:
            rt.broadcast_global(
                "vault.updated",
                {"user_id": owner_uid, "accepted": res["accepted"]},
            )
        return res

    @app.post("/v1/vault/sync-mcp", dependencies=[Depends(require_auth)])
    async def vault_sync_mcp_all() -> dict[str, Any]:
        return await asyncio.to_thread(
            rt.studio_vault.sync_vault_mcp_to_all_agents,
            gateway_port=rt.config.port,
            api_token=rt.config.api_token,
            hermes_home=rt.config.hermes_home,
            dsh_home=rt.config.dsh_home,
        )

    @app.get("/v1/vault/recommend", dependencies=[Depends(require_auth)])
    async def vault_recommend_capabilities(
        q: str = "",
        agent_id: str | None = None,
        max_repos: int = 3,
        max_plugins: int = 3,
        max_skills: int = 3,
    ) -> dict[str, Any]:
        rec = await asyncio.to_thread(
            rt.studio_vault.recommend_capabilities_for_prompt,
            q,
            agent_id=agent_id,
            max_repos=max(1, min(10, int(max_repos))),
            max_plugins=max(1, min(10, int(max_plugins))),
            max_skills=max(1, min(10, int(max_skills))),
        )
        return {"ok": True, **rec}

    @app.post("/v1/mcp/vault", dependencies=[Depends(require_auth)])
    async def vault_mcp_rpc(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.studio_vault.handle_mcp_rpc, payload)

    # --- AI-OS PRO Unified Engine (SSOT `hq-agent --aios rpc` + Upgradeable Policies) ---

    @app.post("/v1/mcp/aios", dependencies=[Depends(require_auth)])
    async def aios_mcp_rpc(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.handle_mcp_rpc, payload)

    @app.post("/v1/mcp/corel", dependencies=[Depends(require_auth)])
    async def corel_mcp_rpc(payload: dict[str, Any]) -> dict[str, Any]:
        return await rt.corel.handle_mcp_rpc_async(payload)

    @app.post("/v1/aios/sync-mcp", dependencies=[Depends(require_auth)])
    async def aios_sync_mcp_all() -> dict[str, Any]:
        return await asyncio.to_thread(
            rt.aios_hub.sync_aios_mcp_to_all_agents,
            gateway_port=rt.config.port,
            api_token=rt.config.api_token,
            hermes_home=rt.config.hermes_home,
            dsh_home=rt.config.dsh_home,
        )

    @app.get("/v1/aios/health", dependencies=[Depends(require_auth)])
    async def aios_health() -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "doctor")

    @app.get("/v1/aios/roles", dependencies=[Depends(require_auth)])
    async def aios_roles(project_id: str = Query(default=""), group_id: str = Query(default="")) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "roles", {"project_id": project_id, "group_id": group_id})

    @app.get("/v1/aios/policies/presets", dependencies=[Depends(require_auth)])
    async def aios_policy_presets() -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "policy_presets")

    @app.get("/v1/aios/policies/effective", dependencies=[Depends(require_auth)])
    async def aios_policy_effective(project_id: str = Query(default=""), group_id: str = Query(default="")) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.get_effective_policy, project_id=project_id, group_id=group_id)

    @app.get("/v1/aios/policies", dependencies=[Depends(require_auth)])
    async def aios_policy_list(scope: str = Query(default=""), scope_id: str = Query(default="")) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "policy_list", {"scope": scope, "scope_id": scope_id})

    @app.post("/v1/aios/policies", dependencies=[Depends(require_auth)])
    async def aios_policy_save(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "policy_save", payload)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể lưu policy."))
        return res

    @app.post("/v1/aios/policies/{policy_id}/activate", dependencies=[Depends(require_auth)])
    async def aios_policy_activate(policy_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = dict(payload or {})
        body["policy_id"] = policy_id
        res = await asyncio.to_thread(rt.aios_hub.call, "policy_activate", body)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể kích hoạt policy."))
        return res

    @app.post("/v1/aios/policies/rollback", dependencies=[Depends(require_auth)])
    async def aios_policy_rollback(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "policy_rollback", payload)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể rollback policy."))
        return res

    @app.get("/v1/aios/policies/export", dependencies=[Depends(require_auth)])
    async def aios_policy_export(project_id: str = Query(default=""), group_id: str = Query(default="")) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "policy_export", {"project_id": project_id, "group_id": group_id})

    @app.post("/v1/aios/policies/import", dependencies=[Depends(require_auth)])
    async def aios_policy_import(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "policy_import", payload)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể nhập policy."))
        return res

    @app.get("/v1/aios/tasks", dependencies=[Depends(require_auth)])
    async def aios_list_tasks(project_id: str = Query(default="")) -> dict[str, Any]:
        params = {"project_id": project_id} if project_id else {}
        return await asyncio.to_thread(rt.aios_hub.call, "list_tasks", params)

    @app.post("/v1/aios/tasks", dependencies=[Depends(require_auth)])
    async def aios_create_task(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "create_task", payload)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể tạo task."))
        return res

    @app.post("/v1/aios/tasks/recover", dependencies=[Depends(require_auth)])
    async def aios_recover_tasks() -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "recover_tasks")

    @app.get("/v1/aios/tasks/{task_id}", dependencies=[Depends(require_auth)])
    async def aios_get_task(task_id: str) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "get_task", {"task_id": task_id})
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "Không tìm thấy task."))
        return res

    @app.post("/v1/aios/tasks/{task_id}/transition", dependencies=[Depends(require_auth)])
    async def aios_transition_task(task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {**payload, "task_id": task_id}
        res = await asyncio.to_thread(rt.aios_hub.call, "transition_task", body)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Chuyển trạng thái bị từ chối."))
        return res

    @app.get("/v1/aios/tasks/{task_id}/evidence", dependencies=[Depends(require_auth)])
    async def aios_list_evidence(task_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "list_evidence", {"task_id": task_id})

    @app.post("/v1/aios/tasks/{task_id}/evidence", dependencies=[Depends(require_auth)])
    async def aios_record_evidence(task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {**payload, "task_id": task_id}
        res = await asyncio.to_thread(rt.aios_hub.call, "record_evidence", body)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể ghi evidence."))
        return res

    @app.post("/v1/aios/tasks/{task_id}/qc", dependencies=[Depends(require_auth)])
    async def aios_evaluate_qc(task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {**(payload or {}), "task_id": task_id}
        return await asyncio.to_thread(rt.aios_hub.call, "qc_evaluate", body)

    @app.get("/v1/aios/tasks/{task_id}/qc", dependencies=[Depends(require_auth)])
    async def aios_show_qc(task_id: str) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "qc_show", {"task_id": task_id})
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "Chưa có báo cáo QC."))
        return res

    @app.get("/v1/aios/tasks/{task_id}/budget", dependencies=[Depends(require_auth)])
    async def aios_check_budget(task_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "budget_check", {"task_id": task_id})

    @app.post("/v1/aios/scope-check", dependencies=[Depends(require_auth)])
    async def aios_scope_check(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "scope_check", payload)

    @app.get("/v1/aios/events", dependencies=[Depends(require_auth)])
    async def aios_list_events(task_id: str = Query(default="")) -> dict[str, Any]:
        params = {"task_id": task_id} if task_id else {}
        return await asyncio.to_thread(rt.aios_hub.call, "list_events", params)

    @app.get("/v1/aios/dlq", dependencies=[Depends(require_auth)])
    async def aios_list_dlq() -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "list_dlq")

    @app.get("/v1/aios/usage", dependencies=[Depends(require_auth)])
    async def aios_usage_report(
        project_id: str = Query(default=""),
        days: int = Query(default=7, ge=1, le=365),
        format: str = Query(default="json"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            rt.aios_hub.call,
            "usage_report",
            {"project_id": project_id, "days": days, "format": format},
        )

    @app.get("/v1/aios/errors", dependencies=[Depends(require_auth)])
    async def aios_list_errors() -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "list_errors")

    @app.post("/v1/aios/errors", dependencies=[Depends(require_auth)])
    async def aios_log_error(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "log_error", payload)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể ghi lỗi."))
        return res

    @app.get("/v1/aios/proposals", dependencies=[Depends(require_auth)])
    async def aios_list_proposals() -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "list_proposals")

    @app.post("/v1/aios/proposals", dependencies=[Depends(require_auth)])
    async def aios_propose_skill(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "propose_skill", payload)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Không thể tạo proposal."))
        return res

    @app.post("/v1/aios/proposals/{proposal_id}/test", dependencies=[Depends(require_auth)])
    async def aios_test_proposal(proposal_id: str) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "test_proposal", {"proposal_id": proposal_id})
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Kiểm thử proposal thất bại."))
        return res

    @app.post("/v1/aios/proposals/{proposal_id}/approve", dependencies=[Depends(require_auth)])
    async def aios_approve_proposal(proposal_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {**(payload or {}), "proposal_id": proposal_id}
        res = await asyncio.to_thread(rt.aios_hub.call, "approve_proposal", body)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Phê duyệt proposal thất bại."))
        return res

    @app.post("/v1/aios/backups", dependencies=[Depends(require_auth)])
    async def aios_create_backup() -> dict[str, Any]:
        return await asyncio.to_thread(rt.aios_hub.call, "backup_create")

    @app.post("/v1/aios/backups/verify", dependencies=[Depends(require_auth)])
    async def aios_verify_backup(payload: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(rt.aios_hub.call, "backup_verify", payload)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Backup không hợp lệ."))
        return res

    # --- Agent Roster (Auto-Discover + Custom Job Agents) & Multi-Agent Groups (#7, #8) ---

    @app.get("/v1/studio/agents", dependencies=[Depends(require_auth)])
    async def studio_list_agents(include_remote: bool = Query(default=True)) -> dict[str, Any]:
        agents = await asyncio.to_thread(rt.agent_roster.list_agents)
        if include_remote:
            remote_agents = await asyncio.to_thread(rt.agent_roster.list_remote_agents, rt)
            agents = [*agents, *remote_agents]
        return {"ok": True, "agents": agents, "count": len(agents)}

    @app.get("/v1/studio/agents/health", dependencies=[Depends(require_auth)])
    async def studio_agents_health(force: bool = Query(default=False)) -> dict[str, Any]:
        health = await rt.agent_roster.get_agents_health(rt, force=force)
        return {"ok": True, "health": health, "count": len(health)}

    @app.post("/v1/studio/agents", dependencies=[Depends(require_auth)])
    async def studio_create_agent(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.agent_roster.create_custom_agent, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/studio/agents/{slug}", dependencies=[Depends(require_auth)])
    async def studio_delete_agent(slug: str) -> dict[str, Any]:
        deleted = await asyncio.to_thread(rt.agent_roster.delete_custom_agent, slug)
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy Custom Agent.")
        return {"ok": True, "deleted": slug}

    @app.get("/v1/studio/agent-groups", dependencies=[Depends(require_auth)])
    async def studio_list_agent_groups() -> dict[str, Any]:
        groups = await asyncio.to_thread(rt.agent_roster.list_groups)
        return {"ok": True, "groups": groups, "count": len(groups)}

    @app.post("/v1/studio/agent-groups", dependencies=[Depends(require_auth)])
    async def studio_save_agent_group(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.agent_roster.create_or_update_group, payload, rt=rt)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/studio/agent-groups/import-room/{room_id}", dependencies=[Depends(require_auth)])
    async def studio_import_legacy_group_room(room_id: str) -> dict[str, Any]:
        try:
            res = await asyncio.to_thread(rt.agent_roster.import_legacy_group_room, rt, room_id)
            rt.broadcast_global("agent_group.updated", {"group_id": res["group"]["group_id"], "reason": "imported"})
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/studio/agent-groups/{group_id}", dependencies=[Depends(require_auth)])
    async def studio_get_agent_group(group_id: str) -> dict[str, Any]:
        g = await asyncio.to_thread(rt.agent_roster.get_group, group_id)
        if not g:
            raise HTTPException(status_code=404, detail="Không tìm thấy nhóm Agent.")
        health = await rt.agent_roster.get_agents_health(rt, force=False)
        for m in g.get("members") or []:
            aid = str(m.get("agent_id") or "")
            if aid in health:
                m["health"] = health[aid]
        return {"ok": True, "group": g}

    @app.post("/v1/studio/agent-groups/{group_id}/messages", dependencies=[Depends(require_auth)])
    async def studio_send_agent_group_message(group_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            rt.flow_tracker.emit(
                source="user",
                via="gateway",
                target="groups",
                kind="run",
                engine="groups",
                action="group_message",
                label="Điều phối Nhóm AI",
                detail=str(payload.get("text") or "")[:90],
            )
            return await rt.agent_roster.dispatch_group_message(
                rt,
                group_id,
                text=str(payload.get("text") or ""),
                sender_name=str(payload.get("sender_name") or "Bạn"),
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.post("/v1/studio/agent-groups/{group_id}/stop", dependencies=[Depends(require_auth)])
    async def studio_stop_agent_group(group_id: str) -> dict[str, Any]:
        stopped = await rt.agent_roster.stop_group(rt, group_id)
        return {"ok": True, "stopped": stopped, "group_id": group_id}

    @app.post("/v1/studio/agent-groups/{group_id}/plan/approve", dependencies=[Depends(require_auth)])
    async def studio_approve_agent_group_plan(
        group_id: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            body = payload or {}
            raw_assignments = body.get("assignments")
            return await rt.agent_roster.approve_pending_plan(
                rt,
                group_id,
                modified_assignments=raw_assignments if isinstance(raw_assignments, list) else None,
                sender_name=str(body.get("sender_name") or "Bạn"),
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.post("/v1/studio/agent-groups/{group_id}/plan/reject", dependencies=[Depends(require_auth)])
    async def studio_reject_agent_group_plan(
        group_id: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            body = payload or {}
            return await asyncio.to_thread(
                rt.agent_roster.reject_pending_plan,
                rt,
                group_id,
                reason=str(body.get("reason") or ""),
                sender_name=str(body.get("sender_name") or "Bạn"),
            )
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.post("/v1/studio/agent-groups/{group_id}/retry/{agent_id}", dependencies=[Depends(require_auth)])
    async def studio_retry_agent_group_member(
        group_id: str,
        agent_id: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            return await rt.agent_roster.retry_member(
                rt,
                group_id,
                agent_id,
                prompt=str((payload or {}).get("prompt") or ""),
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404 if isinstance(exc, KeyError) else 400, detail=str(exc)) from exc

    @app.get("/v1/studio/agent-groups/{group_id}/logs/{agent_id}", dependencies=[Depends(require_auth)])
    async def studio_agent_group_member_logs(group_id: str, agent_id: str) -> dict[str, Any]:
        logs = await asyncio.to_thread(rt.agent_roster.get_member_logs, rt, group_id, agent_id)
        return {"ok": True, "group_id": group_id, "agent_id": agent_id, **logs}

    @app.delete("/v1/studio/agent-groups/{group_id}", dependencies=[Depends(require_auth)])
    async def studio_delete_agent_group(group_id: str) -> dict[str, Any]:
        await rt.agent_roster.stop_group(rt, group_id)
        deleted = await asyncio.to_thread(rt.agent_roster.delete_group, group_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy nhóm Agent.")
        return {"ok": True, "deleted": group_id}

    # --- Unified Connections & Routines (Hermes + HQ Agent) (#9) ---

    @app.get("/v1/studio/connections", dependencies=[Depends(require_auth)])
    async def studio_list_connections() -> dict[str, Any]:
        items = await asyncio.to_thread(rt.studio_ops.list_connections)
        return {"ok": True, "connections": items, "count": len(items)}

    @app.post("/v1/studio/connections", dependencies=[Depends(require_auth)])
    async def studio_save_connection(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.studio_ops.save_connection, payload)

    @app.get("/v1/studio/routines", dependencies=[Depends(require_auth)])
    async def studio_list_routines() -> dict[str, Any]:
        items = await asyncio.to_thread(rt.studio_ops.list_routines)
        return {"ok": True, "routines": items, "count": len(items)}

    @app.post("/v1/studio/routines", dependencies=[Depends(require_auth)])
    async def studio_save_routine(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.studio_ops.save_routine, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/studio/routines/{routine_id}", dependencies=[Depends(require_auth)])
    async def studio_delete_routine(routine_id: str, source: str = Query(default="hq")) -> dict[str, Any]:
        deleted = await asyncio.to_thread(rt.studio_ops.delete_routine, routine_id, source=source)
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy Routine.")
        return {"ok": True, "deleted": routine_id}

    # --- Freefall Voice & Screen Controller (On-Demand 0 MB Idle) ---

    @app.get("/v1/studio/freefall/status", dependencies=[Depends(require_auth)])
    async def studio_freefall_status(refresh: bool = Query(default=True)) -> dict[str, Any]:
        return await rt.freefall.get_status(refresh_tasks=refresh)

    @app.post("/v1/studio/freefall/observe", dependencies=[Depends(require_auth)])
    async def studio_freefall_observe() -> dict[str, Any]:
        try:
            return await rt.freefall.observe()
        except FreefallBridgeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/v1/studio/freefall/mode", dependencies=[Depends(require_auth)])
    async def studio_freefall_mode(payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("mode") or "").strip()
        try:
            return await rt.freefall.set_mode(mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FreefallBridgeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/v1/studio/freefall/run", dependencies=[Depends(require_auth)])
    async def studio_freefall_run(payload: dict[str, Any]) -> dict[str, Any]:
        raw_lines = payload.get("lines")
        lines = [str(x) for x in raw_lines] if isinstance(raw_lines, list) else None
        try:
            return await rt.freefall.run_task(
                text=str(payload.get("text") or ""),
                lines=lines,
                mode=payload.get("mode"),
                provider=payload.get("provider"),
                decider=payload.get("decider"),
                replace_active=bool(payload.get("replace_active", False)),
                from_voice=bool(payload.get("from_voice", False)),
                engine=payload.get("engine"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FreefallBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FreefallBridgeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/v1/studio/freefall/stop", dependencies=[Depends(require_auth)])
    async def studio_freefall_stop(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        force = bool((payload or {}).get("force", False))
        return await rt.freefall.stop(force=force)

    @app.post("/v1/studio/freefall/doctor", dependencies=[Depends(require_auth)])
    async def studio_freefall_doctor() -> dict[str, Any]:
        return await rt.freefall.run_doctor()

    @app.get("/v1/studio/freefall/config", dependencies=[Depends(require_auth)])
    async def studio_freefall_get_config() -> dict[str, Any]:
        return await asyncio.to_thread(rt.freefall.get_config)

    @app.put("/v1/studio/freefall/config", dependencies=[Depends(require_auth)])
    async def studio_freefall_save_config(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.freefall.save_config, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/studio/freefall/models", dependencies=[Depends(require_auth)])
    async def studio_freefall_models(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        return await asyncio.to_thread(
            rt.freefall.list_provider_models,
            base_url=str(body.get("base_url") or ""),
            hq_provider_id=str(body.get("hq_provider_id") or ""),
            api_key=str(body.get("api_key") or ""),
        )

    @app.post("/v1/studio/freefall/test-provider", dependencies=[Depends(require_auth)])
    async def studio_freefall_test_provider(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return await rt.freefall.test_provider(payload or {})

    @app.get("/v1/studio/freefall/memory", dependencies=[Depends(require_auth)])
    async def studio_freefall_get_memory() -> dict[str, Any]:
        return await asyncio.to_thread(rt.freefall.get_memory)

    @app.post("/v1/studio/freefall/memory/app-note", dependencies=[Depends(require_auth)])
    async def studio_freefall_add_app_note(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                rt.freefall.add_app_note,
                str(payload.get("app") or ""),
                str(payload.get("note") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/studio/freefall/memory/app-note", dependencies=[Depends(require_auth)])
    async def studio_freefall_delete_app_note(
        app_name: str = Query(..., alias="app"),
        index: int = Query(default=0),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(rt.freefall.delete_app_note, app_name, index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/studio/freefall/memory/episode/{episode_id}", dependencies=[Depends(require_auth)])
    async def studio_freefall_delete_episode(episode_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(rt.freefall.delete_episode, episode_id)

    @app.post("/v1/studio/freefall/memory/clear", dependencies=[Depends(require_auth)])
    async def studio_freefall_clear_memory(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        return await asyncio.to_thread(
            rt.freefall.clear_memory,
            include_app_notes=bool(body.get("include_app_notes", False)),
        )

    @app.post("/v1/studio/omni/run", dependencies=[Depends(require_auth)])
    async def studio_omni_run(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await rt.freefall.run_task(
                text=str(payload.get("text") or ""),
                mode=payload.get("mode"),
                provider=payload.get("provider"),
                decider=payload.get("decider"),
                replace_active=bool(payload.get("replace_active", False)),
                from_voice=bool(payload.get("from_voice", False)),
                engine=str(payload.get("engine") or "omni"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FreefallBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FreefallBridgeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/v1/studio/omni/download", dependencies=[Depends(require_auth)])
    async def studio_omni_download(file: str = Query(...)) -> FileResponse:
        try:
            target = rt.freefall.omni.resolve_safe_report_path(file)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(path=str(target), filename=target.name)

    # --- CorelDRAW Dual-Engine Studio (COM Vector + SVG Import + Freefall Visual Control) ---

    @app.get("/v1/studio/corel/status", dependencies=[Depends(require_auth)])
    async def studio_corel_status(machine: str = Query(default="")) -> dict[str, Any]:
        return await asyncio.to_thread(rt.corel.status, machine=machine or None)

    @app.post("/v1/studio/corel/fonts", dependencies=[Depends(require_auth)])
    async def studio_corel_fonts(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        return await asyncio.to_thread(
            rt.corel.list_fonts,
            query=str(body.get("query") or ""),
            machine=body.get("machine"),
        )

    @app.post("/v1/studio/corel/inspect", dependencies=[Depends(require_auth)])
    async def studio_corel_inspect(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        return await asyncio.to_thread(
            rt.corel.inspect_doc,
            machine=body.get("machine"),
            max_shapes=int(body.get("max_shapes") or 40),
        )

    @app.post("/v1/studio/corel/create-design", dependencies=[Depends(require_auth)])
    async def studio_corel_create_design(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.corel.create_design, payload)

    @app.post("/v1/studio/corel/import-html", dependencies=[Depends(require_auth)])
    async def studio_corel_import_html(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.corel.import_html_design, payload)

    @app.post("/v1/studio/corel/import-svg", dependencies=[Depends(require_auth)])
    async def studio_corel_import_svg(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.corel.import_svg, payload)

    @app.post("/v1/studio/corel/export", dependencies=[Depends(require_auth)])
    async def studio_corel_export(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(rt.corel.export_active, payload or {})

    @app.post("/v1/studio/corel/freefall-control", dependencies=[Depends(require_auth)])
    async def studio_corel_freefall_control(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return await rt.corel.freefall_control(payload or {})

    @app.post("/v1/studio/corel/sync-mcp", dependencies=[Depends(require_auth)])
    async def studio_corel_sync_mcp() -> dict[str, Any]:
        return await asyncio.to_thread(
            rt.corel.sync_corel_mcp_to_all_agents,
            gateway_port=rt.config.port,
            api_token=rt.config.api_token,
            hermes_home=rt.config.hermes_home,
            dsh_home=rt.config.dsh_home,
        )

    # --- Smart Object-to-Vector Extraction Studio (Shared across HQ Agent & All Agents) ---

    @app.get("/v1/studio/vector/status", dependencies=[Depends(require_auth)])
    async def studio_vector_status() -> dict[str, Any]:
        return await asyncio.to_thread(rt.vector.status)

    @app.post("/v1/studio/vector/detect", dependencies=[Depends(require_auth)])
    async def studio_vector_detect(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.vector.detect_objects, payload)

    @app.post("/v1/studio/vector/extract", dependencies=[Depends(require_auth)])
    async def studio_vector_extract(payload: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(rt.vector.extract_object_vector, payload)

    # --- Live Project Flow Diagram Snapshot ---

    @app.get("/v1/studio/flow/snapshot", dependencies=[Depends(require_auth)])
    async def studio_flow_snapshot() -> dict[str, Any]:
        sessions = await asyncio.to_thread(rt.store.list_sessions, limit=200)
        running_engines: dict[str, int] = {}
        active_sessions = 0
        for s in sessions:
            if str(s.get("status") or "") == "running":
                active_sessions += 1
                eng = resolve_engine_node(str(s.get("engine") or ""))
                running_engines[eng] = running_engines.get(eng, 0) + 1
        try:
            groups = await asyncio.to_thread(rt.fleet_store.list_group_rooms, include_all=True)
            running_groups = sum(1 for g in groups if str(g.get("status") or "") == "running")
            if running_groups:
                running_engines["groups"] = running_groups
        except Exception:
            pass
        avg_tps = await asyncio.to_thread(rt.telemetry.get_system_avg_tps)
        return await asyncio.to_thread(
            rt.flow_tracker.build_snapshot,
            state_dir=rt.config.state_dir,
            studio_vault=rt.studio_vault,
            studio_ops=rt.studio_ops,
            memory_hub=rt.memory_hub,
            active_sessions_count=active_sessions,
            active_engines=running_engines,
            system_avg_tps=avg_tps,
        )

    return app


app = create_app()
