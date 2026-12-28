from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# 4-column operational topology matching the real HQ AI Studio runtime.
FLOW_NODES: list[dict[str, Any]] = [
    # Column 0: Inputs & Triggers
    {"id": "user", "col": 0, "row": 0, "group": "input", "label": "Desktop / iOS", "subtitle": "Phiên chat & thao tác", "nav_target": "threads"},
    {"id": "schedules", "col": 0, "row": 1, "group": "input", "label": "Lịch trình", "subtitle": "Hermes Cron & HQ Scheduler", "nav_target": "schedules"},
    {"id": "connections", "col": 0, "row": 2, "group": "input", "label": "Kết nối ngoài", "subtitle": "Telegram · Discord · GitHub", "nav_target": "links"},
    # Column 1: Agent Engines & Multi-Agent Groups
    {"id": "hq", "col": 1, "row": 0, "group": "agent", "label": "HQ Agent", "subtitle": "Native Engine", "nav_target": "threads"},
    {"id": "hermes", "col": 1, "row": 1, "group": "agent", "label": "Hermes", "subtitle": "CLI & Cron Agent", "nav_target": "threads"},
    {"id": "harness", "col": 1, "row": 2, "group": "agent", "label": "Harness", "subtitle": "DeepSeek / Claude CLI", "nav_target": "threads"},
    {"id": "antigravity", "col": 1, "row": 3, "group": "agent", "label": "Antigravity", "subtitle": "IDE & ACP Agent", "nav_target": "threads"},
    {"id": "groups", "col": 1, "row": 4, "group": "agent", "label": "Nhóm AI", "subtitle": "Multi-Agent / War Room", "nav_target": "groups"},
    # Column 2: Gateway & MCP Bridges
    {"id": "gateway", "col": 2, "row": 0, "group": "bridge", "label": "Agent Gateway", "subtitle": "FastAPI :8765 · /ws/events", "nav_target": "settings"},
    {"id": "mcp_memory", "col": 2, "row": 1, "group": "bridge", "label": "Memory MCP", "subtitle": "/v1/mcp/memory", "nav_target": "studio"},
    {"id": "mcp_vault", "col": 2, "row": 2, "group": "bridge", "label": "Vault MCP", "subtitle": "/v1/mcp/vault", "nav_target": "studio"},
    {"id": "mcp_aios", "col": 2, "row": 3, "group": "bridge", "label": "AI-OS PRO MCP", "subtitle": "/v1/mcp/aios", "nav_target": "aios"},
    # Column 3: Data Stores & Observability
    {"id": "memory_state", "col": 3, "row": 0, "group": "store", "label": "Working State", "subtitle": "Episodes & trạng thái phiên", "nav_target": "threads"},
    {"id": "memory_facts", "col": 3, "row": 1, "group": "store", "label": "Shared Facts", "subtitle": "FTS5 + sqlite-vec", "nav_target": "studio"},
    {"id": "vault_skills", "col": 3, "row": 2, "group": "store", "label": "Skills & Plugins", "subtitle": "Kho biên dịch dùng chung", "nav_target": "studio"},
    {"id": "vault_repos", "col": 3, "row": 3, "group": "store", "label": "Kho Repo", "subtitle": "GitHub FTS5 local index", "nav_target": "studio"},
    {"id": "aios_store", "col": 3, "row": 4, "group": "store", "label": "AI-OS PRO Store", "subtitle": "Policy · Tasks · QC · EVD", "nav_target": "aios"},
    {"id": "telemetry", "col": 3, "row": 5, "group": "store", "label": "Telemetry", "subtitle": "Token & tốc độ tok/s", "nav_target": "threads"},
]

