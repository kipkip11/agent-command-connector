from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import struct
import subprocess
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .session_store import SessionStore

_ENGINE_LABELS: dict[str, str] = {
    "antigravity": "Antigravity IDE",
    "hq": "HQ Agent",
    "hermes": "Hermes Agent",
    "harness": "DeepSeek Harness",
}

_QUOTA_ERROR_MARKERS = (
    "quota reached",
    "individual quota",
    "insufficient_quota",
    "exceeded your current quota",
    "rate limit",
    "rate_limit",
    "http 429",
    "status 429",
    "too many requests",
    "credit balance is too low",
    "out of tokens",
    "hết quota",
    "hết token",
)


def is_quota_exhausted_error(text: str | None) -> bool:
    low = (text or "").lower()
    return any(m in low for m in _QUOTA_ERROR_MARKERS)


def _engine_label(engine: str) -> str:
    return _ENGINE_LABELS.get((engine or "").strip().lower(), engine or "Agent")

_FILE_PATH_RE = re.compile(
    r"(?:(?:/Users/|/home/|/var/|/tmp/|/opt/|/etc/|[A-Za-z]:\\)[^\s'\"`<>|,;:\)\]]{2,180}|"
    r"\b[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}\b)"
)


_VEC_DIMS = 256


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", (text or "").replace("đ", "d").replace("Đ", "D"))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _local_text_embedding(text: str, dims: int = _VEC_DIMS) -> list[float]:
    """Deterministic zero-token L2-normalized local embedding (accent-folded words + char n-grams)."""
    norm = _strip_accents(text).lower()
    tokens = [t for t in re.split(r"[^a-z0-9_]+", norm) if len(t) >= 2]
    if not tokens:
        return [0.0] * dims
    vec = [0.0] * dims

    def _add(feat: str, weight: float) -> None:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dims
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight

    for tok in tokens:
        _add(f"w:{tok}", 2.0)
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                _add(f"c3:{tok[i:i+3]}", 0.7)
        if len(tok) >= 4:
            for i in range(len(tok) - 3):
                _add(f"c4:{tok[i:i+4]}", 0.5)

    mag = math.sqrt(sum(v * v for v in vec))
    if mag > 0.0:
        inv = 1.0 / mag
        vec = [v * inv for v in vec]
    return vec


