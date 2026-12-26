from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .models import EngineId, StreamEvent, utc_now_iso


class SessionStore:
    """SQLite persistence for sessions and ordered stream events across restarts and projects."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    engine TEXT NOT NULL,
                    title TEXT NOT NULL,
                    cwd TEXT NOT NULL DEFAULT '',
                    profile TEXT,
                    model TEXT,
                    status TEXT NOT NULL DEFAULT 'idle',
                    updated_at TEXT NOT NULL,
                    recovery_attempted INTEGER NOT NULL DEFAULT 0,
                    hidden INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'user'
                )
                """
            )
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "recovery_attempted" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN recovery_attempted INTEGER NOT NULL DEFAULT 0"
                )
            if "hidden" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0"
                )
            if "source" not in cols:
                self._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN source TEXT NOT NULL DEFAULT 'user'"
                )
            # One-time safe cleanup: hide legacy group sub-sessions so they never clutter `Phiên`.
            self._conn.execute(
                """
                UPDATE sessions
                SET hidden = 1, source = 'group'
                WHERE COALESCE(hidden, 0) = 0
                  AND (title LIKE '[Group] %' OR title LIKE 'Group grp_%' OR title LIKE 'Group %')
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    event_id TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    type TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    UNIQUE(session_id, seq)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, seq)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_session(
        self,
        *,
        session_id: str,
        engine: str,
        title: str,
        cwd: str = "",
        profile: str | None = None,
        model: str | None = None,
        status: str = "idle",
        updated_at: str | None = None,
        recovery_attempted: int | None = None,
        hidden: bool | None = None,
        source: str | None = None,
    ) -> None:
        ts = updated_at or utc_now_iso()
        effective_recovery = (
            int(recovery_attempted)
            if recovery_attempted is not None
            else (0 if status == "running" else None)
        )
        eff_hidden = int(hidden) if hidden is not None else None
        eff_source = source.strip() if source else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions (session_id, engine, title, cwd, profile, model, status, updated_at, recovery_attempted, hidden, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    engine = excluded.engine,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE sessions.title END,
                    cwd = CASE WHEN excluded.cwd != '' THEN excluded.cwd ELSE sessions.cwd END,
                    profile = COALESCE(excluded.profile, sessions.profile),
                    model = COALESCE(excluded.model, sessions.model),
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    recovery_attempted = CASE
                        WHEN ? IS NOT NULL THEN ?
                        ELSE sessions.recovery_attempted
                    END,
                    hidden = CASE
                        WHEN ? IS NOT NULL THEN ?
                        ELSE sessions.hidden
                    END,
                    source = CASE
                        WHEN ? IS NOT NULL THEN ?
                        ELSE sessions.source
                    END
                """,
                (
                    session_id,
                    engine,
                    title,
                    cwd,
                    profile,
                    model,
                    status,
                    ts,
                    effective_recovery if effective_recovery is not None else 0,
                    eff_hidden if eff_hidden is not None else 0,
                    eff_source if eff_source is not None else "user",
                    effective_recovery,
                    effective_recovery,
                    eff_hidden,
                    eff_hidden,
                    eff_source,
                    eff_source,
                ),
            )
            self._conn.commit()

    def list_sessions(
        self,
        *,
        engine: str | None = None,
        profile: str | None = None,
        cwd: str | None = None,
        limit: int = 80,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_hidden:
            clauses.append("COALESCE(hidden, 0) = 0")
        if engine:
            clauses.append("engine = ?")
            params.append(engine)
        if profile:
            clauses.append("profile = ?")
            params.append(profile)
        if cwd:
            clauses.append("cwd = ?")
            params.append(cwd)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM sessions {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [
            {
                "session_id": r["session_id"],
                "engine": r["engine"],
                "title": r["title"],
                "cwd": r["cwd"],
                "profile": r["profile"],
                "model": r["model"],
                "status": r["status"],
                "updated_at": r["updated_at"],
                "hidden": bool(r["hidden"]) if "hidden" in r.keys() else False,
                "source": str(r["source"]) if "source" in r.keys() else "user",
            }
            for r in rows
        ]

    def hidden_session_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id FROM sessions WHERE COALESCE(hidden, 0) = 1"
            ).fetchall()
        return {str(r["session_id"]) for r in rows}

    def set_session_hidden(self, session_id: str, *, hidden: bool = True, source: str = "group") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET hidden = ?, source = ? WHERE session_id = ?",
                (1 if hidden else 0, source, session_id),
            )
            self._conn.commit()

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "session_id": row["session_id"],
            "engine": row["engine"],
            "title": row["title"],
            "cwd": row["cwd"],
            "profile": row["profile"],
            "model": row["model"],
            "status": row["status"],
            "updated_at": row["updated_at"],
            "hidden": bool(row["hidden"]) if "hidden" in row.keys() else False,
            "source": str(row["source"]) if "source" in row.keys() else "user",
        }

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM events WHERE session_id = ?", (session_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def update_session_status(self, session_id: str, status: str) -> None:
        ts = utc_now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ? WHERE session_id = ?",
                (status, ts, session_id),
            )
            self._conn.commit()

    def reset_stale_running_sessions(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE sessions SET status = 'idle' WHERE status = 'running'"
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def claim_interrupted_running_sessions(self) -> list[dict[str, Any]]:
        """Atomically capture sessions left in 'running' state before a restart and reset them to 'idle'.

        Each claimed row includes its prior `recovery_attempted` flag so callers can auto-resume
        at most once per user turn and prevent infinite restart loops.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions WHERE status = 'running' ORDER BY updated_at DESC"
            ).fetchall()
            interrupted = [
                {
                    "session_id": r["session_id"],
                    "engine": r["engine"],
                    "title": r["title"],
                    "cwd": r["cwd"],
                    "profile": r["profile"],
                    "model": r["model"],
                    "status": r["status"],
                    "updated_at": r["updated_at"],
                    "recovery_attempted": int(r["recovery_attempted"] or 0),
                }
                for r in rows
            ]
            if interrupted:
                self._conn.execute(
                    "UPDATE sessions SET status = 'idle', recovery_attempted = 1 WHERE status = 'running'"
                )
                self._conn.commit()
            return interrupted

    def max_seq(self, session_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return int(row["m"]) if row else 0

    def append_event(self, event: StreamEvent) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO events (session_id, seq, event_id, engine, type, timestamp, data_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.session_id,
                    event.seq,
                    event.event_id,
                    event.engine,
                    event.type,
                    event.timestamp,
                    json.dumps(event.data, ensure_ascii=False),
                ),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (event.timestamp, event.session_id),
            )
            self._conn.commit()

    def _rows_to_events(self, rows: list[sqlite3.Row]) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        for r in rows:
            try:
                data = json.loads(r["data_json"])
            except json.JSONDecodeError:
                data = {}
            ev_type = str(r["type"])
            if isinstance(data, dict) and ev_type.startswith("tool.") and "raw_input" in data:
                data.pop("raw_input", None)
            eng: EngineId = r["engine"] if r["engine"] in ("antigravity", "hermes", "harness", "hq") else "antigravity"
            events.append(
                StreamEvent(
                    seq=int(r["seq"]),
                    event_id=str(r["event_id"]),
                    session_id=str(r["session_id"]),
                    engine=eng,
                    type=ev_type,
                    timestamp=str(r["timestamp"]),
                    data=data if isinstance(data, dict) else {},
                )
            )
        return events

    def load_events(self, session_id: str, after_seq: int = 0, limit: int = 1000) -> list[StreamEvent]:
        with self._lock:
            if after_seq == 0:
                # Never truncate the newest tail of long sessions: fetch the latest `limit`
                # events in descending order, then restore ascending chronological order.
                rows = self._conn.execute(
                    """
                    SELECT seq, event_id, session_id, engine, type, timestamp, data_json
                    FROM events
                    WHERE session_id = ?
                    ORDER BY seq DESC
                    LIMIT ?
                    """,
                    (session_id, limit),
                ).fetchall()
                rows.reverse()
            else:
                rows = self._conn.execute(
                    """
                    SELECT seq, event_id, session_id, engine, type, timestamp, data_json
                    FROM events
                    WHERE session_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (session_id, after_seq, limit),
                ).fetchall()
        return self._rows_to_events(rows)

    def load_recent_events(self, session_id: str, limit: int = 600) -> list[StreamEvent]:
        return self.load_events(session_id, after_seq=0, limit=limit)
