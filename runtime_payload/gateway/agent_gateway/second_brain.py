from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .memory_hub import (
    _ENGINE_LABELS,
    _local_text_embedding,
    _pack_f32,
    _strip_accents,
    normalize_workspace_cwd,
)

# Mirror secret redaction patterns from `hq_agent/src/security.rs` plus private key blocks.
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"), "[REDACTED_ANTHROPIC_KEY]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"AIza[0-9A-Za-z\-_]{30,}"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9\-]{16,}"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\b\d{8,12}:[A-Za-z0-9_\-]{30,}\b"), "[REDACTED_BOT_TOKEN]"),
    (
        re.compile(
            r"((?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqp)://[^:\s/@]+:)[^\s@/'\"]+(@)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]\2",
    ),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(
            r"^((?:authorization|x-api-key|cookie|set-cookie)\s*:\s*)(.+)$",
            re.IGNORECASE | re.MULTILINE,
        ),
        r"\1[REDACTED_HEADER]",
    ),
    (
        re.compile(r"^(\s*(?:enable\s+)?secret\s+[0-9]\s+)\S+", re.IGNORECASE | re.MULTILINE),
        r"\1[REDACTED_SECRET]",
    ),
    (
        re.compile(
            r"^(\s*username\s+\S+\s+(?:privilege\s+\d+\s+)?(?:secret|password)\s+[0-9]\s+)\S+",
            re.IGNORECASE | re.MULTILINE,
        ),
        r"\1[REDACTED_PASSWORD]",
    ),
    (
        re.compile(r"(password\s*=\s*['\"]?)[^\s'\",;]+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
]

_SENSITIVE_PATH_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.[^/]+)?|id_rsa|id_ed25519|credentials\.json|secrets\.ya?ml|[^/]+\.(?:pem|key|p12|pfx))$",
    re.IGNORECASE,
)

_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

_WIKI_CATEGORIES = ("projects", "devices", "agents", "runbooks", "concepts")

_DEFAULT_SCHEMA_MD = """# HQ AI Studio — Second Brain Schema

Đây là **Second Brain trung tâm** kết nối toàn bộ Agent (`Antigravity IDE`, `HQ Agent`, `Hermes Agent`, `DeepSeek Harness`) và mọi thiết bị trong HQ AI Studio (`macOS Hub`, `Windows`, `Ubuntu`).

## Cấu trúc Vault (tương thích Obsidian)
- `raw/` — Nguồn dữ liệu thô bất biến (capture từ agent/thiết bị, đã lọc secret tự động). Không sửa thủ công nội dung lịch sử.
- `wiki/` — Tri thức đã biên dịch có liên kết `[[wikilinks]]`:
  - `wiki/projects/` — Hồ sơ từng dự án (mục tiêu, trạng thái, quyết định, lịch sử phiên).
  - `wiki/devices/` — Hồ sơ từng thiết bị trong fleet (engine hoạt động, đồng bộ gần nhất, số liệu tri thức).
  - `wiki/agents/` — Tổng hợp hoạt động & thế mạnh của từng Agent.
  - `wiki/runbooks/` — Hướng dẫn vận hành, xử lý sự cố chuẩn.
  - `wiki/concepts/` — Kiến thức nền, kiến trúc, quy ước chung.
- `index.md` — Mục lục tổng (tự động cập nhật khi compile).
- `log.md` — Nhật ký thời gian (append-only).
- `second_brain.db` — Chỉ mục dẫn xuất (FTS5 + vector cục bộ + đồ thị backlinks). **Không** đồng bộ file `.db` nhị phân qua mạng; chỉ đồng bộ JSON delta.

## Quy tắc an toàn
1. **Lọc bí mật bắt buộc**: API key, token, Bearer, mật khẩu DB, private key luôn được redaction trước khi lưu/đồng bộ.
2. **Không ghi đè ngoài Vault**: mọi đường dẫn ghi phải nằm trong `second_brain/`.
3. **Liên kết chuẩn**: ưu tiên `[[wiki/projects/...]]`, `[[wiki/devices/...]]`, `[[wiki/agents/...]]` để duy trì đồ thị tri thức.
"""

