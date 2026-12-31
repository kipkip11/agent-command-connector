from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .memory_hub import normalize_workspace_cwd

logger = logging.getLogger("agent_gateway.agent_roster")

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)

_VI_STOPWORDS = {
    "và", "của", "các", "cho", "với", "trong", "được", "không", "những", "này", "khi",
    "một", "như", "từ", "để", "hay", "hoặc", "nhưng", "tuy", "nên", "cần", "phải",
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "have", "will",
    "into", "your", "their", "about", "there", "which", "should", "would", "could",
}


def _extract_key_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"```.*?```", " ", text or "", flags=re.DOTALL)
    words = re.findall(r"[0-9a-zA-ZÀ-ỹ_]{3,}", cleaned.lower())
    return {w for w in words if w not in _VI_STOPWORDS and not w.isdigit()}


def _extract_bullet_points(text: str, *, limit: int = 4) -> list[str]:
    out: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("```"):
            continue
        m = re.match(r"^(?:[-*•]|\d+[.)])\s+(.*)", line)
        cand = (m.group(1) if m else "").strip()
        if not cand and not out and len(line) >= 24:
            cand = line
        if len(cand) >= 16:
            cand = re.sub(r"\*+", "", cand).strip()
            out.append(cand[:160] + ("..." if len(cand) > 160 else ""))
        if len(out) >= limit:
            break
    return out


def _build_consensus_card(
    results: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    synthesis_text: str = "",
    prompt: str = "",
) -> dict[str, Any]:
    """Deterministic 0-LLM Consensus Card comparing member outputs in parallel_council."""
    total = len(results)
    rows: list[dict[str, Any]] = []
    ok_token_sets: list[tuple[str, set[str], list[str]]] = []

    for member, res in results:
        ok = bool(res.get("ok"))
        out_txt = str(res.get("output") or "").strip()
        bullets = _extract_bullet_points(out_txt, limit=2) if ok else []
        excerpt = bullets[0] if bullets else (out_txt[:220] + ("..." if len(out_txt) > 220 else ""))
        rows.append(
            {
                "agent_id": str(member.get("agent_id") or ""),
                "name": str(member.get("name") or ""),
                "engine": str(member.get("engine") or ""),
                "kind": str(member.get("kind") or "local"),
                "os": str(member.get("os") or ""),
                "ok": ok,
                "error_code": str(res.get("error_code") or ""),
                "elapsed_s": round(float(res.get("elapsed_s") or 0.0), 1),
                "excerpt": excerpt,
            }
        )
        if ok:
            ok_token_sets.append(
                (str(member.get("name") or ""), _extract_key_tokens(out_txt), _extract_bullet_points(out_txt, limit=4))
            )

    ok_count = len(ok_token_sets)
    failed_count = total - ok_count

    shared_points: list[str] = []
    divergent_points: list[str] = []
    agreement_score = 100 if ok_count == 1 else 0

    if ok_count >= 2:
        # Pairwise Jaccard similarity normalized for practical technical answers
        sims: list[float] = []
        token_freq: dict[str, int] = {}
        for _, tset, _ in ok_token_sets:
            for t in tset:
                token_freq[t] = token_freq.get(t, 0) + 1
        for i in range(ok_count):
            for j in range(i + 1, ok_count):
                a = ok_token_sets[i][1]
                b = ok_token_sets[j][1]
                if not a or not b:
                    sims.append(0.0)
                    continue
                inter = len(a & b)
                union = len(a | b)
                sims.append(inter / union if union else 0.0)
        avg_jaccard = sum(sims) / len(sims) if sims else 0.0
        # Calibrate: ~0.12-0.35 Jaccard is typical strong thematic agreement in free-form Vietnamese replies
        agreement_score = max(10, min(98, int(round(min(1.0, avg_jaccard / 0.35) * 100))))

        common_tokens = {tok for tok, cnt in token_freq.items() if cnt >= 2}
        for name, _, bullets in ok_token_sets:
            for b in bullets:
                bt = _extract_key_tokens(b)
                overlap = len(bt & common_tokens)
                if overlap >= 2 and len(shared_points) < 4:
                    if not any(b[:36].lower() == x[:36].lower() for x in shared_points):
                        shared_points.append(b)
                elif overlap <= 1 and len(divergent_points) < 4:
                    tag = f"{name}: {b}"
                    if not any(tag[:40].lower() == x[:40].lower() for x in divergent_points):
                        divergent_points.append(tag)

    return {
        "prompt": (prompt or "")[:180],
        "ok_count": ok_count,
        "failed_count": failed_count,
        "total_count": total,
        "agreement_score": agreement_score,
        "shared_points": shared_points,
        "divergent_points": divergent_points,
        "member_rows": rows,
        "synthesis_preview": (synthesis_text or "").strip()[:500],
    }

