from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .session_store import SessionStore

_FILE_PATH_RE = re.compile(
    r"(?:(?:/Users/|/home/|/var/|/tmp/|/opt/|/etc/|[A-Za-z]:\\)[^\s'\"`<>|,;:\)\]]{2,180}|"
    r"\b[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8}\b)"
)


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

    def __init__(self, store: SessionStore, db_path: Path | None = None) -> None:
        self._store = store
        resolved = db_path or getattr(store, "db_path", None) or getattr(store, "_db_path", None)
        if resolved is None:
            raise ValueError("MemoryHub requires a SessionStore with _db_path or an explicit db_path")
        self._db_path = Path(resolved)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._engine_switch_notes: dict[str, str] = {}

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
            return int(cur.lastrowid) if cur.lastrowid is not None else None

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

        return self.record_episode(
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