FLOW_EDGES: list[dict[str, Any]] = [
    # Inputs -> Gateway / Agents
    {"id": "user->gateway", "source": "user", "target": "gateway", "category": "run"},
    {"id": "schedules->gateway", "source": "schedules", "target": "gateway", "category": "run"},
    {"id": "connections->gateway", "source": "connections", "target": "gateway", "category": "sync"},
    {"id": "connections->vault_repos", "source": "connections", "target": "vault_repos", "category": "sync"},
    # Gateway <-> Agents & Groups
    {"id": "gateway->hq", "source": "gateway", "target": "hq", "category": "run"},
    {"id": "gateway->hermes", "source": "gateway", "target": "hermes", "category": "run"},
    {"id": "gateway->harness", "source": "gateway", "target": "harness", "category": "run"},
    {"id": "gateway->antigravity", "source": "gateway", "target": "antigravity", "category": "run"},
    {"id": "gateway->groups", "source": "gateway", "target": "groups", "category": "run"},
    # Agents -> MCP Bridges
    {"id": "hq->mcp_memory", "source": "hq", "target": "mcp_memory", "category": "mcp"},
    {"id": "hermes->mcp_memory", "source": "hermes", "target": "mcp_memory", "category": "mcp"},
    {"id": "harness->mcp_memory", "source": "harness", "target": "mcp_memory", "category": "mcp"},
    {"id": "antigravity->mcp_memory", "source": "antigravity", "target": "mcp_memory", "category": "mcp"},
    {"id": "groups->mcp_memory", "source": "groups", "target": "mcp_memory", "category": "mcp"},
    {"id": "hq->mcp_vault", "source": "hq", "target": "mcp_vault", "category": "mcp"},
    {"id": "hermes->mcp_vault", "source": "hermes", "target": "mcp_vault", "category": "mcp"},
    {"id": "harness->mcp_vault", "source": "harness", "target": "mcp_vault", "category": "mcp"},
    {"id": "antigravity->mcp_vault", "source": "antigravity", "target": "mcp_vault", "category": "mcp"},
    {"id": "groups->mcp_vault", "source": "groups", "target": "mcp_vault", "category": "mcp"},
    {"id": "hq->mcp_aios", "source": "hq", "target": "mcp_aios", "category": "mcp"},
    {"id": "hermes->mcp_aios", "source": "hermes", "target": "mcp_aios", "category": "mcp"},
    {"id": "harness->mcp_aios", "source": "harness", "target": "mcp_aios", "category": "mcp"},
    {"id": "antigravity->mcp_aios", "source": "antigravity", "target": "mcp_aios", "category": "mcp"},
    {"id": "groups->mcp_aios", "source": "groups", "target": "mcp_aios", "category": "mcp"},
    # Gateway -> MCP / Stores directly (REST & background hooks)
    {"id": "gateway->mcp_memory", "source": "gateway", "target": "mcp_memory", "category": "mcp"},
    {"id": "gateway->mcp_vault", "source": "gateway", "target": "mcp_vault", "category": "mcp"},
    {"id": "gateway->mcp_aios", "source": "gateway", "target": "mcp_aios", "category": "mcp"},
    {"id": "gateway->memory_state", "source": "gateway", "target": "memory_state", "category": "write"},
    {"id": "gateway->telemetry", "source": "gateway", "target": "telemetry", "category": "write"},
    # Bridges -> Data Stores
    {"id": "mcp_memory->memory_state", "source": "mcp_memory", "target": "memory_state", "category": "read"},
    {"id": "mcp_memory->memory_facts", "source": "mcp_memory", "target": "memory_facts", "category": "write"},
    {"id": "mcp_vault->vault_skills", "source": "mcp_vault", "target": "vault_skills", "category": "sync"},
    {"id": "mcp_vault->vault_repos", "source": "mcp_vault", "target": "vault_repos", "category": "read"},
    {"id": "mcp_aios->aios_store", "source": "mcp_aios", "target": "aios_store", "category": "write"},
    # Internal compile / cross-link
    {"id": "vault_skills->vault_repos", "source": "vault_skills", "target": "vault_repos", "category": "sync"},
]

_KNOWN_NODE_IDS = {n["id"] for n in FLOW_NODES}
_ENGINE_NODE_MAP = {
    "hq": "hq",
    "hermes": "hermes",
    "harness": "harness",
    "antigravity": "antigravity",
    "groups": "groups",
    "group": "groups",
}


def resolve_engine_node(raw: str | None) -> str:
    key = (raw or "").strip().lower()
    if key in _ENGINE_NODE_MAP:
        return _ENGINE_NODE_MAP[key]
    if key.startswith("agy") or "anti" in key:
        return "antigravity"
    if "hermes" in key:
        return "hermes"
    if "harness" in key or "claude" in key or "deepseek" in key:
        return "harness"
    if key == "hq_agent" or key.startswith("hq"):
        return "hq"
    return "gateway"


def _safe_sqlite_count(db_path: Path, query: str) -> int:
    if not db_path.is_file():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(query).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