CORE_AGENT_DEFINITIONS: list[dict[str, Any]] = [
    {
        "agent_id": "core:hq",
        "slug": "hq",
        "name": "HQ Agent",
        "role": "Rust Native Studio Agent · Skills, Plugins, Design, Browser",
        "engine": "hq",
        "profile": "",
        "kind": "core",
        "source": "builtin",
        "editable": False,
    },
    {
        "agent_id": "core:hermes",
        "slug": "hermes",
        "name": "Hermes Agent",
        "role": "Autonomous Agent · Profiles, Routines, Connections, Skills",
        "engine": "hermes",
        "profile": "default",
        "kind": "core",
        "source": "builtin",
        "editable": False,
    },
    {
        "agent_id": "core:harness",
        "slug": "harness",
        "name": "DeepSeek Harness",
        "role": "Plugin-First Deep Coding Agent · Cordis Bundles & Sandbox",
        "engine": "harness",
        "profile": "",
        "kind": "core",
        "source": "builtin",
        "editable": False,
    },
    {
        "agent_id": "core:antigravity",
        "slug": "antigravity",
        "name": "Antigravity IDE",
        "role": "Google ACP Architect · Deep Reasoning & Multi-Profile Quota",
        "engine": "antigravity",
        "profile": "",
        "kind": "core",
        "source": "builtin",
        "editable": False,
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(raw: str) -> str:
    clean = re.sub(r"[^a-z0-9\-_]+", "-", (raw or "").strip().lower()).strip("-_")
    if not clean or ".." in clean:
        raise ValueError(f"Slug không hợp lệ: '{raw}'")
    return clean[:48]


def _extract_first_line(path: Path, max_len: int = 160) -> str:
    if not path.is_file():
        return ""
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip().lstrip("#").strip()
            if len(s) >= 6:
                return s[:max_len]
    except Exception:
        pass
    return ""


def _classify_error(message: str) -> tuple[str, str]:
    """Classifies agent failure text into (error_code, short_vietnamese_label)."""
    low = (message or "").lower()
    if any(k in low for k in ("401", "403", "unauthorized", "api key", "invalid key", "auth")):
        return "auth", "Lỗi xác thực / API key"
    if any(k in low for k in ("quota", "429", "rate limit", "exhausted", "credit")):
        return "quota", "Hết quota / giới hạn tần suất"
    if any(k in low for k in ("timeout", "timed out", "quá hạn", "no response", "stall")):
        return "timeout", "Quá thời gian / treo phản hồi"
    if any(k in low for k in ("not found", "command not found", "no such file", "missing", "chưa cài")):
        return "cli_missing", "Thiếu CLI hoặc runtime"
    if any(k in low for k in ("connection refused", "offline", "không kết nối", "unavailable", "không sẵn sàng")):
        return "offline", "Engine đang OFF / chưa bật"
    return "runtime_error", "Lỗi thực thi"


def _extract_lead_agent_plan(
    raw_reply: str,
    eligible_ids: set[str],
) -> tuple[str, list[dict[str, Any]]] | None:
    """Extracts structured JSON DAG assignments emitted by the Lead Agent."""
    if not raw_reply:
        return None
    candidates: list[str] = []
    m_fence = _JSON_FENCE_RE.search(raw_reply)
    if m_fence:
        candidates.append(m_fence.group(1))
    fb = raw_reply.find("{")
    lb = raw_reply.rfind("}")
    if fb >= 0 and lb > fb:
        candidates.append(raw_reply[fb : lb + 1])

    for blob in candidates:
        try:
            obj = json.loads(blob)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        raw_items = obj.get("assignments")
        if not isinstance(raw_items, list):
            continue
        valid: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            aid = str(item.get("agent_id") or "").strip()
            task = str(item.get("task") or "").strip()
            if not (aid and task and aid in eligible_ids):
                continue
            tid = str(item.get("id") or f"t{idx + 1}").strip() or f"t{idx + 1}"
            while tid in used_ids:
                tid = f"{tid}_{idx + 1}"
            used_ids.add(tid)
            raw_deps = item.get("depends_on")
            deps = (
                [str(d).strip() for d in raw_deps if str(d).strip()]
                if isinstance(raw_deps, list)
                else ([raw_deps.strip()] if isinstance(raw_deps, str) and raw_deps.strip() else [])
            )
            valid.append({"id": tid, "agent_id": aid, "task": task, "depends_on": deps})
        if valid:
            id_set = {it["id"] for it in valid}
            for it in valid:
                it["depends_on"] = [d for d in it["depends_on"] if d in id_set and d != it["id"]]
            return str(obj.get("plan_summary") or "").strip(), valid
    return None


def _compute_waves(assignments: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    remaining = list(assignments)
    done_ids: set[str] = set()
    waves: list[list[dict[str, Any]]] = []
    while remaining:
        ready = [it for it in remaining if all(d in done_ids for d in (it.get("depends_on") or []))]
        if not ready:
            waves.append(remaining)
            break
        waves.append(ready)
        for it in ready:
            done_ids.add(it["id"])
        rset = {it["id"] for it in ready}
        remaining = [it for it in remaining if it["id"] not in rset]
    return waves


class AgentRosterManager:
    """Discovers existing Agents (Hermes Profiles, Harness, Antigravity, HQ),
    creates Custom Job Agents, monitors real ON/OFF/ERROR health, and orchestrates
    Multi-Agent Groups inside isolated hidden sessions (never leaking to `Phiên`)."""

    _HEALTH_TTL_S = 8.0
    _MEMBER_TIMEOUT_S = 180.0
    _PROGRESS_THROTTLE_S = 0.35

    def __init__(self, state_dir: Path, *, hermes_home: Path | None = None) -> None:
        self._state_dir = Path(state_dir)
        self._hermes_home = Path(hermes_home or (Path.home() / ".hermes"))
        self._agents_dir = self._state_dir / "studio_vault" / "agents"
        self._agents_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self._state_dir / "studio_vault" / "roster.db"
        self._lock = threading.Lock()
        self._schema_ready = False
        self._active_group_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_member_sessions: dict[str, set[tuple[str, str]]] = {}  # group_id -> {(engine, sid)}
        self._health_cache: tuple[float, dict[str, dict[str, Any]]] | None = None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        if not self._schema_ready:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_groups (
                    group_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    workspace_cwd TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'lead_dag',
                    lead_agent_id TEXT NOT NULL DEFAULT '',
                    members_json TEXT NOT NULL DEFAULT '[]',
                    require_approval INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'idle',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            g_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(agent_groups)").fetchall()
            }
            if "require_approval" not in g_cols:
                conn.execute(
                    "ALTER TABLE agent_groups ADD COLUMN require_approval INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_group_pending_plans (
                    group_id TEXT PRIMARY KEY,
                    plan_id TEXT NOT NULL,
                    user_prompt TEXT NOT NULL,
                    lead_agent_id TEXT NOT NULL,
                    lead_name TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    assignments_json TEXT NOT NULL DEFAULT '[]',
                    waves_json TEXT NOT NULL DEFAULT '[]',
                    capsule_text TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_group_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    sender_role TEXT NOT NULL,
                    sender_agent_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    engine TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                )
                """
            )
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(agent_group_messages)").fetchall()
            }
            if "meta_json" not in cols:
                conn.execute(
                    "ALTER TABLE agent_group_messages ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_group_sessions (
                    group_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (group_id, agent_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_group_member_state (
                    group_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'idle',
                    current_tool TEXT NOT NULL DEFAULT '',
                    elapsed_s REAL NOT NULL DEFAULT 0,
                    error_code TEXT NOT NULL DEFAULT '',
                    error_detail TEXT NOT NULL DEFAULT '',
                    partial_preview TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (group_id, agent_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ag_msgs_group ON agent_group_messages(group_id, id DESC)"
            )
            conn.commit()
            self._schema_ready = True
        return conn

    # ------------------------------------------------------------------
    # 1. Agent Discovery, Custom Job Agents & Real Health Check
    # ------------------------------------------------------------------

    def list_agents(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [dict(c) for c in CORE_AGENT_DEFINITIONS]
        seen_ids = {a["agent_id"] for a in out}

        profiles_dir = self._hermes_home / "profiles"
        if profiles_dir.is_dir():
            for child in sorted(profiles_dir.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                slug = child.name
                aid = f"hermes:{slug}"
                if aid in seen_ids:
                    continue
                seen_ids.add(aid)
                role = _extract_first_line(child / "SOUL.md") or f"Hermes Job Agent ({slug})"
                out.append(
                    {
                        "agent_id": aid,
                        "slug": slug,
                        "name": slug.replace("-", " ").title(),
                        "role": role,
                        "engine": "hermes",
                        "profile": slug,
                        "kind": "profile",
                        "source": "hermes_local",
                        "path": str(child),
                        "editable": True,
                    }
                )

        for child in sorted(self._agents_dir.iterdir()):
            cfg_file = child / "agent.json"
            if not child.is_dir() or not cfg_file.is_file():
                continue
            try:
                cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            aid = str(cfg.get("agent_id") or f"custom:{child.name}")
            if aid in seen_ids:
                continue
            seen_ids.add(aid)
            out.append(cfg)

        return out

    def list_remote_agents(self, rt: Any) -> list[dict[str, Any]]:
        """Discovers connected & enrolled Remote Mac/Windows spoke machines as Group-eligible agents."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        relay_hub = getattr(rt, "relay_hub", None)
        if relay_hub is None:
            return out

        enrolled: list[dict[str, Any]] = []
        auth_store = getattr(rt, "auth_store", None)
        if auth_store is not None:
            with suppress(Exception):
                list_dev = getattr(auth_store, "list_enrolled_devices", None)
                if callable(list_dev):
                    enrolled = list(list_dev() or [])

        list_fn = getattr(relay_hub, "list_machines", None)
        items = list_fn(enrolled_devices=enrolled) if callable(list_fn) else []
        for m in items or []:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("machine_id") or "").strip()
            if not mid or mid == "hub" or mid in seen:
                continue
            seen.add(mid)
            name = str(m.get("name") or mid)
            os_name = str(m.get("os") or "Remote")
            is_online = bool(m.get("connected")) or (relay_hub.get(mid) is not None)
            out.append(
                {
                    "agent_id": f"remote:{mid}",
                    "slug": _slugify(f"remote-{mid}"),
                    "name": name,
                    "role": f"Máy từ xa · {os_name}",
                    "engine": "antigravity",
                    "profile": "",
                    "machine_id": mid,
                    "os": os_name,
                    "kind": "remote",
                    "source": "relay",
                    "online": is_online,
                    "editable": False,
                }
            )
        return out

    async def get_agents_health(self, rt: Any, *, force: bool = False) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        if not force and self._health_cache and (now - self._health_cache[0]) < self._HEALTH_TTL_S:
            return {k: dict(v) for k, v in self._health_cache[1].items()}

        agents = await asyncio.to_thread(self.list_agents)
        engines = sorted({str(a.get("engine") or "hq") for a in agents})
        eng_status: dict[str, dict[str, Any]] = {}

        async def _probe_engine(eng: str) -> None:
            try:
                adapter = rt.adapter_for(eng)
                status_fn = getattr(adapter, "status", None)
                if callable(status_fn):
                    st = await asyncio.wait_for(status_fn(), timeout=4.0)
                    if isinstance(st, dict):
                        avail = bool(st.get("available"))
                        detail = str(st.get("error") or st.get("reason") or st.get("detail") or st.get("subtitle") or "")
                        eng_status[eng] = {
                            "online": avail,
                            "state": "online" if avail else "offline",
                            "label": "ON" if avail else "OFF",
                            "detail": detail[:220],
                        }
                        return
                eng_status[eng] = {"online": True, "state": "online", "label": "ON", "detail": ""}
            except Exception as exc:
                code, lbl = _classify_error(str(exc))
                eng_status[eng] = {
                    "online": False,
                    "state": "error",
                    "label": "LỖI",
                    "error_code": code,
                    "detail": f"{lbl}: {exc}"[:220],
                }

        await asyncio.gather(*(_probe_engine(e) for e in engines))

        result: dict[str, dict[str, Any]] = {}
        checked_at = _utc_now()
        for a in agents:
            aid = str(a.get("agent_id") or "")
            eng = str(a.get("engine") or "hq")
            base = dict(eng_status.get(eng) or {"online": False, "state": "offline", "label": "OFF", "detail": ""})
            base["agent_id"] = aid
            base["engine"] = eng
            base["checked_at"] = checked_at
            result[aid] = base

        # Include live health of Remote Mac/Windows spoke machines
        relay_hub = getattr(rt, "relay_hub", None)
        for ra in await asyncio.to_thread(self.list_remote_agents, rt):
            aid = str(ra["agent_id"])
            mid = str(ra.get("machine_id") or "")
            online = bool(relay_hub is not None and relay_hub.get(mid) is not None)
            os_name = str(ra.get("os") or "Remote")
            result[aid] = {
                "agent_id": aid,
                "engine": str(ra.get("engine") or "antigravity"),
                "online": online,
                "state": "online" if online else "offline",
                "label": "ON" if online else "OFF",
                "detail": f"{os_name} · Máy từ xa ({'đang kết nối' if online else 'mất kết nối'})",
                "checked_at": checked_at,
            }

        self._health_cache = (now, {k: dict(v) for k, v in result.items()})
        return result

    def create_custom_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("Tên Agent không được để trống.")
        slug = _slugify(str(payload.get("slug") or name))
        engine = str(payload.get("engine") or "hq").strip().lower()
        if engine not in ("hq", "hermes", "harness", "antigravity"):
            raise ValueError("engine phải là hq, hermes, harness hoặc antigravity.")
        role = str(payload.get("role") or f"Custom {engine.upper()} Job Agent").strip()[:220]
        system_prompt = str(payload.get("system_prompt") or "").strip()
        model = str(payload.get("model") or "").strip()
        skills = [str(x).strip() for x in (payload.get("skills") or []) if str(x).strip()]
        plugins = [str(x).strip() for x in (payload.get("plugins") or []) if str(x).strip()]
        repos = [str(x).strip() for x in (payload.get("repos") or []) if str(x).strip()]

        agent_id = f"hermes:{slug}" if engine == "hermes" else f"custom:{slug}"
        profile_name = slug if engine == "hermes" else ""

        if engine == "hermes":
            pdir = self._hermes_home / "profiles" / slug
            pdir.mkdir(parents=True, exist_ok=True)
            soul_body = system_prompt or f"# {name}\n\nVai trò: {role}\n"
            (pdir / "SOUL.md").write_text(soul_body, encoding="utf-8")

        adir = self._agents_dir / slug
        adir.mkdir(parents=True, exist_ok=True)
        record = {
            "agent_id": agent_id,
            "slug": slug,
            "name": name,
            "role": role,
            "engine": engine,
            "profile": profile_name,
            "model": model,
            "system_prompt": system_prompt,
            "skills": skills,
            "plugins": plugins,
            "repos": repos,
            "kind": "custom",
            "source": "studio",
            "editable": True,
            "updated_at": _utc_now(),
        }
        (adir / "agent.json").write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if system_prompt:
            (adir / "SOUL.md").write_text(system_prompt + "\n", encoding="utf-8")
        self._health_cache = None
        return {"ok": True, "agent": record}

    def delete_custom_agent(self, slug: str) -> bool:
        clean = _slugify(slug)
        adir = self._agents_dir / clean
        if adir.is_dir():
            import shutil

            shutil.rmtree(adir, ignore_errors=True)
            self._health_cache = None
            return True
        return False

    # ------------------------------------------------------------------
    # 2. Multi-Agent Groups Persistence & Member State
    # ------------------------------------------------------------------

    def is_group_running(self, group_id: str) -> bool:
        t = self._active_group_tasks.get(group_id)
        return t is not None and not t.done()

    def _get_saved_member_session(self, group_id: str, agent_id: str) -> str:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT session_id FROM agent_group_sessions WHERE group_id = ? AND agent_id = ?",
                    (group_id, agent_id),
                ).fetchone()
                return str(row["session_id"]) if row else ""
            finally:
                conn.close()

    def _save_member_session(
        self,
        group_id: str,
        agent_id: str,
        session_id: str,
        engine: str,
        profile: str = "",
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO agent_group_sessions (group_id, agent_id, session_id, engine, profile, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, agent_id) DO UPDATE SET
                        session_id=excluded.session_id,
                        engine=excluded.engine,
                        profile=excluded.profile,
                        updated_at=excluded.updated_at
                    """,
                    (group_id, agent_id, session_id, engine, profile, _utc_now()),
                )
                conn.commit()
            finally:
                conn.close()

    def _set_member_state(
        self,
        group_id: str,
        agent_id: str,
        *,
        state: str,
        current_tool: str = "",
        elapsed_s: float = 0.0,
        error_code: str = "",
        error_detail: str = "",
        partial_preview: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        clean_tool = (current_tool or "")[:80]
        clean_err = (error_detail or "")[:400]
        clean_prev = (partial_preview or "")[-400:]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO agent_group_member_state (
                        group_id, agent_id, state, current_tool, elapsed_s,
                        error_code, error_detail, partial_preview, session_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, agent_id) DO UPDATE SET
                        state=excluded.state,
                        current_tool=excluded.current_tool,
                        elapsed_s=excluded.elapsed_s,
                        error_code=excluded.error_code,
                        error_detail=excluded.error_detail,
                        partial_preview=excluded.partial_preview,
                        session_id=CASE WHEN excluded.session_id != '' THEN excluded.session_id ELSE agent_group_member_state.session_id END,
                        updated_at=excluded.updated_at
                    """,
                    (
                        group_id,
                        agent_id,
                        state,
                        clean_tool,
                        round(float(elapsed_s), 1),
                        error_code,
                        clean_err,
                        clean_prev,
                        session_id,
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return {
            "group_id": group_id,
            "agent_id": agent_id,
            "state": state,
            "current_tool": clean_tool,
            "elapsed_s": round(float(elapsed_s), 1),
            "error_code": error_code,
            "error_detail": clean_err,
            "partial_preview": clean_prev,
            "session_id": session_id,
            "updated_at": now,
        }

    def _save_pending_plan(
        self,
        group_id: str,
        *,
        plan_id: str,
        user_prompt: str,
        lead_agent_id: str,
        lead_name: str,
        summary: str,
        assignments: list[dict[str, Any]],
        waves: list[list[dict[str, Any]]],
        capsule_text: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO agent_group_pending_plans (
                        group_id, plan_id, user_prompt, lead_agent_id, lead_name,
                        summary, assignments_json, waves_json, capsule_text, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        plan_id=excluded.plan_id,
                        user_prompt=excluded.user_prompt,
                        lead_agent_id=excluded.lead_agent_id,
                        lead_name=excluded.lead_name,
                        summary=excluded.summary,
                        assignments_json=excluded.assignments_json,
                        waves_json=excluded.waves_json,
                        capsule_text=excluded.capsule_text,
                        status='pending',
                        created_at=excluded.created_at
                    """,
                    (
                        group_id,
                        plan_id,
                        user_prompt,
                        lead_agent_id,
                        lead_name,
                        summary,
                        json.dumps(assignments, ensure_ascii=False),
                        json.dumps(waves, ensure_ascii=False),
                        capsule_text,
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return self._get_pending_plan(group_id) or {}

    def _get_pending_plan(self, group_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM agent_group_pending_plans WHERE group_id = ? AND status = 'pending'",
                    (group_id,),
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        d = dict(row)
        try:
            d["assignments"] = json.loads(d.pop("assignments_json", "[]") or "[]")
        except Exception:
            d["assignments"] = []
        try:
            d["waves"] = json.loads(d.pop("waves_json", "[]") or "[]")
        except Exception:
            d["waves"] = []
        return d

    def _clear_pending_plan(self, group_id: str, *, status: str = "approved") -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE agent_group_pending_plans SET status = ? WHERE group_id = ?",
                    (status, group_id),
                )
                conn.commit()
            finally:
                conn.close()

    def list_groups(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM agent_groups ORDER BY updated_at DESC").fetchall()
                states = conn.execute("SELECT * FROM agent_group_member_state").fetchall()
                pending_rows = conn.execute(
                    "SELECT group_id FROM agent_group_pending_plans WHERE status = 'pending'"
                ).fetchall()
            finally:
                conn.close()
        pending_ids = {str(r["group_id"]) for r in pending_rows}
        state_map: dict[str, dict[str, dict[str, Any]]] = {}
        for s in states:
            state_map.setdefault(str(s["group_id"]), {})[str(s["agent_id"])] = dict(s)
        out = []
        for r in rows:
            d = dict(r)
            gid = str(d["group_id"])
            try:
                d["members"] = json.loads(d.pop("members_json", "[]") or "[]")
            except Exception:
                d["members"] = []
            d["require_approval"] = bool(d.get("require_approval"))
            d["has_pending_plan"] = gid in pending_ids
            d["member_states"] = state_map.get(gid, {})
            d["is_running"] = self.is_group_running(gid)
            if not d["is_running"] and d.get("status") == "running":
                d["status"] = "awaiting_approval" if gid in pending_ids else "idle"
            out.append(d)
        return out

    def get_group(self, group_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM agent_groups WHERE group_id = ?", (group_id,)).fetchone()
                if not row:
                    return None
                msgs = conn.execute(
                    "SELECT * FROM agent_group_messages WHERE group_id = ? ORDER BY id ASC LIMIT 200",
                    (group_id,),
                ).fetchall()
                states = conn.execute(
                    "SELECT * FROM agent_group_member_state WHERE group_id = ?",
                    (group_id,),
                ).fetchall()
            finally:
                conn.close()
        d = dict(row)
        try:
            d["members"] = json.loads(d.pop("members_json", "[]") or "[]")
        except Exception:
            d["members"] = []
        parsed_msgs: list[dict[str, Any]] = []
        for m in msgs:
            md = dict(m)
            raw_meta = md.pop("meta_json", "{}") or "{}"
            try:
                md["meta"] = json.loads(raw_meta)
            except Exception:
                md["meta"] = {}
            parsed_msgs.append(md)
        pending = self._get_pending_plan(group_id)
        d["require_approval"] = bool(d.get("require_approval"))
        d["pending_plan"] = pending
        d["has_pending_plan"] = pending is not None
        d["messages"] = parsed_msgs
        d["member_states"] = {str(s["agent_id"]): dict(s) for s in states}
        d["is_running"] = self.is_group_running(group_id)
        if not d["is_running"] and d.get("status") == "running":
            d["status"] = "awaiting_approval" if pending is not None else "idle"
        return d

    def create_or_update_group(self, payload: dict[str, Any], *, rt: Any = None) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("Tên nhóm Agent không được để trống.")
        gid = str(payload.get("group_id") or f"ag_{secrets.token_hex(4)}").strip()
        mode = str(payload.get("mode") or "aios_pro").strip().lower()
        if mode not in ("lead_dag", "sequential_pipeline", "parallel_council", "mention_manual", "aios_pro"):
            mode = "aios_pro"
        require_approval = 1 if bool(payload.get("require_approval")) else 0
        raw_members = payload.get("members") or []
        if not isinstance(raw_members, list) or not raw_members:
            raise ValueError("Nhóm phải có ít nhất 1 Agent thành viên.")

        roster_by_id = {a["agent_id"]: a for a in self.list_agents()}
        if rt is not None:
            for ra in self.list_remote_agents(rt):
                roster_by_id.setdefault(ra["agent_id"], ra)
        members: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_members:
            aid = item if isinstance(item, str) else (str(item.get("agent_id") or "") if isinstance(item, dict) else "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            info = roster_by_id.get(aid) or {}
            is_remote = aid.startswith("remote:") or (isinstance(item, dict) and str(item.get("kind") or "") == "remote")
            if isinstance(item, str) and not info and not is_remote:
                continue
            machine_id = (
                str((item.get("machine_id") if isinstance(item, dict) else None) or info.get("machine_id") or (aid.split(":", 1)[1] if aid.startswith("remote:") else ""))
                if is_remote
                else ""
            )
            os_name = str((item.get("os") if isinstance(item, dict) else None) or info.get("os") or ("Remote" if is_remote else ""))
            entry: dict[str, Any] = {
                "agent_id": aid,
                "name": str((item.get("name") if isinstance(item, dict) else None) or info.get("name") or (machine_id or aid)),
                "engine": str((item.get("engine") if isinstance(item, dict) else None) or info.get("engine") or ("antigravity" if is_remote else "hq")),
                "profile": str((item.get("profile") if isinstance(item, dict) else None) or info.get("profile") or ""),
                "role_in_group": str((item.get("role_in_group") if isinstance(item, dict) else None) or info.get("role") or (f"Máy từ xa · {os_name}" if is_remote else "")),
                "aios_role": str((item.get("aios_role") if isinstance(item, dict) else None) or info.get("aios_role") or "").strip().lstrip("@").lower(),
                "kind": "remote" if is_remote else str((item.get("kind") if isinstance(item, dict) else None) or info.get("kind") or "local"),
            }
            if is_remote:
                entry["machine_id"] = machine_id
                entry["os"] = os_name
            members.append(entry)
        if not members:
            raise ValueError("Không tìm thấy thành viên hợp lệ nào.")

        lead_id = str(payload.get("lead_agent_id") or "").strip()
        if not lead_id or not any(m["agent_id"] == lead_id for m in members):
            lead_id = members[0]["agent_id"]
        cwd = normalize_workspace_cwd(str(payload.get("workspace_cwd") or ""))
        desc = str(payload.get("description") or "").strip()[:240]
        now = _utc_now()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO agent_groups (
                        group_id, name, description, workspace_cwd, mode,
                        lead_agent_id, members_json, require_approval, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        name=excluded.name,
                        description=excluded.description,
                        workspace_cwd=excluded.workspace_cwd,
                        mode=excluded.mode,
                        lead_agent_id=excluded.lead_agent_id,
                        members_json=excluded.members_json,
                        require_approval=excluded.require_approval,
                        updated_at=excluded.updated_at
                    """,
                    (gid, name, desc, cwd, mode, lead_id, json.dumps(members, ensure_ascii=False), require_approval, now, now),
                )
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "group": self.get_group(gid)}

    def import_legacy_group_room(self, rt: Any, room_id: str) -> dict[str, Any]:
        """Unifies a legacy multi-machine `Nhóm AI` room into `agent_groups`."""
        room = rt.fleet_store.get_group_room(room_id)
        if not room:
            raise KeyError("Không tìm thấy Nhóm AI đa máy.")
        mids = list(room.get("member_machine_ids") or [])
        remote_by_id = {str(r.get("machine_id") or ""): r for r in self.list_remote_agents(rt)}
        members: list[dict[str, Any]] = []
        default_eng = str(room.get("engine") or "antigravity")
        for mid in mids:
            if mid == "hub":
                members.append({"agent_id": f"core:{default_eng}" if default_eng in ("hq", "hermes", "harness", "antigravity") else "core:antigravity"})
            elif mid in remote_by_id:
                rm = dict(remote_by_id[mid])
                rm["engine"] = default_eng
                members.append(rm)
            else:
                members.append({"agent_id": f"remote:{mid}", "machine_id": mid, "name": mid, "engine": default_eng, "kind": "remote", "os": "Remote"})
        if not members:
            raise ValueError("Phòng Nhóm AI không có thành viên để hợp nhất.")
        lead_mid = str(room.get("lead_machine_id") or "")
        lead_aid = (
            (f"core:{default_eng}" if default_eng in ("hq", "hermes", "harness", "antigravity") else "core:antigravity")
            if lead_mid == "hub"
            else (f"remote:{lead_mid}" if lead_mid else members[0].get("agent_id", ""))
        )
        mode_map = {"lead_auto": "lead_dag", "broadcast": "parallel_council", "mention_only": "mention_manual"}
        mode = mode_map.get(str(room.get("dispatch_mode") or "lead_auto"), "lead_dag")
        res = self.create_or_update_group(
            {
                "group_id": f"ag_legacy_{room_id[-6:]}",
                "name": str(room.get("name") or f"Nhóm AI {room_id}"),
                "description": f"Hợp nhất từ Nhóm AI đa máy ({room_id})",
                "mode": mode,
                "lead_agent_id": lead_aid,
                "members": members,
            },
            rt=rt,
        )
        return res

    def delete_group(self, group_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM agent_groups WHERE group_id = ?", (group_id,))
                conn.execute("DELETE FROM agent_group_messages WHERE group_id = ?", (group_id,))
                conn.execute("DELETE FROM agent_group_sessions WHERE group_id = ?", (group_id,))
                conn.execute("DELETE FROM agent_group_member_state WHERE group_id = ?", (group_id,))
                conn.execute("DELETE FROM agent_group_pending_plans WHERE group_id = ?", (group_id,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def append_group_message(
        self,
        group_id: str,
        *,
        sender_role: str,
        content: str,
        sender_agent_id: str = "",
        sender_name: str = "",
        engine: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        meta_obj = meta if isinstance(meta, dict) else {}
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO agent_group_messages (
                        group_id, sender_role, sender_agent_id, sender_name, engine, content, meta_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        group_id,
                        sender_role,
                        sender_agent_id,
                        sender_name,
                        engine,
                        content,
                        json.dumps(meta_obj, ensure_ascii=False),
                        now,
                    ),
                )
                conn.execute("UPDATE agent_groups SET updated_at = ? WHERE group_id = ?", (now, group_id))
                conn.commit()
                mid = int(cur.lastrowid)
            finally:
                conn.close()
        return {
            "id": mid,
            "group_id": group_id,
            "sender_role": sender_role,
            "sender_agent_id": sender_agent_id,
            "sender_name": sender_name,
            "engine": engine,
            "content": content,
            "meta": meta_obj,
            "created_at": now,
        }

    def set_group_status(self, group_id: str, status: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE agent_groups SET status = ?, updated_at = ? WHERE group_id = ?",
                    (status, _utc_now(), group_id),
                )
                conn.commit()
            finally:
                conn.close()

    def get_member_logs(self, rt: Any, group_id: str, agent_id: str, *, limit: int = 40) -> dict[str, Any]:
        sid = self._get_saved_member_session(group_id, agent_id)
        if not sid:
            return {"session_id": "", "events": []}
        events = rt.store.load_recent_events(sid, limit=limit)
        out = []
        for ev in events:
            data = ev.data or {}
            summary = ""
            if ev.type == "message.delta":
                continue
            elif ev.type == "message.final":
                summary = str(data.get("text") or "")[:400]
            elif ev.type.startswith("tool."):
                summary = f"{data.get('title') or ''} {str(data.get('preview') or '')[:140]}".strip()
            elif ev.type == "error":
                summary = str(data.get("message") or "")[:300]
            elif ev.type == "user.message":
                summary = str(data.get("text") or "")[:200]
            else:
                summary = str(data.get("message") or data.get("status") or data.get("stop_reason") or "")[:200]
            out.append(
                {
                    "seq": ev.seq,
                    "type": ev.type,
                    "timestamp": ev.timestamp,
                    "summary": summary,
                }
            )
        return {"session_id": sid, "events": out}

    # ------------------------------------------------------------------
    # 3. True Streaming Multi-Agent Orchestrator (Zero Fake "(Hoàn tất)")
    # ------------------------------------------------------------------

    def _emit_updated(self, rt: Any, group_id: str, reason: str = "state") -> None:
        with suppress(Exception):
            rt.broadcast_global("agent_group.updated", {"group_id": group_id, "reason": reason})

    def _emit_progress(self, rt: Any, group_id: str, state_obj: dict[str, Any]) -> None:
        with suppress(Exception):
            rt.broadcast_global("agent_group.progress", state_obj)

    def _build_handoff_capsule(self, group: dict[str, Any], *, exclude_msg_id: int = 0, limit: int = 6) -> str:
        """Compact structured capsule (avoids O(N^2) raw chat history bloat)."""
        msgs = group.get("messages") or []
        parts: list[str] = []
        for m in msgs:
            if exclude_msg_id and int(m.get("id") or 0) == exclude_msg_id:
                continue
            if m.get("sender_role") == "system":
                continue
            meta = m.get("meta") or {}
            if meta.get("error"):
                continue
            txt = str(m.get("content") or "").strip()
            if not txt:
                continue
            snippet = txt if len(txt) <= 360 else (txt[:357].rstrip() + "...")
            who = str(m.get("sender_name") or m.get("sender_role") or "Agent")
            parts.append(f"- [{who}]: {snippet}")
        return "\n".join(parts[-limit:])

    async def _run_member_streaming(
        self,
        rt: Any,
        group: dict[str, Any],
        member: dict[str, Any],
        prompt_text: str,
        *,
        health_map: dict[str, dict[str, Any]] | None = None,
        shared_context: str = "",
    ) -> dict[str, Any]:
        group_id = str(group["group_id"])
        aid = str(member["agent_id"])
        mname = str(member.get("name") or aid)
        engine = str(member.get("engine") or "hq")
        profile = str(member.get("profile") or "") or None
        cwd = str(group.get("workspace_cwd") or "") or str(rt.config.resolve_workspace(None))

        t0 = time.monotonic()

        # Pre-flight health gate
        h = (health_map or {}).get(aid)
        if h is not None and not h.get("online", True):
            detail = str(h.get("detail") or f"Engine '{engine}' hiện đang OFF hoặc chưa được cấu hình.")
            code = str(h.get("error_code") or "offline")
            st = self._set_member_state(
                group_id,
                aid,
                state="failed",
                elapsed_s=0.0,
                error_code=code,
                error_detail=detail,
            )
            self._emit_progress(rt, group_id, st)
            return {
                "ok": False,
                "agent_id": aid,
                "name": mname,
                "engine": engine,
                "error_code": code,
                "error_detail": detail,
                "output": f"⚠️ **{mname} đang OFF / không sẵn sàng** ({detail})",
                "elapsed_s": 0.0,
            }

        # Remote Mac/Windows spoke execution path (reuses GroupOrchestrator relay bridge)
        is_remote = str(member.get("kind") or "") == "remote" or aid.startswith("remote:")
        if is_remote:
            machine_id = str(member.get("machine_id") or (aid.split(":", 1)[1] if aid.startswith("remote:") else "")).strip()
            relay_hub = getattr(rt, "relay_hub", None)
            if not machine_id or relay_hub is None or relay_hub.get(machine_id) is None:
                detail = f"Máy từ xa '{machine_id or mname}' hiện đang OFF / chưa kết nối Relay."
                st = self._set_member_state(
                    group_id,
                    aid,
                    state="failed",
                    elapsed_s=0.0,
                    error_code="offline",
                    error_detail=detail,
                )
                self._emit_progress(rt, group_id, st)
                return {
                    "ok": False,
                    "agent_id": aid,
                    "name": mname,
                    "engine": engine,
                    "error_code": "offline",
                    "error_detail": detail,
                    "output": f"⚠️ **{mname} (máy từ xa) đang OFF**: {detail}",
                    "elapsed_s": 0.0,
                }
            st_r = self._set_member_state(
                group_id,
                aid,
                state="running",
                current_tool=f"Remote · {member.get('os') or 'Spoke'}",
                elapsed_s=0.0,
            )
            self._emit_progress(rt, group_id, st_r)
            parts_r: list[str] = [
                f"[NHÓM MULTI-AGENT: {group['name']} | Vai trò: {mname} ({member.get('os') or 'Remote'})]",
                "Hãy trả lời trực tiếp, súc tích, có cấu trúc rõ ràng cho cả nhóm.",
            ]
            if shared_context:
                parts_r.append(f"[Trao đổi & bàn giao trong nhóm]:\n{shared_context}")
            parts_r.append(f"[Yêu cầu]:\n{prompt_text}")
            last_r_push = 0.0

            def _on_remote_progress(partial: str) -> None:
                nonlocal last_r_push
                now_m = time.monotonic()
                if now_m - last_r_push >= self._PROGRESS_THROTTLE_S:
                    last_r_push = now_m
                    st_live = self._set_member_state(
                        group_id,
                        aid,
                        state="running",
                        current_tool=f"Remote · {member.get('os') or 'Spoke'}",
                        elapsed_s=now_m - t0,
                        partial_preview=partial[-320:],
                    )
                    self._emit_progress(rt, group_id, st_live)

            try:
                out_r = await asyncio.wait_for(
                    rt.group_orchestrator._execute_remote_spoke(
                        machine_id,
                        group_id,
                        engine,
                        "\n\n".join(parts_r),
                        on_progress=_on_remote_progress,
                    ),
                    timeout=self._MEMBER_TIMEOUT_S,
                )
            except asyncio.CancelledError:
                self._set_member_state(group_id, aid, state="idle", elapsed_s=time.monotonic() - t0)
                raise
            except Exception as exc:
                code, lbl = _classify_error(str(exc))
                detail = f"{lbl}: {exc}"
                elapsed_r = time.monotonic() - t0
                st_fail = self._set_member_state(
                    group_id,
                    aid,
                    state="failed",
                    elapsed_s=elapsed_r,
                    error_code=code,
                    error_detail=detail,
                )
                self._emit_progress(rt, group_id, st_fail)
                return {
                    "ok": False,
                    "agent_id": aid,
                    "name": mname,
                    "engine": engine,
                    "error_code": code,
                    "error_detail": detail,
                    "output": f"⚠️ **{mname} (máy từ xa) bị lỗi**: {detail}",
                    "elapsed_s": elapsed_r,
                }
            elapsed_r = time.monotonic() - t0
            out_r = (out_r or "").strip()
            if not out_r:
                detail = "Máy từ xa kết thúc nhưng không trả về nội dung."
                st_fail = self._set_member_state(
                    group_id,
                    aid,
                    state="failed",
                    elapsed_s=elapsed_r,
                    error_code="runtime_error",
                    error_detail=detail,
                )
                self._emit_progress(rt, group_id, st_fail)
                return {
                    "ok": False,
                    "agent_id": aid,
                    "name": mname,
                    "engine": engine,
                    "error_code": "runtime_error",
                    "error_detail": detail,
                    "output": f"⚠️ **{mname} (máy từ xa)**: {detail}",
                    "elapsed_s": elapsed_r,
                }
            st_done = self._set_member_state(
                group_id,
                aid,
                state="done",
                current_tool="",
                elapsed_s=elapsed_r,
                partial_preview=out_r[-320:],
            )
            self._emit_progress(rt, group_id, st_done)
            return {
                "ok": True,
                "agent_id": aid,
                "name": mname,
                "engine": engine,
                "output": out_r,
                "elapsed_s": elapsed_r,
            }

        # Reuse hidden session per (group_id, agent_id) so follow-ups stay inside the group
        sid = self._get_saved_member_session(group_id, aid)
        adapter = rt.adapter_for(engine)
        sess_title = f"[Group] {group['name']} · {mname}"

        if sid:
            existing = rt.store.get_session(sid)
            if not existing:
                sid = ""

        if not sid:
            try:
                created = await adapter.create_session(cwd, title=sess_title, profile=profile)
                sess_obj = (created.get("session") or created) if isinstance(created, dict) else {}
                sid = str(sess_obj.get("session_id") or "")
            except Exception as exc:
                code, lbl = _classify_error(str(exc))
                detail = f"{lbl}: {exc}"
                st = self._set_member_state(
                    group_id,
                    aid,
                    state="failed",
                    elapsed_s=time.monotonic() - t0,
                    error_code=code,
                    error_detail=detail,
                )
                self._emit_progress(rt, group_id, st)
                return {
                    "ok": False,
                    "agent_id": aid,
                    "name": mname,
                    "engine": engine,
                    "error_code": code,
                    "error_detail": detail,
                    "output": f"⚠️ **{mname} không khởi tạo được phiên**: {detail}",
                    "elapsed_s": time.monotonic() - t0,
                }
            if not sid:
                detail = f"Adapter '{engine}' không trả về session_id hợp lệ."
                st = self._set_member_state(
                    group_id,
                    aid,
                    state="failed",
                    elapsed_s=time.monotonic() - t0,
                    error_code="engine_unavailable",
                    error_detail=detail,
                )
                self._emit_progress(rt, group_id, st)
                return {
                    "ok": False,
                    "agent_id": aid,
                    "name": mname,
                    "engine": engine,
                    "error_code": "engine_unavailable",
                    "error_detail": detail,
                    "output": f"⚠️ **{mname}**: {detail}",
                    "elapsed_s": time.monotonic() - t0,
                }
            self._save_member_session(group_id, aid, sid, engine, profile or "")

        # Mark session strictly hidden/internal so it NEVER pollutes the `Phiên` sidebar!
        rt.store.upsert_session(
            session_id=sid,
            engine=engine,
            title=sess_title,
            cwd=cwd,
            profile=profile,
            status="running",
            hidden=True,
            source="group",
        )
        self._active_member_sessions.setdefault(group_id, set()).add((engine, sid))

        st = self._set_member_state(
            group_id,
            aid,
            state="running",
            current_tool="Khởi chạy",
            elapsed_s=0.0,
            session_id=sid,
        )
        self._emit_progress(rt, group_id, st)

        capsule = ""
        with suppress(Exception):
            capsule = rt.memory_hub.render_working_state_capsule(workspace_cwd=cwd, max_chars=700)

        aios_header = ""
        aios_hub = getattr(rt, "aios_hub", None)
        aios_member_tier = "full"
        if (
            str(group.get("mode") or "") != "aios_pro"
            and aios_hub is not None
            and aios_hub.is_auto_sessions_enabled()
        ):
            aios_intent = aios_hub.classify_aios_intent(
                prompt_text,
                has_active_task=aios_hub.has_session_task(engine, sid),
            )
            aios_member_tier = str(aios_intent.get("tier") or "light")
            if aios_member_tier == "full":
                with suppress(Exception):
                    aios_ctx = await asyncio.to_thread(
                        aios_hub.ensure_session_task,
                        engine=engine,
                        session_id=sid,
                        cwd=cwd,
                        title=f"[Nhóm {group['name']}] {mname}: {prompt_text[:60]}",
                        project_id=group_id,
                    )
                    if aios_ctx.get("ok"):
                        if aios_ctx.get("budget_blocked"):
                            reason = str(aios_ctx.get("budget_reason") or "Vượt ngân sách AI-OS PRO.")
                            self._active_member_sessions.get(group_id, set()).discard((engine, sid))
                            rt.store.update_session_status(sid, "idle")
                            st_b = self._set_member_state(
                                group_id,
                                aid,
                                state="failed",
                                elapsed_s=time.monotonic() - t0,
                                error_code="budget_blocked",
                                error_detail=reason,
                                session_id=sid,
                            )
                            self._emit_progress(rt, group_id, st_b)
                            return {
                                "ok": False,
                                "agent_id": aid,
                                "name": mname,
                                "engine": engine,
                                "error_code": "budget_blocked",
                                "error_detail": reason,
                                "output": f"⚠️ **{mname} bị chặn bởi AI-OS PRO Budget Gate**: {reason}",
                                "elapsed_s": time.monotonic() - t0,
                            }
                        aios_header = str(aios_ctx.get("header") or "").strip()

        parts: list[str] = [
            f"[NHÓM MULTI-AGENT: {group['name']} | Vai trò của bạn: {mname} ({member.get('role_in_group') or engine})]",
            "Hãy trả lời trực tiếp, súc tích, có cấu trúc rõ ràng cho cả nhóm (không cần chào hỏi dài dòng).",
        ]
        if aios_header:
            parts.append(aios_header)
        try:
            if getattr(rt, "studio_vault", None) is not None:
                vault_hint = await asyncio.to_thread(
                    rt.studio_vault.build_capability_prompt_hint,
                    prompt_text,
                    agent_id=engine,
                )
                if vault_hint:
                    parts.append(vault_hint)
        except Exception:
            pass
        if capsule:
            parts.append(f"[Bộ nhớ chung dự án]:\n{capsule}")
        if shared_context:
            parts.append(f"[Trao đổi & bàn giao trong nhóm]:\n{shared_context}")
        parts.append(f"[Yêu cầu]:\n{prompt_text}")
        full_prompt = "\n\n".join(parts)

        start_seq = await rt.bus.latest_seq(sid)
        try:
            await adapter.start_prompt(sid, full_prompt, cwd=cwd, profile=profile)
        except Exception as exc:
            self._active_member_sessions.get(group_id, set()).discard((engine, sid))
            rt.store.update_session_status(sid, "idle")
            code, lbl = _classify_error(str(exc))
            detail = f"{lbl}: {exc}"
            st = self._set_member_state(
                group_id,
                aid,
                state="failed",
                elapsed_s=time.monotonic() - t0,
                error_code=code,
                error_detail=detail,
                session_id=sid,
            )
            self._emit_progress(rt, group_id, st)
            return {
                "ok": False,
                "agent_id": aid,
                "name": mname,
                "engine": engine,
                "error_code": code,
                "error_detail": detail,
                "output": f"⚠️ **{mname} gặp lỗi khi gửi lệnh**: {detail}",
                "elapsed_s": time.monotonic() - t0,
            }

        deltas: list[str] = []
        final_text = ""
        error_text = ""
        current_tool = "Đang suy luận"
        last_push = 0.0

        async def _consume() -> None:
            nonlocal final_text, error_text, current_tool, last_push
            async for ev in rt.bus.subscribe(sid, after_seq=start_seq):
                et = ev.type
                ed = ev.data or {}
                if et == "message.delta":
                    d = str(ed.get("delta") or "")
                    if d:
                        deltas.append(d)
                elif et == "message.final":
                    t = str(ed.get("text") or "")
                    if t:
                        final_text = t
                elif et in ("tool.started", "tool.updated"):
                    tname = str(ed.get("title") or "").strip()
                    if tname:
                        current_tool = tname[:60]
                elif et == "error":
                    msg = str(ed.get("message") or "").strip()
                    if msg:
                        error_text = msg
                elif et == "done":
                    break

                now_m = time.monotonic()
                if now_m - last_push >= self._PROGRESS_THROTTLE_S:
                    last_push = now_m
                    preview = "".join(deltas).strip()[-320:] or final_text.strip()[-320:]
                    st_live = self._set_member_state(
                        group_id,
                        aid,
                        state="running",
                        current_tool=current_tool,
                        elapsed_s=now_m - t0,
                        partial_preview=preview,
                        session_id=sid,
                    )
                    self._emit_progress(rt, group_id, st_live)

        try:
            await asyncio.wait_for(_consume(), timeout=self._MEMBER_TIMEOUT_S)
        except asyncio.TimeoutError:
            with suppress(Exception):
                await adapter.stop_session(sid)
            partial = ("".join(deltas).strip() or final_text.strip())
            if not partial:
                error_text = f"Quá thời gian phản hồi ({int(self._MEMBER_TIMEOUT_S)}s)."
        except asyncio.CancelledError:
            with suppress(Exception):
                await adapter.stop_session(sid)
            self._set_member_state(
                group_id,
                aid,
                state="idle",
                elapsed_s=time.monotonic() - t0,
                session_id=sid,
            )
            raise
        finally:
            self._active_member_sessions.get(group_id, set()).discard((engine, sid))
            rt.store.update_session_status(sid, "idle")

        elapsed = time.monotonic() - t0
        output = ("".join(deltas).strip() or final_text.strip())

        if not output:
            reason = error_text or "Agent kết thúc nhưng không trả về nội dung văn bản."
            code, lbl = _classify_error(reason)
            detail = f"{lbl}: {reason}" if lbl.lower() not in reason.lower() else reason
            st_fail = self._set_member_state(
                group_id,
                aid,
                state="failed",
                elapsed_s=elapsed,
                error_code=code,
                error_detail=detail,
                session_id=sid,
            )
            self._emit_progress(rt, group_id, st_fail)
            return {
                "ok": False,
                "agent_id": aid,
                "name": mname,
                "engine": engine,
                "error_code": code,
                "error_detail": detail,
                "output": f"⚠️ **{mname} bị lỗi** ({lbl}): {reason}",
                "elapsed_s": elapsed,
            }

        st_done = self._set_member_state(
            group_id,
            aid,
            state="done",
            current_tool="",
            elapsed_s=elapsed,
            partial_preview=output[-320:],
            session_id=sid,
        )
        self._emit_progress(rt, group_id, st_done)
        return {
            "ok": True,
            "agent_id": aid,
            "name": mname,
            "engine": engine,
            "output": output,
            "elapsed_s": elapsed,
            "session_id": sid,
        }

    def _select_members_for_text(self, text: str, members: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
        mentions = [m.lower() for m in re.findall(r"@([A-Za-z0-9_\-]+)", text or "")]
        if not mentions:
            return False, list(members)
        if any(t in ("all", "tatca", "everyone") for t in mentions):
            return True, list(members)
        matched = [
            m
            for m in members
            if any(
                tok in str(m.get("name") or "").lower()
                or tok in str(m.get("engine") or "").lower()
                or tok in str(m.get("profile") or "").lower()
                or tok in str(m.get("agent_id") or "").lower()
                for tok in mentions
            )
        ]
        return bool(matched), matched or []

    async def stop_group(self, rt: Any, group_id: str) -> bool:
        task = self._active_group_tasks.pop(group_id, None)
        was_running = task is not None and not task.done()
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=3.0)
        for eng, sid in list(self._active_member_sessions.pop(group_id, set())):
            with suppress(Exception):
                await rt.adapter_for(eng).stop_session(sid)
            with suppress(Exception):
                rt.store.update_session_status(sid, "idle")
        if self._get_pending_plan(group_id) is not None:
            self._clear_pending_plan(group_id, status="cancelled")
        self.set_group_status(group_id, "idle")
        if was_running:
            self.append_group_message(
                group_id,
                sender_role="system",
                sender_name="Hệ thống",
                content="⏹ Đã dừng toàn bộ tác vụ trong Group theo yêu cầu.",
                meta={"kind": "stopped"},
            )
        self._emit_updated(rt, group_id, "stopped")
        return was_running

    async def retry_member(
        self,
        rt: Any,
        group_id: str,
        agent_id: str,
        *,
        prompt: str = "",
    ) -> dict[str, Any]:
        group = self.get_group(group_id)
        if not group:
            raise KeyError("Không tìm thấy nhóm Agent.")
        if self.is_group_running(group_id):
            raise RuntimeError("Nhóm đang chạy tác vụ. Hãy chờ hoặc bấm Dừng nhóm trước.")
        member = next((m for m in (group.get("members") or []) if m.get("agent_id") == agent_id), None)
        if not member:
            raise KeyError(f"Không tìm thấy thành viên '{agent_id}' trong nhóm.")

        target_prompt = (prompt or "").strip()
        if not target_prompt:
            user_msgs = [m for m in (group.get("messages") or []) if m.get("sender_role") == "user"]
            if not user_msgs:
                raise ValueError("Chưa có yêu cầu nào trong nhóm để thử lại.")
            target_prompt = str(user_msgs[-1].get("content") or "").strip()

        self.set_group_status(group_id, "running")
        self._emit_updated(rt, group_id, "retry_started")

        async def _do_retry() -> None:
            try:
                health = await self.get_agents_health(rt, force=True)
                capsule = self._build_handoff_capsule(group, limit=6)
                res = await self._run_member_streaming(
                    rt,
                    group,
                    member,
                    target_prompt,
                    health_map=health,
                    shared_context=capsule,
                )
                self.append_group_message(
                    group_id,
                    sender_role="agent",
                    sender_agent_id=member["agent_id"],
                    sender_name=member["name"],
                    engine=member["engine"],
                    content=res["output"],
                    meta={
                        "error": not res["ok"],
                        "error_code": res.get("error_code", ""),
                        "elapsed_s": round(float(res.get("elapsed_s") or 0), 1),
                        "retry": True,
                    },
                )
            finally:
                self.set_group_status(group_id, "idle")
                self._emit_updated(rt, group_id, "retry_done")

        self._active_group_tasks[group_id] = asyncio.create_task(_do_retry())
        return {"ok": True, "group_id": group_id, "agent_id": agent_id}

    async def _execute_dag_waves(
        self,
        rt: Any,
        group: dict[str, Any],
        *,
        clean_prompt: str,
        lead: dict[str, Any],
        assignments: list[dict[str, Any]],
        by_id: dict[str, dict[str, Any]],
        health: dict[str, dict[str, Any]],
        capsule: str = "",
    ) -> None:
        group_id = str(group["group_id"])
        waves = _compute_waves(assignments)

        def _post_res(m: dict[str, Any], res: dict[str, Any], *, role: str = "agent", extra_meta: dict[str, Any] | None = None) -> None:
            meta: dict[str, Any] = {
                "error": not res["ok"],
                "error_code": res.get("error_code", ""),
                "elapsed_s": round(float(res.get("elapsed_s") or 0), 1),
            }
            if extra_meta:
                meta.update(extra_meta)
            self.append_group_message(
                group_id,
                sender_role=role,
                sender_agent_id=m["agent_id"],
                sender_name=m["name"],
                engine=m["engine"],
                content=res["output"],
                meta=meta,
            )
            self._emit_updated(rt, group_id, "member_replied")

        blackboard: dict[str, dict[str, Any]] = {}
        summary_blocks: list[str] = []
        for wave in waves:
            async def _exec(it: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
                tm = by_id[it["agent_id"]]
                handoff = "\n".join(
                    f"- [{dep}] ({blackboard[dep]['name']}): {blackboard[dep]['output'][:800]}"
                    for dep in (it.get("depends_on") or [])
                    if dep in blackboard
                )
                ctx = "\n".join(x for x in (capsule, handoff) if x)
                r = await self._run_member_streaming(rt, group, tm, it["task"], health_map=health, shared_context=ctx)
                return it, r

            wave_out = await asyncio.gather(*(_exec(it) for it in wave))
            for it, r in wave_out:
                tm = by_id[it["agent_id"]]
                blackboard[it["id"]] = {"name": tm["name"], **r}
                _post_res(
                    tm,
                    r,
                    role="lead" if tm["agent_id"] == lead["agent_id"] else "agent",
                    extra_meta={"task_id": it["id"]},
                )
                if r["ok"]:
                    summary_blocks.append(f"=== [{it['id']}] {tm['name']} ===\n{r['output'][:1500]}")

        if len(summary_blocks) >= 2:
            synth_prompt = (
                f"Tổng kết kết quả thực hiện của nhóm cho yêu cầu: \"{clean_prompt}\"\n\n"
                + "\n\n".join(summary_blocks)
                + "\n\nTrình bày ngắn gọn, rõ ràng kết quả cuối cùng và bước tiếp theo."
            )
            sres = await self._run_member_streaming(rt, group, lead, synth_prompt, health_map=health)
            if sres["ok"]:
                _post_res(lead, sres, role="lead", extra_meta={"kind": "synthesis"})

    async def approve_pending_plan(
        self,
        rt: Any,
        group_id: str,
        *,
        modified_assignments: list[dict[str, Any]] | None = None,
        sender_name: str = "Bạn",
    ) -> dict[str, Any]:
        group = self.get_group(group_id)
        if not group:
            raise KeyError("Không tìm thấy nhóm Agent.")
        if self.is_group_running(group_id):
            raise RuntimeError("Nhóm đang chạy tác vụ khác.")
        pending = self._get_pending_plan(group_id)
        if not pending:
            raise ValueError("Không có kế hoạch nào đang chờ duyệt trong nhóm này.")

        members = list(group.get("members") or [])
        by_id = {m["agent_id"]: m for m in members}
        raw_assignments = modified_assignments if isinstance(modified_assignments, list) and modified_assignments else list(pending.get("assignments") or [])
        valid_assignments: list[dict[str, Any]] = []
        for idx, it in enumerate(raw_assignments):
            if not isinstance(it, dict):
                continue
            aid = str(it.get("agent_id") or "").strip()
            task = str(it.get("task") or "").strip()
            if aid in by_id and task:
                valid_assignments.append(
                    {
                        "id": str(it.get("id") or f"t{idx + 1}"),
                        "agent_id": aid,
                        "task": task,
                        "depends_on": [str(d) for d in (it.get("depends_on") or []) if str(d).strip()],
                    }
                )
        if not valid_assignments:
            raise ValueError("Danh sách công việc sau khi chỉnh sửa không có mục nào hợp lệ.")

        valid_ids = {x["id"] for x in valid_assignments}
        for x in valid_assignments:
            x["depends_on"] = [d for d in x["depends_on"] if d in valid_ids and d != x["id"]]

        lead_id = str(pending.get("lead_agent_id") or group.get("lead_agent_id") or members[0]["agent_id"])
        lead = by_id.get(lead_id) or members[0]
        waves = _compute_waves(valid_assignments)

        self._clear_pending_plan(group_id, status="approved")
        self.append_group_message(
            group_id,
            sender_role="system",
            sender_name="Hệ thống",
            content=f"✅ **{sender_name} đã duyệt kế hoạch** — bắt đầu thực thi {len(valid_assignments)} việc qua {len(waves)} đợt.",
            meta={"kind": "plan_approved", "plan_id": pending.get("plan_id", "")},
        )
        self.set_group_status(group_id, "running")
        self._emit_updated(rt, group_id, "plan_approved")

        async def _run_approved() -> None:
            try:
                health = await self.get_agents_health(rt, force=False)
                await self._execute_dag_waves(
                    rt,
                    group,
                    clean_prompt=str(pending.get("user_prompt") or ""),
                    lead=lead,
                    assignments=valid_assignments,
                    by_id=by_id,
                    health=health,
                    capsule=str(pending.get("capsule_text") or ""),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Approved plan execution failed for %s", group_id)
                self.append_group_message(
                    group_id,
                    sender_role="system",
                    sender_name="Hệ thống",
                    content=f"⚠️ Lỗi khi chạy kế hoạch đã duyệt: {exc}",
                    meta={"kind": "error"},
                )
            finally:
                self.set_group_status(group_id, "idle")
                self._emit_updated(rt, group_id, "idle")

        self._active_group_tasks[group_id] = asyncio.create_task(_run_approved())
        return {"ok": True, "group_id": group_id, "assignments_count": len(valid_assignments), "waves_count": len(waves)}

    def reject_pending_plan(
        self,
        rt: Any,
        group_id: str,
        *,
        reason: str = "",
        sender_name: str = "Bạn",
    ) -> dict[str, Any]:
        group = self.get_group(group_id)
        if not group:
            raise KeyError("Không tìm thấy nhóm Agent.")
        pending = self._get_pending_plan(group_id)
        if not pending:
            raise ValueError("Không có kế hoạch nào đang chờ duyệt.")
        self._clear_pending_plan(group_id, status="rejected")
        self.set_group_status(group_id, "idle")
        note = f": {reason.strip()}" if reason.strip() else "."
        self.append_group_message(
            group_id,
            sender_role="system",
            sender_name="Hệ thống",
            content=f"↩️ **{sender_name} đã từ chối kế hoạch**{note} Bạn có thể gửi yêu cầu chỉnh sửa để Lead lập lại.",
            meta={"kind": "plan_rejected", "plan_id": pending.get("plan_id", ""), "reason": reason.strip()},
        )
        self._emit_updated(rt, group_id, "plan_rejected")
        return {"ok": True, "group_id": group_id, "rejected": True}

    async def dispatch_group_message(
        self,
        rt: Any,
        group_id: str,
        *,
        text: str,
        sender_name: str = "Bạn",
    ) -> dict[str, Any]:
        group = self.get_group(group_id)
        if not group:
            raise KeyError("Không tìm thấy nhóm Agent.")
        if self.is_group_running(group_id):
            raise RuntimeError("Nhóm đang xử lý lượt trước. Hãy chờ hoặc bấm Dừng nhóm.")
        clean = (text or "").strip()
        if not clean:
            raise ValueError("Nội dung tin nhắn không được để trống.")

        msg = self.append_group_message(
            group_id,
            sender_role="user",
            sender_name=sender_name,
            content=clean,
        )
        user_msg_id = int(msg["id"])
        self.set_group_status(group_id, "running")
        self._emit_updated(rt, group_id, "user_message")

        async def _orchestrate() -> None:
            try:
                members: list[dict[str, Any]] = list(group.get("members") or [])
                mode = str(group.get("mode") or "lead_dag")
                has_explicit_mention, matched = self._select_members_for_text(clean, members)

                if has_explicit_mention:
                    selected = matched
                elif mode == "mention_manual":
                    tags = ", ".join(f"@{m['engine']}" for m in members)
                    self.append_group_message(
                        group_id,
                        sender_role="system",
                        sender_name="Hệ thống",
                        content=f"Nhóm đang ở chế độ gọi theo @mention. Hãy gắn thẻ @all hoặc: {tags}.",
                        meta={"kind": "notice"},
                    )
                    return
                else:
                    selected = members

                health = await self.get_agents_health(rt, force=False)
                capsule = self._build_handoff_capsule(group, exclude_msg_id=user_msg_id, limit=6)

                # Mark selected queued before launching
                for m in selected:
                    st_q = self._set_member_state(group_id, m["agent_id"], state="queued")
                    self._emit_progress(rt, group_id, st_q)

                def _post_res(m: dict[str, Any], res: dict[str, Any], *, role: str = "agent", extra_meta: dict[str, Any] | None = None) -> None:
                    meta = {
                        "error": not res["ok"],
                        "error_code": res.get("error_code", ""),
                        "elapsed_s": round(float(res.get("elapsed_s") or 0), 1),
                    }
                    if extra_meta:
                        meta.update(extra_meta)
                    self.append_group_message(
                        group_id,
                        sender_role=role,
                        sender_agent_id=m["agent_id"],
                        sender_name=m["name"],
                        engine=m["engine"],
                        content=res["output"],
                        meta=meta,
                    )
                    self._emit_updated(rt, group_id, "member_replied")

                if mode == "parallel_council" or (has_explicit_mention and len(selected) > 1):
                    results = await asyncio.gather(
                        *(
                            self._run_member_streaming(
                                rt,
                                group,
                                m,
                                clean,
                                health_map=health,
                                shared_context=capsule,
                            )
                            for m in selected
                        ),
                        return_exceptions=True,
                    )
                    ok_blocks: list[str] = []
                    council_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
                    for m, res in zip(selected, results):
                        if isinstance(res, asyncio.CancelledError):
                            raise res
                        if isinstance(res, Exception):
                            code, lbl = _classify_error(str(res))
                            res_obj = {
                                "ok": False,
                                "error_code": code,
                                "output": f"⚠️ **{m['name']} lỗi ({lbl})**: {res}",
                                "elapsed_s": 0.0,
                            }
                            self._set_member_state(group_id, m["agent_id"], state="failed", error_code=code, error_detail=str(res))
                            _post_res(m, res_obj)
                            council_pairs.append((m, res_obj))
                        else:
                            _post_res(m, res)
                            council_pairs.append((m, res))
                            if res["ok"]:
                                ok_blocks.append(f"=== {m['name']} ({m['engine']}) ===\n{res['output'][:1600]}")

                    # Optional Lead synthesis when >= 2 members returned real answers
                    synth_text = ""
                    if mode == "parallel_council" and len(ok_blocks) >= 2:
                        lead_id = str(group.get("lead_agent_id") or "")
                        lead = next((m for m in selected if m["agent_id"] == lead_id and (health.get(lead_id) or {}).get("online", True)), None)
                        if lead is None:
                            lead = next((m for m in selected if (health.get(m["agent_id"]) or {}).get("online", True)), None)
                        if lead is not None:
                            synth_prompt = (
                                f"Bạn là Trưởng nhóm ({lead['name']}). Hãy tổng hợp ngắn gọn câu trả lời của các Agent "
                                f"cho yêu cầu: \"{clean}\"\n\n"
                                + "\n\n".join(ok_blocks)
                                + "\n\nNêu rõ: (1) Điểm đồng thuận chính, (2) Điểm khác biệt/bổ sung, (3) Khuyến nghị hành động cuối cùng."
                            )
                            sres = await self._run_member_streaming(rt, group, lead, synth_prompt, health_map=health)
                            if sres["ok"]:
                                synth_text = str(sres["output"] or "")
                                _post_res(lead, sres, role="lead", extra_meta={"kind": "synthesis"})

                    # Deterministic 0-LLM Consensus Card for parallel_council rounds
                    if mode == "parallel_council" and len(council_pairs) >= 2:
                        card = _build_consensus_card(council_pairs, synthesis_text=synth_text, prompt=clean)
                        self.append_group_message(
                            group_id,
                            sender_role="system",
                            sender_name="Bảng đồng thuận",
                            content=(
                                f"Tổng hợp đối chiếu {card['ok_count']}/{card['total_count']} Agent "
                                f"· Mức độ đồng thuận: {card['agreement_score']}%"
                            ),
                            meta={"kind": "consensus", "consensus": card},
                        )
                        self._emit_updated(rt, group_id, "consensus_posted")

                elif mode == "aios_pro" and getattr(rt, "aios_hub", None) is not None:
                    aios = rt.aios_hub
                    cwd = str(group.get("workspace_cwd") or "")
                    group_intent = aios.classify_aios_intent(clean)
                    effective_clean = str(group_intent.get("clean_prompt") or clean)
                    group_tier = str(group_intent.get("tier") or "light")

                    if group_tier != "full":
                        # Fast-Path for greetings / lightweight Q&A: single responder, no task/pipeline/QC overhead
                        roled_online = [
                            (aios.infer_role_id(m), m)
                            for m in selected
                            if (health.get(m["agent_id"]) or {}).get("online", True)
                        ]
                        responder = next((m for rid, m in roled_online if rid == "assistant"), None)
                        if responder is None:
                            lead_id = str(group.get("lead_agent_id") or "")
                            responder = next((m for _, m in roled_online if m["agent_id"] == lead_id), None)
                        if responder is None:
                            responder = roled_online[0][1] if roled_online else selected[0]

                        for other in selected:
                            if other["agent_id"] != responder["agent_id"]:
                                st_idle = self._set_member_state(group_id, other["agent_id"], state="idle")
                                self._emit_progress(rt, group_id, st_idle)

                        res = await self._run_member_streaming(
                            rt,
                            group,
                            responder,
                            effective_clean,
                            health_map=health,
                            shared_context=capsule,
                        )
                        _post_res(
                            responder,
                            res,
                            extra_meta={
                                "aios_fast_path": True,
                                "aios_tier": group_tier,
                                "aios_reason": str(group_intent.get("reason") or ""),
                            },
                        )
                    else:
                        policy = await asyncio.to_thread(
                            aios.get_effective_policy,
                            project_id=group_id,
                            group_id=group_id,
                        )
                        pcfg = policy.get("config") if isinstance(policy.get("config"), dict) else {}
                        stages = [str(s).strip().lstrip("@").lower() for s in (pcfg.get("pipeline_stages") or ["assistant", "analyst", "reviewer", "designer", "developer", "qc"])]
                        budget_cfg = pcfg.get("budget") if isinstance(pcfg.get("budget"), dict) else {}
                        qc_cfg = pcfg.get("qc") if isinstance(pcfg.get("qc"), dict) else {}

                        task_res = await asyncio.to_thread(
                            aios.call,
                            "create_task",
                            {
                                "project_id": group_id,
                                "title": effective_clean[:120],
                                "description": effective_clean,
                                "priority": "P2",
                                "cwd": cwd,
                                "max_calls": int(budget_cfg.get("max_calls") or 12),
                                "max_input_tokens": int(budget_cfg.get("max_input_tokens") or 80000),
                                "max_output_tokens": int(budget_cfg.get("max_output_tokens") or 20000),
                            },
                            engine="groups",
                        )
                        task_id = str(task_res.get("task_id") or "")
                        if task_id:
                            for st_next in ("TRIAGED", "READY", "RUNNING"):
                                await asyncio.to_thread(
                                    aios.call,
                                    "transition_task",
                                    {"task_id": task_id, "to_state": st_next, "actor": "orchestrator", "reason": f"Group {group['name']} (aios_pro)"},
                                    engine="groups",
                                )

                        # Map members to AI-OS PRO roles & order according to active policy `pipeline_stages`
                        roled_members = [(aios.infer_role_id(m), m) for m in selected]
                        ordered_plan: list[tuple[str, dict[str, Any]]] = []
                        used_aids: set[str] = set()
                        for stg in stages:
                            for rid, m in roled_members:
                                if rid == stg and m["agent_id"] not in used_aids:
                                    ordered_plan.append((rid, m))
                                    used_aids.add(m["agent_id"])
                        if not ordered_plan:
                            ordered_plan = roled_members

                        preset_lbl = str(policy.get("preset") or "standard")
                        pol_ver = policy.get("version", 1)
                        stage_summary = " → ".join(f"@{r} ({m['name']})" for r, m in ordered_plan)
                        self.append_group_message(
                            group_id,
                            sender_role="system",
                            sender_name="AI-OS PRO",
                            content=(
                                f"🛡️ **Khởi chạy AI-OS PRO** · Task: `{task_id or 'N/A'}` · Policy: **`{preset_lbl}` v{pol_ver}**\n"
                                f"- Luồng vai trò: {stage_summary}\n"
                                f"- Budget mode: `{budget_cfg.get('mode', 'warn')}` · User duyệt COMPLETED: `{'Bật' if qc_cfg.get('require_user_approval') else 'Theo QC Gate'}`"
                            ),
                            meta={"kind": "aios_start", "task_id": task_id, "policy_preset": preset_lbl},
                        )
                        self._emit_updated(rt, group_id, "aios_started")

                        acc = capsule
                        has_qc_member = False
                        budget_blocked = False
                        budget_mode = str(budget_cfg.get("mode") or "warn")

                        for rid, m in ordered_plan:
                            if rid == "qc":
                                has_qc_member = True
                            role_contract = aios.build_role_prompt(rid, policy=policy, task_id=task_id)
                            step_prompt = f"{role_contract}\n\n[Yêu cầu gốc]:\n{effective_clean}"
                            res = await self._run_member_streaming(
                                rt,
                                group,
                                m,
                                step_prompt,
                                health_map=health,
                                shared_context=acc,
                            )
                            _post_res(m, res, extra_meta={"aios_role": rid, "task_id": task_id})

                            # Record token estimate & enforce budget gate
                            in_est = max(1, (len(step_prompt) + len(acc)) // 4)
                            out_est = max(0, len(str(res.get("output") or "")) // 4)
                            if task_id:
                                usage_res = await asyncio.to_thread(
                                    aios.call,
                                    "record_usage",
                                    {
                                        "project_id": group_id,
                                        "task_id": task_id,
                                        "session_id": group_id,
                                        "agent": rid,
                                        "provider": str(m.get("engine") or "group"),
                                        "model": str(m.get("engine") or ""),
                                        "input_tokens": in_est,
                                        "output_tokens": out_est,
                                        "latency_ms": int(float(res.get("elapsed_s") or 0) * 1000),
                                        "status": "ok" if res["ok"] else "error",
                                    },
                                    engine=str(m.get("engine") or "groups"),
                                )
                                bchk = usage_res.get("budget") if isinstance(usage_res, dict) else None
                                if isinstance(bchk, dict) and bchk.get("exceeded"):
                                    self.append_group_message(
                                        group_id,
                                        sender_role="system",
                                        sender_name="AI-OS PRO Budget",
                                        content=f"⚠️ **Cảnh báo ngân sách** (`{task_id}`): {bchk.get('reason')}",
                                        meta={"kind": "aios_budget", "task_id": task_id},
                                    )
                                    if budget_mode == "block":
                                        budget_blocked = True
                                        await asyncio.to_thread(
                                            aios.call,
                                            "transition_task",
                                            {"task_id": task_id, "to_state": "BLOCKED_BUDGET", "actor": "orchestrator", "reason": str(bchk.get("reason") or "Budget exceeded")},
                                            engine="groups",
                                        )
                                        break

                            if res["ok"]:
                                acc = (acc + f"\n- [@{rid} · {m['name']}]: {res['output'][:600]}").strip()[-2200:]
                            elif task_id:
                                await asyncio.to_thread(
                                    aios.call,
                                    "log_error",
                                    {
                                        "task_id": task_id,
                                        "agent": rid,
                                        "category": "external_api_failure" if res.get("error_code") in ("quota", "offline", "timeout") else "invalid_output",
                                        "symptom": str(res.get("error_detail") or res.get("output") or "")[:300],
                                    },
                                    engine=str(m.get("engine") or "groups"),
                                )

                        if task_id and not budget_blocked:
                            for st_next in ("VALIDATING", "QC_PENDING", "QC_RUNNING"):
                                await asyncio.to_thread(
                                    aios.call,
                                    "transition_task",
                                    {"task_id": task_id, "to_state": st_next, "actor": "orchestrator", "reason": "Chuyển sang kiểm tra QC Gate"},
                                    engine="groups",
                                )
                            qc_res = await asyncio.to_thread(
                                aios.call,
                                "qc_evaluate",
                                {"task_id": task_id, "cwd": cwd, "check_scope": bool(cwd)},
                                engine="groups",
                            )
                            qc_status = str(qc_res.get("qc_status") or "BLOCKED").upper()
                            next_state = "PASSED" if qc_status == "PASS" else ("FAILED" if qc_status == "FAIL" else "BLOCKED")
                            await asyncio.to_thread(
                                aios.call,
                                "transition_task",
                                {"task_id": task_id, "to_state": next_state, "actor": "qc", "reason": str(qc_res.get("decision") or "")},
                                engine="groups",
                            )
                            final_note = ""
                            if qc_status == "PASS":
                                if has_qc_member and qc_cfg.get("allow_qc_complete", True) and not qc_cfg.get("require_user_approval", False):
                                    await asyncio.to_thread(
                                        aios.call,
                                        "transition_task",
                                        {"task_id": task_id, "to_state": "COMPLETED", "actor": "qc", "reason": "QC Gate PASS"},
                                        engine="groups",
                                    )
                                    final_note = "\n- Trạng thái cuối: **`COMPLETED`** (QC Gate PASS)."
                                else:
                                    final_note = "\n- Trạng thái cuối: **`PASSED`** — chờ bạn duyệt **`COMPLETED`** trong màn **AI-OS PRO**."
                            else:
                                final_note = f"\n- Trạng thái cuối: **`{next_state}`** — {qc_res.get('decision', '')}"
                            self.append_group_message(
                                group_id,
                                sender_role="system",
                                sender_name="AI-OS PRO QC Gate",
                                content=f"🧪 **Kết quả QC Gate (`{task_id}`): `{qc_status}`**{final_note}",
                                meta={"kind": "aios_qc", "task_id": task_id, "qc_status": qc_status},
                            )
                            self._emit_updated(rt, group_id, "aios_qc_done")

                elif mode == "sequential_pipeline" or len(selected) == 1:
                    acc = capsule
                    for m in selected:
                        res = await self._run_member_streaming(
                            rt,
                            group,
                            m,
                            clean,
                            health_map=health,
                            shared_context=acc,
                        )
                        _post_res(m, res)
                        if res["ok"]:
                            acc = (acc + f"\n- [{m['name']}]: {res['output'][:500]}").strip()[-1800:]

                else:
                    # Real `lead_dag`: Lead emits JSON plan -> waves run -> Lead synthesizes
                    lead_id = str(group.get("lead_agent_id") or selected[0]["agent_id"])
                    lead = next((m for m in selected if m["agent_id"] == lead_id), selected[0])
                    online_selected = [m for m in selected if (health.get(m["agent_id"]) or {}).get("online", True)]
                    if not online_selected:
                        self.append_group_message(
                            group_id,
                            sender_role="system",
                            sender_name="Hệ thống",
                            content="⚠️ Tất cả Agent trong nhóm hiện đang OFF hoặc lỗi kết nối.",
                            meta={"kind": "error"},
                        )
                        return
                    if lead not in online_selected:
                        lead = online_selected[0]

                    roster_desc = "\n".join(
                        f'- agent_id="{m["agent_id"]}" | name="{m["name"]}" | engine="{m["engine"]}" | role="{m.get("role_in_group") or ""}"'
                        for m in online_selected
                    )
                    plan_prompt = (
                        f"Bạn là TRƯỞNG NHÓM ({lead['name']}). Các Agent đang ONLINE trong nhóm:\n{roster_desc}\n\n"
                        f"Yêu cầu của người dùng:\n{clean}\n\n"
                        "Hãy lập kế hoạch phân công DAG dạng JSON duy nhất (không giải thích dài ngoài JSON):\n"
                        "```json\n"
                        '{"plan_summary":"Tóm tắt ngắn","assignments":[{"id":"t1","agent_id":"<id>","task":"<việc cụ thể>","depends_on":[]}]}\n'
                        "```"
                    )
                    plan_res = await self._run_member_streaming(rt, group, lead, plan_prompt, health_map=health, shared_context=capsule)
                    if not plan_res["ok"]:
                        _post_res(lead, plan_res, role="lead")
                        return

                    parsed = _extract_lead_agent_plan(plan_res["output"], {m["agent_id"] for m in online_selected})
                    if not parsed:
                        _post_res(lead, plan_res, role="lead")
                        return

                    summary, assignments = parsed
                    waves = _compute_waves(assignments)
                    by_id = {m["agent_id"]: m for m in online_selected}
                    lines = [f"🎯 **Kế hoạch DAG ({lead['name']} · {len(waves)} đợt)**: {summary or 'Phân công nhóm'}"]
                    for wi, wave in enumerate(waves, start=1):
                        if len(waves) > 1:
                            lines.append(f"**Đợt {wi}**")
                        for it in wave:
                            m = by_id[it["agent_id"]]
                            dep = f" *(chờ {', '.join(it['depends_on'])})*" if it.get("depends_on") else ""
                            lines.append(f"• `[{it['id']}]` **@{m['name']}**{dep}: {it['task']}")
                    plan_id = f"plan_{secrets.token_hex(4)}"
                    need_approval = bool(group.get("require_approval"))
                    self.append_group_message(
                        group_id,
                        sender_role="lead",
                        sender_agent_id=lead["agent_id"],
                        sender_name=lead["name"],
                        engine=lead["engine"],
                        content="\n".join(lines),
                        meta={
                            "kind": "plan",
                            "plan_id": plan_id,
                            "require_approval": need_approval,
                            "assignments": assignments,
                            "waves": waves,
                        },
                    )

                    if need_approval:
                        self._save_pending_plan(
                            group_id,
                            plan_id=plan_id,
                            user_prompt=clean,
                            lead_agent_id=lead["agent_id"],
                            lead_name=lead["name"],
                            summary=summary or "Phân công nhóm",
                            assignments=assignments,
                            waves=waves,
                            capsule_text=capsule,
                        )
                        self.set_group_status(group_id, "awaiting_approval")
                        self._emit_updated(rt, group_id, "awaiting_approval")
                        return

                    self._emit_updated(rt, group_id, "plan_posted")
                    await self._execute_dag_waves(
                        rt,
                        group,
                        clean_prompt=clean,
                        lead=lead,
                        assignments=assignments,
                        by_id=by_id,
                        health=health,
                        capsule=capsule,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Agent group orchestration error for %s", group_id)
                self.append_group_message(
                    group_id,
                    sender_role="system",
                    sender_name="Hệ thống",
                    content=f"⚠️ Lỗi điều phối nhóm: {exc}",
                    meta={"kind": "error"},
                )
            finally:
                if self._get_pending_plan(group_id) is None:
                    self.set_group_status(group_id, "idle")
                    self._emit_updated(rt, group_id, "idle")

        task = asyncio.create_task(_orchestrate())
        self._active_group_tasks[group_id] = task
        return {"ok": True, "message": msg, "group_id": group_id}
