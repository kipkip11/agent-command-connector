from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
        max_chars: int = 7600,
    ) -> dict[str, Any]:
        """Build a 5-Layer Universal Project Handoff Packet when switching across agents
        (e.g., Antigravity IDE out of quota -> HQ Agent / Hermes / DeepSeek Harness)
        so the target agent understands the project & in-flight work identically to the original agent.
        """
        session_meta = self._store.get_session(source_session_id) or {}
        eff_cwd = normalize_workspace_cwd(cwd or str(session_meta.get("cwd") or ""))
        src_label = _engine_label(source_engine)
        dst_label = _engine_label(target_engine)
        reason_text = (
            "Agent nguồn hết token/quota — cần nối tiếp ngay"
            if reason == "quota_exhausted"
            else "Người dùng chủ động chuyển tiếp sang agent khác"
        )

        header = (
            f"[BÀN GIAO DỰ ÁN XUYÊN AGENT: {src_label} → {dst_label}]\n"
            f"Lý do: {reason_text}.\n"
            f"Phiên nguồn: `{source_engine}/{source_session_id}`\n"
            "CHỈ DẪN BẮT BUỘC: Toàn bộ lịch sử, kế hoạch, hiện trường Git và các file bên dưới ĐÃ ĐƯỢC THỰC HIỆN bởi agent trước. "
            "Hãy kế thừa trọn vẹn ngữ cảnh dự án, KHÔNG hỏi lại yêu cầu cũ, KHÔNG làm lại bước đã xong, và tiếp tục trực tiếp từ điểm đang dừng."
        )

        blocks: list[str] = [header]
        if eff_cwd:
            blocks.append(f"Workspace dự án: `{eff_cwd}`")

        # Layer 3: Live Git Field State (branch, modified files, diff --stat)
        git_info = self._collect_git_snapshot(eff_cwd)
        if git_info["branch"] or git_info["status_lines"]:
            git_lines = [f"[Hiện trường Git trực tiếp — nhánh `{git_info['branch'] or 'HEAD'}`:]"]
            if git_info["status_lines"]:
                git_lines.append("Các file đang thay đổi (git status --short):")
                git_lines.extend(f"  {l}" for l in git_info["status_lines"][:18])
            if git_info["diff_stat"]:
                git_lines.append(f"Tóm tắt diff:\n{git_info['diff_stat']}")
            blocks.append("\n".join(git_lines))

        # Layer 2: Antigravity Brain Artifacts (plans, reports, checklists)
        artifacts = self._collect_brain_artifacts(source_session_id, extra_roots=extra_brain_roots)
        if artifacts:
            art_lines = ["[Kế hoạch & Artifact của phiên gốc:]"]
            for name, snippet in artifacts:
                art_lines.append(f"### {name}\n{snippet}")
            blocks.append("\n".join(art_lines))

        # Layer 1: Conversation Turns & Tools (SessionStore + Source Adapter fallback)
        turns = self.reconstruct_session_turns(source_session_id)
        all_files: list[str] = []
        seen_files: set[str] = set()
        conv_entries: list[str] = []

        if fallback_messages and len(turns) < 3:
            existing_snippets = {t["user"][:80].strip() for t in turns if t.get("user")}
            for m in fallback_messages[-10:]:
                role = m.get("role")
                content = str(m.get("content") or "").strip()
                if role not in ("user", "assistant") or not content:
                    continue
                if role == "user" and content[:80].strip() in existing_snippets:
                    continue
                tag = "User" if role == "user" else f"{src_label}"
                conv_entries.append(f"{tag}: {_truncate(content, 750)}")
                for f in _extract_file_refs(content):
                    if f not in seen_files:
                        seen_files.add(f)
                        all_files.append(f)

        if turns:
            recent = turns[-10:]
            total = len(recent)
            for idx, t in enumerate(recent):
                is_recent = idx >= max(0, total - 4)
                u_cap = 650 if is_recent else 260
                a_cap = 950 if is_recent else 360
                parts: list[str] = []
                if t["user"]:
                    parts.append(f"User: {_truncate(t['user'], u_cap)}")
                if t["tools"]:
                    parts.append(f"[Công cụ đã chạy]: {', '.join(t['tools'][:6])}")
                if t["assistant"]:
                    parts.append(f"{src_label}: {_truncate(t['assistant'], a_cap)}")
                for f in _extract_file_refs(f"{t['user']} {' '.join(t['tools'])} {t['assistant']}"):
                    if f not in seen_files:
                        seen_files.add(f)
                        all_files.append(f)
                if parts:
                    conv_entries.append("\n".join(parts))

        if all_files:
            blocks.append(f"Các file liên quan đã chạm tới: {', '.join(all_files[:15])}")
        if conv_entries:
            blocks.append("[Mạch hội thoại & công việc đã làm:]\n" + "\n---\n".join(conv_entries))

        # Layer 4: Project Guidelines (AGENTS.md / DESIGN.md) + MemoryHub Workspace Episodes
        guides = self._collect_project_guides(eff_cwd)
        if guides:
            blocks.append(f"[Quy ước dự án:]\n{guides}")

        current_len = sum(len(b) for b in blocks)
        remaining = max_chars - current_len - 40
        if eff_cwd and remaining >= 320:
            ws_block = self.build_workspace_recall_seed(
                eff_cwd,
                exclude_session_id=source_session_id,
                max_chars=min(1200, remaining),
            )
            if ws_block:
                blocks.append(ws_block)

        seed_text = "\n\n".join(blocks).strip()
        if len(seed_text) > max_chars:
            head_keep = min(len(header) + 650, 1500)
            tail_keep = max_chars - head_keep - 60
            seed_text = (
                seed_text[:head_keep].rstrip()
                + "\n...(phần đầu lịch sử đã được rút gọn tự động)...\n"
                + seed_text[-tail_keep:].lstrip()
            )

        return {
            "seed_text": seed_text,
            "workspace_cwd": eff_cwd,
            "git_branch": git_info["branch"],
            "git_changed_count": len(git_info["status_lines"]),
            "artifacts_count": len(artifacts),
            "turns_count": len(conv_entries),
            "files_count": len(all_files),
        }