def _pack_f32(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_workspace_cwd(cwd: str | None) -> str:
    raw = (cwd or "").strip()
    if not raw:
        return ""
    if raw == "/" or (len(raw) == 3 and raw.endswith(":\\")):
        return raw
    return raw.rstrip("/\\")


def _truncate(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if len(s) <= max_chars:
        return s
    return s[: max(0, max_chars - 1)].rstrip() + "…"


def _extract_file_refs(text: str, max_items: int = 10) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for m in _FILE_PATH_RE.finditer(text or ""):
        cand = m.group(0).rstrip(".,;:)]}\"'`")
        if cand and cand not in seen:
            seen.add(cand)
            found.append(cand)
            if len(found) >= max_items:
                break
    return found


class MemoryHub:
    """Centralized Zero-Amnesia Memory Hub for Agent Gateway v2.11+.

    Solves amnesia across:
    1. Multi-hop Antigravity Google account switches (Gmail A -> Gmail B -> Gmail C)
       by reconstructing full session turns & tool activity directly from Gateway's
       central SQLite SessionStore (`events` table) rather than single-account files.
    2. Cross-engine & cross-session continuity (Antigravity <-> HQ Agent <-> Hermes <-> Harness)
       by persisting compact structured `shared_episodes` per workspace on every completed turn.
    """

    def __init__(
        self,
        store: SessionStore,
        db_path: Path | None = None,
        embed_fn: Callable[[str], list[float]] | None = None,
        on_flow_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._store = store
        self._embed_fn = embed_fn
        self._on_flow_event = on_flow_event
        resolved = db_path or getattr(store, "db_path", None) or getattr(store, "_db_path", None)
        if resolved is None:
            raise ValueError("MemoryHub requires a SessionStore with _db_path or an explicit db_path")
        self._db_path = Path(resolved)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._vec_enabled = False
        self._vec_dims = _VEC_DIMS
        self._init_schema()
        self._engine_switch_notes: dict[str, str] = {}

    def _emit_flow(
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
    ) -> None:
        if self._on_flow_event is None:
            return
        try:
            self._on_flow_event(
                {
                    "source": source,
                    "target": target,
                    "kind": kind,
                    "label": label,
                    "detail": detail,
                    "engine": engine,
                    "via": via,
                    "action": action,
                }
            )
        except Exception:
            pass

    def _embed_bytes(self, text: str) -> bytes:
        vec = self._embed_fn(text) if self._embed_fn is not None else _local_text_embedding(text, self._vec_dims)
        return _pack_f32(vec)

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shared_episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    workspace_cwd TEXT NOT NULL DEFAULT '',
                    profile TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    last_user_event_id TEXT NOT NULL DEFAULT '',
                    user_intent TEXT NOT NULL DEFAULT '',
                    actions_summary TEXT NOT NULL DEFAULT '',
                    files_touched TEXT NOT NULL DEFAULT '',
                    outcome_summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shared_episodes_cwd ON shared_episodes(workspace_cwd, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shared_episodes_session ON shared_episodes(session_id, id DESC)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_handoffs (
                    target_session_id TEXT PRIMARY KEY,
                    source_engine TEXT NOT NULL,
                    source_session_id TEXT NOT NULL,
                    target_engine TEXT NOT NULL,
                    workspace_cwd TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT 'manual',
                    seed_text TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            # Tier 1: Always-Warm Working State Capsule (fixed-budget <=450 tok per session/workspace)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS working_states (
                    scope_key TEXT PRIMARY KEY,
                    scope_kind TEXT NOT NULL DEFAULT 'session',
                    session_id TEXT NOT NULL DEFAULT '',
                    workspace_cwd TEXT NOT NULL DEFAULT '',
                    goal TEXT NOT NULL DEFAULT '',
                    current_step TEXT NOT NULL DEFAULT '',
                    next_step TEXT NOT NULL DEFAULT '',
                    decisions_json TEXT NOT NULL DEFAULT '[]',
                    files_touched_json TEXT NOT NULL DEFAULT '[]',
                    open_blockers_json TEXT NOT NULL DEFAULT '[]',
                    last_engine TEXT NOT NULL DEFAULT '',
                    last_model TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_working_states_cwd ON working_states(workspace_cwd, updated_at DESC)"
            )
            # Tier 2: Bi-temporal Shared Facts & Decisions with Provenance
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shared_facts (
                    fact_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL DEFAULT 'workspace',
                    workspace_cwd TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    topic TEXT NOT NULL DEFAULT '',
                    fact TEXT NOT NULL,
                    author_engine TEXT NOT NULL DEFAULT 'studio',
                    author_session_id TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 1.0,
                    superseded_by INTEGER DEFAULT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shared_facts_scope ON shared_facts(scope, workspace_cwd, superseded_by, updated_at DESC)"
            )
            self._fts_enabled = False
            try:
                self._conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS shared_facts_fts
                    USING fts5(topic, fact, content='shared_facts', content_rowid='fact_id')
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False
            # Tier 2b: Optional sqlite-vec hybrid vector index (graceful fallback if unavailable)
            self._vec_enabled = False
            try:
                import sqlite_vec  # type: ignore

                self._conn.enable_load_extension(True)
                try:
                    sqlite_vec.load(self._conn)
                finally:
                    self._conn.enable_load_extension(False)
                self._conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS shared_facts_vec
                    USING vec0(fact_id INTEGER PRIMARY KEY, embedding float[{self._vec_dims}])
                    """
                )
                self._vec_enabled = True
                # Backfill any existing active facts missing vector embeddings
                missing = self._conn.execute(
                    """
                    SELECT f.fact_id, f.topic, f.fact
                    FROM shared_facts f
                    LEFT JOIN shared_facts_vec v ON v.fact_id = f.fact_id
                    WHERE f.superseded_by IS NULL AND v.fact_id IS NULL
                    """
                ).fetchall()
                for mr in missing:
                    blob = self._embed_bytes(f"{mr['topic']} {mr['fact']}")
                    self._conn.execute(
                        "INSERT OR REPLACE INTO shared_facts_vec(fact_id, embedding) VALUES (?, ?)",
                        (int(mr["fact_id"]), blob),
                    )
            except Exception:
                self._vec_enabled = False
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def note_account_switch(self, engine: str, account_label: str) -> None:
        """Record the active account/profile label after a switch so handoff briefs mention it clearly."""
        clean = (account_label or "").strip()
        if clean:
            self._engine_switch_notes[engine] = clean

    def record_episode(
        self,
        *,
        session_id: str,
        engine: str,
        workspace_cwd: str = "",
        profile: str = "",
        model: str = "",
        last_user_event_id: str = "",
        user_intent: str = "",
        actions_summary: str = "",
        files_touched: str = "",
        outcome_summary: str = "",
    ) -> int | None:
        if not (user_intent.strip() or actions_summary.strip() or outcome_summary.strip()):
            return None
        norm_cwd = normalize_workspace_cwd(workspace_cwd)
        now = _utc_now()
        with self._lock:
            if last_user_event_id:
                existing = self._conn.execute(
                    """
                    SELECT id FROM shared_episodes
                    WHERE session_id = ? AND last_user_event_id = ?
                    LIMIT 1
                    """,
                    (session_id, last_user_event_id),
                ).fetchone()
                if existing:
                    self._conn.execute(
                        """
                        UPDATE shared_episodes
                        SET workspace_cwd = CASE WHEN ? != '' THEN ? ELSE workspace_cwd END,
                            profile = CASE WHEN ? != '' THEN ? ELSE profile END,
                            model = CASE WHEN ? != '' THEN ? ELSE model END,
                            actions_summary = ?,
                            files_touched = ?,
                            outcome_summary = ?,
                            created_at = ?
                        WHERE id = ?
                        """,
                        (
                            norm_cwd,
                            norm_cwd,
                            profile,
                            profile,
                            model,
                            model,
                            _truncate(actions_summary, 420),
                            _truncate(files_touched, 360),
                            _truncate(outcome_summary, 480),
                            now,
                            int(existing["id"]),
                        ),
                    )
                    self._conn.commit()
                    return int(existing["id"])

            cur = self._conn.execute(
                """
                INSERT INTO shared_episodes (
                    session_id, engine, workspace_cwd, profile, model, last_user_event_id,
                    user_intent, actions_summary, files_touched, outcome_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    engine,
                    norm_cwd,
                    profile or "",
                    model or "",
                    last_user_event_id or "",
                    _truncate(user_intent, 300),
                    _truncate(actions_summary, 420),
                    _truncate(files_touched, 360),
                    _truncate(outcome_summary, 480),
                    now,
                ),
            )
            self._conn.commit()
            ep_id = int(cur.lastrowid) if cur.lastrowid is not None else None

        # Deterministically warm Tier-1 Working State Capsule (0 LLM tokens!)
        try:
            self._warm_working_state_from_turn(
                session_id=session_id,
                workspace_cwd=norm_cwd,
                engine=engine,
                model=model,
                user_intent=user_intent,
                actions_summary=actions_summary,
                files_touched=files_touched,
                outcome_summary=outcome_summary,
            )
        except Exception:
            pass
        return ep_id

    # ------------------------------------------------------------------
    # Tier 1: Always-Warm Working State Capsule (Zero-Amnesia, <=450 tok)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_json_list(raw: Any) -> list[str]:
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                pass
        return []

    @staticmethod
    def _merge_unique_tail(existing: list[str], incoming: list[str], max_items: int) -> list[str]:
        merged = list(existing)
        seen = {x.lower() for x in merged}
        for item in incoming:
            clean = item.strip()
            if not clean:
                continue
            key = clean.lower()
            if key in seen:
                merged = [x for x in merged if x.lower() != key]
            seen.add(key)
            merged.append(clean)
        return merged[-max_items:]

    def _warm_working_state_from_turn(
        self,
        *,
        session_id: str,
        workspace_cwd: str,
        engine: str,
        model: str,
        user_intent: str,
        actions_summary: str,
        files_touched: str,
        outcome_summary: str,
    ) -> None:
        files_list = [f.strip() for f in (files_touched or "").split(",") if f.strip()]
        blockers: list[str] = []
        if is_quota_exhausted_error(outcome_summary):
            blockers.append(f"{_engine_label(engine)} hết quota/rate-limit — cần tiếp nối")
        elif any(m in (outcome_summary or "").lower() for m in ("traceback", "error:", "failed", "lỗi")):
            blockers.append(_truncate(outcome_summary, 160))

        decision_note = ""
        if outcome_summary.strip():
            decision_note = f"[{_engine_label(engine)}] {_truncate(outcome_summary, 180)}"

        targets: list[tuple[str, str]] = []
        if session_id:
            targets.append((f"session:{session_id}", "session"))
        if workspace_cwd:
            targets.append((f"workspace:{workspace_cwd}", "workspace"))

        now = _utc_now()
        with self._lock:
            for scope_key, scope_kind in targets:
                row = self._conn.execute(
                    "SELECT * FROM working_states WHERE scope_key = ?",
                    (scope_key,),
                ).fetchone()
                prev_files = self._parse_json_list(row["files_touched_json"]) if row else []
                prev_decisions = self._parse_json_list(row["decisions_json"]) if row else []
                prev_version = int(row["version"] or 0) if row else 0
                prev_goal = str(row["goal"] or "") if row else ""

                goal = _truncate(user_intent, 240) if user_intent.strip() else prev_goal
                current_step = (
                    _truncate(f"{actions_summary} → {outcome_summary}" if actions_summary else outcome_summary, 280)
                    if (actions_summary.strip() or outcome_summary.strip())
                    else (str(row["current_step"] or "") if row else "")
                )
                next_step = (
                    "Tiếp tục từ điểm vừa dừng và hoàn tất mục tiêu đang mở"
                    if blockers
                    else (str(row["next_step"] or "") if row else "")
                )
                merged_files = self._merge_unique_tail(prev_files, files_list, 14)
                merged_decisions = self._merge_unique_tail(
                    prev_decisions,
                    [decision_note] if decision_note else [],
                    6,
                )

                self._conn.execute(
                    """
                    INSERT INTO working_states (
                        scope_key, scope_kind, session_id, workspace_cwd,
                        goal, current_step, next_step,
                        decisions_json, files_touched_json, open_blockers_json,
                        last_engine, last_model, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scope_key) DO UPDATE SET
                        session_id = CASE WHEN excluded.session_id != '' THEN excluded.session_id ELSE working_states.session_id END,
                        workspace_cwd = CASE WHEN excluded.workspace_cwd != '' THEN excluded.workspace_cwd ELSE working_states.workspace_cwd END,
                        goal = excluded.goal,
                        current_step = excluded.current_step,
                        next_step = excluded.next_step,
                        decisions_json = excluded.decisions_json,
                        files_touched_json = excluded.files_touched_json,
                        open_blockers_json = excluded.open_blockers_json,
                        last_engine = excluded.last_engine,
                        last_model = excluded.last_model,
                        version = working_states.version + 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        scope_key,
                        scope_kind,
                        session_id,
                        workspace_cwd,
                        goal,
                        current_step,
                        next_step,
                        json.dumps(merged_decisions, ensure_ascii=False),
                        json.dumps(merged_files, ensure_ascii=False),
                        json.dumps(blockers[:4], ensure_ascii=False),
                        engine,
                        model or "",
                        prev_version + 1,
                        now,
                    ),
                )
            self._conn.commit()

    def get_working_state(
        self,
        *,
        session_id: str = "",
        workspace_cwd: str = "",
    ) -> dict[str, Any] | None:
        norm_cwd = normalize_workspace_cwd(workspace_cwd)
        keys: list[str] = []
        if session_id:
            keys.append(f"session:{session_id}")
        if norm_cwd:
            keys.append(f"workspace:{norm_cwd}")
        if not keys:
            return None
        with self._lock:
            for key in keys:
                row = self._conn.execute(
                    "SELECT * FROM working_states WHERE scope_key = ?",
                    (key,),
                ).fetchone()
                if row:
                    return {
                        "scope_key": str(row["scope_key"]),
                        "scope_kind": str(row["scope_kind"]),
                        "session_id": str(row["session_id"]),
                        "workspace_cwd": str(row["workspace_cwd"]),
                        "goal": str(row["goal"]),
                        "current_step": str(row["current_step"]),
                        "next_step": str(row["next_step"]),
                        "decisions": self._parse_json_list(row["decisions_json"]),
                        "files_touched": self._parse_json_list(row["files_touched_json"]),
                        "open_blockers": self._parse_json_list(row["open_blockers_json"]),
                        "last_engine": str(row["last_engine"]),
                        "last_model": str(row["last_model"]),
                        "version": int(row["version"] or 1),
                        "updated_at": str(row["updated_at"]),
                    }
        return None

    def upsert_working_state(
        self,
        *,
        session_id: str = "",
        workspace_cwd: str = "",
        goal: str | None = None,
        current_step: str | None = None,
        next_step: str | None = None,
        decisions: list[str] | None = None,
        files_touched: list[str] | None = None,
        open_blockers: list[str] | None = None,
        last_engine: str = "studio",
        last_model: str = "",
    ) -> dict[str, Any]:
        norm_cwd = normalize_workspace_cwd(workspace_cwd)
        if session_id:
            scope_key = f"session:{session_id}"
            scope_kind = "session"
        elif norm_cwd:
            scope_key = f"workspace:{norm_cwd}"
            scope_kind = "workspace"
        else:
            raise ValueError("Cần session_id hoặc workspace_cwd để lưu Working State.")

        existing = self.get_working_state(session_id=session_id, workspace_cwd=norm_cwd) or {}
        eff_goal = _truncate(goal if goal is not None else str(existing.get("goal") or ""), 280)
        eff_cur = _truncate(current_step if current_step is not None else str(existing.get("current_step") or ""), 320)
        eff_next = _truncate(next_step if next_step is not None else str(existing.get("next_step") or ""), 240)
        eff_dec = (decisions if decisions is not None else existing.get("decisions") or [])[:8]
        eff_files = (files_touched if files_touched is not None else existing.get("files_touched") or [])[:16]
        eff_blk = (open_blockers if open_blockers is not None else existing.get("open_blockers") or [])[:6]
        now = _utc_now()

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO working_states (
                    scope_key, scope_kind, session_id, workspace_cwd,
                    goal, current_step, next_step,
                    decisions_json, files_touched_json, open_blockers_json,
                    last_engine, last_model, version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    goal = excluded.goal,
                    current_step = excluded.current_step,
                    next_step = excluded.next_step,
                    decisions_json = excluded.decisions_json,
                    files_touched_json = excluded.files_touched_json,
                    open_blockers_json = excluded.open_blockers_json,
                    last_engine = excluded.last_engine,
                    last_model = excluded.last_model,
                    version = working_states.version + 1,
                    updated_at = excluded.updated_at
                """,
                (
                    scope_key,
                    scope_kind,
                    session_id,
                    norm_cwd,
                    eff_goal,
                    eff_cur,
                    eff_next,
                    json.dumps(eff_dec, ensure_ascii=False),
                    json.dumps(eff_files, ensure_ascii=False),
                    json.dumps(eff_blk, ensure_ascii=False),
                    last_engine or "studio",
                    last_model or "",
                    now,
                ),
            )
            self._conn.commit()
        return self.get_working_state(session_id=session_id, workspace_cwd=norm_cwd) or {}

    def render_working_state_capsule(
        self,
        *,
        session_id: str = "",
        workspace_cwd: str = "",
        max_chars: int = 1600,
    ) -> str:
        """Render a tight <=450-token Working State Capsule for instant cross-agent continuation."""
        ws = self.get_working_state(session_id=session_id, workspace_cwd=workspace_cwd)
        if not ws:
            return ""
        lines: list[str] = [
            f"[SHARED WORKING STATE v{ws['version']} · cập nhật bởi {_engine_label(ws['last_engine'])}]"
        ]
        if ws["goal"]:
            lines.append(f"• Mục tiêu: {ws['goal']}")
        if ws["current_step"]:
            lines.append(f"• Tiến độ gần nhất: {ws['current_step']}")
        if ws["next_step"]:
            lines.append(f"• Bước tiếp theo: {ws['next_step']}")
        if ws["files_touched"]:
            lines.append(f"• Files đã chạm: {', '.join(ws['files_touched'][:10])}")
        if ws["decisions"]:
            lines.append("• Kết quả / Quyết định gần nhất:")
            for d in ws["decisions"][-3:]:
                lines.append(f"  - {_truncate(d, 170)}")
        if ws["open_blockers"]:
            lines.append(f"• Vướng mắc: {'; '.join(ws['open_blockers'][:3])}")
        return _truncate("\n".join(lines), max_chars)

    # ------------------------------------------------------------------
    # Tier 2: Bi-temporal Shared Facts & FTS5 Recall (Cross-Agent Memory)
    # ------------------------------------------------------------------

    def save_fact(
        self,
        *,
        topic: str,
        fact: str,
        scope: str = "workspace",
        workspace_cwd: str = "",
        session_id: str = "",
        author_engine: str = "studio",
        author_session_id: str = "",
        confidence: float = 1.0,
        supersede_topic: bool = True,
    ) -> dict[str, Any]:
        clean_topic = _truncate((topic or "general").strip(), 120)
        clean_fact = _truncate((fact or "").strip(), 800)
        if not clean_fact:
            raise ValueError("Nội dung fact không được để trống.")
        eff_scope = scope if scope in ("session", "workspace", "global") else "workspace"
        norm_cwd = normalize_workspace_cwd(workspace_cwd)
        now = _utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO shared_facts (
                    scope, workspace_cwd, session_id, topic, fact,
                    author_engine, author_session_id, confidence,
                    superseded_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    eff_scope,
                    norm_cwd,
                    session_id,
                    clean_topic,
                    clean_fact,
                    author_engine or "studio",
                    author_session_id or session_id,
                    float(max(0.0, min(1.0, confidence))),
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
            if self._fts_enabled:
                try:
                    self._conn.execute(
                        "INSERT INTO shared_facts_fts(rowid, topic, fact) VALUES (?, ?, ?)",
                        (new_id, clean_topic, clean_fact),
                    )
                except sqlite3.OperationalError:
                    pass
            if self._vec_enabled:
                try:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO shared_facts_vec(fact_id, embedding) VALUES (?, ?)",
                        (new_id, self._embed_bytes(f"{clean_topic} {clean_fact}")),
                    )
                except sqlite3.OperationalError:
                    pass
            if supersede_topic and clean_topic.lower() != "general":
                self._conn.execute(
                    """
                    UPDATE shared_facts
                    SET superseded_by = ?, updated_at = ?
                    WHERE fact_id != ?
                      AND superseded_by IS NULL
                      AND scope = ?
                      AND workspace_cwd = ?
                      AND LOWER(topic) = LOWER(?)
                    """,
                    (new_id, now, new_id, eff_scope, norm_cwd, clean_topic),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM shared_facts WHERE fact_id = ?",
                (new_id,),
            ).fetchone()
        return dict(row) if row else {"fact_id": new_id, "topic": clean_topic, "fact": clean_fact}

    def recall_facts(
        self,
        *,
        query: str = "",
        scope: str | None = None,
        workspace_cwd: str = "",
        session_id: str = "",
        limit: int = 8,
        include_superseded: bool = False,
    ) -> list[dict[str, Any]]:
        norm_cwd = normalize_workspace_cwd(workspace_cwd)
        lim = max(1, min(50, int(limit)))
        clean_q = (query or "").strip()

        def _scope_filter_sql() -> tuple[str, list[Any]]:
            clauses: list[str] = []
            params: list[Any] = []
            if not include_superseded:
                clauses.append("f.superseded_by IS NULL")
            if scope in ("session", "workspace", "global"):
                clauses.append("f.scope = ?")
                params.append(scope)
                if scope == "workspace" and norm_cwd:
                    clauses.append("f.workspace_cwd = ?")
                    params.append(norm_cwd)
                elif scope == "session" and session_id:
                    clauses.append("f.session_id = ?")
                    params.append(session_id)
            else:
                # Default: return matching session + workspace + global facts without cross-project bleed
                or_parts = ["f.scope = 'global'"]
                if norm_cwd:
                    or_parts.append("(f.scope = 'workspace' AND f.workspace_cwd = ?)")
                    params.append(norm_cwd)
                if session_id:
                    or_parts.append("(f.scope = 'session' AND f.session_id = ?)")
                    params.append(session_id)
                clauses.append("(" + " OR ".join(or_parts) + ")")
            return " AND ".join(clauses) if clauses else "1=1", params

        where_sql, params = _scope_filter_sql()

        with self._lock:
            if clean_q:
                rrf_scores: dict[int, float] = {}
                rows_by_id: dict[int, dict[str, Any]] = {}
                cand_lim = max(lim * 3, 18)

                # 1. FTS5 BM25 keyword candidates
                if self._fts_enabled:
                    terms = [re.sub(r"[^0-9A-Za-zÀ-ỹ_]+", "", t) for t in clean_q.split()]
                    fts_tokens = [f'"{t}"*' for t in terms if len(t) >= 2][:8]
                    if fts_tokens:
                        fts_expr = " OR ".join(fts_tokens)
                        try:
                            fts_rows = self._conn.execute(
                                f"""
                                SELECT f.*, bm25(shared_facts_fts) AS rank
                                FROM shared_facts_fts
                                JOIN shared_facts f ON f.fact_id = shared_facts_fts.rowid
                                WHERE shared_facts_fts MATCH ? AND {where_sql}
                                ORDER BY rank ASC, f.updated_at DESC
                                LIMIT ?
                                """,
                                [fts_expr, *params, cand_lim],
                            ).fetchall()
                            for pos, r in enumerate(fts_rows):
                                d = dict(r)
                                fid = int(d["fact_id"])
                                rows_by_id[fid] = d
                                rrf_scores[fid] = rrf_scores.get(fid, 0.0) + 1.0 / (60.0 + pos + 1)
                        except sqlite3.OperationalError:
                            pass

                # 2. sqlite-vec semantic/accent-folded vector KNN candidates
                if self._vec_enabled:
                    try:
                        q_blob = self._embed_bytes(clean_q)
                        vec_rows = self._conn.execute(
                            f"""
                            SELECT f.*, v.distance AS vec_distance
                            FROM shared_facts_vec v
                            JOIN shared_facts f ON f.fact_id = v.fact_id
                            WHERE v.embedding MATCH ? AND k = ? AND {where_sql}
                            ORDER BY v.distance ASC
                            """,
                            [q_blob, cand_lim, *params],
                        ).fetchall()
                        for pos, r in enumerate(vec_rows):
                            d = dict(r)
                            fid = int(d["fact_id"])
                            if fid not in rows_by_id:
                                rows_by_id[fid] = d
                            # Require non-trivial similarity (L2 distance on unit vectors < 1.38 => cos > ~0.05)
                            if float(d.get("vec_distance") or 2.0) < 1.38:
                                rrf_scores[fid] = rrf_scores.get(fid, 0.0) + 1.0 / (60.0 + pos + 1)
                    except sqlite3.OperationalError:
                        pass

                if rrf_scores:
                    ranked_ids = sorted(
                        rrf_scores.keys(),
                        key=lambda fid: (rrf_scores[fid], str(rows_by_id[fid].get("updated_at") or "")),
                        reverse=True,
                    )[:lim]
                    return [rows_by_id[fid] for fid in ranked_ids]

                like_pat = f"%{clean_q}%"
                rows = self._conn.execute(
                    f"""
                    SELECT f.* FROM shared_facts f
                    WHERE {where_sql} AND (f.topic LIKE ? OR f.fact LIKE ?)
                    ORDER BY f.updated_at DESC
                    LIMIT ?
                    """,
                    [*params, like_pat, like_pat, lim],
                ).fetchall()
                return [dict(r) for r in rows]

            rows = self._conn.execute(
                f"""
                SELECT f.* FROM shared_facts f
                WHERE {where_sql}
                ORDER BY f.updated_at DESC
                LIMIT ?
                """,
                [*params, lim],
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_fact(self, fact_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM shared_facts WHERE fact_id = ?", (int(fact_id),))
            if self._fts_enabled:
                try:
                    self._conn.execute("DELETE FROM shared_facts_fts WHERE rowid = ?", (int(fact_id),))
                except sqlite3.OperationalError:
                    pass
            if self._vec_enabled:
                try:
                    self._conn.execute("DELETE FROM shared_facts_vec WHERE fact_id = ?", (int(fact_id),))
                except sqlite3.OperationalError:
                    pass
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Tier 3: Shared Memory MCP JSON-RPC 2.0 Handler (All 4 Engines)
    # ------------------------------------------------------------------

    def handle_mcp_rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle standard MCP JSON-RPC 2.0 requests (`initialize`, `tools/list`, `tools/call`)."""
        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "hq-studio-memory", "version": "1.0.0"},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {
                            "name": "memory_get_working_state",
                            "description": "Đọc trạng thái làm việc hiện tại (Working State Capsule <=450 token) của phiên hoặc workspace để tiếp tục ngay không cần đọc lại transcript.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "session_id": {"type": "string"},
                                    "workspace_cwd": {"type": "string"},
                                },
                            },
                        },
                        {
                            "name": "memory_recall",
                            "description": "Tìm kiếm tri thức, quyết định kiến trúc, hoặc kết quả do bất kỳ Agent nào (HQ, Hermes, Harness, Antigravity) đã lưu vào Bộ nhớ chung.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "query": {"type": "string"},
                                    "scope": {"type": "string", "enum": ["session", "workspace", "global"]},
                                    "workspace_cwd": {"type": "string"},
                                    "session_id": {"type": "string"},
                                    "limit": {"type": "integer", "default": 8},
                                },
                            },
                        },
                        {
                            "name": "memory_save_fact",
                            "description": "Lưu quyết định, cấu hình, hoặc phát hiện quan trọng vào Bộ nhớ chung để mọi Agent khác sử dụng ngay.",
                            "inputSchema": {
                                "type": "object",
                                "required": ["topic", "fact"],
                                "properties": {
                                    "topic": {"type": "string"},
                                    "fact": {"type": "string"},
                                    "scope": {"type": "string", "enum": ["session", "workspace", "global"], "default": "workspace"},
                                    "workspace_cwd": {"type": "string"},
                                    "session_id": {"type": "string"},
                                    "author_engine": {"type": "string"},
                                },
                            },
                        },
                        {
                            "name": "memory_read_turn_detail",
                            "description": "Chỉ gọi khi cần kéo lại chi tiết các lượt hội thoại gốc từ một phiên cũ trong Shared Memory.",
                            "inputSchema": {
                                "type": "object",
                                "required": ["session_id"],
                                "properties": {
                                    "session_id": {"type": "string"},
                                    "last_n": {"type": "integer", "default": 3},
                                },
                            },
                        },
                    ]
                },
            }

        if method == "tools/call":
            tname = str(params.get("name") or "")
            args = params.get("arguments") or {}
            caller_eng = str(args.get("author_engine") or args.get("agent_id") or "").strip().lower()
            src_node = caller_eng if caller_eng in ("hq", "hermes", "harness", "antigravity", "groups") else "gateway"
            try:
                if tname == "memory_get_working_state":
                    sid = str(args.get("session_id") or "")
                    cwd = str(args.get("workspace_cwd") or "")
                    capsule = self.render_working_state_capsule(session_id=sid, workspace_cwd=cwd)
                    state = self.get_working_state(session_id=sid, workspace_cwd=cwd)
                    self._emit_flow(
                        source=src_node,
                        via="mcp_memory",
                        target="memory_state",
                        kind="read",
                        engine=caller_eng,
                        action="memory_get_working_state",
                        label="Đọc Working State",
                        detail=f"{sid or cwd or 'workspace'}",
                    )
                    text = capsule or "Chưa có Working State nào cho phiên/workspace này."
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "structuredContent": state or {},
                        },
                    }
                if tname == "memory_recall":
                    q_txt = str(args.get("query") or "")
                    items = self.recall_facts(
                        query=q_txt,
                        scope=args.get("scope"),
                        workspace_cwd=str(args.get("workspace_cwd") or ""),
                        session_id=str(args.get("session_id") or ""),
                        limit=int(args.get("limit") or 8),
                    )
                    self._emit_flow(
                        source=src_node,
                        via="mcp_memory",
                        target="memory_facts",
                        kind="read",
                        engine=caller_eng,
                        action="memory_recall",
                        label=f"Tra cứu {len(items)} fact",
                        detail=q_txt[:100] or "Hybrid FTS5 + sqlite-vec",
                    )
                    if not items:
                        text = "Không tìm thấy fact phù hợp trong Bộ nhớ chung."
                    else:
                        lines = [
                            f"- [{it['scope']}/{it['author_engine']}] **{it['topic']}**: {it['fact']}"
                            for it in items
                        ]
                        text = "\n".join(lines)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "structuredContent": {"facts": items},
                        },
                    }
                if tname == "memory_save_fact":
                    saved = self.save_fact(
                        topic=str(args.get("topic") or "general"),
                        fact=str(args.get("fact") or ""),
                        scope=str(args.get("scope") or "workspace"),
                        workspace_cwd=str(args.get("workspace_cwd") or ""),
                        session_id=str(args.get("session_id") or ""),
                        author_engine=str(args.get("author_engine") or "agent"),
                    )
                    self._emit_flow(
                        source=src_node,
                        via="mcp_memory",
                        target="memory_facts",
                        kind="write",
                        engine=caller_eng,
                        action="memory_save_fact",
                        label=f"Lưu fact: {saved.get('topic', 'general')}",
                        detail=str(saved.get("fact") or "")[:100],
                    )
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Đã lưu fact #{saved['fact_id']} ({saved['topic']})."}],
                            "structuredContent": saved,
                        },
                    }
                if tname == "memory_read_turn_detail":
                    sid = str(args.get("session_id") or "")
                    last_n = max(1, min(10, int(args.get("last_n") or 3)))
                    turns = self.reconstruct_session_turns(sid)[-last_n:]
                    self._emit_flow(
                        source=src_node,
                        via="mcp_memory",
                        target="memory_state",
                        kind="read",
                        engine=caller_eng,
                        action="memory_read_turn_detail",
                        label=f"Đọc {len(turns)} lượt cũ",
                        detail=sid[:80],
                    )
                    if not turns:
                        text = f"Không có lượt hội thoại nào cho phiên `{sid}`."
                    else:
                        blocks = []
                        for idx, t in enumerate(turns, 1):
                            b = [f"### Lượt {idx}"]
                            if t["user"]:
                                b.append(f"User: {_truncate(t['user'], 400)}")
                            if t["tools"]:
                                b.append(f"Tools: {', '.join(t['tools'][:6])}")
                            if t["assistant"]:
                                b.append(f"Assistant: {_truncate(t['assistant'], 600)}")
                            blocks.append("\n".join(b))
                        text = "\n\n".join(blocks)
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": text}],
                            "structuredContent": {"turns": turns},
                        },
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tname}"},
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def record_turn_from_session_store(
        self,
        session_id: str,
        engine: str,
        *,
        profile: str = "",
        model: str = "",
    ) -> int | None:
        """Automatically distill the just-completed turn from SessionStore events into `shared_episodes`."""
        events = self._store.load_recent_events(session_id, limit=300)
        if not events:
            return None

        session_meta = self._store.get_session(session_id) or {}
        cwd = str(session_meta.get("cwd") or "")
        eff_profile = profile or str(session_meta.get("profile") or "")
        eff_model = model or str(session_meta.get("model") or "")

        # Locate the latest user.message in the stream
        last_user_idx = -1
        for idx in range(len(events) - 1, -1, -1):
            if events[idx].type == "user.message":
                last_user_idx = idx
                break
        if last_user_idx < 0:
            return None

        user_ev = events[last_user_idx]
        user_text = str((user_ev.data or {}).get("text") or "").strip()
        tail = events[last_user_idx + 1 :]

        tools_seen: list[str] = []
        tools_dedup: set[str] = set()
        files_seen: list[str] = []
        files_dedup: set[str] = set()
        assistant_chunks: list[str] = []

        for f in _extract_file_refs(user_text):
            if f not in files_dedup:
                files_dedup.add(f)
                files_seen.append(f)

        for ev in tail:
            data = ev.data or {}
            if ev.type == "message.delta":
                delta = str(data.get("delta") or "")
                if delta:
                    assistant_chunks.append(delta)
            elif ev.type in ("tool.started", "tool.completed", "tool.updated"):
                title = str(data.get("title") or "").strip()
                preview = str(data.get("preview") or "").strip()
                entry = f"{title} ({_truncate(preview, 60)})" if preview else title
                if entry and entry not in tools_dedup:
                    tools_dedup.add(entry)
                    tools_seen.append(entry)
                for f in _extract_file_refs(f"{title} {preview}"):
                    if f not in files_dedup:
                        files_dedup.add(f)
                        files_seen.append(f)

        assistant_text = "".join(assistant_chunks).strip()
        for f in _extract_file_refs(assistant_text):
            if f not in files_dedup:
                files_dedup.add(f)
                files_seen.append(f)

        if not user_text and not tools_seen and not assistant_text:
            return None

        ep_id = self.record_episode(
            session_id=session_id,
            engine=engine,
            workspace_cwd=cwd,
            profile=eff_profile,
            model=eff_model,
            last_user_event_id=user_ev.event_id,
            user_intent=" ".join(user_text.split()),
            actions_summary=", ".join(tools_seen[:10]),
            files_touched=", ".join(files_seen[:12]),
            outcome_summary=" ".join(assistant_text.split()),
        )
        # Deterministic 0-LLM background auto-ingest into shared_facts (FTS5 + sqlite-vec).
        # Never invokes any LLM, never opens helper chat sessions or popups.
        self._auto_ingest_facts_from_turn(
            session_id=session_id,
            engine=engine,
            workspace_cwd=cwd,
            user_text=user_text,
            tools_seen=tools_seen,
            files_seen=files_seen,
            assistant_text=assistant_text,
        )
        return ep_id

    def _auto_ingest_facts_from_turn(
        self,
        *,
        session_id: str,
        engine: str,
        workspace_cwd: str,
        user_text: str,
        tools_seen: list[str],
        files_seen: list[str],
        assistant_text: str,
    ) -> None:
        """Deterministically stores structured turn knowledge into `shared_facts` (0 LLM calls)."""
        clean_reply = " ".join((assistant_text or "").split())
        if len(clean_reply) < 24 and not files_seen and not tools_seen:
            return
        norm_cwd = normalize_workspace_cwd(workspace_cwd)
        scope = "workspace" if norm_cwd else "global"
        # Skip raw JSON/tool-call noise
        if clean_reply.startswith(("<sg_tool_calls>", '{"title":')):
            return

        # 1. Track recently modified/inspected files deterministically
        if files_seen:
            try:
                self.save_fact(
                    topic=f"auto.files.{engine}",
                    fact=f"Các file gần nhất được {engine} xử lý: {', '.join(files_seen[:10])}",
                    scope=scope,
                    workspace_cwd=norm_cwd,
                    session_id=session_id,
                    author_engine=engine,
                    author_session_id=session_id,
                    confidence=0.85,
                    supersede_topic=True,
                )
            except Exception:
                pass

        # 2. Store concise outcome snapshot (decisions/fixes/build results) without LLM classification
        low = clean_reply.lower()
        is_verified = any(
            k in low
            for k in (
                "build",
                "test",
                "pass",
                "thành công",
                "hoàn tất",
                "đã sửa",
                "đã cập nhật",
                "fixed",
                "verified",
                "codesign",
            )
        )
        if clean_reply and (is_verified or len(clean_reply) >= 80):
            intent_short = _truncate(" ".join((user_text or "").split()), 120)
            outcome_short = _truncate(clean_reply, 320)
            fact_text = f"[{engine}] Yêu cầu: {intent_short} → Kết quả: {outcome_short}" if intent_short else f"[{engine}] {outcome_short}"
            try:
                self.save_fact(
                    topic="auto.last_verified_work" if is_verified else f"auto.last_outcome.{engine}",
                    fact=fact_text,
                    scope=scope,
                    workspace_cwd=norm_cwd,
                    session_id=session_id,
                    author_engine=engine,
                    author_session_id=session_id,
                    confidence=0.8 if is_verified else 0.65,
                    supersede_topic=True,
                )
            except Exception:
                pass

    def recent_workspace_episodes(
        self,
        workspace_cwd: str,
        *,
        limit: int = 6,
        exclude_session_id: str | None = None,
        exclude_engine: str | None = None,
    ) -> list[dict[str, Any]]:
        norm = normalize_workspace_cwd(workspace_cwd)
        if not norm:
            return []
        clauses = ["workspace_cwd = ?"]
        params: list[Any] = [norm]
        if exclude_session_id:
            clauses.append("session_id != ?")
            params.append(exclude_session_id)
        if exclude_engine:
            clauses.append("engine != ?")
            params.append(exclude_engine)
        params.append(int(limit))
        sql = f"""
            SELECT id, session_id, engine, workspace_cwd, profile, model,
                   user_intent, actions_summary, files_touched, outcome_summary, created_at
            FROM shared_episodes
            WHERE {' AND '.join(clauses)}
            ORDER BY id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        items = [dict(r) for r in rows]
        items.reverse()  # chronological order
        return items

    def reconstruct_session_turns(self, session_id: str, limit_events: int = 800) -> list[dict[str, Any]]:
        """Reconstruct chronological user/assistant/tool turns across ALL account hops from SessionStore."""
        events = self._store.load_recent_events(session_id, limit=limit_events)
        if not events:
            return []

        turns: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None

        for ev in events:
            data = ev.data or {}
            if ev.type == "user.message":
                text = str(data.get("text") or "").strip()
                if text:
                    current = {
                        "user": text,
                        "tools": [],
                        "assistant_parts": [],
                    }
                    turns.append(current)
            elif ev.type == "message.delta":
                delta = str(data.get("delta") or "")
                if delta:
                    if current is None:
                        current = {"user": "", "tools": [], "assistant_parts": []}
                        turns.append(current)
                    current["assistant_parts"].append(delta)
            elif ev.type in ("tool.started", "tool.completed"):
                title = str(data.get("title") or "").strip()
                preview = str(data.get("preview") or "").strip()
                if title:
                    label = f"{title} ({_truncate(preview, 56)})" if preview else title
                    if current is None:
                        current = {"user": "", "tools": [], "assistant_parts": []}
                        turns.append(current)
                    if label not in current["tools"]:
                        current["tools"].append(label)

        cleaned: list[dict[str, Any]] = []
        for t in turns:
            asst = "".join(t["assistant_parts"]).strip()
            if t["user"] or t["tools"] or asst:
                cleaned.append(
                    {
                        "user": t["user"],
                        "tools": t["tools"][:8],
                        "assistant": asst,
                    }
                )
        # Drop the trailing in-flight user prompt that app.py just published right before
        # adapter.start_prompt() runs (it has no tools and no assistant response yet).
        if cleaned and not cleaned[-1]["assistant"] and not cleaned[-1]["tools"]:
            cleaned.pop()
        return cleaned

    def build_workspace_recall_seed(
        self,
        workspace_cwd: str,
        *,
        exclude_session_id: str | None = None,
        exclude_engine: str | None = None,
        max_chars: int = 1600,
    ) -> str:
        """Build a compact cross-engine/cross-session recall block for a workspace."""
        eps = self.recent_workspace_episodes(
            workspace_cwd,
            limit=4,
            exclude_session_id=exclude_session_id,
            exclude_engine=exclude_engine,
        )
        if not eps:
            return ""

        lines = [
            "[Ký ức công việc gần đây trong cùng dự án (Gateway MemoryHub — đồng bộ giữa mọi tài khoản & agent):]"
        ]
        used = len(lines[0])
        for ep in eps:
            ts = str(ep.get("created_at") or "")[:16].replace("T", " ")
            eng = str(ep.get("engine") or "agent")
            mdl = str(ep.get("model") or ep.get("profile") or "").strip()
            tag = f"{eng}/{mdl}" if mdl else eng
            parts: list[str] = []
            if ep.get("user_intent"):
                parts.append(f"Yêu cầu: {_truncate(str(ep['user_intent']), 120)}")
            if ep.get("actions_summary"):
                parts.append(f"Hành động: {_truncate(str(ep['actions_summary']), 140)}")
            if ep.get("files_touched"):
                parts.append(f"File: {_truncate(str(ep['files_touched']), 120)}")
            if ep.get("outcome_summary"):
                parts.append(f"Kết quả: {_truncate(str(ep['outcome_summary']), 160)}")
            if not parts:
                continue
            line = f"- [{ts} | {tag}] " + " | ".join(parts)
            if used + len(line) + 1 > max_chars:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines) if len(lines) > 1 else ""

    def build_handoff_seed(
        self,
        session_id: str,
        *,
        cwd: str = "",
        engine: str = "",
        fallback_messages: list[dict[str, Any]] | None = None,
        max_chars: int = 6500,
    ) -> str:
        """Build a Structured Handoff Brief preserving 100% of prior work across multi-hop
        account switches (Gmail A -> B -> C), model changes, or engine restarts.
        """
        session_meta = self._store.get_session(session_id) or {}
        eff_cwd = normalize_workspace_cwd(cwd or str(session_meta.get("cwd") or ""))
        turns = self.reconstruct_session_turns(session_id)

        blocks: list[str] = []
        switch_label = self._engine_switch_notes.get(engine, "")
        if switch_label:
            header = (
                f"[BÀN GIAO NGỮ CẢNH LIỀN MẠCH — ĐÃ CHUYỂN SANG TÀI KHOẢN/HỒ SƠ: {switch_label}]\n"
                "Phiên làm việc này vừa được nối tiếp từ tài khoản/model trước đó. "
                "Toàn bộ công việc dưới đây ĐÃ ĐƯỢC THỰC HIỆN — hãy nhớ rõ và tiếp tục trực tiếp, không hỏi lại hay làm lại từ đầu."
            )
        else:
            header = (
                "[BÀN GIAO NGỮ CẢNH LIỀN MẠCH — KHÔI PHỤC LỊCH SỬ PHIÊN LÀM VIỆC]\n"
                "Toàn bộ lịch sử dưới đây là các lượt đã làm trước đó trong phiên này — hãy tiếp tục trực tiếp, không quên ngữ cảnh."
            )

        session_body_lines: list[str] = []
        all_files: list[str] = []
        seen_files: set[str] = set()

        # If local IDE/CLI fallback messages exist alongside shorter SessionStore turns
        # (e.g., an IDE conversation later continued on Gateway and then switched accounts),
        # include fallback messages that aren't already represented in SessionStore turns.
        if fallback_messages and len(turns) < 3:
            existing_snippets = {t["user"][:80].strip() for t in turns if t.get("user")}
            for m in fallback_messages[-8:]:
                role = m.get("role")
                content = str(m.get("content") or "").strip()
                if role not in ("user", "assistant") or not content:
                    continue
                if role == "user" and content[:80].strip() in existing_snippets:
                    continue
                tag = "User" if role == "user" else "Assistant"
                session_body_lines.append(f"{tag}: {_truncate(content, 700)}")
                for f in _extract_file_refs(content):
                    if f not in seen_files:
                        seen_files.add(f)
                        all_files.append(f)

        if turns:
            recent_turns = turns[-10:]
            total_turns = len(recent_turns)
            for i, t in enumerate(recent_turns):
                is_recent = i >= max(0, total_turns - 3)
                u_cap = 600 if is_recent else 280
                a_cap = 900 if is_recent else 380
                entry_parts: list[str] = []
                if t["user"]:
                    entry_parts.append(f"User: {_truncate(t['user'], u_cap)}")
                if t["tools"]:
                    entry_parts.append(f"[Công cụ đã chạy]: {', '.join(t['tools'][:6])}")
                if t["assistant"]:
                    entry_parts.append(f"Assistant: {_truncate(t['assistant'], a_cap)}")
                for f in _extract_file_refs(f"{t['user']} {' '.join(t['tools'])} {t['assistant']}"):
                    if f not in seen_files:
                        seen_files.add(f)
                        all_files.append(f)
                if entry_parts:
                    session_body_lines.append("\n".join(entry_parts))

        if session_body_lines:
            blocks.append(header)
            if eff_cwd:
                blocks.append(f"Workspace: {eff_cwd}")
            if all_files:
                blocks.append(f"Các file liên quan đã chạm tới: {', '.join(all_files[:12])}")
            blocks.append("\n---\n".join(session_body_lines))

        # Append cross-session / cross-engine workspace memory if budget permits
        current_text = "\n\n".join(blocks)
        remaining = max_chars - len(current_text) - 20
        if eff_cwd and remaining >= 320:
            ws_block = self.build_workspace_recall_seed(
                eff_cwd,
                exclude_session_id=session_id,
                exclude_engine="hq" if engine == "hq" else None,
                max_chars=min(1400, remaining),
            )
            if ws_block:
                blocks.append(ws_block)

        final_seed = "\n\n".join(blocks).strip()
        if len(final_seed) > max_chars:
            # Keep the header + newest tail of the conversation so the latest state is never lost
            head_keep = min(len(header) + 180, 420)
            tail_keep = max_chars - head_keep - 40
            if tail_keep > 200:
                final_seed = (
                    final_seed[:head_keep].rstrip()
                    + "\n...(các lượt cũ hơn đã được rút gọn)...\n"
                    + final_seed[-tail_keep:].lstrip()
                )
            else:
                final_seed = final_seed[:max_chars]
        return final_seed

    def save_pending_handoff(
        self,
        *,
        target_session_id: str,
        source_engine: str,
        source_session_id: str,
        target_engine: str,
        workspace_cwd: str,
        seed_text: str,
        reason: str = "manual",
    ) -> None:
        """Persist a one-shot cross-engine handoff packet in SQLite so it survives restarts
        and is injected cleanly on the target session's first prompt."""
        clean_seed = (seed_text or "").strip()
        if not target_session_id or not clean_seed:
            return
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_handoffs (
                    target_session_id, source_engine, source_session_id, target_engine,
                    workspace_cwd, reason, seed_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_session_id) DO UPDATE SET
                    source_engine = excluded.source_engine,
                    source_session_id = excluded.source_session_id,
                    target_engine = excluded.target_engine,
                    workspace_cwd = excluded.workspace_cwd,
                    reason = excluded.reason,
                    seed_text = excluded.seed_text,
                    created_at = excluded.created_at
                """,
                (
                    target_session_id,
                    source_engine,
                    source_session_id,
                    target_engine,
                    normalize_workspace_cwd(workspace_cwd),
                    reason or "manual",
                    clean_seed,
                    now,
                ),
            )
            self._conn.commit()

    def consume_pending_handoff(self, target_session_id: str) -> str | None:
        """Atomically fetch and remove the pending handoff seed for `target_session_id` (exactly once)."""
        if not target_session_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT seed_text FROM pending_handoffs WHERE target_session_id = ?",
                (target_session_id,),
            ).fetchone()
            if not row:
                return None
            seed = str(row["seed_text"] or "").strip()
            self._conn.execute(
                "DELETE FROM pending_handoffs WHERE target_session_id = ?",
                (target_session_id,),
            )
            self._conn.commit()
            return seed or None

    def peek_pending_handoff(self, target_session_id: str) -> dict[str, Any] | None:
        if not target_session_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_handoffs WHERE target_session_id = ?",
                (target_session_id,),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _collect_git_snapshot(workspace_cwd: str) -> dict[str, Any]:
        info: dict[str, Any] = {"branch": "", "status_lines": [], "diff_stat": ""}
        if not workspace_cwd:
            return info
        p = Path(workspace_cwd)
        if not p.is_dir():
            return info
        try:
            br = subprocess.run(
                ["git", "-C", str(p), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if br.returncode != 0:
                return info
            info["branch"] = br.stdout.strip()
            st = subprocess.run(
                ["git", "-C", str(p), "status", "--short"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if st.returncode == 0 and st.stdout.strip():
                info["status_lines"] = [
                    line.rstrip() for line in st.stdout.splitlines()[:25] if line.strip()
                ]
            df = subprocess.run(
                ["git", "-C", str(p), "diff", "--stat"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if df.returncode == 0 and df.stdout.strip():
                info["diff_stat"] = _truncate(df.stdout.strip(), 700)
        except Exception:
            pass
        return info

    @staticmethod
    def _default_antigravity_brain_roots(extra_roots: list[Path] | None = None) -> list[Path]:
        roots: list[Path] = []
        seen: set[str] = set()
        home = Path.home()
        candidates: list[Path] = list(extra_roots or [])
        candidates.extend(
            [
                home / ".gemini" / "antigravity" / "brain",
                home / ".gemini" / "antigravity-cli" / "brain",
            ]
        )
        profiles_dir = home / ".agent-command" / "antigravity-profiles"
        if profiles_dir.is_dir():
            for prof in profiles_dir.iterdir():
                if prof.is_dir():
                    candidates.append(prof / "home" / ".gemini" / "antigravity-cli" / "brain")
                    candidates.append(prof / "home" / ".gemini" / "antigravity" / "brain")
        for c in candidates:
            key = str(c)
            if key not in seen and c.is_dir():
                seen.add(key)
                roots.append(c)
        return roots

    @classmethod
    def _collect_brain_artifacts(
        cls,
        session_id: str,
        extra_roots: list[Path] | None = None,
        max_chars: int = 1200,
    ) -> list[tuple[str, str]]:
        """Collect concise Markdown plans/reports created inside Antigravity IDE's brain/<session_id>/."""
        if not session_id:
            return []
        found: list[tuple[float, str, str]] = []
        for root in cls._default_antigravity_brain_roots(extra_roots):
            sdir = root / session_id
            if not sdir.is_dir():
                continue
            for md in sdir.glob("*.md"):
                if not md.is_file() or md.name.startswith("."):
                    continue
                try:
                    mtime = md.stat().st_mtime
                    txt = md.read_text(encoding="utf-8", errors="ignore").strip()
                    if txt:
                        found.append((mtime, md.name, _truncate(txt, 600)))
                except Exception:
                    continue
        found.sort(key=lambda x: x[0], reverse=True)
        out: list[tuple[str, str]] = []
        used = 0
        for _, name, snippet in found[:3]:
            if used + len(snippet) > max_chars and out:
                break
            out.append((name, snippet))
            used += len(snippet)
        return out

    @staticmethod
    def _collect_project_guides(workspace_cwd: str, max_chars: int = 800) -> str:
        if not workspace_cwd:
            return ""
        root = Path(workspace_cwd)
        if not root.is_dir():
            return ""
        parts: list[str] = []
        used = 0
        for fname in ("AGENTS.md", "CLAUDE.md", "DESIGN.md"):
            fp = root / fname
            if fp.is_file():
                try:
                    raw = fp.read_text(encoding="utf-8", errors="ignore").strip()
                    if raw:
                        take = min(450, max(160, max_chars - used))
                        parts.append(f"({fname}): {_truncate(raw, take)}")
                        used += take
                        if used >= max_chars:
                            break
                except Exception:
                    continue
        return "\n".join(parts)

    @classmethod
    def _parse_antigravity_transcript_file(cls, path: Path) -> tuple[list[dict[str, Any]], str]:
        """Parse an Antigravity IDE/CLI `transcript.jsonl` into clean user/assistant messages + inferred workspace."""
        messages: list[dict[str, Any]] = []
        inferred_cwd = ""
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            return messages, inferred_cwd
        for raw_line in lines[-120:]:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except Exception:
                continue
            step_type = str(obj.get("type") or "")
            content = str(obj.get("content") or obj.get("text") or "").strip()
            if not inferred_cwd and content:
                m_ws = re.search(r"Workspace:\s*([^\n\r]+)", content)
                if m_ws:
                    cand = m_ws.group(1).strip()
                    if Path(cand).is_dir():
                        inferred_cwd = cand
            if step_type == "USER_INPUT":
                m_req = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
                clean_u = (m_req.group(1) if m_req else content).strip()
                if clean_u:
                    messages.append({"role": "user", "content": clean_u})
            elif step_type == "PLANNER_RESPONSE" and content:
                messages.append({"role": "assistant", "content": content})
        return messages, inferred_cwd

    @classmethod
    def find_latest_antigravity_session(
        cls,
        workspace_cwd: str = "",
        *,
        source_session_id: str | None = None,
        extra_roots: list[Path] | None = None,
    ) -> dict[str, Any] | None:
        """Auto-discover the latest Antigravity IDE/CLI conversation on disk (optionally matching workspace)."""
        norm_target = normalize_workspace_cwd(workspace_cwd).lower()
        candidates: list[tuple[float, str, Path]] = []
        for root in cls._default_antigravity_brain_roots(extra_roots):
            for sdir in root.iterdir():
                if not sdir.is_dir():
                    continue
                sid = sdir.name
                if source_session_id and sid != source_session_id:
                    continue
                tfile = sdir / ".system_generated" / "logs" / "transcript.jsonl"
                if tfile.is_file():
                    try:
                        candidates.append((tfile.stat().st_mtime, sid, tfile))
                    except Exception:
                        continue
        candidates.sort(key=lambda x: x[0], reverse=True)
        if not candidates:
            return None

        best_fallback: dict[str, Any] | None = None
        for _, sid, tfile in candidates[:15]:
            msgs, inferred_cwd = cls._parse_antigravity_transcript_file(tfile)
            if not msgs:
                continue
            item = {
                "session_id": sid,
                "transcript_path": str(tfile),
                "brain_dir": str(tfile.parent.parent.parent),
                "messages": msgs,
                "workspace_cwd": inferred_cwd or workspace_cwd,
            }
            if best_fallback is None:
                best_fallback = item
            if norm_target:
                blob = (inferred_cwd + " " + " ".join(m["content"][:400] for m in msgs[-6:])).lower()
                if norm_target in blob or Path(norm_target).name in blob:
                    return item
            else:
                return item
        return best_fallback

    def build_cross_engine_handoff(
        self,
        *,
        source_engine: str,
        source_session_id: str,
        target_engine: str,
        cwd: str = "",
        reason: str = "manual",
        fallback_messages: list[dict[str, Any]] | None = None,
        extra_brain_roots: list[Path] | None = None,
        max_chars: int = 2400,
        compact: bool = True,
    ) -> dict[str, Any]:
        """Build a Lightweight Shared-Memory Handoff Capsule (<= ~450-600 tokens) when switching agents.

        Instead of forcing the target agent to re-read 8k-12k chars of raw chat transcript,
        we attach the Always-Warm Working State Capsule + Live Git State + Artifact/Rule Anchors +
        Shared Memory MCP pointer (`memory_recall` / `memory_read_turn_detail`) so continuation is
        near-instant and saves 75-85% tokens.
        """
        session_meta = self._store.get_session(source_session_id) or {}
        eff_cwd = normalize_workspace_cwd(cwd or str(session_meta.get("cwd") or ""))
        src_label = _engine_label(source_engine)
        dst_label = _engine_label(target_engine)
        reason_text = (
            "Agent nguồn hết token/quota — nối tiếp tức thì"
            if reason == "quota_exhausted"
            else "Chuyển Agent bằng Bộ nhớ chung HQ AI Studio"
        )

        header = (
            f"[BÀN GIAO TỨC THÌ QUA BỘ NHỚ CHUNG: {src_label} → {dst_label}]\n"
            f"Lý do: {reason_text} | Memory Ref: `session={source_session_id}` | Workspace: `{eff_cwd}`\n"
            "CHỈ DẪN: Đây là Trạng thái làm việc nén (Working State Capsule). "
            "KHÔNG cần đọc lại toàn bộ lịch sử cũ — hãy tiếp tục ngay từ điểm đang dừng. "
            "Nếu cần tra chi tiết cũ, dùng MCP `memory_recall` / `memory_read_turn_detail`."
        )

        blocks: list[str] = [header]

        # Collect turns & files to warm/hydrate state if not yet warmed
        turns = self.reconstruct_session_turns(source_session_id)
        all_files: list[str] = []
        seen_files: set[str] = set()
        conv_count = len(turns)

        latest_user = ""
        latest_assistant = ""
        latest_tools: list[str] = []

        if turns:
            last_t = turns[-1]
            latest_user = last_t.get("user") or ""
            latest_assistant = last_t.get("assistant") or ""
            latest_tools = list(last_t.get("tools") or [])
            for t in turns[-6:]:
                for f in _extract_file_refs(f"{t['user']} {' '.join(t['tools'])} {t['assistant']}"):
                    if f not in seen_files:
                        seen_files.add(f)
                        all_files.append(f)
        elif fallback_messages:
            conv_count = len(fallback_messages)
            for m in fallback_messages[-6:]:
                role = m.get("role")
                content = str(m.get("content") or "").strip()
                if role == "user" and content:
                    latest_user = content
                elif role == "assistant" and content:
                    latest_assistant = content
                for f in _extract_file_refs(content):
                    if f not in seen_files:
                        seen_files.add(f)
                        all_files.append(f)

        # Ensure Tier-1 Working State is warm right now (0 LLM tokens)
        if latest_user or latest_assistant:
            self._warm_working_state_from_turn(
                session_id=source_session_id,
                workspace_cwd=eff_cwd,
                engine=source_engine,
                model=str(session_meta.get("model") or ""),
                user_intent=latest_user,
                actions_summary=", ".join(latest_tools[:6]),
                files_touched=", ".join(all_files[:12]),
                outcome_summary=latest_assistant,
            )

        # Layer 1: Compact Working State Capsule (Tier 1)
        capsule = self.render_working_state_capsule(
            session_id=source_session_id,
            workspace_cwd=eff_cwd,
            max_chars=950 if compact else 1800,
        )
        if capsule:
            blocks.append(capsule)

        # Layer 2: Live Git Field State (compact)
        git_info = self._collect_git_snapshot(eff_cwd)
        if git_info["branch"] or git_info["status_lines"]:
            changed_preview = ", ".join(line.strip() for line in git_info["status_lines"][:10])
            git_line = f"[Git `{git_info['branch'] or 'HEAD'}`] Thay đổi ({len(git_info['status_lines'])}): {changed_preview}"
            blocks.append(_truncate(git_line, 360))

        # Layer 3: Compact Brain Artifacts & Project Guides
        artifacts = self._collect_brain_artifacts(
            source_session_id,
            extra_roots=extra_brain_roots,
            max_chars=420 if compact else 1200,
        )
        if artifacts:
            art_parts = [f"- {name}: {_truncate(' '.join(snippet.split()), 220)}" for name, snippet in artifacts[:2]]
            blocks.append("[Kế hoạch/Artifact:]\n" + "\n".join(art_parts))

        guides = self._collect_project_guides(eff_cwd, max_chars=260 if compact else 800)
        if guides:
            blocks.append(f"[Quy ước:] {' '.join(guides.split())}")

        # Layer 4: Relevant Shared Facts (Tier 2)
        shared_facts = self.recall_facts(
            workspace_cwd=eff_cwd,
            session_id=source_session_id,
            limit=4,
        )
        if shared_facts:
            fact_lines = [
                f"- ({f['topic']}) {_truncate(str(f['fact']), 140)}"
                for f in shared_facts[:4]
            ]
            blocks.append("[Bộ nhớ chung (Facts):]\n" + "\n".join(fact_lines))

        # Optional full-transcript fallback only when explicitly requested (compact=False)
        if not compact and turns:
            conv_entries: list[str] = []
            for t in turns[-6:]:
                parts: list[str] = []
                if t["user"]:
                    parts.append(f"User: {_truncate(t['user'], 400)}")
                if t["assistant"]:
                    parts.append(f"{src_label}: {_truncate(t['assistant'], 600)}")
                if parts:
                    conv_entries.append("\n".join(parts))
            if conv_entries:
                blocks.append("[Chi tiết gần nhất:]\n" + "\n---\n".join(conv_entries))

        seed_text = "\n\n".join(blocks).strip()
        if len(seed_text) > max_chars:
            seed_text = _truncate(seed_text, max_chars)

        raw_transcript_chars = sum(
            len(t.get("user") or "") + len(t.get("assistant") or "") for t in turns
        ) + sum(len(str(m.get("content") or "")) for m in (fallback_messages or []))
        capsule_tokens_est = max(1, len(seed_text) // 4)
        saved_tokens_est = max(0, (raw_transcript_chars - len(seed_text)) // 4)

        return {
            "seed_text": seed_text,
            "workspace_cwd": eff_cwd,
            "git_branch": git_info["branch"],
            "git_changed_count": len(git_info["status_lines"]),
            "artifacts_count": len(artifacts),
            "turns_count": conv_count,
            "files_count": len(all_files),
            "memory_ref": f"session:{source_session_id}",
            "capsule_tokens_est": capsule_tokens_est,
            "saved_tokens_est": saved_tokens_est,
            "compact": compact,
        }
