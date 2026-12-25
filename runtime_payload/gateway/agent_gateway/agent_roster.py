from __future__ import annotations

import asyncio
import json
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .memory_hub import normalize_workspace_cwd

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


class AgentRosterManager:
    """Discovers existing Agents (Hermes Profiles, Harness Presets, Core Engines),
    creates Custom Job Agents, and orchestrates Multi-Agent Groups (Hermes + Harness + Antigravity + HQ)."""

    def __init__(self, state_dir: Path, *, hermes_home: Path | None = None) -> None:
        self._state_dir = Path(state_dir)
        self._hermes_home = Path(hermes_home or (Path.home() / ".hermes"))
        self._agents_dir = self._state_dir / "studio_vault" / "agents"
        self._agents_dir.mkdir(parents=True, exist_ok=True)
        self._db_path = self._state_dir / "studio_vault" / "roster.db"
        self._lock = threading.Lock()
        self._schema_ready = False
        self._active_group_tasks: dict[str, asyncio.Task[None]] = {}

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
                    status TEXT NOT NULL DEFAULT 'idle',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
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
                    created_at TEXT NOT NULL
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
    # 1. Agent Discovery & Custom Job Agents (#8)
    # ------------------------------------------------------------------

    def list_agents(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [dict(c) for c in CORE_AGENT_DEFINITIONS]
        seen_ids = {a["agent_id"] for a in out}

        # Auto-discover existing Hermes Profiles on disk (exactly like Hermes Desktop!)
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

        # Load Custom Job Agents created in HQ AI Studio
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

        # If backed by Hermes, create a real Hermes profile folder so it works natively in Hermes too!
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
        return {"ok": True, "agent": record}

    def delete_custom_agent(self, slug: str) -> bool:
        clean = _slugify(slug)
        adir = self._agents_dir / clean
        if adir.is_dir():
            import shutil

            shutil.rmtree(adir, ignore_errors=True)
            return True
        return False

    # ------------------------------------------------------------------
    # 2. Multi-Agent Groups (Hermes + Harness + Antigravity + HQ + Custom) (#7, #8)
    # ------------------------------------------------------------------

    def list_groups(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM agent_groups ORDER BY updated_at DESC").fetchall()
            finally:
                conn.close()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["members"] = json.loads(d.pop("members_json", "[]") or "[]")
            except Exception:
                d["members"] = []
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
                    "SELECT * FROM agent_group_messages WHERE group_id = ? ORDER BY id ASC LIMIT 120",
                    (group_id,),
                ).fetchall()
            finally:
                conn.close()
        d = dict(row)
        try:
            d["members"] = json.loads(d.pop("members_json", "[]") or "[]")
        except Exception:
            d["members"] = []
        d["messages"] = [dict(m) for m in msgs]
        return d

    def create_or_update_group(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("Tên nhóm Agent không được để trống.")
        gid = str(payload.get("group_id") or f"ag_{secrets.token_hex(4)}").strip()
        mode = str(payload.get("mode") or "lead_dag").strip().lower()
        if mode not in ("lead_dag", "sequential_pipeline", "parallel_council", "mention_manual"):
            mode = "lead_dag"
        raw_members = payload.get("members") or []
        if not isinstance(raw_members, list) or not raw_members:
            raise ValueError("Nhóm phải có ít nhất 1 Agent thành viên.")

        roster_by_id = {a["agent_id"]: a for a in self.list_agents()}
        members: list[dict[str, Any]] = []
        for item in raw_members:
            if isinstance(item, str):
                info = roster_by_id.get(item)
                if info:
                    members.append(
                        {
                            "agent_id": info["agent_id"],
                            "name": info["name"],
                            "engine": info["engine"],
                            "profile": info.get("profile") or "",
                            "role_in_group": info.get("role") or "",
                        }
                    )
            elif isinstance(item, dict) and item.get("agent_id"):
                aid = str(item["agent_id"])
                info = roster_by_id.get(aid) or {}
                members.append(
                    {
                        "agent_id": aid,
                        "name": str(item.get("name") or info.get("name") or aid),
                        "engine": str(item.get("engine") or info.get("engine") or "hq"),
                        "profile": str(item.get("profile") or info.get("profile") or ""),
                        "role_in_group": str(item.get("role_in_group") or info.get("role") or ""),
                    }
                )
        if not members:
            raise ValueError("Không tìm thấy thành viên hợp lệ nào.")

        lead_id = str(payload.get("lead_agent_id") or members[0]["agent_id"]).strip()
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
                        lead_agent_id, members_json, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)
                    ON CONFLICT(group_id) DO UPDATE SET
                        name=excluded.name,
                        description=excluded.description,
                        workspace_cwd=excluded.workspace_cwd,
                        mode=excluded.mode,
                        lead_agent_id=excluded.lead_agent_id,
                        members_json=excluded.members_json,
                        updated_at=excluded.updated_at
                    """,
                    (gid, name, desc, cwd, mode, lead_id, json.dumps(members, ensure_ascii=False), now, now),
                )
                conn.commit()
            finally:
                conn.close()
        return {"ok": True, "group": self.get_group(gid)}

    def delete_group(self, group_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM agent_groups WHERE group_id = ?", (group_id,))
                conn.execute("DELETE FROM agent_group_messages WHERE group_id = ?", (group_id,))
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
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO agent_group_messages (
                        group_id, sender_role, sender_agent_id, sender_name, engine, content, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (group_id, sender_role, sender_agent_id, sender_name, engine, content, now),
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

    async def dispatch_group_message(self, rt: Any, group_id: str, *, text: str, sender_name: str = "Bạn") -> dict[str, Any]:
        group = self.get_group(group_id)
        if not group:
            raise KeyError("Không tìm thấy nhóm Agent.")
        clean = (text or "").strip()
        if not clean:
            raise ValueError("Nội dung tin nhắn không được để trống.")
        msg = self.append_group_message(group_id, sender_role="user", sender_name=sender_name, content=clean)
        self.set_group_status(group_id, "running")

        async def _run_member(member: dict[str, Any], prompt_text: str) -> str:
            engine = str(member.get("engine") or "hq")
            profile = str(member.get("profile") or "") or None
            cwd = group.get("workspace_cwd") or str(rt.config.resolve_workspace(None))
            adapter = rt.adapter_for(engine)
            created = await adapter.create_session(cwd, title=f"[Group] {group['name']} · {member['name']}", profile=profile)
            sid = str((created.get("session") or {}).get("session_id") or "")
            if not sid:
                return f"[{member['name']}] Không khởi tạo được phiên trên {engine}."

            # Inject Shared Working State Capsule (<=450 tok) + member role
            capsule = rt.memory_hub.render_working_state_capsule(workspace_cwd=cwd, max_chars=900)
            full_prompt = (
                f"[NHÓM MULTI-AGENT: {group['name']} | Vai trò của bạn: {member['name']} ({member.get('role_in_group') or engine})]\n"
                + (f"{capsule}\n\n" if capsule else "")
                + prompt_text
            )
            await adapter.start_prompt(sid, full_prompt, cwd=cwd, profile=profile)
            # Wait briefly for completion (bounded at 120s)
            deadline = asyncio.get_running_loop().time() + 120.0
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.5)
                sess = rt.store.get_session(sid) or {}
                if sess.get("status") != "running":
                    break
            reply = rt.bus.get_last_assistant_preview(sid, max_len=2400) or "(Hoàn tất)"
            return reply

        async def _orchestrate() -> None:
            try:
                members: list[dict[str, Any]] = group.get("members") or []
                mode = str(group.get("mode") or "lead_dag")
                # Check explicit @mentions first
                mentions = [m.lower() for m in re.findall(r"@([A-Za-z0-9_\-]+)", clean)]
                selected = members
                if mentions and "all" not in mentions:
                    matched = [
                        m for m in members
                        if any(
                            tok in str(m.get("name") or "").lower()
                            or tok in str(m.get("engine") or "").lower()
                            or tok in str(m.get("profile") or "").lower()
                            for tok in mentions
                        )
                    ]
                    if matched:
                        selected = matched

                if mode == "parallel_council":
                    results = await asyncio.gather(
                        *(_run_member(m, clean) for m in selected),
                        return_exceptions=True,
                    )
                    for m, res in zip(selected, results):
                        body = f"Lỗi: {res}" if isinstance(res, Exception) else str(res)
                        self.append_group_message(
                            group_id,
                            sender_role="agent",
                            sender_agent_id=m["agent_id"],
                            sender_name=m["name"],
                            engine=m["engine"],
                            content=body,
                        )
                else:
                    # Sequential pipeline / lead-assisted wave passing compact shared results forward
                    acc_context = ""
                    for m in selected:
                        step_prompt = clean if not acc_context else f"{clean}\n\n[Kết quả từ thành viên trước trong nhóm:]\n{acc_context[:1800]}"
                        try:
                            res = await _run_member(m, step_prompt)
                        except Exception as exc:
                            res = f"Lỗi thực thi: {exc}"
                        self.append_group_message(
                            group_id,
                            sender_role="agent",
                            sender_agent_id=m["agent_id"],
                            sender_name=m["name"],
                            engine=m["engine"],
                            content=res,
                        )
                        acc_context += f"\n- {m['name']}: {res[:500]}"
            finally:
                self.set_group_status(group_id, "idle")
                rt.broadcast_global("agent_group.updated", {"group_id": group_id})

        task = asyncio.create_task(_orchestrate())
        self._active_group_tasks[group_id] = task
        return {"ok": True, "message": msg, "group_id": group_id}