_SECOND_BRAIN_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "brain_search",
        "description": "Tìm kiếm tri thức hợp nhất (Hybrid FTS5 + semantic vector cục bộ) trong Second Brain của toàn bộ Agent và thiết bị.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "scope": {
                    "type": "string",
                    "description": "Tuỳ chọn lọc: 'wiki', 'raw', 'projects', 'devices', 'agents', 'runbooks', 'concepts'",
                },
                "limit": {"type": "integer", "default": 8},
            },
        },
    },
    {
        "name": "brain_read",
        "description": "Đọc nội dung đầy đủ của một ghi chú trong Second Brain kèm danh sách liên kết đi/đến (outlinks & backlinks).",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tương đối trong Vault, ví dụ: wiki/projects/hq_agent.md hoặc index.md"},
            },
        },
    },
    {
        "name": "brain_capture_raw",
        "description": "Ghi lại ghi chú/phát hiện thô mới vào `raw/` (tự động lọc secret & chống trùng lặp SHA-256) để biên dịch vào Wiki chung.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "content"],
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "project": {"type": "string"},
                "engine": {"type": "string"},
                "machine_id": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "brain_write_note",
        "description": "Tạo hoặc cập nhật ghi chú tri thức trong `wiki/` (runbooks, concepts, projects...) có frontmatter và `[[wikilinks]]`.",
        "inputSchema": {
            "type": "object",
            "required": ["path", "content"],
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tương đối dưới wiki/, ví dụ: wiki/runbooks/serverdata_network.md"},
                "content": {"type": "string"},
                "title": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "brain_links",
        "description": "Xem danh sách outlinks và backlinks (những trang nào đang trỏ tới) của một ghi chú trong Second Brain.",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string"},
            },
        },
    },
    {
        "name": "brain_sync_status",
        "description": "Xem trạng thái Second Brain: số lượng ghi chú, tri thức đã gom từ các thiết bị/agent, cursor đồng bộ gần nhất.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "brain_lint",
        "description": "Kiểm tra sức khoẻ Vault Second Brain: tìm trang mồ côi (orphan), liên kết `[[wikilink]]` hỏng và trang rỗng.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _short_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _slugify(value: str, fallback: str = "general", max_len: int = 64) -> str:
    folded = _strip_accents((value or "").strip()).lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", folded).strip("-._")
    if not slug:
        return fallback
    return slug[:max_len].strip("-._") or fallback


def _truncate(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if len(s) <= max_chars:
        return s
    return s[: max(0, max_chars - 1)].rstrip() + "…"


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact credentials, API keys, bearer tokens, DB URLs, and private keys."""
    if not text:
        return "", 0
    out = text
    total = 0
    for pattern, repl in _SECRET_PATTERNS:
        out, n = pattern.subn(repl, out)
        total += n
    return out, total


def is_sensitive_path(rel_path: str) -> bool:
    norm = (rel_path or "").replace("\\", "/").strip()
    return bool(_SENSITIVE_PATH_RE.search(norm))


def _unpack_f32(blob: bytes | None) -> list[float]:
    if not blob:
        return []
    n = len(blob) // 4
    if n <= 0:
        return []
    return list(struct.unpack(f"<{n}f", blob[: n * 4]))


def _cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    if dot <= 0.0:
        return 0.0
    ma = math.sqrt(sum(x * x for x in a))
    mb = math.sqrt(sum(y * y for y in b))
    if ma <= 0.0 or mb <= 0.0:
        return 0.0
    return dot / (ma * mb)


def _fts_query(raw: str) -> str:
    norm = _strip_accents((raw or "").lower())
    tokens = [t for t in re.split(r"[^a-z0-9_]+", norm) if len(t) >= 2]
    if not tokens:
        return ""
    seen: set[str] = set()
    parts: list[str] = []
    for tok in tokens[:10]:
        if tok in seen:
            continue
        seen.add(tok)
        parts.append(f'"{tok}"*')
    return " OR ".join(parts)


def _extract_wikilinks(markdown: str) -> list[str]:
    if not markdown:
        return []
    cleaned = _CODE_FENCE_RE.sub("", markdown)
    cleaned = _INLINE_CODE_RE.sub("", cleaned)
    seen: set[str] = set()
    out: list[str] = []
    for m in _WIKILINK_RE.finditer(cleaned):
        raw_target = m.group(1).strip()
        if not raw_target:
            continue
        if "#" in raw_target:
            raw_target = raw_target.split("#", 1)[0].strip()
        norm = raw_target.replace("\\", "/").strip("/")
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _parse_frontmatter(raw_md: str) -> tuple[dict[str, Any], str]:
    text = raw_md or ""
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return {}, text
    lines = text.splitlines()
    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        return {}, text
    meta: dict[str, Any] = {}
    for line in lines[1:end_idx]:
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip()
        v = val.strip()
        if not k:
            continue
        if v.startswith("[") and v.endswith("]"):
            try:
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    meta[k] = [str(x).strip() for x in parsed if str(x).strip()]
                    continue
            except Exception:
                inner = v[1:-1].strip()
                meta[k] = [p.strip().strip("'\"") for p in inner.split(",") if p.strip()]
                continue
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        meta[k] = v
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def _format_frontmatter(meta: dict[str, Any]) -> str:
    lines = ["---"]
    for key, val in meta.items():
        if val is None or val == "":
            continue
        if isinstance(val, list):
            lines.append(f"{key}: {json.dumps([str(x) for x in val], ensure_ascii=False)}")
        else:
            s = str(val).replace("\n", " ").strip()
            if any(ch in s for ch in (":", "#", '"', "[", "]")):
                lines.append(f"{key}: {json.dumps(s, ensure_ascii=False)}")
            else:
                lines.append(f"{key}: {s}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def _extract_title(meta: dict[str, Any], body: str, rel_path: str) -> str:
    t = str(meta.get("title") or "").strip()
    if t:
        return t
    for line in (body or "").splitlines():
        st = line.strip()
        if st.startswith("# "):
            return st[2:].strip()
    return Path(rel_path).stem.replace("-", " ").replace("_", " ").title()


def _project_slug_from_cwd(cwd: str, fallback: str = "") -> str:
    clean = normalize_workspace_cwd(cwd)
    if clean:
        base = Path(clean).name.strip()
        if base:
            return _slugify(base, fallback="general")
    if fallback:
        return _slugify(fallback, fallback="general")
    return "general"


def _snippet(body: str, query: str, max_chars: int = 220) -> str:
    flat = re.sub(r"\s+", " ", (body or "").replace("#", " ")).strip()
    if not flat:
        return ""
    norm_flat = _strip_accents(flat).lower()
    tokens = [t for t in re.split(r"[^a-z0-9_]+", _strip_accents(query).lower()) if len(t) >= 2]
    best_pos = -1
    for tok in tokens:
        pos = norm_flat.find(tok)
        if pos >= 0 and (best_pos == -1 or pos < best_pos):
            best_pos = pos
    if best_pos < 0 or len(flat) <= max_chars:
        return _truncate(flat, max_chars)
    start = max(0, best_pos - 60)
    end = min(len(flat), start + max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return f"{prefix}{flat[start:end].strip()}{suffix}"


def _engine_label(engine: str) -> str:
    key = (engine or "").strip().lower()
    return _ENGINE_LABELS.get(key, engine or "Agent")


class SecondBrainService:
    """Centralized, Obsidian-compatible Multi-Agent & Multi-Device Second Brain.

    Unifies knowledge across all 4 engines (Antigravity, HQ Agent, Hermes, DeepSeek Harness)
    and all fleet machines (macOS Hub, Windows, Ubuntu) via:
    1. Redacted immutable `raw/` captures + compiled `wiki/` Markdown with `[[wikilinks]]`.
    2. Derived local SQLite index (`second_brain.db`) with FTS5 + 256-dim cosine vector search
       + backlink graph (never synced as binary).
    3. Idempotent cursor-based JSON delta sync over Hub Relay (`push_delta` / `pull_delta`).
    4. Standard MCP JSON-RPC 2.0 endpoint (`/v1/mcp/second-brain`).
    """

    def __init__(
        self,
        state_dir: Path,
        *,
        memory_hub: Any | None = None,
        machine_id: str = "",
        on_flow_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._state_dir = Path(state_dir)
        self.root_dir = self._state_dir / "second_brain"
        self.raw_dir = self.root_dir / "raw"
        self.wiki_dir = self.root_dir / "wiki"
        self.db_path = self.root_dir / "second_brain.db"
        self._memory_hub = memory_hub
        self._machine_id = _slugify(machine_id or socket.gethostname(), fallback="local-host")
        self._on_flow_event = on_flow_event
        self._lock = threading.RLock()
        self._fts_enabled = False

        self._ensure_layout()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    @property
    def machine_id(self) -> str:
        return self._machine_id

    def _emit_flow(self, action: str, label: str, detail: str = "", kind: str = "write") -> None:
        if self._on_flow_event is None:
            return
        try:
            self._on_flow_event(
                {
                    "source": "gateway",
                    "via": "mcp_memory",
                    "target": "memory_facts",
                    "kind": kind,
                    "engine": "studio",
                    "action": action,
                    "label": label,
                    "detail": _truncate(detail, 100),
                }
            )
        except Exception:
            pass

    def _ensure_layout(self) -> None:
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        for cat in _WIKI_CATEGORIES:
            (self.wiki_dir / cat).mkdir(parents=True, exist_ok=True)
        schema_path = self.root_dir / "SCHEMA.md"
        if not schema_path.is_file():
            schema_path.write_text(_DEFAULT_SCHEMA_MD, encoding="utf-8")
        index_path = self.root_dir / "index.md"
        if not index_path.is_file():
            index_path.write_text(
                "# Second Brain Index\n\n_Chưa có ghi chú nào được biên dịch. Gọi compile hoặc capture để bắt đầu._\n",
                encoding="utf-8",
            )
        log_path = self.root_dir / "log.md"
        if not log_path.is_file():
            log_path.write_text("# Second Brain Log\n\n", encoding="utf-8")

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    rel_path TEXT PRIMARY KEY,
                    kind TEXT NOT NULL DEFAULT 'wiki',
                    title TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    machine_id TEXT NOT NULL DEFAULT '',
                    engine TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    source_id TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    body_norm TEXT NOT NULL DEFAULT '',
                    embedding_blob BLOB,
                    updated_at TEXT NOT NULL,
                    seq INTEGER NOT NULL DEFAULT 0,
                    owner_user_id TEXT NOT NULL DEFAULT '__master__'
                )
                """
            )
            try:
                self._conn.execute(
                    "ALTER TABLE notes ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT '__master__'"
                )
            except sqlite3.OperationalError:
                pass
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_notes_kind ON notes(kind, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_notes_seq ON notes(seq)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS links (
                    source_path TEXT NOT NULL,
                    target_raw TEXT NOT NULL,
                    target_path TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (source_path, target_raw)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_links_target ON links(target_path)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_items (
                    item_key TEXT PRIMARY KEY,
                    source_machine TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    engine TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    workspace_cwd TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    seq INTEGER NOT NULL DEFAULT 0,
                    owner_user_id TEXT NOT NULL DEFAULT '__master__'
                )
                """
            )
            try:
                self._conn.execute(
                    "ALTER TABLE sync_items ADD COLUMN owner_user_id TEXT NOT NULL DEFAULT '__master__'"
                )
            except sqlite3.OperationalError:
                pass
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_sync_seq ON sync_items(seq)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_sync_owner_seq ON sync_items(owner_user_id, seq)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sb_sync_machine ON sync_items(source_machine, source_type)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sync_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            try:
                self._conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts
                    USING fts5(rel_path, title, tags, body_norm)
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _next_seq_locked(self) -> int:
        row = self._conn.execute("SELECT value FROM sync_meta WHERE key = 'next_seq'").fetchone()
        val = int(row["value"]) + 1 if row else 1
        self._conn.execute(
            "INSERT OR REPLACE INTO sync_meta(key, value) VALUES ('next_seq', ?)",
            (str(val),),
        )
        return val

    def _get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def _set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO sync_meta(key, value) VALUES (?, ?)",
                (key, value),
            )
            self._conn.commit()

    def _safe_rel_path(self, raw_path: str) -> tuple[str, Path]:
        norm = (raw_path or "").replace("\\", "/").strip()
        if not norm:
            raise ValueError("Đường dẫn ghi chú không được để trống.")
        if "\x00" in norm or norm.startswith("/") or _DRIVE_PREFIX_RE.match(norm):
            raise ValueError(f"Đường dẫn không hợp lệ: {raw_path}")
        parts = [p for p in norm.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            raise ValueError(f"Phát hiện path traversal không hợp lệ: {raw_path}")
        rel = "/".join(parts)
        low = rel.lower()
        if low.startswith("second_brain.db"):
            raise ValueError("Không được ghi đè file chỉ mục nội bộ.")
        if is_sensitive_path(rel):
            raise ValueError(f"Từ chối lưu đường dẫn nhạy cảm: {rel}")
        resolved = (self.root_dir / rel).resolve()
        root_resolved = self.root_dir.resolve()
        try:
            resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"Đường dẫn vượt khỏi phạm vi Second Brain: {raw_path}") from exc
        return rel, resolved

    def _append_log(self, event_type: str, summary: str) -> None:
        log_path = self.root_dir / "log.md"
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        line = f"- `[{stamp}]` **{event_type}** — {summary}\n"
        with self._lock:
            if not log_path.is_file():
                log_path.write_text("# Second Brain Log\n\n", encoding="utf-8")
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)

    def _infer_kind(self, rel_path: str) -> str:
        low = rel_path.lower()
        if low.startswith("raw/"):
            return "raw"
        if low.startswith("wiki/"):
            parts = low.split("/")
            if len(parts) >= 3 and parts[1] in _WIKI_CATEGORIES:
                return parts[1]
            return "wiki"
        return "meta"

    def _index_file_locked(self, rel_path: str, abs_path: Path, *, bump_seq: bool = True) -> bool:
        if not abs_path.is_file():
            return False
        raw_md = abs_path.read_text(encoding="utf-8", errors="ignore")
        content_hash = _sha256_text(raw_md)
        existing = self._conn.execute(
            "SELECT content_hash FROM notes WHERE rel_path = ?",
            (rel_path,),
        ).fetchone()
        if existing and str(existing["content_hash"]) == content_hash:
            return False

        meta, body = _parse_frontmatter(raw_md)
        title = _extract_title(meta, body, rel_path)
        tags_raw = meta.get("tags") or []
        tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
        kind = str(meta.get("kind") or self._infer_kind(rel_path))
        machine_id = str(meta.get("machine_id") or "")
        engine = str(meta.get("engine") or "")
        project = str(meta.get("project") or "")
        source_id = str(meta.get("source_id") or "")
        updated_at = str(meta.get("updated_at") or _utc_now())

        body_norm = _strip_accents(f"{title} {' '.join(tags)} {body}").lower()
        emb_blob = _pack_f32(_local_text_embedding(f"{title} {' '.join(tags)} {body[:2000]}"))
        seq = self._next_seq_locked() if bump_seq else 0

        self._conn.execute(
            """
            INSERT OR REPLACE INTO notes(
                rel_path, kind, title, tags_json, machine_id, engine, project,
                source_id, content_hash, body, body_norm, embedding_blob, updated_at, seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rel_path,
                kind,
                title,
                json.dumps(tags, ensure_ascii=False),
                machine_id,
                engine,
                project,
                source_id,
                content_hash,
                body,
                body_norm,
                emb_blob,
                updated_at,
                seq,
            ),
        )
        if self._fts_enabled:
            self._conn.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rel_path,))
            self._conn.execute(
                "INSERT INTO notes_fts(rel_path, title, tags, body_norm) VALUES (?, ?, ?, ?)",
                (rel_path, _strip_accents(title).lower(), _strip_accents(" ".join(tags)).lower(), body_norm),
            )
        # Update outgoing wikilinks (resolved in a pass after batch updates)
        self._conn.execute("DELETE FROM links WHERE source_path = ?", (rel_path,))
        for target in _extract_wikilinks(body):
            self._conn.execute(
                "INSERT OR REPLACE INTO links(source_path, target_raw, target_path) VALUES (?, ?, '')",
                (rel_path, target),
            )
        return True

    def _resolve_all_links_locked(self) -> None:
        rows = self._conn.execute("SELECT rel_path, title FROM notes").fetchall()
        by_exact: dict[str, str] = {}
        by_stem: dict[str, str] = {}
        by_title: dict[str, str] = {}
        for r in rows:
            rp = str(r["rel_path"])
            low = rp.lower()
            by_exact[low] = rp
            if low.endswith(".md"):
                by_exact[low[:-3]] = rp
            stem = Path(rp).stem.lower()
            by_stem.setdefault(stem, rp)
            t_low = _strip_accents(str(r["title"] or "")).lower().strip()
            if t_low:
                by_title.setdefault(t_low, rp)

        link_rows = self._conn.execute("SELECT source_path, target_raw FROM links").fetchall()
        for lr in link_rows:
            raw = str(lr["target_raw"]).strip().replace("\\", "/")
            raw_low = raw.lower().strip("/")
            resolved = by_exact.get(raw_low) or by_exact.get(f"{raw_low}.md")
            if not resolved:
                stem = Path(raw_low).stem
                resolved = by_stem.get(stem)
            if not resolved:
                resolved = by_title.get(_strip_accents(raw_low))
            self._conn.execute(
                "UPDATE links SET target_path = ? WHERE source_path = ? AND target_raw = ?",
                (resolved or "", str(lr["source_path"]), str(lr["target_raw"])),
            )

    def _upsert_sync_item_locked(
        self,
        *,
        source_machine: str,
        source_type: str,
        source_id: str,
        engine: str = "",
        project: str = "",
        workspace_cwd: str = "",
        title: str = "",
        content: str = "",
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: str = "",
        updated_at: str = "",
        owner_user_id: str = "__master__",
    ) -> tuple[bool, int]:
        """Idempotently store a redacted sync item. Returns (changed, redacted_count)."""
        clean_owner = (owner_user_id or "__master__").strip() or "__master__"
        clean_machine = _slugify(source_machine or self._machine_id, fallback="local-host")
        clean_type = _slugify(source_type or "raw", fallback="raw", max_len=24)
        clean_sid = str(source_id or "").strip()
        if not clean_sid:
            clean_sid = _sha256_text(f"{clean_machine}:{clean_type}:{title}:{content}")[:16]
        item_key = (
            f"{clean_machine}:{clean_type}:{clean_sid}"
            if clean_owner == "__master__"
            else f"{clean_owner}:{clean_machine}:{clean_type}:{clean_sid}"
        )

        red_title, n1 = redact_secrets(title or "")
        red_content, n2 = redact_secrets(content or "")
        red_count = n1 + n2
        tags_list = [str(t).strip() for t in (tags or []) if str(t).strip()]
        meta_obj = metadata if isinstance(metadata, dict) else {}
        content_hash = _sha256_text(
            json.dumps(
                {
                    "title": red_title,
                    "content": red_content,
                    "project": project,
                    "engine": engine,
                    "tags": sorted(set(tags_list)),
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )
        existing = self._conn.execute(
            "SELECT content_hash FROM sync_items WHERE item_key = ?",
            (item_key,),
        ).fetchone()
        if existing and str(existing["content_hash"]) == content_hash:
            return False, red_count

        now = _utc_now()
        seq = self._next_seq_locked()
        self._conn.execute(
            """
            INSERT OR REPLACE INTO sync_items(
                item_key, source_machine, source_type, source_id, engine, project,
                workspace_cwd, title, content, tags_json, metadata_json,
                content_hash, created_at, updated_at, seq, owner_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_key,
                clean_machine,
                clean_type,
                clean_sid,
                (engine or "").strip().lower(),
                _slugify(project, fallback="general") if project else _project_slug_from_cwd(workspace_cwd),
                normalize_workspace_cwd(workspace_cwd),
                red_title,
                red_content,
                json.dumps(tags_list, ensure_ascii=False),
                json.dumps(meta_obj, ensure_ascii=False),
                content_hash,
                created_at or now,
                updated_at or now,
                seq,
                clean_owner,
            ),
        )
        return True, red_count

    def capture_raw(
        self,
        title: str,
        content: str,
        *,
        machine_id: str = "",
        engine: str = "studio",
        project: str = "",
        workspace_cwd: str = "",
        tags: list[str] | None = None,
        source_id: str = "",
        enqueue_sync: bool = True,
        owner_user_id: str = "__master__",
    ) -> dict[str, Any]:
        clean_title, n1 = redact_secrets((title or "").strip() or "Captured Note")
        clean_content, n2 = redact_secrets((content or "").strip())
        if not clean_content:
            raise ValueError("Nội dung capture không được để trống.")
        redacted_count = n1 + n2
        mid = _slugify(machine_id or self._machine_id, fallback="local-host")
        eng = _slugify(engine or "studio", fallback="studio", max_len=24)
        proj = _slugify(project, fallback="") if project else _project_slug_from_cwd(workspace_cwd, fallback="general")
        digest = _sha256_text(f"{mid}:{eng}:{clean_title}:{clean_content}")
        sid = (source_id or digest[:16]).strip()
        fname = f"{_short_date()}-{_slugify(clean_title, fallback='note', max_len=40)}-{digest[:8]}.md"
        rel_path, abs_path = self._safe_rel_path(f"raw/{mid}/{eng}/{fname}")

        abs_path.parent.mkdir(parents=True, exist_ok=True)
        tag_list = sorted(set([*(tags or []), "raw", mid, eng, proj]))
        if not abs_path.is_file():
            meta = {
                "title": clean_title,
                "kind": "raw",
                "machine_id": mid,
                "engine": eng,
                "project": proj,
                "source_id": sid,
                "tags": tag_list,
                "updated_at": _utc_now(),
            }
            links_footer = (
                f"\n\n---\n"
                f"Liên quan: [[wiki/projects/{proj}]] · [[wiki/devices/{mid}]] · [[wiki/agents/{eng}]]\n"
            )
            abs_path.write_text(
                _format_frontmatter(meta) + f"# {clean_title}\n\n{clean_content}{links_footer}",
                encoding="utf-8",
            )
            duplicate = False
        else:
            duplicate = True

        with self._lock:
            self._index_file_locked(rel_path, abs_path)
            if enqueue_sync:
                self._upsert_sync_item_locked(
                    source_machine=mid,
                    source_type="raw",
                    source_id=sid,
                    engine=eng,
                    project=proj,
                    workspace_cwd=workspace_cwd,
                    title=clean_title,
                    content=clean_content,
                    tags=tag_list,
                    metadata={"rel_path": rel_path},
                    owner_user_id=owner_user_id,
                )
            self._resolve_all_links_locked()
            self._conn.commit()

        if not duplicate:
            self._append_log("capture", f"`{rel_path}` ({mid}/{eng}, redacted={redacted_count})")
            self._emit_flow("capture_raw", "Capture Second Brain", rel_path)

        return {
            "ok": True,
            "path": rel_path,
            "duplicate": duplicate,
            "redacted_count": redacted_count,
            "source_id": sid,
        }

    def write_note(
        self,
        rel_path: str,
        content: str,
        *,
        title: str = "",
        tags: list[str] | None = None,
        project: str = "",
        engine: str = "studio",
        machine_id: str = "",
        enqueue_sync: bool = True,
        owner_user_id: str = "__master__",
    ) -> dict[str, Any]:
        target = (rel_path or "").strip()
        if target and not target.lower().endswith(".md"):
            target = f"{target}.md"
        safe_rel, abs_path = self._safe_rel_path(target)
        clean_body, n1 = redact_secrets(content or "")
        clean_title, n2 = redact_secrets((title or "").strip())
        redacted_count = n1 + n2

        if clean_body.lstrip().startswith("---\n"):
            meta, body_only = _parse_frontmatter(clean_body)
        else:
            meta, body_only = {}, clean_body

        if clean_title:
            meta["title"] = clean_title
        elif not meta.get("title"):
            meta["title"] = _extract_title(meta, body_only, safe_rel)
        if tags is not None:
            meta["tags"] = sorted(set(str(t).strip() for t in tags if str(t).strip()))
        meta.setdefault("kind", self._infer_kind(safe_rel))
        if project:
            meta["project"] = _slugify(project, fallback="general")
        if engine:
            meta.setdefault("engine", _slugify(engine, fallback="studio", max_len=24))
        mid = _slugify(machine_id or self._machine_id, fallback="local-host")
        meta.setdefault("machine_id", mid)
        meta["updated_at"] = _utc_now()

        abs_path.parent.mkdir(parents=True, exist_ok=True)
        full_md = _format_frontmatter(meta) + body_only.rstrip() + "\n"
        abs_path.write_text(full_md, encoding="utf-8")

        with self._lock:
            self._index_file_locked(safe_rel, abs_path)
            if enqueue_sync and safe_rel.startswith("wiki/"):
                self._upsert_sync_item_locked(
                    source_machine=str(meta.get("machine_id") or mid),
                    source_type="note",
                    source_id=safe_rel,
                    engine=str(meta.get("engine") or ""),
                    project=str(meta.get("project") or ""),
                    title=str(meta.get("title") or ""),
                    content=full_md,
                    tags=list(meta.get("tags") or []),
                    metadata={"rel_path": safe_rel},
                    owner_user_id=owner_user_id,
                )
            self._resolve_all_links_locked()
            self._conn.commit()

        self._append_log("write", f"`{safe_rel}` (redacted={redacted_count})")
        self._emit_flow("write_note", "Ghi Wiki Second Brain", safe_rel)
        return {"ok": True, "path": safe_rel, "redacted_count": redacted_count}

    def read_note(self, rel_path: str) -> dict[str, Any]:
        target = (rel_path or "").strip()
        safe_rel, abs_path = self._safe_rel_path(target)
        if not abs_path.is_file() and not safe_rel.lower().endswith(".md"):
            safe_rel, abs_path = self._safe_rel_path(f"{target}.md")
        if not abs_path.is_file():
            raise FileNotFoundError(f"Không tìm thấy ghi chú: {rel_path}")
        raw_md = abs_path.read_text(encoding="utf-8", errors="ignore")
        meta, body = _parse_frontmatter(raw_md)
        links = self.get_links(safe_rel)
        return {
            "ok": True,
            "path": safe_rel,
            "title": _extract_title(meta, body, safe_rel),
            "meta": meta,
            "content": raw_md,
            "body": body,
            "outlinks": links["outlinks"],
            "backlinks": links["backlinks"],
        }

    def list_notes(self, *, kind: str = "", limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    """
                    SELECT rel_path, kind, title, tags_json, machine_id, engine, project, updated_at
                    FROM notes WHERE kind = ? ORDER BY updated_at DESC LIMIT ?
                    """,
                    (kind.strip().lower(), lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT rel_path, kind, title, tags_json, machine_id, engine, project, updated_at
                    FROM notes ORDER BY kind ASC, updated_at DESC LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "path": str(r["rel_path"]),
                    "kind": str(r["kind"]),
                    "title": str(r["title"]),
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "machine_id": str(r["machine_id"]),
                    "engine": str(r["engine"]),
                    "project": str(r["project"]),
                    "updated_at": str(r["updated_at"]),
                }
            )
        return out

    def get_links(self, rel_path: str) -> dict[str, Any]:
        norm = (rel_path or "").replace("\\", "/").strip("/")
        if norm and not (self.root_dir / norm).is_file() and not norm.lower().endswith(".md"):
            norm = f"{norm}.md"
        with self._lock:
            out_rows = self._conn.execute(
                "SELECT target_raw, target_path FROM links WHERE source_path = ? ORDER BY target_raw",
                (norm,),
            ).fetchall()
            back_rows = self._conn.execute(
                "SELECT DISTINCT source_path FROM links WHERE target_path = ? ORDER BY source_path",
                (norm,),
            ).fetchall()
        return {
            "path": norm,
            "outlinks": [
                {"raw": str(r["target_raw"]), "resolved": str(r["target_path"])}
                for r in out_rows
            ],
            "backlinks": [str(r["source_path"]) for r in back_rows],
        }

    def get_graph(self, *, limit_nodes: int = 200) -> dict[str, Any]:
        lim = max(10, min(1000, int(limit_nodes)))
        with self._lock:
            n_rows = self._conn.execute(
                """
                SELECT rel_path, kind, title, machine_id, engine, project
                FROM notes ORDER BY updated_at DESC LIMIT ?
                """,
                (lim,),
            ).fetchall()
            node_set = {str(r["rel_path"]) for r in n_rows}
            l_rows = self._conn.execute(
                "SELECT source_path, target_path FROM links WHERE target_path != ''"
            ).fetchall()
        nodes = [
            {
                "id": str(r["rel_path"]),
                "kind": str(r["kind"]),
                "title": str(r["title"]),
                "machine_id": str(r["machine_id"]),
                "engine": str(r["engine"]),
                "project": str(r["project"]),
            }
            for r in n_rows
        ]
        edges = [
            {"source": str(r["source_path"]), "target": str(r["target_path"])}
            for r in l_rows
            if str(r["source_path"]) in node_set and str(r["target_path"]) in node_set
        ]
        return {"ok": True, "nodes": nodes, "edges": edges}

    def search(self, query: str, *, limit: int = 8, scope: str = "") -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return self.list_notes(kind=scope, limit=limit)
        lim = max(1, min(50, int(limit)))
        sc = (scope or "").strip().lower()
        q_vec = _local_text_embedding(q)
        fts_q = _fts_query(q)

        fts_scores: dict[str, float] = {}
        with self._lock:
            if self._fts_enabled and fts_q:
                try:
                    f_rows = self._conn.execute(
                        """
                        SELECT rel_path, bm25(notes_fts) AS rank
                        FROM notes_fts
                        WHERE notes_fts MATCH ?
                        LIMIT ?
                        """,
                        (fts_q, lim * 5),
                    ).fetchall()
                    for fr in f_rows:
                        # bm25() returns smaller/negative values for better matches
                        raw_rank = float(fr["rank"] or 0.0)
                        fts_scores[str(fr["rel_path"])] = 1.0 / (1.0 + max(0.0, raw_rank + 10.0) * 0.1)
                except sqlite3.OperationalError:
                    pass

            if sc in ("raw", "wiki", "meta"):
                if sc == "wiki":
                    all_rows = self._conn.execute(
                        "SELECT * FROM notes WHERE rel_path LIKE 'wiki/%'"
                    ).fetchall()
                else:
                    all_rows = self._conn.execute(
                        "SELECT * FROM notes WHERE kind = ?",
                        (sc,),
                    ).fetchall()
            elif sc in _WIKI_CATEGORIES:
                all_rows = self._conn.execute(
                    "SELECT * FROM notes WHERE kind = ? OR rel_path LIKE ?",
                    (sc, f"wiki/{sc}/%"),
                ).fetchall()
            else:
                all_rows = self._conn.execute("SELECT * FROM notes").fetchall()

        scored: list[tuple[float, dict[str, Any]]] = []
        norm_q = _strip_accents(q).lower()
        for r in all_rows:
            rp = str(r["rel_path"])
            title = str(r["title"])
            body = str(r["body"])
            vec_score = _cosine_sim(q_vec, _unpack_f32(r["embedding_blob"]))
            lex_score = fts_scores.get(rp, 0.0)
            title_bonus = 0.25 if norm_q in _strip_accents(title).lower() else 0.0
            score = 0.55 * lex_score + 0.45 * vec_score + title_bonus
            if score <= 0.05 and lex_score == 0.0 and vec_score < 0.08:
                continue
            scored.append(
                (
                    score,
                    {
                        "path": rp,
                        "kind": str(r["kind"]),
                        "title": title,
                        "score": round(score, 4),
                        "fts_score": round(lex_score, 4),
                        "vec_score": round(vec_score, 4),
                        "snippet": _snippet(body, q),
                        "tags": json.loads(r["tags_json"] or "[]"),
                        "machine_id": str(r["machine_id"]),
                        "engine": str(r["engine"]),
                        "project": str(r["project"]),
                        "updated_at": str(r["updated_at"]),
                    },
                )
            )
        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:lim]]

    def reindex_disk(self) -> dict[str, Any]:
        """Scan all Markdown files inside `second_brain/` and refresh SQLite index & backlinks."""
        indexed = 0
        removed = 0
        seen: set[str] = set()
        with self._lock:
            for md_file in sorted(self.root_dir.rglob("*.md")):
                rel = md_file.relative_to(self.root_dir).as_posix()
                if is_sensitive_path(rel):
                    continue
                seen.add(rel)
                if self._index_file_locked(rel, md_file):
                    indexed += 1
            existing_rows = self._conn.execute("SELECT rel_path FROM notes").fetchall()
            for row in existing_rows:
                rp = str(row["rel_path"])
                if rp not in seen:
                    self._conn.execute("DELETE FROM notes WHERE rel_path = ?", (rp,))
                    self._conn.execute("DELETE FROM links WHERE source_path = ?", (rp,))
                    if self._fts_enabled:
                        self._conn.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rp,))
                    removed += 1
            self._resolve_all_links_locked()
            self._conn.commit()
        return {"indexed": indexed, "removed": removed, "total_files": len(seen)}

    def ingest_from_memory_hub(self, memory_hub: Any | None = None, *, limit_per_table: int = 1000) -> dict[str, Any]:
        """Read facts, episodes, and working states from local MemoryHub (read-only) into sync_items."""
        hub = memory_hub or self._memory_hub
        if hub is None:
            return {"ok": False, "reason": "memory_hub_unavailable", "added": 0, "redacted": 0}
        db_path = getattr(hub, "_db_path", None)
        if db_path is None or not Path(db_path).is_file():
            return {"ok": False, "reason": "sessions_db_missing", "added": 0, "redacted": 0}

        added = 0
        redacted_total = 0
        facts_seen = 0
        episodes_seen = 0
        states_seen = 0
        lim = max(10, min(5000, int(limit_per_table)))

        ro_conn = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True, timeout=5.0)
        ro_conn.row_factory = sqlite3.Row
        try:
            tables = {
                str(r[0])
                for r in ro_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }

            with self._lock:
                if "shared_facts" in tables:
                    for r in ro_conn.execute(
                        """
                        SELECT fact_id, scope, workspace_cwd, session_id, topic, fact,
                               author_engine, confidence, created_at, updated_at
                        FROM shared_facts
                        WHERE superseded_by IS NULL
                        ORDER BY updated_at DESC LIMIT ?
                        """,
                        (lim,),
                    ).fetchall():
                        facts_seen += 1
                        cwd = str(r["workspace_cwd"] or "")
                        proj = _project_slug_from_cwd(cwd, fallback="global" if r["scope"] == "global" else "general")
                        changed, nred = self._upsert_sync_item_locked(
                            source_machine=self._machine_id,
                            source_type="fact",
                            source_id=str(r["fact_id"]),
                            engine=str(r["author_engine"] or "studio"),
                            project=proj,
                            workspace_cwd=cwd,
                            title=str(r["topic"] or "Fact"),
                            content=str(r["fact"] or ""),
                            tags=["fact", str(r["scope"] or "workspace"), proj],
                            metadata={"scope": str(r["scope"] or "workspace"), "session_id": str(r["session_id"] or "")},
                            created_at=str(r["created_at"] or ""),
                            updated_at=str(r["updated_at"] or ""),
                        )
                        redacted_total += nred
                        if changed:
                            added += 1

                if "shared_episodes" in tables:
                    for r in ro_conn.execute(
                        """
                        SELECT id, session_id, engine, workspace_cwd, profile, model,
                               user_intent, actions_summary, files_touched, outcome_summary, created_at
                        FROM shared_episodes
                        ORDER BY id DESC LIMIT ?
                        """,
                        (lim,),
                    ).fetchall():
                        episodes_seen += 1
                        cwd = str(r["workspace_cwd"] or "")
                        proj = _project_slug_from_cwd(cwd, fallback="general")
                        intent = _truncate(str(r["user_intent"] or ""), 240)
                        body_parts = []
                        if intent:
                            body_parts.append(f"**Yêu cầu:** {intent}")
                        if r["actions_summary"]:
                            body_parts.append(f"**Hành động:** {_truncate(str(r['actions_summary']), 260)}")
                        if r["files_touched"]:
                            body_parts.append(f"**Files:** {_truncate(str(r['files_touched']), 240)}")
                        if r["outcome_summary"]:
                            body_parts.append(f"**Kết quả:** {_truncate(str(r['outcome_summary']), 400)}")
                        content = "\n".join(body_parts).strip()
                        if not content:
                            continue
                        changed, nred = self._upsert_sync_item_locked(
                            source_machine=self._machine_id,
                            source_type="episode",
                            source_id=str(r["id"]),
                            engine=str(r["engine"] or "studio"),
                            project=proj,
                            workspace_cwd=cwd,
                            title=_truncate(intent or f"Session {r['session_id']}", 90),
                            content=content,
                            tags=["episode", proj, str(r["engine"] or "studio")],
                            metadata={"session_id": str(r["session_id"] or ""), "model": str(r["model"] or "")},
                            created_at=str(r["created_at"] or ""),
                            updated_at=str(r["created_at"] or ""),
                        )
                        redacted_total += nred
                        if changed:
                            added += 1

                if "working_states" in tables:
                    for r in ro_conn.execute(
                        """
                        SELECT scope_key, scope_kind, session_id, workspace_cwd, goal,
                               current_step, next_step, decisions_json, open_blockers_json,
                               last_engine, updated_at
                        FROM working_states
                        ORDER BY updated_at DESC LIMIT ?
                        """,
                        (min(lim, 200),),
                    ).fetchall():
                        states_seen += 1
                        cwd = str(r["workspace_cwd"] or "")
                        proj = _project_slug_from_cwd(cwd, fallback="general")
                        parts = []
                        if r["goal"]:
                            parts.append(f"**Mục tiêu:** {_truncate(str(r['goal']), 220)}")
                        if r["current_step"]:
                            parts.append(f"**Đang làm:** {_truncate(str(r['current_step']), 220)}")
                        if r["next_step"]:
                            parts.append(f"**Bước tiếp:** {_truncate(str(r['next_step']), 220)}")
                        content = "\n".join(parts).strip()
                        if not content:
                            continue
                        changed, nred = self._upsert_sync_item_locked(
                            source_machine=self._machine_id,
                            source_type="state",
                            source_id=str(r["scope_key"]),
                            engine=str(r["last_engine"] or "studio"),
                            project=proj,
                            workspace_cwd=cwd,
                            title=f"State: {proj}",
                            content=content,
                            tags=["state", proj],
                            metadata={"scope_kind": str(r["scope_kind"] or "session")},
                            created_at=str(r["updated_at"] or ""),
                            updated_at=str(r["updated_at"] or ""),
                        )
                        redacted_total += nred
                        if changed:
                            added += 1
                self._conn.commit()
        finally:
            ro_conn.close()

        return {
            "ok": True,
            "facts_seen": facts_seen,
            "episodes_seen": episodes_seen,
            "states_seen": states_seen,
            "added": added,
            "redacted": redacted_total,
        }

    def compile_wiki(self, *, ingest_local_memory: bool = True) -> dict[str, Any]:
        """Deterministically compile all synced items across devices & agents into Obsidian wiki pages."""
        ingest_stats: dict[str, Any] = {}
        if ingest_local_memory:
            ingest_stats = self.ingest_from_memory_hub()

        with self._lock:
            items = self._conn.execute(
                "SELECT * FROM sync_items ORDER BY updated_at DESC, seq DESC"
            ).fetchall()

        by_project: dict[str, list[sqlite3.Row]] = defaultdict(list)
        by_device: dict[str, list[sqlite3.Row]] = defaultdict(list)
        by_agent: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in items:
            proj = _slugify(str(row["project"] or "general"), fallback="general")
            dev = _slugify(str(row["source_machine"] or self._machine_id), fallback="local-host")
            eng = _slugify(str(row["engine"] or "studio"), fallback="studio", max_len=24)
            by_project[proj].append(row)
            by_device[dev].append(row)
            by_agent[eng].append(row)

        now = _utc_now()
        pages_written = 0

        def _write_wiki_if_changed(rel: str, md: str) -> None:
            nonlocal pages_written
            _, abs_p = self._safe_rel_path(rel)
            abs_p.parent.mkdir(parents=True, exist_ok=True)
            # Compare ignoring updated_at line so unchanged pages don't churn disk or log
            if abs_p.is_file():
                old = abs_p.read_text(encoding="utf-8", errors="ignore")
                old_norm = re.sub(r"^updated_at:.*$", "", old, flags=re.MULTILINE)
                new_norm = re.sub(r"^updated_at:.*$", "", md, flags=re.MULTILINE)
                if old_norm == new_norm:
                    return
            abs_p.write_text(md, encoding="utf-8")
            pages_written += 1

        # 1. Projects wiki pages
        for proj, rows in sorted(by_project.items()):
            devices = sorted({_slugify(str(r["source_machine"]), fallback="local-host") for r in rows})
            agents = sorted({_slugify(str(r["engine"] or "studio"), fallback="studio") for r in rows})
            facts = [r for r in rows if r["source_type"] == "fact"][:20]
            episodes = [r for r in rows if r["source_type"] == "episode"][:15]
            states = [r for r in rows if r["source_type"] == "state"][:5]
            raws = [r for r in rows if r["source_type"] == "raw"][:10]
            cwds = sorted({str(r["workspace_cwd"]) for r in rows if r["workspace_cwd"]})

            meta = {
                "title": f"Dự án: {proj}",
                "kind": "projects",
                "project": proj,
                "tags": sorted(set(["project", proj, *agents, *devices])),
                "updated_at": now,
            }
            lines = [
                f"# Dự án: {proj}",
                "",
                f"- **Thiết bị tham gia:** " + (", ".join(f"[[wiki/devices/{d}|{d}]]" for d in devices) or "—"),
                f"- **Agent tham gia:** " + (", ".join(f"[[wiki/agents/{a}|{_engine_label(a)}]]" for a in agents) or "—"),
                f"- **Workspace:** " + (", ".join(f"`{c}`" for c in cwds[:3]) or "—"),
                f"- **Tổng tri thức:** {len(facts)} facts · {len(episodes)} episodes · {len(raws)} raw notes",
                "",
            ]
            if states:
                lines += ["## Trạng thái làm việc mới nhất", ""]
                for s in states[:3]:
                    lines += [f"### {s['title']} ({s['source_machine']}/{s['engine']})", str(s["content"]), ""]
            if facts:
                lines += ["## Quyết định & Tri thức (Facts)", ""]
                for f in facts:
                    stamp = str(f["updated_at"] or "")[:10]
                    lines.append(
                        f"- **[{f['title']}]** ({stamp}, [[wiki/devices/{f['source_machine']}|{f['source_machine']}]], "
                        f"[[wiki/agents/{f['engine'] or 'studio'}|{_engine_label(str(f['engine']))}]]): "
                        f"{_truncate(str(f['content']).replace(chr(10), ' '), 320)}"
                    )
                lines.append("")
            if raws:
                lines += ["## Raw Captures liên quan", ""]
                for rw in raws:
                    rmeta = json.loads(rw["metadata_json"] or "{}")
                    rpath = str(rmeta.get("rel_path") or "")
                    if rpath:
                        lines.append(f"- [[{rpath}|{rw['title']}]] ({rw['source_machine']})")
                    else:
                        lines.append(f"- **{rw['title']}** ({rw['source_machine']}): {_truncate(str(rw['content']), 200)}")
                lines.append("")
            if episodes:
                lines += ["## Lịch sử phiên gần nhất", ""]
                for ep in episodes:
                    stamp = str(ep["updated_at"] or "")[:16].replace("T", " ")
                    summary = _truncate(str(ep["content"]).replace("\n", " | "), 280)
                    lines.append(
                        f"- `{stamp}` · [[wiki/agents/{ep['engine'] or 'studio'}|{ep['engine'] or 'studio'}]] "
                        f"@ [[wiki/devices/{ep['source_machine']}|{ep['source_machine']}]] — {summary}"
                    )
                lines.append("")
            _write_wiki_if_changed(f"wiki/projects/{proj}.md", _format_frontmatter(meta) + "\n".join(lines).rstrip() + "\n")

        # 2. Devices wiki pages
        for dev, rows in sorted(by_device.items()):
            projs = sorted({_slugify(str(r["project"] or "general"), fallback="general") for r in rows})
            agents = sorted({_slugify(str(r["engine"] or "studio"), fallback="studio") for r in rows})
            latest_at = max((str(r["updated_at"] or "") for r in rows), default=now)
            counts = defaultdict(int)
            for r in rows:
                counts[str(r["source_type"])] += 1
            meta = {
                "title": f"Thiết bị: {dev}",
                "kind": "devices",
                "machine_id": dev,
                "tags": sorted(set(["device", dev, *agents])),
                "updated_at": now,
            }
            lines = [
                f"# Thiết bị: {dev}",
                "",
                f"- **Hoạt động gần nhất:** `{latest_at[:19].replace('T', ' ')} UTC`",
                f"- **Vai trò:** {'Hub trung tâm' if dev == self._machine_id else 'Spoke đã đồng bộ'}",
                f"- **Dữ liệu đã thu thập:** {counts['fact']} facts · {counts['episode']} episodes · {counts['state']} states · {counts['raw']} raw",
                f"- **Agent hoạt động:** " + (", ".join(f"[[wiki/agents/{a}|{_engine_label(a)}]]" for a in agents) or "—"),
                f"- **Dự án đã chạm:** " + (", ".join(f"[[wiki/projects/{p}|{p}]]" for p in projs[:20]) or "—"),
                "",
                "## Hoạt động gần đây",
                "",
            ]
            for r in rows[:15]:
                stamp = str(r["updated_at"] or "")[:16].replace("T", " ")
                lines.append(f"- `{stamp}` `[{r['source_type']}]` **{r['title']}** → [[wiki/projects/{r['project'] or 'general'}|{r['project'] or 'general'}]]")
            _write_wiki_if_changed(f"wiki/devices/{dev}.md", _format_frontmatter(meta) + "\n".join(lines).rstrip() + "\n")

        # 3. Agents wiki pages
        for eng, rows in sorted(by_agent.items()):
            projs = sorted({_slugify(str(r["project"] or "general"), fallback="general") for r in rows})
            devices = sorted({_slugify(str(r["source_machine"] or self._machine_id), fallback="local-host") for r in rows})
            counts = defaultdict(int)
            for r in rows:
                counts[str(r["source_type"])] += 1
            meta = {
                "title": f"Agent: {_engine_label(eng)}",
                "kind": "agents",
                "engine": eng,
                "tags": sorted(set(["agent", eng, *devices])),
                "updated_at": now,
            }
            lines = [
                f"# Agent: {_engine_label(eng)}",
                "",
                f"- **Mã engine:** `{eng}`",
                f"- **Thiết bị sử dụng:** " + (", ".join(f"[[wiki/devices/{d}|{d}]]" for d in devices) or "—"),
                f"- **Đóng góp tri thức:** {counts['fact']} facts · {counts['episode']} episodes · {counts['raw']} raw · {counts['note']} notes",
                f"- **Dự án:** " + (", ".join(f"[[wiki/projects/{p}|{p}]]" for p in projs[:20]) or "—"),
                "",
                "## Tri thức gần nhất",
                "",
            ]
            for r in rows[:15]:
                stamp = str(r["updated_at"] or "")[:16].replace("T", " ")
                lines.append(f"- `{stamp}` `[{r['source_type']}]` **{r['title']}** ([[wiki/projects/{r['project'] or 'general'}|{r['project'] or 'general'}]])")
            _write_wiki_if_changed(f"wiki/agents/{eng}.md", _format_frontmatter(meta) + "\n".join(lines).rstrip() + "\n")

        # 4. Reindex everything on disk & regenerate index.md
        idx_stats = self.reindex_disk()
        self._rebuild_index_md()
        self.reindex_disk()
        self._set_meta("last_compile_at", now)
        if pages_written > 0 or ingest_stats.get("added", 0) > 0:
            self._append_log(
                "compile",
                f"pages_written={pages_written}, local_ingested={ingest_stats.get('added', 0)}, total_files={idx_stats['total_files']}",
            )
            self._emit_flow(
                "compile_wiki",
                "Biên dịch Second Brain",
                f"{pages_written} trang · {len(by_project)} dự án · {len(by_device)} máy",
            )
        return {
            "ok": True,
            "pages_written": pages_written,
            "projects_count": len(by_project),
            "devices_count": len(by_device),
            "agents_count": len(by_agent),
            "ingest": ingest_stats,
            "index": idx_stats,
            "compiled_at": now,
        }

    def _rebuild_index_md(self) -> None:
        with self._lock:
            rows = self._conn.execute(
                "SELECT rel_path, kind, title, updated_at FROM notes ORDER BY kind, title"
            ).fetchall()
        grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for r in rows:
            if str(r["rel_path"]) in ("index.md", "log.md", "SCHEMA.md"):
                continue
            grouped[str(r["kind"])].append(r)

        lines = [
            "# HQ AI Studio — Second Brain Index",
            "",
            f"_Cập nhật: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} · Hub: `{self._machine_id}`_",
            "",
        ]
        section_order = [
            ("projects", "Dự án"),
            ("devices", "Thiết bị (Fleet)"),
            ("agents", "Agents"),
            ("runbooks", "Runbooks"),
            ("concepts", "Kiến thức / Concepts"),
            ("wiki", "Wiki khác"),
            ("raw", "Raw Captures (gần nhất)"),
        ]
        for key, heading in section_order:
            items = grouped.get(key) or []
            if not items:
                continue
            lines += [f"## {heading} ({len(items)})", ""]
            show = items[:50] if key == "raw" else items
            for r in show:
                lines.append(f"- [[{r['rel_path']}|{r['title']}]]")
            lines.append("")
        (self.root_dir / "index.md").write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    def push_delta(
        self,
        payload: dict[str, Any],
        *,
        auto_compile: bool = True,
        owner_user_id: str = "__master__",
    ) -> dict[str, Any]:
        """Idempotently accept JSON delta items pushed from a spoke Gateway or client."""
        clean_owner = (owner_user_id or "__master__").strip() or "__master__"
        raw_items = payload.get("items") or []
        if not isinstance(raw_items, list):
            raise ValueError("`items` phải là danh sách JSON.")
        default_machine = _slugify(str(payload.get("machine_id") or ""), fallback="remote-spoke")
        accepted = 0
        duplicates = 0
        redacted_total = 0

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            src_machine = _slugify(str(item.get("source_machine") or default_machine), fallback=default_machine)
            src_type = _slugify(str(item.get("source_type") or "raw"), fallback="raw", max_len=24)
            src_id = str(item.get("source_id") or "")
            engine = str(item.get("engine") or "studio")
            project = str(item.get("project") or "")
            cwd = str(item.get("workspace_cwd") or "")
            title = str(item.get("title") or "")
            content = str(item.get("content") or "")
            tags = item.get("tags") if isinstance(item.get("tags"), list) else []
            meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}

            if src_type == "note" and str(meta.get("rel_path") or "").startswith("wiki/"):
                rel_p = str(meta["rel_path"])
                try:
                    w_res = self.write_note(
                        rel_p,
                        content,
                        title=title,
                        tags=tags,
                        project=project,
                        engine=engine,
                        machine_id=src_machine,
                        enqueue_sync=True,
                        owner_user_id=clean_owner,
                    )
                    redacted_total += int(w_res.get("redacted_count") or 0)
                    accepted += 1
                    continue
                except ValueError:
                    duplicates += 1
                    continue

            if src_type == "raw":
                try:
                    c_res = self.capture_raw(
                        title or "Remote Capture",
                        content,
                        machine_id=src_machine,
                        engine=engine,
                        project=project,
                        workspace_cwd=cwd,
                        tags=tags,
                        source_id=src_id,
                        enqueue_sync=True,
                        owner_user_id=clean_owner,
                    )
                    redacted_total += int(c_res.get("redacted_count") or 0)
                    if c_res.get("duplicate"):
                        duplicates += 1
                    else:
                        accepted += 1
                    continue
                except ValueError:
                    duplicates += 1
                    continue

            with self._lock:
                changed, nred = self._upsert_sync_item_locked(
                    source_machine=src_machine,
                    source_type=src_type,
                    source_id=src_id,
                    engine=engine,
                    project=project,
                    workspace_cwd=cwd,
                    title=title,
                    content=content,
                    tags=tags,
                    metadata=meta,
                    created_at=str(item.get("created_at") or ""),
                    updated_at=str(item.get("updated_at") or ""),
                    owner_user_id=clean_owner,
                )
                redacted_total += nred
                if changed:
                    accepted += 1
                else:
                    duplicates += 1
                self._conn.commit()

        now = _utc_now()
        self._set_meta("last_push_at", now)
        self._set_meta(f"device_last_push:{default_machine}", now)

        compile_res: dict[str, Any] | None = None
        if auto_compile and accepted > 0:
            compile_res = self.compile_wiki(ingest_local_memory=False)
            self._append_log("sync.push", f"from `{default_machine}`: accepted={accepted}, dup={duplicates}, redacted={redacted_total}")
            self._emit_flow(
                "sync_push",
                f"Đồng bộ Second Brain ← {default_machine}",
                f"+{accepted} mục (dup={duplicates})",
            )

        return {
            "ok": True,
            "machine_id": default_machine,
            "accepted": accepted,
            "skipped_duplicate": duplicates,
            "redacted_count": redacted_total,
            "next_cursor": self.current_cursor(),
            "compiled": compile_res is not None,
        }

    def current_cursor(self) -> int:
        val = self._get_meta("next_seq", "0")
        try:
            return int(val)
        except ValueError:
            return 0

    def pull_delta(
        self,
        *,
        since_cursor: int = 0,
        machine_id: str = "",
        exclude_machine: str = "",
        owner_user_id: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        lim = max(1, min(1000, int(limit)))
        cursor = max(0, int(since_cursor))
        clauses = ["seq > ?"]
        params: list[Any] = [cursor]
        if owner_user_id.strip():
            clauses.append("owner_user_id = ?")
            params.append(owner_user_id.strip())
        if machine_id.strip():
            clauses.append("source_machine = ?")
            params.append(_slugify(machine_id, fallback="local-host"))
        if exclude_machine.strip():
            clauses.append("source_machine != ?")
            params.append(_slugify(exclude_machine, fallback="local-host"))
        sql = f"SELECT * FROM sync_items WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?"
        params.append(lim + 1)

        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()

        has_more = len(rows) > lim
        rows = rows[:lim]
        items: list[dict[str, Any]] = []
        next_cursor = cursor
        for r in rows:
            seq = int(r["seq"])
            if seq > next_cursor:
                next_cursor = seq
            items.append(
                {
                    "seq": seq,
                    "source_machine": str(r["source_machine"]),
                    "source_type": str(r["source_type"]),
                    "source_id": str(r["source_id"]),
                    "engine": str(r["engine"]),
                    "project": str(r["project"]),
                    "workspace_cwd": str(r["workspace_cwd"]),
                    "title": str(r["title"]),
                    "content": str(r["content"]),
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "metadata": json.loads(r["metadata_json"] or "{}"),
                    "content_hash": str(r["content_hash"]),
                    "created_at": str(r["created_at"]),
                    "updated_at": str(r["updated_at"]),
                }
            )
        return {
            "ok": True,
            "items": items,
            "since_cursor": cursor,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "hub_machine_id": self._machine_id,
        }

    def sync_with_hub_blocking(
        self,
        *,
        hub_url: str,
        hub_token: str,
        limit: int = 200,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        """Spoke helper: ingest local MemoryHub, push delta to Hub, pull shared delta back."""
        base = (hub_url or "").strip().rstrip("/")
        if not base:
            return {"ok": False, "error": "hub_url_empty"}
        if base.startswith("ws://"):
            base = "http://" + base[5:]
        elif base.startswith("wss://"):
            base = "https://" + base[6:]

        ingest = self.ingest_from_memory_hub()
        last_pushed = int(self._get_meta("spoke_pushed_cursor", "0") or 0)
        outgoing = self.pull_delta(
            since_cursor=last_pushed,
            machine_id=self._machine_id,
            limit=limit,
        )
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "AgentCommandSpoke/1.0",
        }
        if hub_token.strip():
            headers["Authorization"] = f"Bearer {hub_token.strip()}"

        pushed = 0
        if outgoing["items"]:
            req_push = urllib.request.Request(
                f"{base}/v1/second-brain/sync/push",
                data=json.dumps(
                    {"machine_id": self._machine_id, "items": outgoing["items"]},
                    ensure_ascii=False,
                ).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req_push, timeout=timeout) as resp:
                push_data = json.loads(resp.read().decode("utf-8"))
                if push_data.get("ok"):
                    pushed = int(push_data.get("accepted") or 0)
                    self._set_meta("spoke_pushed_cursor", str(outgoing["next_cursor"]))

        last_pulled = int(self._get_meta("spoke_pulled_cursor", "0") or 0)
        pull_qs = urllib.parse.urlencode(
            {
                "since_cursor": last_pulled,
                "exclude_machine": self._machine_id,
                "limit": limit,
            }
        )
        req_pull = urllib.request.Request(
            f"{base}/v1/second-brain/sync/pull?{pull_qs}",
            headers=headers,
            method="GET",
        )
        pulled = 0
        with urllib.request.urlopen(req_pull, timeout=timeout) as resp:
            pull_data = json.loads(resp.read().decode("utf-8"))
            items = pull_data.get("items") or []
            if items:
                res_in = self.push_delta(
                    {"machine_id": pull_data.get("hub_machine_id") or "hub", "items": items},
                    auto_compile=True,
                )
                pulled = int(res_in.get("accepted") or 0)
                self._set_meta("spoke_pulled_cursor", str(int(pull_data.get("next_cursor") or last_pulled)))
        self._set_meta("last_pull_at", _utc_now())
        return {
            "ok": True,
            "local_ingested": ingest.get("added", 0),
            "pushed": pushed,
            "pulled": pulled,
        }

    def lint(self) -> dict[str, Any]:
        """Inspect Second Brain health: orphan pages, broken [[wikilinks]], and empty/stub notes."""
        with self._lock:
            notes = self._conn.execute("SELECT rel_path, kind, title, body FROM notes").fetchall()
            links = self._conn.execute("SELECT source_path, target_raw, target_path FROM links").fetchall()

        inbound: dict[str, set[str]] = defaultdict(set)
        broken: list[dict[str, str]] = []
        for lr in links:
            src = str(lr["source_path"])
            tp = str(lr["target_path"] or "")
            if tp:
                if src != "index.md":
                    inbound[tp].add(src)
            else:
                broken.append({"source": src, "target": str(lr["target_raw"])})

        orphans: list[str] = []
        stubs: list[str] = []
        for n in notes:
            rp = str(n["rel_path"])
            if rp in ("index.md", "log.md", "SCHEMA.md"):
                continue
            body_clean = str(n["body"] or "").strip()
            if len(body_clean) < 30:
                stubs.append(rp)
            if str(n["kind"]) != "raw" and not inbound.get(rp):
                orphans.append(rp)

        now = _utc_now()
        self._set_meta("last_lint_at", now)
        return {
            "ok": True,
            "total_notes": len(notes),
            "total_links": len(links),
            "orphans": sorted(orphans),
            "broken_links": broken[:100],
            "stubs": sorted(stubs),
            "checked_at": now,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            note_counts = {
                str(r["kind"]): int(r["cnt"])
                for r in self._conn.execute(
                    "SELECT kind, COUNT(*) AS cnt FROM notes GROUP BY kind"
                ).fetchall()
            }
            link_count = int(self._conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
            broken_count = int(self._conn.execute("SELECT COUNT(*) FROM links WHERE target_path = ''").fetchone()[0])
            device_rows = self._conn.execute(
                """
                SELECT source_machine,
                       COUNT(*) AS items_count,
                       MAX(updated_at) AS last_updated_at,
                       GROUP_CONCAT(DISTINCT engine) AS engines
                FROM sync_items
                GROUP BY source_machine
                ORDER BY last_updated_at DESC
                """
            ).fetchall()
            agent_rows = self._conn.execute(
                """
                SELECT engine,
                       COUNT(*) AS items_count,
                       COUNT(DISTINCT source_machine) AS devices_count,
                       MAX(updated_at) AS last_updated_at
                FROM sync_items
                GROUP BY engine
                ORDER BY items_count DESC
                """
            ).fetchall()
            total_sync_items = int(self._conn.execute("SELECT COUNT(*) FROM sync_items").fetchone()[0])
            meta_rows = {
                str(r["key"]): str(r["value"])
                for r in self._conn.execute("SELECT key, value FROM sync_meta").fetchall()
            }

        return {
            "ok": True,
            "root_dir": str(self.root_dir),
            "machine_id": self._machine_id,
            "fts_enabled": self._fts_enabled,
            "total_notes": sum(note_counts.values()),
            "note_counts": note_counts,
            "total_links": link_count,
            "broken_links": broken_count,
            "total_sync_items": total_sync_items,
            "cursor": int(meta_rows.get("next_seq", "0") or 0),
            "last_compile_at": meta_rows.get("last_compile_at", ""),
            "last_push_at": meta_rows.get("last_push_at", ""),
            "last_pull_at": meta_rows.get("last_pull_at", ""),
            "last_lint_at": meta_rows.get("last_lint_at", ""),
            "devices": [
                {
                    "machine_id": str(r["source_machine"]),
                    "items_count": int(r["items_count"]),
                    "engines": [e for e in str(r["engines"] or "").split(",") if e],
                    "last_updated_at": str(r["last_updated_at"] or ""),
                    "last_push_at": meta_rows.get(f"device_last_push:{r['source_machine']}", ""),
                }
                for r in device_rows
            ],
            "agents": [
                {
                    "engine": str(r["engine"] or "studio"),
                    "label": _engine_label(str(r["engine"] or "studio")),
                    "items_count": int(r["items_count"]),
                    "devices_count": int(r["devices_count"]),
                    "last_updated_at": str(r["last_updated_at"] or ""),
                }
                for r in agent_rows
            ],
        }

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
                    "serverInfo": {"name": "hq-second-brain", "version": "1.0.0"},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _SECOND_BRAIN_MCP_TOOLS}}

        if method == "tools/call":
            tname = str(params.get("name") or "")
            args = params.get("arguments") or {}
            try:
                if tname == "brain_search":
                    res: Any = {
                        "ok": True,
                        "results": self.search(
                            str(args.get("query") or ""),
                            limit=int(args.get("limit") or 8),
                            scope=str(args.get("scope") or ""),
                        ),
                    }
                elif tname == "brain_read":
                    res = self.read_note(str(args.get("path") or ""))
                elif tname == "brain_capture_raw":
                    res = self.capture_raw(
                        str(args.get("title") or ""),
                        str(args.get("content") or ""),
                        machine_id=str(args.get("machine_id") or ""),
                        engine=str(args.get("engine") or "studio"),
                        project=str(args.get("project") or ""),
                        tags=args.get("tags") if isinstance(args.get("tags"), list) else None,
                    )
                elif tname == "brain_write_note":
                    res = self.write_note(
                        str(args.get("path") or ""),
                        str(args.get("content") or ""),
                        title=str(args.get("title") or ""),
                        tags=args.get("tags") if isinstance(args.get("tags"), list) else None,
                    )
                elif tname == "brain_links":
                    res = {"ok": True, **self.get_links(str(args.get("path") or ""))}
                elif tname == "brain_sync_status":
                    res = self.get_status()
                elif tname == "brain_lint":
                    res = self.lint()
                else:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tname}"},
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Unsupported method: {method}"},
        }

    def sync_mcp_to_all_agents(
        self,
        *,
        gateway_port: int,
        api_token: str = "",
        hermes_home: Path | None = None,
        dsh_home: Path | None = None,
        gemini_config_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Idempotently register `hq-second-brain` MCP across all 4 agents, preserving existing servers."""
        home = Path.home()
        url = f"http://127.0.0.1:{int(gateway_port)}/v1/mcp/second-brain"
        headers: dict[str, str] = {}
        if api_token.strip():
            headers["Authorization"] = f"Bearer {api_token.strip()}"
        results: dict[str, Any] = {}

        # 1. HQ Agent (`~/.agent-command/hq_agent.json`)
        hq_cfg_path = self._state_dir / "hq_agent.json"
        try:
            hq_cfg = json.loads(hq_cfg_path.read_text(encoding="utf-8")) if hq_cfg_path.is_file() else {}
            if not isinstance(hq_cfg, dict):
                hq_cfg = {}
            servers = hq_cfg.get("mcp_servers")
            if not isinstance(servers, list):
                servers = []
            entry = {
                "id": "hq-second-brain",
                "name": "HQ Second Brain (Cross-Agent · Multi-Device Wiki)",
                "transport": "http",
                "command": "",
                "args": [],
                "env": {},
                "url": url,
                "headers": headers,
                "oauth_token_url": "",
                "oauth_client_id": "",
                "oauth_client_secret": "",
                "enabled": True,
            }
            updated = False
            for idx, srv in enumerate(servers):
                if isinstance(srv, dict) and str(srv.get("id") or "") == "hq-second-brain":
                    servers[idx] = entry
                    updated = True
                    break
            if not updated:
                servers.append(entry)
            hq_cfg["mcp_servers"] = servers
            hq_cfg_path.parent.mkdir(parents=True, exist_ok=True)
            hq_cfg_path.write_text(json.dumps(hq_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            results["hq"] = {"ok": True, "path": str(hq_cfg_path)}
        except Exception as exc:
            results["hq"] = {"ok": False, "error": str(exc)}

        # 2. Hermes Agent (`~/.hermes/config.yaml`)
        h_home = Path(hermes_home) if hermes_home else (home / ".hermes")
        h_cfg_path = h_home / "config.yaml"
        try:
            if h_home.is_dir() or h_cfg_path.is_file():
                import yaml  # type: ignore[import-untyped]

                data = yaml.safe_load(h_cfg_path.read_text(encoding="utf-8")) if h_cfg_path.is_file() else {}
                if not isinstance(data, dict):
                    data = {}
                mcp_map = data.get("mcp_servers")
                if not isinstance(mcp_map, dict):
                    mcp_map = {}
                mcp_entry: dict[str, Any] = {"enabled": True, "url": url}
                if headers:
                    mcp_entry["headers"] = dict(headers)
                mcp_map["hq_second_brain"] = mcp_entry
                data["mcp_servers"] = mcp_map
                h_cfg_path.parent.mkdir(parents=True, exist_ok=True)
                h_cfg_path.write_text(
                    yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                    encoding="utf-8",
                )
                results["hermes"] = {"ok": True, "path": str(h_cfg_path)}
            else:
                results["hermes"] = {"ok": False, "skipped": "Hermes home not found"}
        except Exception as exc:
            results["hermes"] = {"ok": False, "error": str(exc)}

        # 3. Antigravity IDE (`~/.gemini/config/mcp_config.json` + isolated profiles)
        gem_root = Path(gemini_config_dir) if gemini_config_dir else (home / ".gemini" / "config")
        agy_targets: list[Path] = [gem_root / "mcp_config.json"]
        for prof_folder in ("antigravity-profiles", "antigravity_profiles"):
            proot = self._state_dir / prof_folder
            if proot.is_dir():
                for child in sorted(proot.iterdir()):
                    if child.is_dir() and (child / "home").is_dir():
                        agy_targets.append(child / "home" / ".gemini" / "config" / "mcp_config.json")
        agy_updated: list[str] = []
        agy_errors: list[str] = []
        for target in agy_targets:
            try:
                if target.is_file():
                    doc = json.loads(target.read_text(encoding="utf-8"))
                    if not isinstance(doc, dict):
                        doc = {}
                else:
                    doc = {"mcpServers": {}}
                srvs = doc.get("mcpServers")
                if not isinstance(srvs, dict):
                    srvs = {}
                agy_entry: dict[str, Any] = {"serverUrl": url}
                if headers:
                    agy_entry["headers"] = dict(headers)
                srvs["hq-second-brain"] = agy_entry
                doc["mcpServers"] = srvs
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                agy_updated.append(str(target))
            except Exception as exc:
                agy_errors.append(f"{target}: {exc}")
        results["antigravity"] = {
            "ok": bool(agy_updated) and not agy_errors,
            "updated": agy_updated,
            "errors": agy_errors,
        }

        # 4. DeepSeek Harness (`~/.dsh/profiles/acp/hq_second_brain_mcp.json`)
        d_home = Path(dsh_home) if dsh_home else (home / ".dsh")
        try:
            d_acp = d_home / "profiles" / "acp"
            d_acp.mkdir(parents=True, exist_ok=True)
            d_mcp_file = d_acp / "hq_second_brain_mcp.json"
            d_mcp_file.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "hq-second-brain": {
                                "url": url,
                                "headers": headers,
                                "tools": [t["name"] for t in _SECOND_BRAIN_MCP_TOOLS],
                            }
                        }
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            results["harness"] = {"ok": True, "path": str(d_mcp_file)}
        except Exception as exc:
            results["harness"] = {"ok": False, "error": str(exc)}

        return {"ok": True, "endpoint": url, "results": results}

    # ---------- Account-Scoped GitHub Second Brain Sync ----------

    @staticmethod
    def _normalize_github_repo(raw: str) -> str:
        s = (raw or "").strip()
        if not s:
            return ""
        if s.startswith(("https://", "http://", "ssh://", "git@", "file://")):
            return s
        p = Path(s).expanduser()
        if p.exists():
            return str(p.resolve())
        if re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", s):
            return f"https://github.com/{s}.git"
        return s

    def _ensure_github_gitignore(self) -> None:
        gi = self.root_dir / ".gitignore"
        required = [
            "second_brain.db",
            "second_brain.db-shm",
            "second_brain.db-wal",
            "*.db",
            "*.db-*",
            ".git_askpass*",
            ".DS_Store",
        ]
        existing = gi.read_text(encoding="utf-8", errors="ignore").splitlines() if gi.is_file() else []
        existing_set = {line.strip() for line in existing}
        added = [item for item in required if item not in existing_set]
        if added or not gi.is_file():
            merged = list(existing) + added
            gi.write_text("\n".join(merged).rstrip() + "\n", encoding="utf-8")

    def _run_git_cmd(
        self,
        args: list[str],
        *,
        token: str = "",
        timeout: float = 45.0,
    ) -> subprocess.CompletedProcess[str]:
        git_bin = shutil.which("git")
        if not git_bin:
            raise RuntimeError("Không tìm thấy lệnh `git` trên máy này.")

        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        askpass_path: Path | None = None
        try:
            clean_tok = (token or "").strip()
            if clean_tok:
                suffix = ".cmd" if sys.platform == "win32" else ".sh"
                fd, tmp_name = tempfile.mkstemp(prefix="hq_sb_askpass_", suffix=suffix)
                os.close(fd)
                askpass_path = Path(tmp_name)
                if sys.platform == "win32":
                    askpass_path.write_text(
                        "@echo off\r\n"
                        "echo %* | findstr /I \"Username\" >nul && (echo x-access-token) || (echo %HQ_SB_GIT_TOKEN%)\r\n",
                        encoding="utf-8",
                    )
                else:
                    askpass_path.write_text(
                        "#!/bin/sh\n"
                        "case \"$1\" in\n"
                        "  *Username*|*username*) echo 'x-access-token' ;;\n"
                        "  *) printf '%s\\n' \"$HQ_SB_GIT_TOKEN\" ;;\n"
                        "esac\n",
                        encoding="utf-8",
                    )
                    os.chmod(askpass_path, 0o700)
                env["GIT_ASKPASS"] = str(askpass_path)
                env["HQ_SB_GIT_TOKEN"] = clean_tok

            kwargs: dict[str, Any] = {
                "cwd": str(self.root_dir),
                "env": env,
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": timeout,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = 0x08000000
            return subprocess.run([git_bin, *args], **kwargs)
        finally:
            if askpass_path is not None:
                try:
                    askpass_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def reindex_from_disk(self) -> int:
        """Scan all Markdown files in `wiki/` and `raw/` and refresh the local SQLite FTS5 index."""
        indexed = 0
        with self._lock:
            for root_dir in (self.wiki_dir, self.raw_dir):
                if not root_dir.is_dir():
                    continue
                for md_file in sorted(root_dir.rglob("*.md")):
                    if not md_file.is_file():
                        continue
                    rel = md_file.relative_to(self.root_dir).as_posix()
                    if self._index_file_locked(rel, md_file, bump_seq=False):
                        indexed += 1
            for top_name in ("SCHEMA.md", "index.md", "log.md"):
                top_file = self.root_dir / top_name
                if top_file.is_file():
                    self._index_file_locked(top_name, top_file, bump_seq=False)
            self._conn.commit()
        return indexed

    def get_github_status(self) -> dict[str, Any]:
        git_bin = shutil.which("git")
        git_dir = self.root_dir / ".git"
        remote_url = ""
        branch = ""
        dirty_count = 0
        if git_bin and git_dir.is_dir():
            r_url = self._run_git_cmd(["remote", "get-url", "origin"])
            if r_url.returncode == 0:
                remote_url = r_url.stdout.strip()
            r_br = self._run_git_cmd(["rev-parse", "--abbrev-ref", "HEAD"])
            if r_br.returncode == 0:
                branch = r_br.stdout.strip()
            r_st = self._run_git_cmd(["status", "--porcelain"])
            if r_st.returncode == 0:
                dirty_count = len([ln for ln in r_st.stdout.splitlines() if ln.strip()])
        return {
            "git_available": bool(git_bin),
            "initialized": git_dir.is_dir(),
            "remote_url": remote_url,
            "branch": branch,
            "dirty_files": dirty_count,
            "last_sync_at": self._get_meta("last_github_sync_at", ""),
            "last_sync_status": self._get_meta("last_github_sync_status", ""),
            "last_sync_error": self._get_meta("last_github_sync_error", ""),
        }

    def sync_github(
        self,
        *,
        repo: str,
        branch: str = "main",
        token: str = "",
        mode: str = "sync",
        actor: str = "system",
    ) -> dict[str, Any]:
        """Synchronize the account's Second Brain Markdown vault with a shared GitHub repository."""
        remote_url = self._normalize_github_repo(repo)
        if not remote_url:
            raise ValueError("Chưa cấu hình GitHub repository cho Second Brain.")
        clean_branch = (branch or "main").strip() or "main"
        clean_mode = (mode or "sync").strip().lower()
        if clean_mode not in ("sync", "push", "pull"):
            raise ValueError("Chế độ đồng bộ phải là 'sync', 'push' hoặc 'pull'.")

        self._ensure_github_gitignore()
        if clean_mode in ("sync", "push"):
            self.compile_wiki(ingest_local_memory=True)

        if not (self.root_dir / ".git").is_dir():
            init_res = self._run_git_cmd(["init", "-b", clean_branch])
            if init_res.returncode != 0:
                init_fb = self._run_git_cmd(["init"])
                if init_fb.returncode != 0:
                    raise RuntimeError(init_fb.stderr.strip() or "Không thể khởi tạo git cho Second Brain.")
                self._run_git_cmd(["checkout", "-B", clean_branch])

        self._run_git_cmd(["config", "user.name", f"HQ AI Studio ({self._machine_id})"])
        self._run_git_cmd(["config", "user.email", "second-brain@hq-ai-studio.local"])

        cur_remote = self._run_git_cmd(["remote", "get-url", "origin"])
        if cur_remote.returncode != 0:
            self._run_git_cmd(["remote", "add", "origin", remote_url])
        elif cur_remote.stdout.strip() != remote_url:
            self._run_git_cmd(["remote", "set-url", "origin", remote_url])

        cur_head = self._run_git_cmd(["rev-parse", "--abbrev-ref", "HEAD"])
        if cur_head.returncode == 0 and cur_head.stdout.strip() != clean_branch:
            self._run_git_cmd(["checkout", "-B", clean_branch])

        pulled = False
        pushed = False
        reindexed = 0

        try:
            if clean_mode in ("sync", "pull"):
                fetch_res = self._run_git_cmd(["fetch", "origin", clean_branch], token=token, timeout=60.0)
                remote_exists = (
                    fetch_res.returncode == 0
                    and self._run_git_cmd(["rev-parse", "--verify", f"origin/{clean_branch}"]).returncode == 0
                )
                if remote_exists:
                    # Commit any local vault changes cleanly before rebasing/merging
                    self._run_git_cmd(["add", "-A"])
                    st_pre = self._run_git_cmd(["status", "--porcelain"])
                    if st_pre.returncode == 0 and st_pre.stdout.strip():
                        self._run_git_cmd(
                            ["commit", "-m", f"second-brain: local snapshot ({self._machine_id})"]
                        )
                    pull_res = self._run_git_cmd(
                        ["pull", "--rebase", "--autostash", "origin", clean_branch],
                        token=token,
                        timeout=60.0,
                    )
                    if pull_res.returncode != 0:
                        self._run_git_cmd(["rebase", "--abort"])
                        merge_res = self._run_git_cmd(
                            ["merge", "--no-edit", "--allow-unrelated-histories", "-X", "theirs", f"origin/{clean_branch}"]
                        )
                        if merge_res.returncode != 0:
                            raise RuntimeError(
                                redact_secrets(pull_res.stderr.strip() or merge_res.stderr.strip() or "Lỗi pull từ GitHub")[0]
                            )
                    pulled = True
                    reindexed = self.reindex_from_disk()
                    self.compile_wiki(ingest_local_memory=False)

            if clean_mode in ("sync", "push"):
                self._run_git_cmd(["add", "-A"])
                st = self._run_git_cmd(["status", "--porcelain"])
                if st.returncode == 0 and st.stdout.strip():
                    msg = f"second-brain: sync from {self._machine_id} ({actor or 'user'})"
                    c_res = self._run_git_cmd(["commit", "-m", msg])
                    if c_res.returncode != 0:
                        raise RuntimeError(redact_secrets(c_res.stderr.strip() or c_res.stdout.strip())[0])
                has_commits = self._run_git_cmd(["rev-parse", "--verify", "HEAD"]).returncode == 0
                if has_commits:
                    p_res = self._run_git_cmd(
                        ["push", "-u", "origin", clean_branch],
                        token=token,
                        timeout=60.0,
                    )
                    if p_res.returncode != 0:
                        raise RuntimeError(redact_secrets(p_res.stderr.strip() or p_res.stdout.strip())[0])
                    pushed = True

            now = _utc_now()
            self._set_meta("last_github_sync_at", now)
            self._set_meta("last_github_sync_status", "ok")
            self._set_meta("last_github_sync_error", "")
            return {
                "ok": True,
                "mode": clean_mode,
                "repo": remote_url,
                "branch": clean_branch,
                "pulled": pulled,
                "pushed": pushed,
                "reindexed": reindexed,
                "synced_at": now,
            }
        except Exception as exc:
            err = redact_secrets(str(exc))[0][:400]
            self._set_meta("last_github_sync_at", _utc_now())
            self._set_meta("last_github_sync_status", "error")
            self._set_meta("last_github_sync_error", err)
            raise RuntimeError(err) from exc
