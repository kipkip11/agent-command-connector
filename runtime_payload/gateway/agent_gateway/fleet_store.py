from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_COLLAB_MODES = ("standalone", "group", "mesh")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_mode(raw: str | None, default: str = "mesh") -> str:
    val = (raw or "").strip().lower()
    if val in VALID_COLLAB_MODES:
        return val
    return default


def _clean_id_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in values:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _clean_preferred_targets(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k or "").strip().lower()
        val = str(v or "").strip()
        if key in ("windows", "macos", "linux") and val:
            out[key] = val
    return out


class FleetStore:
    """SQLite persistence for cross-machine collaboration policies, clusters, and dispatch audit logs."""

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
                CREATE TABLE IF NOT EXISTS machine_policies (
                    machine_id TEXT PRIMARY KEY,
                    collab_mode TEXT NOT NULL DEFAULT 'mesh',
                    allow_incoming INTEGER NOT NULL DEFAULT 1,
                    allow_outgoing INTEGER NOT NULL DEFAULT 1,
                    peer_machine_ids_json TEXT NOT NULL DEFAULT '[]',
                    preferred_targets_json TEXT NOT NULL DEFAULT '{}',
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS machine_clusters (
                    cluster_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    owner_user_id TEXT NOT NULL DEFAULT '__master__',
                    member_machine_ids_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dispatch_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_machine_id TEXT NOT NULL,
                    target_machine_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    elapsed_ms INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dispatch_logs_created ON dispatch_logs(id DESC)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS group_rooms (
                    room_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    cluster_id TEXT NOT NULL DEFAULT '',
                    owner_user_id TEXT NOT NULL DEFAULT '__master__',
                    member_machine_ids_json TEXT NOT NULL DEFAULT '[]',
                    lead_machine_id TEXT NOT NULL DEFAULT 'hub',
                    dispatch_mode TEXT NOT NULL DEFAULT 'lead_auto',
                    engine TEXT NOT NULL DEFAULT 'antigravity',
                    status TEXT NOT NULL DEFAULT 'idle',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS group_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    sender_role TEXT NOT NULL,
                    sender_machine_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    sender_os TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    UNIQUE(room_id, seq)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_group_messages_room_seq ON group_messages(room_id, seq)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS group_tasks (
                    task_id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    machine_id TEXT NOT NULL,
                    machine_name TEXT NOT NULL DEFAULT '',
                    machine_os TEXT NOT NULL DEFAULT '',
                    assigned_prompt TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    result_preview TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_group_tasks_room ON group_tasks(room_id, started_at DESC)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _default_policy(self, machine_id: str) -> dict[str, Any]:
        return {
            "machine_id": machine_id,
            "collab_mode": "mesh",
            "allow_incoming": True,
            "allow_outgoing": True,
            "peer_machine_ids": [],
            "preferred_targets": {},
            "notes": "",
            "updated_at": "",
        }

    def _row_to_policy(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            peers = _clean_id_list(json.loads(row["peer_machine_ids_json"] or "[]"))
        except Exception:
            peers = []
        try:
            pref = _clean_preferred_targets(json.loads(row["preferred_targets_json"] or "{}"))
        except Exception:
            pref = {}
        return {
            "machine_id": str(row["machine_id"]),
            "collab_mode": _normalize_mode(row["collab_mode"]),
            "allow_incoming": bool(row["allow_incoming"]),
            "allow_outgoing": bool(row["allow_outgoing"]),
            "peer_machine_ids": peers,
            "preferred_targets": pref,
            "notes": str(row["notes"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def get_policy(self, machine_id: str) -> dict[str, Any]:
        mid = (machine_id or "").strip()
        if not mid:
            return self._default_policy("")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM machine_policies WHERE machine_id = ?",
                (mid,),
            ).fetchone()
        if row is None:
            return self._default_policy(mid)
        return self._row_to_policy(row)

    def list_policies(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM machine_policies").fetchall()
        return {str(r["machine_id"]): self._row_to_policy(r) for r in rows}

    def upsert_policy(
        self,
        machine_id: str,
        *,
        collab_mode: str | None = None,
        allow_incoming: bool | None = None,
        allow_outgoing: bool | None = None,
        peer_machine_ids: list[str] | None = None,
        preferred_targets: dict[str, str] | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        mid = (machine_id or "").strip()
        if not mid:
            raise ValueError("machine_id is required")
        current = self.get_policy(mid)
        next_mode = (
            _normalize_mode(collab_mode, current["collab_mode"])
            if collab_mode is not None
            else current["collab_mode"]
        )
        if collab_mode is not None and collab_mode.strip().lower() not in VALID_COLLAB_MODES:
            raise ValueError(f"collab_mode must be one of {', '.join(VALID_COLLAB_MODES)}")
        next_in = bool(allow_incoming) if allow_incoming is not None else bool(current["allow_incoming"])
        next_out = bool(allow_outgoing) if allow_outgoing is not None else bool(current["allow_outgoing"])
        next_peers = (
            [p for p in _clean_id_list(peer_machine_ids) if p != mid]
            if peer_machine_ids is not None
            else list(current["peer_machine_ids"])
        )
        next_pref = (
            _clean_preferred_targets(preferred_targets)
            if preferred_targets is not None
            else dict(current["preferred_targets"])
        )
        next_notes = notes.strip()[:240] if notes is not None else str(current["notes"])
        now = _utc_now_iso()

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO machine_policies (
                    machine_id, collab_mode, allow_incoming, allow_outgoing,
                    peer_machine_ids_json, preferred_targets_json, notes, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(machine_id) DO UPDATE SET
                    collab_mode = excluded.collab_mode,
                    allow_incoming = excluded.allow_incoming,
                    allow_outgoing = excluded.allow_outgoing,
                    peer_machine_ids_json = excluded.peer_machine_ids_json,
                    preferred_targets_json = excluded.preferred_targets_json,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (
                    mid,
                    next_mode,
                    1 if next_in else 0,
                    1 if next_out else 0,
                    json.dumps(next_peers, ensure_ascii=False),
                    json.dumps(next_pref, ensure_ascii=False),
                    next_notes,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_policy(mid)

    def _row_to_cluster(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            members = _clean_id_list(json.loads(row["member_machine_ids_json"] or "[]"))
        except Exception:
            members = []
        return {
            "cluster_id": str(row["cluster_id"]),
            "name": str(row["name"]),
            "description": str(row["description"] or ""),
            "owner_user_id": str(row["owner_user_id"] or "__master__"),
            "member_machine_ids": members,
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def list_clusters(
        self,
        *,
        owner_user_id: str | None = None,
        include_all: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if include_all or not owner_user_id:
                rows = self._conn.execute(
                    "SELECT * FROM machine_clusters ORDER BY updated_at DESC, name ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM machine_clusters WHERE owner_user_id = ? ORDER BY updated_at DESC, name ASC",
                    (owner_user_id,),
                ).fetchall()
        return [self._row_to_cluster(r) for r in rows]

    def get_cluster(self, cluster_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM machine_clusters WHERE cluster_id = ?",
                (cluster_id.strip(),),
            ).fetchone()
        return self._row_to_cluster(row) if row is not None else None

    def create_cluster(
        self,
        *,
        name: str,
        description: str = "",
        owner_user_id: str = "__master__",
        member_machine_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()[:80]
        if not cleaned_name:
            raise ValueError("Tên cụm máy không được để trống.")
        cid = f"cls_{secrets.token_hex(6)}"
        members = _clean_id_list(member_machine_ids or [])
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO machine_clusters (
                    cluster_id, name, description, owner_user_id,
                    member_machine_ids_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    cleaned_name,
                    (description or "").strip()[:240],
                    owner_user_id or "__master__",
                    json.dumps(members, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_cluster(cid) or {}

    def update_cluster(
        self,
        cluster_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        member_machine_ids: list[str] | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_cluster(cluster_id)
        if existing is None:
            return None
        next_name = (name.strip()[:80] if name is not None else existing["name"])
        if not next_name:
            raise ValueError("Tên cụm máy không được để trống.")
        next_desc = description.strip()[:240] if description is not None else existing["description"]
        next_members = (
            _clean_id_list(member_machine_ids)
            if member_machine_ids is not None
            else list(existing["member_machine_ids"])
        )
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE machine_clusters
                SET name = ?, description = ?, member_machine_ids_json = ?, updated_at = ?
                WHERE cluster_id = ?
                """,
                (
                    next_name,
                    next_desc,
                    json.dumps(next_members, ensure_ascii=False),
                    now,
                    existing["cluster_id"],
                ),
            )
            self._conn.commit()
        return self.get_cluster(existing["cluster_id"])

    def delete_cluster(self, cluster_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM machine_clusters WHERE cluster_id = ?",
                (cluster_id.strip(),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def clusters_for_machine(self, machine_id: str, clusters: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
        mid = (machine_id or "").strip()
        all_clusters = clusters if clusters is not None else self.list_clusters(include_all=True)
        return [
            {"cluster_id": c["cluster_id"], "name": c["name"]}
            for c in all_clusters
            if mid in (c.get("member_machine_ids") or [])
        ]

    def groups_for_machine(self, machine_id: str, groups: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
        mid = (machine_id or "").strip()
        all_groups = groups if groups is not None else self.list_group_rooms(include_all=True)
        return [
            {"room_id": g["room_id"], "name": g["name"]}
            for g in all_groups
            if mid in (g.get("member_machine_ids") or [])
        ]

    def can_collaborate(
        self,
        source_machine_id: str,
        target_machine_id: str,
        *,
        source_owner: str = "__master__",
        target_owner: str = "__master__",
        is_admin: bool = False,
    ) -> tuple[bool, str]:
        src = (source_machine_id or "").strip()
        dst = (target_machine_id or "").strip()
        if not src or not dst:
            return False, "Thiếu mã máy nguồn hoặc máy đích."
        if src == dst:
            return True, "same_machine"

        if not is_admin and source_owner != target_owner:
            return False, "Hai máy không thuộc cùng một tài khoản người dùng."

        src_pol = self.get_policy(src)
        dst_pol = self.get_policy(dst)

        if not src_pol["allow_outgoing"]:
            return False, f"Máy nguồn '{src}' đã tắt quyền gửi tác vụ sang máy khác."
        if not dst_pol["allow_incoming"]:
            return False, f"Máy đích '{dst}' đã tắt quyền nhận tác vụ từ máy khác."

        src_mode = src_pol["collab_mode"]
        dst_mode = dst_pol["collab_mode"]
        if src_mode == "standalone":
            return False, f"Máy nguồn '{src}' đang ở chế độ Độc lập (standalone)."
        if dst_mode == "standalone":
            return False, f"Máy đích '{dst}' đang ở chế độ Độc lập (standalone)."

        if src_mode == "mesh" and dst_mode == "mesh":
            return True, "mesh"

        # At least one machine is in 'group' mode: require shared AI Group, shared legacy cluster, or explicit peer pairing.
        groups = self.list_group_rooms(include_all=True)
        for g in groups:
            members = g.get("member_machine_ids") or []
            if src in members and dst in members:
                return True, f"group:{g['name']}"

        clusters = self.list_clusters(include_all=True)
        for c in clusters:
            members = c.get("member_machine_ids") or []
            if src in members and dst in members:
                return True, f"cluster:{c['name']}"

        src_has_dst = dst in (src_pol.get("peer_machine_ids") or [])
        dst_has_src = src in (dst_pol.get("peer_machine_ids") or [])
        if src_has_dst and (dst_mode == "mesh" or dst_has_src):
            return True, "paired"
        if dst_has_src and src_mode == "mesh":
            return True, "paired"

        return (
            False,
            f"Máy '{src}' ({src_mode}) và '{dst}' ({dst_mode}) không thuộc cùng cụm máy chỉ định.",
        )

    def resolve_target(
        self,
        source_machine_id: str,
        *,
        candidates: list[dict[str, Any]],
        target_os: str = "",
        source_owner: str = "__master__",
        is_admin: bool = False,
    ) -> dict[str, Any]:
        want_os = (target_os or "").strip().lower()
        os_aliases = {
            "win": "windows",
            "windows": "windows",
            "mac": "macos",
            "macos": "macos",
            "darwin": "macos",
            "linux": "linux",
            "ubuntu": "linux",
        }
        norm_os = os_aliases.get(want_os, want_os)

        src_pol = self.get_policy(source_machine_id)
        preferred_id = (src_pol.get("preferred_targets") or {}).get(norm_os, "")

        eligible: list[dict[str, Any]] = []
        blocked: list[dict[str, str]] = []

        for m in candidates:
            mid = str(m.get("machine_id") or "").strip()
            if not mid or mid == source_machine_id:
                continue
            if not m.get("connected", False):
                continue
            os_label = str(m.get("os") or "").lower()
            if norm_os and norm_os not in os_label:
                continue

            allowed, reason = self.can_collaborate(
                source_machine_id,
                mid,
                source_owner=source_owner,
                target_owner=str(m.get("owner_user_id") or "__master__"),
                is_admin=is_admin,
            )
            if allowed:
                priority = 0
                if preferred_id and mid == preferred_id:
                    priority = 30
                elif reason.startswith("group:") or reason.startswith("cluster:") or reason == "paired":
                    priority = 20
                else:
                    priority = 10
                eligible.append({**m, "match_reason": reason, "_priority": priority})
            else:
                blocked.append({"machine_id": mid, "name": str(m.get("name") or mid), "reason": reason})

        eligible.sort(key=lambda item: (-int(item["_priority"]), str(item.get("name") or "")))
        cleaned_eligible = [{k: v for k, v in item.items() if k != "_priority"} for item in eligible]

        if cleaned_eligible:
            return {
                "ok": True,
                "source_machine_id": source_machine_id,
                "target_os": norm_os,
                "selected": cleaned_eligible[0],
                "candidates": cleaned_eligible,
                "blocked": blocked,
            }

        detail = (
            f"Không tìm thấy máy '{norm_os or 'phù hợp'}' nào đang online và được phép kết hợp với '{source_machine_id}'."
        )
        if blocked:
            detail += " Lý do bị chặn: " + "; ".join(f"{b['name']}: {b['reason']}" for b in blocked[:3])
        return {
            "ok": False,
            "source_machine_id": source_machine_id,
            "target_os": norm_os,
            "selected": None,
            "candidates": [],
            "blocked": blocked,
            "detail": detail,
        }

    def record_dispatch_log(
        self,
        *,
        source_machine_id: str,
        target_machine_id: str,
        action: str,
        summary: str = "",
        status: str = "ok",
        elapsed_ms: int = 0,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO dispatch_logs (
                    source_machine_id, target_machine_id, action, summary, status, elapsed_ms, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (source_machine_id or "hub").strip(),
                    (target_machine_id or "").strip(),
                    (action or "exec").strip()[:48],
                    (summary or "").strip()[:240],
                    (status or "ok").strip()[:24],
                    max(0, int(elapsed_ms)),
                    now,
                ),
            )
            # Keep latest 200 entries
            self._conn.execute(
                """
                DELETE FROM dispatch_logs
                WHERE id NOT IN (SELECT id FROM dispatch_logs ORDER BY id DESC LIMIT 200)
                """
            )
            self._conn.commit()
            row_id = int(cur.lastrowid or 0)
        return {
            "id": row_id,
            "source_machine_id": source_machine_id,
            "target_machine_id": target_machine_id,
            "action": action,
            "summary": summary,
            "status": status,
            "elapsed_ms": elapsed_ms,
            "created_at": now,
        }

    def list_dispatch_logs(
        self,
        *,
        limit: int = 40,
        allowed_machine_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 200))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dispatch_logs ORDER BY id DESC LIMIT ?",
                (clamped * 2 if allowed_machine_ids is not None else clamped,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            src = str(r["source_machine_id"])
            dst = str(r["target_machine_id"])
            if allowed_machine_ids is not None and (
                src not in allowed_machine_ids and dst not in allowed_machine_ids
            ):
                continue
            out.append(
                {
                    "id": int(r["id"]),
                    "source_machine_id": src,
                    "target_machine_id": dst,
                    "action": str(r["action"]),
                    "summary": str(r["summary"]),
                    "status": str(r["status"]),
                    "elapsed_ms": int(r["elapsed_ms"] or 0),
                    "created_at": str(r["created_at"]),
                }
            )
            if len(out) >= clamped:
                break
        return out

    # --- Group War Room persistence ---

    def _row_to_group_room(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            members = _clean_id_list(json.loads(row["member_machine_ids_json"] or "[]"))
        except Exception:
            members = []
        return {
            "room_id": str(row["room_id"]),
            "name": str(row["name"]),
            "cluster_id": str(row["cluster_id"] or ""),
            "owner_user_id": str(row["owner_user_id"] or "__master__"),
            "member_machine_ids": members,
            "lead_machine_id": str(row["lead_machine_id"] or (members[0] if members else "hub")),
            "dispatch_mode": str(row["dispatch_mode"] or "lead_auto"),
            "engine": str(row["engine"] or "antigravity"),
            "status": str(row["status"] or "idle"),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    def list_group_rooms(
        self,
        *,
        owner_user_id: str | None = None,
        include_all: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if include_all or not owner_user_id:
                rows = self._conn.execute(
                    "SELECT * FROM group_rooms ORDER BY updated_at DESC, name ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM group_rooms WHERE owner_user_id = ? ORDER BY updated_at DESC, name ASC",
                    (owner_user_id,),
                ).fetchall()
        return [self._row_to_group_room(r) for r in rows]

    def get_group_room(self, room_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM group_rooms WHERE room_id = ?",
                (room_id.strip(),),
            ).fetchone()
        return self._row_to_group_room(row) if row is not None else None

    def create_group_room(
        self,
        *,
        name: str,
        owner_user_id: str = "__master__",
        member_machine_ids: list[str] | None = None,
        lead_machine_id: str = "",
        cluster_id: str = "",
        dispatch_mode: str = "lead_auto",
        engine: str = "antigravity",
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()[:80]
        if not cleaned_name:
            raise ValueError("Tên phòng nhóm không được để trống.")
        members = _clean_id_list(member_machine_ids or [])
        lead = (lead_machine_id or "").strip()
        if not lead:
            lead = members[0] if members else "hub"
        elif lead not in members:
            members.insert(0, lead)
        mode = dispatch_mode if dispatch_mode in ("lead_auto", "broadcast", "mention_only") else "lead_auto"
        eng = engine if engine in ("antigravity", "hermes", "harness", "hq") else "antigravity"
        rid = f"grp_{secrets.token_hex(6)}"
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO group_rooms (
                    room_id, name, cluster_id, owner_user_id, member_machine_ids_json,
                    lead_machine_id, dispatch_mode, engine, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)
                """,
                (
                    rid,
                    cleaned_name,
                    (cluster_id or "").strip(),
                    owner_user_id or "__master__",
                    json.dumps(members, ensure_ascii=False),
                    lead,
                    mode,
                    eng,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_group_room(rid) or {}

    def update_group_room(
        self,
        room_id: str,
        *,
        name: str | None = None,
        member_machine_ids: list[str] | None = None,
        lead_machine_id: str | None = None,
        dispatch_mode: str | None = None,
        engine: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_group_room(room_id)
        if existing is None:
            return None
        next_name = name.strip()[:80] if name is not None else existing["name"]
        if not next_name:
            raise ValueError("Tên phòng nhóm không được để trống.")
        next_members = (
            _clean_id_list(member_machine_ids)
            if member_machine_ids is not None
            else list(existing["member_machine_ids"])
        )
        next_lead = (lead_machine_id or "").strip() if lead_machine_id is not None else existing["lead_machine_id"]
        if not next_lead and next_members:
            next_lead = next_members[0]
        elif next_lead and next_lead not in next_members:
            next_members.insert(0, next_lead)
        next_mode = (
            dispatch_mode
            if dispatch_mode in ("lead_auto", "broadcast", "mention_only")
            else existing["dispatch_mode"]
        )
        next_eng = (
            engine
            if engine in ("antigravity", "hermes", "harness", "hq")
            else existing["engine"]
        )
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE group_rooms
                SET name = ?, member_machine_ids_json = ?, lead_machine_id = ?,
                    dispatch_mode = ?, engine = ?, updated_at = ?
                WHERE room_id = ?
                """,
                (
                    next_name,
                    json.dumps(next_members, ensure_ascii=False),
                    next_lead,
                    next_mode,
                    next_eng,
                    now,
                    existing["room_id"],
                ),
            )
            self._conn.commit()
        return self.get_group_room(existing["room_id"])

    def set_group_room_status(self, room_id: str, status: str) -> None:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE group_rooms SET status = ?, updated_at = ? WHERE room_id = ?",
                (status, now, room_id.strip()),
            )
            self._conn.commit()

    def delete_group_room(self, room_id: str) -> bool:
        rid = room_id.strip()
        with self._lock:
            cur = self._conn.execute("DELETE FROM group_rooms WHERE room_id = ?", (rid,))
            self._conn.execute("DELETE FROM group_messages WHERE room_id = ?", (rid,))
            self._conn.execute("DELETE FROM group_tasks WHERE room_id = ?", (rid,))
            self._conn.commit()
            return cur.rowcount > 0

    def reset_stale_running_groups(self) -> int:
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE group_rooms SET status = 'idle', updated_at = ? WHERE status = 'running'",
                (now,),
            )
            self._conn.execute(
                "UPDATE group_tasks SET status = 'stopped', finished_at = ? WHERE status IN ('queued', 'running')",
                (now,),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def append_group_message(
        self,
        room_id: str,
        *,
        sender_role: str,
        sender_machine_id: str = "",
        sender_name: str = "",
        sender_os: str = "",
        content: str,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rid = room_id.strip()
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM group_messages WHERE room_id = ?",
                (rid,),
            ).fetchone()
            next_seq = int(row["m"] if row else 0) + 1
            cur = self._conn.execute(
                """
                INSERT INTO group_messages (
                    room_id, seq, sender_role, sender_machine_id, sender_name, sender_os,
                    content, meta_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    next_seq,
                    sender_role,
                    sender_machine_id,
                    sender_name,
                    sender_os,
                    content,
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE group_rooms SET updated_at = ? WHERE room_id = ?",
                (now, rid),
            )
            self._conn.commit()
            row_id = int(cur.lastrowid or 0)
        return {
            "id": row_id,
            "room_id": rid,
            "seq": next_seq,
            "sender_role": sender_role,
            "sender_machine_id": sender_machine_id,
            "sender_name": sender_name,
            "sender_os": sender_os,
            "content": content,
            "meta": meta or {},
            "created_at": now,
        }

    def list_group_messages(
        self,
        room_id: str,
        *,
        after_seq: int = 0,
        limit: int = 120,
    ) -> list[dict[str, Any]]:
        rid = room_id.strip()
        clamped = max(1, min(int(limit), 500))
        with self._lock:
            if after_seq <= 0:
                rows = self._conn.execute(
                    "SELECT * FROM group_messages WHERE room_id = ? ORDER BY seq DESC LIMIT ?",
                    (rid, clamped),
                ).fetchall()
                rows.reverse()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM group_messages WHERE room_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                    (rid, int(after_seq), clamped),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except Exception:
                meta = {}
            out.append(
                {
                    "id": int(r["id"]),
                    "room_id": str(r["room_id"]),
                    "seq": int(r["seq"]),
                    "sender_role": str(r["sender_role"]),
                    "sender_machine_id": str(r["sender_machine_id"] or ""),
                    "sender_name": str(r["sender_name"] or ""),
                    "sender_os": str(r["sender_os"] or ""),
                    "content": str(r["content"] or ""),
                    "meta": meta if isinstance(meta, dict) else {},
                    "created_at": str(r["created_at"] or ""),
                }
            )
        return out

    def upsert_group_task(
        self,
        *,
        task_id: str,
        room_id: str,
        run_id: str,
        machine_id: str,
        machine_name: str = "",
        machine_os: str = "",
        assigned_prompt: str = "",
        status: str = "queued",
        result_preview: str = "",
        finished: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        fin = now if finished else ""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO group_tasks (
                    task_id, room_id, run_id, machine_id, machine_name, machine_os,
                    assigned_prompt, status, result_preview, started_at, finished_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status = excluded.status,
                    result_preview = CASE WHEN excluded.result_preview != '' THEN excluded.result_preview ELSE group_tasks.result_preview END,
                    finished_at = CASE WHEN excluded.finished_at != '' THEN excluded.finished_at ELSE group_tasks.finished_at END
                """,
                (
                    task_id,
                    room_id,
                    run_id,
                    machine_id,
                    machine_name,
                    machine_os,
                    assigned_prompt[:400],
                    status,
                    result_preview[:300],
                    now,
                    fin,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM group_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        assert row is not None
        return {
            "task_id": str(row["task_id"]),
            "room_id": str(row["room_id"]),
            "run_id": str(row["run_id"]),
            "machine_id": str(row["machine_id"]),
            "machine_name": str(row["machine_name"] or ""),
            "machine_os": str(row["machine_os"] or ""),
            "assigned_prompt": str(row["assigned_prompt"] or ""),
            "status": str(row["status"] or "queued"),
            "result_preview": str(row["result_preview"] or ""),
            "started_at": str(row["started_at"] or ""),
            "finished_at": str(row["finished_at"] or ""),
        }

    def list_group_tasks(self, room_id: str, *, limit: int = 24) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM group_tasks WHERE room_id = ? ORDER BY started_at DESC LIMIT ?",
                (room_id.strip(), clamped),
            ).fetchall()
        return [
            {
                "task_id": str(r["task_id"]),
                "room_id": str(r["room_id"]),
                "run_id": str(r["run_id"]),
                "machine_id": str(r["machine_id"]),
                "machine_name": str(r["machine_name"] or ""),
                "machine_os": str(r["machine_os"] or ""),
                "assigned_prompt": str(r["assigned_prompt"] or ""),
                "status": str(r["status"] or "queued"),
                "result_preview": str(r["result_preview"] or ""),
                "started_at": str(r["started_at"] or ""),
                "finished_at": str(r["finished_at"] or ""),
            }
            for r in rows
        ]