class FlowTracker:
    """Lightweight in-memory live activity tracker backing the HQ AI Studio Flow Diagram tab."""

    _MIN_BROADCAST_INTERVAL_S = 0.12

    def __init__(
        self,
        *,
        on_emit: Callable[[dict[str, Any]], None] | None = None,
        max_events: int = 250,
    ) -> None:
        self._on_emit = on_emit
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._edge_counts: dict[str, int] = {}
        self._node_counts: dict[str, int] = {}
        self._last_broadcast_at: dict[tuple[str, str, str], float] = {}
        self._total_events = 0

    def set_emitter(self, on_emit: Callable[[dict[str, Any]], None] | None) -> None:
        self._on_emit = on_emit

    def emit(
        self,
        *,
        source: str,
        target: str,
        kind: str = "run",
        label: str = "",
        detail: str = "",
        engine: str = "",
        via: str | None = None,
        action: str = "",
    ) -> dict[str, Any]:
        """Record a real operational flow event and broadcast it live if registered."""
        src = source if source in _KNOWN_NODE_IDS else resolve_engine_node(source)
        dst = target if target in _KNOWN_NODE_IDS else resolve_engine_node(target)
        relay = via if (via and via in _KNOWN_NODE_IDS and via not in (src, dst)) else None
        norm_kind = kind if kind in ("write", "read", "sync", "run", "error") else "run"

        hops: list[tuple[str, str]] = []
        if relay:
            hops.append((src, relay))
            hops.append((relay, dst))
        else:
            hops.append((src, dst))

        now_mono = time.monotonic()
        event = {
            "id": uuid.uuid4().hex[:12],
            "ts": _utc_now(),
            "source": src,
            "via": relay or "",
            "target": dst,
            "hops": [f"{a}->{b}" for a, b in hops],
            "kind": norm_kind,
            "action": action,
            "engine": (engine or "").strip().lower(),
            "label": (label or f"{src} → {dst}")[:80],
            "detail": (detail or "")[:180],
        }

        should_broadcast = True
        with self._lock:
            self._total_events += 1
            self._events.append(event)
            for a, b in hops:
                eid = f"{a}->{b}"
                self._edge_counts[eid] = self._edge_counts.get(eid, 0) + 1
            for nid in {src, dst, *([relay] if relay else [])}:
                self._node_counts[nid] = self._node_counts.get(nid, 0) + 1

            throttle_key = (src, dst, norm_kind)
            prev_ts = self._last_broadcast_at.get(throttle_key, 0.0)
            if (now_mono - prev_ts) < self._MIN_BROADCAST_INTERVAL_S:
                should_broadcast = False
            else:
                self._last_broadcast_at[throttle_key] = now_mono

        if should_broadcast and self._on_emit is not None:
            try:
                self._on_emit(event)
            except Exception:
                pass
        return event

    def recent_events(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._events)
        return items[-max(1, min(250, limit)) :]

    def build_snapshot(
        self,
        *,
        state_dir: Path,
        studio_vault: Any = None,
        studio_ops: Any = None,
        memory_hub: Any = None,
        active_sessions_count: int = 0,
        active_engines: dict[str, int] | None = None,
        system_avg_tps: float = 0.0,
    ) -> dict[str, Any]:
        """Return live project metrics + node/edge topology + recent real flow events."""
        sessions_db = state_dir / "sessions.db"
        vault_db = state_dir / "studio_vault" / "vault.db"
        telemetry_db = state_dir / "telemetry.db"
        hq_db = state_dir / "hq_agent.db"

        episodes_count = _safe_sqlite_count(sessions_db, "SELECT COUNT(*) FROM shared_episodes")
        working_states_count = _safe_sqlite_count(sessions_db, "SELECT COUNT(*) FROM working_states")
        facts_count = _safe_sqlite_count(sessions_db, "SELECT COUNT(*) FROM shared_facts")
        vec_ready = bool(getattr(memory_hub, "_vec_enabled", False)) if memory_hub is not None else False
        repos_count = _safe_sqlite_count(vault_db, "SELECT COUNT(*) FROM repos")
        repo_files_count = _safe_sqlite_count(vault_db, "SELECT COUNT(*) FROM repo_files")
        turns_count = _safe_sqlite_count(telemetry_db, "SELECT COUNT(*) FROM turn_metrics")
        hq_schedules_count = _safe_sqlite_count(hq_db, "SELECT COUNT(*) FROM schedules WHERE enabled = 1")
        aios_tasks_count = _safe_sqlite_count(hq_db, "SELECT COUNT(*) FROM aios_tasks")
        aios_evd_count = _safe_sqlite_count(hq_db, "SELECT COUNT(*) FROM aios_evidence")
        aios_pol_count = _safe_sqlite_count(hq_db, "SELECT COUNT(*) FROM aios_policies WHERE status = 'active'")

        skills_count = 0
        plugins_count = 0
        if studio_vault is not None:
            try:
                skills_count = len(studio_vault.list_skills())
            except Exception:
                pass
            try:
                plugins_count = len(studio_vault.list_plugins())
            except Exception:
                pass

        connections_count = 0
        routines_count = hq_schedules_count
        if studio_ops is not None:
            try:
                connections_count = sum(1 for c in studio_ops.list_connections() if c.get("enabled"))
            except Exception:
                pass
            try:
                routines_count = sum(1 for r in studio_ops.list_routines() if r.get("enabled"))
            except Exception:
                pass

        eng_counts = active_engines or {}
        with self._lock:
            edge_counts = dict(self._edge_counts)
            node_counts = dict(self._node_counts)
            total_events = self._total_events
            events = list(self._events)[-80:]

        node_badges: dict[str, str] = {
            "user": f"{active_sessions_count} phiên đang chạy" if active_sessions_count else "Sẵn sàng",
            "schedules": f"{routines_count} lịch bật",
            "connections": f"{connections_count} kết nối bật",
            "hq": f"{eng_counts.get('hq', 0)} active" if eng_counts.get("hq") else "Sẵn sàng",
            "hermes": f"{eng_counts.get('hermes', 0)} active" if eng_counts.get("hermes") else "Sẵn sàng",
            "harness": f"{eng_counts.get('harness', 0)} active" if eng_counts.get("harness") else "Sẵn sàng",
            "antigravity": f"{eng_counts.get('antigravity', 0)} active" if eng_counts.get("antigravity") else "Sẵn sàng",
            "groups": f"{eng_counts.get('groups', 0)} active" if eng_counts.get("groups") else "Multi-Agent",
            "gateway": "Online :8765",
            "mcp_memory": f"{node_counts.get('mcp_memory', 0)} lượt",
            "mcp_vault": f"{node_counts.get('mcp_vault', 0)} lượt",
            "mcp_aios": f"{node_counts.get('mcp_aios', 0)} lượt",
            "memory_state": f"{episodes_count} ep · {working_states_count} state",
            "memory_facts": f"{facts_count} fact · {'vec OK' if vec_ready else 'FTS5'}",
            "vault_skills": f"{skills_count} skill · {plugins_count} plugin",
            "vault_repos": f"{repos_count} repo · {repo_files_count} file",
            "aios_store": f"{aios_tasks_count} task · {aios_evd_count} EVD · {aios_pol_count or 1} policy",
            "telemetry": f"{system_avg_tps:.1f} tok/s · {turns_count} turn" if system_avg_tps > 0 else f"{turns_count} turn đã đo",
        }

        nodes = []
        for n in FLOW_NODES:
            nid = n["id"]
            nodes.append(
                {
                    **n,
                    "badge": node_badges.get(nid, ""),
                    "event_count": node_counts.get(nid, 0),
                    "active": bool(eng_counts.get(nid, 0) > 0) if n["group"] == "agent" else False,
                }
            )

        edges = [
            {
                **e,
                "event_count": edge_counts.get(e["id"], 0),
            }
            for e in FLOW_EDGES
        ]

        return {
            "ok": True,
            "generated_at": _utc_now(),
            "stats": {
                "total_events": total_events,
                "active_sessions": active_sessions_count,
                "episodes": episodes_count,
                "working_states": working_states_count,
                "facts": facts_count,
                "vec_enabled": vec_ready,
                "skills": skills_count,
                "plugins": plugins_count,
                "repos": repos_count,
                "repo_files": repo_files_count,
                "connections_enabled": connections_count,
                "routines_enabled": routines_count,
                "turns_measured": turns_count,
                "system_avg_tps": round(system_avg_tps, 2),
            },
            "nodes": nodes,
            "edges": edges,
            "recent_events": events,
        }
