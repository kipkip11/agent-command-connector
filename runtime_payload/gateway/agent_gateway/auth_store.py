from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
_PBKDF2_ITERS = 260_000
_SESSION_TTL_DAYS = 90


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERS)
    return f"pbkdf2_sha256${_PBKDF2_ITERS}${salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, iters_str, salt_hex, dk_hex = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iters = int(iters_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class AuthPrincipal:
    kind: str  # "master" | "user"
    user_id: str
    username: str
    display_name: str
    role: str  # "admin" | "user"
    session_token_hash: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "is_admin": self.is_admin,
        }


class _RateLimiter:
    def __init__(self, max_attempts: int = 8, window_seconds: int = 600) -> None:
        self._max_attempts = max_attempts
        self._window = window_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = defaultdict(list)

    def check(self, key: str) -> int:
        now = time.time()
        cutoff = now - self._window
        with self._lock:
            recent = [ts for ts in self._failures.get(key, []) if ts > cutoff]
            if recent:
                self._failures[key] = recent
            else:
                self._failures.pop(key, None)
            if len(recent) >= self._max_attempts:
                return max(1, int(self._window - (now - recent[0])))
            return 0

    def record_failure(self, key: str) -> None:
        now = time.time()
        cutoff = now - self._window
        with self._lock:
            recent = [ts for ts in self._failures.get(key, []) if ts > cutoff]
            recent.append(now)
            self._failures[key] = recent

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class UserAuthStore:
    """SQLite-backed multi-user auth, per-user device enrollment, and cross-device sync."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._rate_limiter = _RateLimiter()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        try:
            os.chmod(self._db_path, 0o600)
        except OSError:
            pass

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS auth_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    preferences_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    device_name TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT 'unknown',
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_user_sessions_user
                    ON user_sessions(user_id, revoked);

                CREATE TABLE IF NOT EXISTS devices (
                    machine_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    original_name TEXT NOT NULL DEFAULT '',
                    os TEXT NOT NULL DEFAULT '',
                    hostname TEXT NOT NULL DEFAULT '',
                    arch TEXT NOT NULL DEFAULT '',
                    device_token_hash TEXT NOT NULL UNIQUE,
                    device_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    FOREIGN KEY (owner_user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_devices_owner
                    ON devices(owner_user_id);
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO auth_settings(key, value) VALUES ('allow_self_register', 'true')"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Auth Settings ----------

    def get_allow_self_register(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM auth_settings WHERE key = 'allow_self_register'"
            ).fetchone()
            if row is None:
                return True
            return str(row["value"]).strip().lower() in ("1", "true", "yes", "on")

    def set_allow_self_register(self, enabled: bool) -> bool:
        with self._lock:
            self._conn.execute(
                "INSERT INTO auth_settings(key, value) VALUES ('allow_self_register', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("true" if enabled else "false",),
            )
            self._conn.commit()
        return enabled

    def count_users(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return int(row["cnt"]) if row else 0

    # ---------- User Management ----------

    @staticmethod
    def _normalize_username(username: str) -> str:
        norm = username.strip().lower()
        if not _USERNAME_RE.match(norm):
            raise AuthError(
                "Tên đăng nhập phải dài 3–32 ký tự, chỉ gồm chữ thường, số, dấu '.', '_' hoặc '-'.",
                status_code=400,
            )
        return norm

    @staticmethod
    def _validate_password(password: str) -> str:
        if len(password) < 6:
            raise AuthError("Mật khẩu phải có ít nhất 6 ký tự.", status_code=400)
        if len(password) > 128:
            raise AuthError("Mật khẩu không được vượt quá 128 ký tự.", status_code=400)
        return password

    @staticmethod
    def _row_to_user_dict(row: sqlite3.Row) -> dict[str, Any]:
        prefs: dict[str, Any] = {}
        try:
            parsed = json.loads(row["preferences_json"] or "{}")
            if isinstance(parsed, dict):
                prefs = parsed
        except Exception:
            prefs = {}
        return {
            "user_id": row["user_id"],
            "username": row["username"],
            "display_name": row["display_name"] or row["username"],
            "role": row["role"],
            "is_admin": row["role"] == "admin",
            "is_active": bool(row["is_active"]),
            "preferences": prefs,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_user(
        self,
        *,
        username: str,
        password: str,
        display_name: str = "",
        role: str | None = None,
        is_self_register: bool = False,
    ) -> dict[str, Any]:
        norm_user = self._normalize_username(username)
        self._validate_password(password)
        now = _utc_now_iso()
        pwd_hash = _hash_password(password)
        clean_display = display_name.strip()[:80] or norm_user

        with self._lock:
            count_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            existing_count = int(count_row["cnt"]) if count_row else 0

            if is_self_register and existing_count > 0:
                allow_row = self._conn.execute(
                    "SELECT value FROM auth_settings WHERE key = 'allow_self_register'"
                ).fetchone()
                allowed = True if allow_row is None else str(allow_row["value"]).lower() in ("1", "true", "yes", "on")
                if not allowed:
                    raise AuthError(
                        "Quản trị viên đã tắt tính năng tự đăng ký. Hãy liên hệ Admin để tạo tài khoản.",
                        status_code=403,
                    )

            # First user automatically becomes admin so initial setup is seamless
            final_role = "admin" if existing_count == 0 else (
                "admin" if (role == "admin" and not is_self_register) else "user"
            )
            user_id = f"u_{secrets.token_hex(8)}"
            try:
                self._conn.execute(
                    """
                    INSERT INTO users (
                        user_id, username, display_name, password_hash, role,
                        is_active, preferences_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 1, '{}', ?, ?)
                    """,
                    (user_id, norm_user, clean_display, pwd_hash, final_role, now, now),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise AuthError(f"Tên đăng nhập '{norm_user}' đã tồn tại.", status_code=409) from exc

            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            assert row is not None
            return self._row_to_user_dict(row)

    def authenticate(self, *, username: str, password: str, rate_key: str = "") -> dict[str, Any]:
        norm_user = username.strip().lower()
        rk = f"{rate_key}:{norm_user}" if rate_key else norm_user
        retry_after = self._rate_limiter.check(rk)
        if retry_after > 0:
            raise AuthError(
                f"Đăng nhập sai quá nhiều lần. Vui lòng thử lại sau {retry_after} giây.",
                status_code=429,
            )

        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ?",
                (norm_user,),
            ).fetchone()

        if row is None or not _verify_password(password, row["password_hash"]):
            self._rate_limiter.record_failure(rk)
            raise AuthError("Sai tên đăng nhập hoặc mật khẩu.", status_code=401)

        if not bool(row["is_active"]):
            raise AuthError("Tài khoản này đã bị khóa bởi quản trị viên.", status_code=403)

        self._rate_limiter.clear(rk)
        return self._row_to_user_dict(row)

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def list_users_with_device_counts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT u.*, COUNT(d.machine_id) AS device_count
                FROM users u
                LEFT JOIN devices d ON d.owner_user_id = u.user_id
                GROUP BY u.user_id
                ORDER BY CASE WHEN u.role = 'admin' THEN 0 ELSE 1 END, u.created_at ASC
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                item = self._row_to_user_dict(r)
                item["device_count"] = int(r["device_count"] or 0)
                item.pop("preferences", None)
                out.append(item)
            return out

    def update_user(
        self,
        user_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
        new_password: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                raise AuthError("Không tìm thấy người dùng.", status_code=404)

            next_display = row["display_name"]
            if display_name is not None and display_name.strip():
                next_display = display_name.strip()[:80]

            next_role = row["role"]
            if role is not None:
                r_clean = role.strip().lower()
                if r_clean not in ("admin", "user"):
                    raise AuthError("Role phải là 'admin' hoặc 'user'.", status_code=400)
                next_role = r_clean

            next_active = int(row["is_active"])
            if is_active is not None:
                next_active = 1 if is_active else 0

            # Prevent locking/demoting the last active admin
            if row["role"] == "admin" and (next_role != "admin" or next_active == 0):
                other_admins = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND is_active = 1 AND user_id != ?",
                    (user_id,),
                ).fetchone()
                if not other_admins or int(other_admins["cnt"]) == 0:
                    raise AuthError(
                        "Không thể khóa hoặc hạ quyền quản trị viên duy nhất.",
                        status_code=400,
                    )

            next_pwd_hash = row["password_hash"]
            revoke_sessions = next_active == 0
            if new_password is not None and new_password != "":
                self._validate_password(new_password)
                next_pwd_hash = _hash_password(new_password)
                revoke_sessions = True

            self._conn.execute(
                """
                UPDATE users
                SET display_name = ?, role = ?, is_active = ?, password_hash = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (next_display, next_role, next_active, next_pwd_hash, now, user_id),
            )
            if revoke_sessions:
                self._conn.execute(
                    "UPDATE user_sessions SET revoked = 1 WHERE user_id = ?",
                    (user_id,),
                )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            assert updated is not None
            return self._row_to_user_dict(updated)

    def delete_user(self, user_id: str) -> list[str]:
        """Deletes a user (and cascade-deletes sessions/devices). Returns revoked machine_ids."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                raise AuthError("Không tìm thấy người dùng.", status_code=404)
            if row["role"] == "admin":
                other_admins = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND is_active = 1 AND user_id != ?",
                    (user_id,),
                ).fetchone()
                if not other_admins or int(other_admins["cnt"]) == 0:
                    raise AuthError("Không thể xóa quản trị viên duy nhất.", status_code=400)
            dev_rows = self._conn.execute(
                "SELECT machine_id FROM devices WHERE owner_user_id = ?",
                (user_id,),
            ).fetchall()
            machine_ids = [str(r["machine_id"]) for r in dev_rows]
            self._conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
            self._conn.commit()
            return machine_ids

    def change_password(
        self,
        *,
        user_id: str,
        current_password: str,
        new_password: str,
        keep_token_hash: str | None = None,
    ) -> None:
        self._validate_password(new_password)
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                raise AuthError("Không tìm thấy tài khoản.", status_code=404)
            if not _verify_password(current_password, row["password_hash"]):
                raise AuthError("Mật khẩu hiện tại không đúng.", status_code=401)
            new_hash = _hash_password(new_password)
            self._conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE user_id = ?",
                (new_hash, now, user_id),
            )
            if keep_token_hash:
                self._conn.execute(
                    "UPDATE user_sessions SET revoked = 1 WHERE user_id = ? AND token_hash != ?",
                    (user_id, keep_token_hash),
                )
            else:
                self._conn.execute(
                    "UPDATE user_sessions SET revoked = 1 WHERE user_id = ?",
                    (user_id,),
                )
            self._conn.commit()

    # ---------- User Sessions ----------

    def create_session(
        self,
        *,
        user_id: str,
        device_name: str = "",
        platform: str = "desktop",
    ) -> tuple[str, str]:
        raw_token = f"usr_{secrets.token_urlsafe(32)}"
        token_hash = _sha256_hex(raw_token)
        now = _utc_now()
        expires = now + timedelta(days=_SESSION_TTL_DAYS)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO user_sessions (
                    token_hash, user_id, device_name, platform,
                    created_at, last_seen_at, expires_at, revoked
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    token_hash,
                    user_id,
                    device_name.strip()[:80],
                    platform.strip()[:32] or "desktop",
                    now.isoformat(),
                    now.isoformat(),
                    expires.isoformat(),
                ),
            )
            self._conn.commit()
        return raw_token, expires.isoformat()

    def resolve_session(self, raw_token: str) -> AuthPrincipal | None:
        tok = raw_token.strip()
        if not tok.startswith("usr_"):
            return None
        th = _sha256_hex(tok)
        now_iso = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT s.token_hash, s.expires_at, s.revoked,
                       u.user_id, u.username, u.display_name, u.role, u.is_active
                FROM user_sessions s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.token_hash = ?
                """,
                (th,),
            ).fetchone()
            if row is None or int(row["revoked"]) != 0 or int(row["is_active"]) == 0:
                return None
            try:
                exp = datetime.fromisoformat(str(row["expires_at"]))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp < _utc_now():
                    return None
            except Exception:
                return None
            self._conn.execute(
                "UPDATE user_sessions SET last_seen_at = ? WHERE token_hash = ?",
                (now_iso, th),
            )
            self._conn.commit()
            return AuthPrincipal(
                kind="user",
                user_id=str(row["user_id"]),
                username=str(row["username"]),
                display_name=str(row["display_name"] or row["username"]),
                role=str(row["role"]),
                session_token_hash=th,
            )

    def revoke_session(self, raw_token: str) -> None:
        tok = raw_token.strip()
        if not tok:
            return
        th = _sha256_hex(tok)
        with self._lock:
            self._conn.execute(
                "UPDATE user_sessions SET revoked = 1 WHERE token_hash = ?",
                (th,),
            )
            self._conn.commit()

    # ---------- Cross-Device User Sync Profile ----------

    def get_sync_profile(self, user_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT preferences_json, updated_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                return {"preferences": {}, "updated_at": _utc_now_iso()}
            try:
                prefs = json.loads(row["preferences_json"] or "{}")
                if not isinstance(prefs, dict):
                    prefs = {}
            except Exception:
                prefs = {}
            return {
                "preferences": self._mask_public_preferences(prefs),
                "updated_at": row["updated_at"],
            }

    @staticmethod
    def _mask_token_preview(raw: str) -> str:
        s = (raw or "").strip()
        if not s:
            return ""
        if len(s) <= 8:
            return "•" * len(s)
        return f"{s[:4]}••••{s[-4:]}"

    @classmethod
    def _mask_public_preferences(cls, prefs: dict[str, Any]) -> dict[str, Any]:
        out = dict(prefs)
        raw_tok = str(out.pop("second_brain_github_token", "") or "").strip()
        if raw_tok:
            out["second_brain_github_has_token"] = True
            out["second_brain_github_token_masked"] = cls._mask_token_preview(raw_tok)
        return out

    def get_second_brain_github_config(
        self,
        user_id: str,
        *,
        include_token: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT preferences_json FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            prefs: dict[str, Any] = {}
            if row is not None:
                try:
                    parsed = json.loads(row["preferences_json"] or "{}")
                    if isinstance(parsed, dict):
                        prefs = parsed
                except Exception:
                    prefs = {}
        raw_tok = str(prefs.get("second_brain_github_token") or "").strip()
        cfg = {
            "repo": str(prefs.get("second_brain_github_repo") or "").strip(),
            "branch": str(prefs.get("second_brain_github_branch") or "main").strip() or "main",
            "auto_sync": bool(prefs.get("second_brain_github_auto_sync", False)),
            "has_token": bool(raw_tok),
            "token_masked": self._mask_token_preview(raw_tok),
        }
        if include_token:
            cfg["token"] = raw_tok
        return cfg

    def set_second_brain_github_config(
        self,
        user_id: str,
        *,
        repo: str | None = None,
        branch: str | None = None,
        token: str | None = None,
        auto_sync: bool | None = None,
        clear_token: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT preferences_json FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                raise AuthError("Không tìm thấy người dùng.", status_code=404)
            try:
                current = json.loads(row["preferences_json"] or "{}")
                if not isinstance(current, dict):
                    current = {}
            except Exception:
                current = {}
            if repo is not None:
                current["second_brain_github_repo"] = repo.strip()
            if branch is not None:
                current["second_brain_github_branch"] = branch.strip() or "main"
            if clear_token:
                current.pop("second_brain_github_token", None)
            elif token is not None and token.strip():
                current["second_brain_github_token"] = token.strip()
            if auto_sync is not None:
                current["second_brain_github_auto_sync"] = bool(auto_sync)
            self._conn.execute(
                "UPDATE users SET preferences_json = ?, updated_at = ? WHERE user_id = ?",
                (json.dumps(current, ensure_ascii=False), now, user_id),
            )
            self._conn.commit()
        return self.get_second_brain_github_config(user_id, include_token=False)

    def update_sync_profile(self, user_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        allowed_keys = {
            "active_machine_id",
            "active_session_id",
            "selected_engine",
            "tts_voice_id",
            "approval_mode",
            "theme_mode",
            "send_on_enter",
            "host_aliases",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed_keys}
        with self._lock:
            row = self._conn.execute(
                "SELECT preferences_json FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                raise AuthError("Không tìm thấy người dùng.", status_code=404)
            try:
                current = json.loads(row["preferences_json"] or "{}")
                if not isinstance(current, dict):
                    current = {}
            except Exception:
                current = {}
            # Merge host_aliases dict rather than clobbering unrelated keys
            if isinstance(filtered.get("host_aliases"), dict) and isinstance(current.get("host_aliases"), dict):
                merged_aliases = dict(current["host_aliases"])
                for ak, av in filtered["host_aliases"].items():
                    key_s = str(ak).strip()
                    val_s = str(av or "").strip()
                    if key_s:
                        if val_s:
                            merged_aliases[key_s] = val_s[:80]
                        else:
                            merged_aliases.pop(key_s, None)
                filtered["host_aliases"] = merged_aliases
            current.update(filtered)
            self._conn.execute(
                "UPDATE users SET preferences_json = ?, updated_at = ? WHERE user_id = ?",
                (json.dumps(current, ensure_ascii=False), now, user_id),
            )
            self._conn.commit()
            return {"preferences": self._mask_public_preferences(current), "updated_at": now}

    # ---------- Per-User Device Enrollment ----------

    def enroll_device(
        self,
        *,
        owner_user_id: str,
        machine_id: str,
        display_name: str,
        os_label: str = "",
        hostname: str = "",
        arch: str = "",
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        raw_mid = re.sub(r"[^a-zA-Z0-9._-]+", "-", machine_id.strip().lower()).strip("-")
        if not raw_mid:
            raw_mid = f"dev-{secrets.token_hex(4)}"

        clean_name = display_name.strip()[:80] or hostname.strip()[:80] or raw_mid
        device_token = f"dev_{secrets.token_urlsafe(32)}"
        token_hash = _sha256_hex(device_token)

        with self._lock:
            owner_row = self._conn.execute(
                "SELECT user_id, username, display_name FROM users WHERE user_id = ?",
                (owner_user_id,),
            ).fetchone()
            if owner_row is None:
                raise AuthError("Tài khoản sở hữu không tồn tại.", status_code=404)

            final_mid = raw_mid
            existing = self._conn.execute(
                "SELECT machine_id, owner_user_id FROM devices WHERE machine_id = ?",
                (final_mid,),
            ).fetchone()
            if existing is not None and str(existing["owner_user_id"]) != owner_user_id:
                # Re-installing on another user's account gets a distinct machine_id so no hijacking occurs
                final_mid = f"{raw_mid[:40]}-{secrets.token_hex(3)}"

            self._conn.execute(
                """
                INSERT INTO devices (
                    machine_id, owner_user_id, display_name, original_name,
                    os, hostname, arch, device_token_hash, device_token,
                    created_at, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(machine_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    original_name = excluded.original_name,
                    os = excluded.os,
                    hostname = excluded.hostname,
                    arch = excluded.arch,
                    device_token_hash = excluded.device_token_hash,
                    device_token = excluded.device_token,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    final_mid,
                    owner_user_id,
                    clean_name,
                    clean_name,
                    os_label.strip()[:40],
                    hostname.strip()[:80],
                    arch.strip()[:32],
                    token_hash,
                    device_token,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return {
                "machine_id": final_mid,
                "owner_user_id": owner_user_id,
                "owner_username": str(owner_row["username"]),
                "display_name": clean_name,
                "os": os_label.strip(),
                "hostname": hostname.strip(),
                "arch": arch.strip(),
                "device_token": device_token,
                "relay_path": f"/relay/m/{final_mid}",
            }

    def resolve_device_token(self, raw_token: str) -> dict[str, Any] | None:
        tok = raw_token.strip()
        if not tok.startswith("dev_"):
            return None
        th = _sha256_hex(tok)
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT d.*, u.username AS owner_username, u.is_active AS owner_active
                FROM devices d
                JOIN users u ON u.user_id = d.owner_user_id
                WHERE d.device_token_hash = ?
                """,
                (th,),
            ).fetchone()
            if row is None or int(row["owner_active"]) == 0:
                return None
            self._conn.execute(
                "UPDATE devices SET last_seen_at = ? WHERE machine_id = ?",
                (now, row["machine_id"]),
            )
            self._conn.commit()
            return dict(row)

    def get_device(self, machine_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT d.*, u.username AS owner_username
                FROM devices d
                JOIN users u ON u.user_id = d.owner_user_id
                WHERE d.machine_id = ?
                """,
                (machine_id.strip(),),
            ).fetchone()
            return dict(row) if row else None

    def list_devices(self, *, owner_user_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if owner_user_id:
                rows = self._conn.execute(
                    """
                    SELECT d.machine_id, d.owner_user_id, u.username AS owner_username,
                           d.display_name, d.original_name, d.os, d.hostname, d.arch,
                           d.created_at, d.last_seen_at
                    FROM devices d
                    JOIN users u ON u.user_id = d.owner_user_id
                    WHERE d.owner_user_id = ?
                    ORDER BY d.last_seen_at DESC
                    """,
                    (owner_user_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT d.machine_id, d.owner_user_id, u.username AS owner_username,
                           d.display_name, d.original_name, d.os, d.hostname, d.arch,
                           d.created_at, d.last_seen_at
                    FROM devices d
                    JOIN users u ON u.user_id = d.owner_user_id
                    ORDER BY d.last_seen_at DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def update_device_name(self, machine_id: str, name: str) -> None:
        cleaned = name.strip()[:80]
        with self._lock:
            if cleaned:
                self._conn.execute(
                    "UPDATE devices SET display_name = ? WHERE machine_id = ?",
                    (cleaned, machine_id.strip()),
                )
            else:
                self._conn.execute(
                    "UPDATE devices SET display_name = original_name WHERE machine_id = ?",
                    (machine_id.strip(),),
                )
            self._conn.commit()

    def delete_device(self, machine_id: str, *, caller: AuthPrincipal) -> bool:
        mid = machine_id.strip()
        with self._lock:
            row = self._conn.execute(
                "SELECT machine_id, owner_user_id FROM devices WHERE machine_id = ?",
                (mid,),
            ).fetchone()
            if row is None:
                return False
            if not caller.is_admin and str(row["owner_user_id"]) != caller.user_id:
                raise AuthError("Bạn không có quyền gỡ thiết bị này.", status_code=403)
            self._conn.execute("DELETE FROM devices WHERE machine_id = ?", (mid,))
            self._conn.commit()
            return True

    def can_access_machine(
        self,
        principal: AuthPrincipal,
        machine_id: str,
        *,
        live_owner_user_id: str | None = None,
    ) -> bool:
        if principal.is_admin:
            return True
        if live_owner_user_id is not None:
            return live_owner_user_id == principal.user_id
        dev = self.get_device(machine_id)
        if dev is None:
            return False
        return str(dev.get("owner_user_id") or "") == principal.user_id
