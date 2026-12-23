from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import _find_agy_binary, load_gateway_settings, save_gateway_settings

logger = logging.getLogger("agent_gateway.antigravity_profiles")

DEFAULT_PROFILE_ID = "default"
DEFAULT_PROFILE_NAME = "Mặc định (IDE / CLI)"

_AUTH_URL_RE = re.compile(r"https://accounts\.google\.com/[^\s\"'<>]+")
_AUTH_URL_TERMINATED_RE = re.compile(r"(https://accounts\.google\.com/[^\s\"'<>]+)(?=[\s\"'<>])")
_ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
_EMAIL_SIMPLE_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_WIN_CREATE_NO_WINDOW = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
)


def _decode_jwt_email(token: str) -> str:
    parts = token.split(".")
    if len(parts) < 2:
        return ""
    payload_b64 = parts[1]
    pad = "=" * ((4 - len(payload_b64) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + pad)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        if isinstance(data, dict):
            em = str(data.get("email") or "").strip()
            if _EMAIL_SIMPLE_RE.match(em):
                return em
    except Exception:
        pass
    return ""


def extract_email_from_gemini_dir(gem_dir: Path) -> str:
    """Fast local extraction of Google email from saved ACP/CLI OAuth token JSONs."""
    if not gem_dir.is_dir():
        return ""
    candidates: list[Path] = [
        gem_dir / "antigravity-acp" / "acp_token.json",
        gem_dir / "antigravity-cli" / "oauth_creds.json",
        gem_dir / "antigravity-cli" / "credentials.json",
        gem_dir / "oauth_creds.json",
    ]
    for sub_name in ("antigravity-acp", "antigravity-cli"):
        sub = gem_dir / sub_name
        if sub.is_dir():
            with suppress(OSError):
                for p in list(sub.glob("*token*.json")) + list(sub.glob("*cred*.json")):
                    if p not in candidates:
                        candidates.append(p)
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        for k in ("email", "account_email", "user_email"):
            val = str(data.get(k) or "").strip()
            if _EMAIL_SIMPLE_RE.match(val):
                return val
        for k in ("id_token", "idToken"):
            tok = str(data.get(k) or "").strip()
            if tok:
                em = _decode_jwt_email(tok)
                if em:
                    return em
    return ""

_STRIPPED_ENV_KEYS = frozenset(
    {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_CLOUD_QUOTA_PROJECT",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GCLOUD_PROJECT",
        "CLOUDSDK_CORE_PROJECT",
        "AGY_ACP_CCPA_PROJECT",
        "AGY_ADC_AUTH",
        "GEMINI_HOME",
        "AGY_ACP_FORCE_FILE_STORAGE",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
        "AGY_CLI_DISABLE_AUTO_UPDATE",
        "BROWSER",
    }
)


def _slugify(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    return slug[:20] or "account"


@dataclass
class AntigravityProfileRecord:
    id: str
    name: str
    email: str = ""
    tier: str = ""
    signed_in: bool = False
    is_default: bool = False
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "tier": self.tier,
            "signed_in": self.signed_in,
            "is_default": self.is_default,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AntigravityProfileRecord":
        pid = str(raw.get("id") or "").strip()
        return cls(
            id=pid,
            name=str(raw.get("name") or pid or "Tài khoản Antigravity").strip(),
            email=str(raw.get("email") or "").strip(),
            tier=str(raw.get("tier") or "").strip(),
            signed_in=bool(raw.get("signed_in", False)),
            is_default=(pid == DEFAULT_PROFILE_ID),
            created_at=str(raw.get("created_at") or ""),
        )


class AntigravityProfileManager:
    """Manages isolated Antigravity ACP Google account profiles without touching IDE Keychain."""

    def __init__(self, state_dir: Path, real_home: Path | None = None) -> None:
        self.state_dir = state_dir
        self.real_home = (real_home or Path.home()).expanduser()
        self._registry_path = state_dir / "antigravity_profiles.json"
        self._profiles_root = state_dir / "antigravity-profiles"
        self._profiles: dict[str, AntigravityProfileRecord] = {}
        self._active_profile_id: str = DEFAULT_PROFILE_ID
        self._load()

    def _load(self) -> None:
        self._profiles = {
            DEFAULT_PROFILE_ID: AntigravityProfileRecord(
                id=DEFAULT_PROFILE_ID,
                name=DEFAULT_PROFILE_NAME,
                is_default=True,
            )
        }
        if self._registry_path.is_file():
            try:
                data = json.loads(self._registry_path.read_text(encoding="utf-8"))
                items = data.get("profiles") if isinstance(data, dict) else data
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        rec = AntigravityProfileRecord.from_dict(item)
                        if not rec.id:
                            continue
                        if rec.id == DEFAULT_PROFILE_ID:
                            rec.is_default = True
                            if not rec.name:
                                rec.name = DEFAULT_PROFILE_NAME
                        self._profiles[rec.id] = rec
            except Exception:
                pass

        settings = load_gateway_settings(self.state_dir)
        saved_active = settings.get("antigravity_profile_id", "").strip()
        if saved_active and saved_active in self._profiles:
            self._active_profile_id = saved_active
        else:
            self._active_profile_id = DEFAULT_PROFILE_ID

    def _save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "profiles": [
                rec.to_dict()
                for rec in self._ordered_records()
            ]
        }
        self._registry_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(self._registry_path, 0o600)

    def _ordered_records(self) -> list[AntigravityProfileRecord]:
        out: list[AntigravityProfileRecord] = []
        default_rec = self._profiles.get(DEFAULT_PROFILE_ID)
        if default_rec is not None:
            out.append(default_rec)
        others = [
            rec
            for pid, rec in self._profiles.items()
            if pid != DEFAULT_PROFILE_ID
        ]
        others.sort(key=lambda r: (r.created_at or "", r.id))
        out.extend(others)
        return out

    @property
    def active_profile_id(self) -> str:
        if self._active_profile_id not in self._profiles:
            self._active_profile_id = DEFAULT_PROFILE_ID
        return self._active_profile_id

    def get_profile(self, profile_id: str) -> AntigravityProfileRecord | None:
        return self._profiles.get(profile_id.strip())

    def profile_home_dir(self, profile_id: str) -> Path:
        pid = profile_id.strip()
        if pid == DEFAULT_PROFILE_ID:
            return self.real_home
        return self._profiles_root / pid / "home"

    def profile_gemini_dir(self, profile_id: str) -> Path:
        pid = profile_id.strip()
        if pid == DEFAULT_PROFILE_ID:
            return self.real_home / ".gemini"
        return self.profile_home_dir(pid) / ".gemini"

    def has_saved_token(self, profile_id: str) -> bool:
        pid = profile_id.strip()
        rec = self._profiles.get(pid)
        if pid == DEFAULT_PROFILE_ID:
            return bool(rec and (rec.signed_in or rec.email))
        gem = self.profile_gemini_dir(pid)
        if not gem.is_dir():
            return False
        candidates = [
            gem / "antigravity-acp" / "acp_token.json",
            gem / "antigravity-cli" / "oauth_creds.json",
            gem / "antigravity-cli" / "credentials.json",
            gem / "oauth_creds.json",
        ]
        for cand in candidates:
            with suppress(OSError):
                if cand.is_file() and cand.stat().st_size > 10:
                    return True
        # Fallback: scan for any non-empty token/cred json under antigravity-* subdirs
        for sub_name in ("antigravity-acp", "antigravity-cli"):
            sub = gem / sub_name
            if not sub.is_dir():
                continue
            with suppress(OSError):
                for p in sub.glob("*token*.json"):
                    if p.is_file() and p.stat().st_size > 10:
                        return True
                for p in sub.glob("*cred*.json"):
                    if p.is_file() and p.stat().st_size > 10:
                        return True
        return bool(rec and rec.signed_in)

    def list_profiles(self) -> list[dict[str, Any]]:
        active_id = self.active_profile_id
        results: list[dict[str, Any]] = []
        for rec in self._ordered_records():
            signed_in = rec.signed_in or self.has_saved_token(rec.id)
            results.append(
                {
                    "id": rec.id,
                    "name": rec.name,
                    "email": rec.email or None,
                    "tier": rec.tier or None,
                    "signed_in": signed_in,
                    "is_active": rec.id == active_id,
                    "is_default": rec.is_default,
                }
            )
        return results

    def create_profile(self, name: str) -> AntigravityProfileRecord:
        cleaned = name.strip()[:60]
        if not cleaned:
            raise ValueError("Tên tài khoản không được để trống.")
        pid = f"agy_{_slugify(cleaned)}_{secrets.token_hex(2)}"
        while pid in self._profiles:
            pid = f"agy_{_slugify(cleaned)}_{secrets.token_hex(2)}"
        rec = AntigravityProfileRecord(
            id=pid,
            name=cleaned,
            is_default=False,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self._profiles[pid] = rec
        self.prepare_profile_dir(pid)
        self._save()
        return rec

    def rename_profile(self, profile_id: str, new_name: str) -> AntigravityProfileRecord:
        pid = profile_id.strip()
        if pid == DEFAULT_PROFILE_ID:
            raise ValueError("Không thể đổi tên tài khoản mặc định (IDE / CLI).")
        rec = self._profiles.get(pid)
        if rec is None:
            raise KeyError(f"Không tìm thấy tài khoản Antigravity: {pid}")
        cleaned = new_name.strip()[:60]
        if not cleaned:
            cleaned = rec.email or rec.name or pid
        rec.name = cleaned
        self._save()
        return rec

    def create_staging_dir(self) -> tuple[str, Path, Path]:
        staging_id = f"_staging_{secrets.token_hex(4)}"
        staging_root = self._profiles_root / staging_id
        home_dir = staging_root / "home"
        gem_dir = home_dir / ".gemini"
        gem_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(staging_root, 0o700)
        self._sync_customizations_to_dir(gem_dir)
        return staging_id, staging_root, gem_dir

    def commit_staged_profile(
        self,
        staging_root: Path,
        *,
        email: str = "",
        tier: str = "",
    ) -> AntigravityProfileRecord:
        cleaned_email = email.strip()
        staged_home = staging_root / "home"
        if not cleaned_email:
            cleaned_email = extract_email_from_gemini_dir(staged_home / ".gemini")

        # If an isolated profile already exists for this exact email, update its credentials cleanly
        existing_match: AntigravityProfileRecord | None = None
        if cleaned_email:
            low = cleaned_email.lower()
            for rec in self._profiles.values():
                if not rec.is_default and rec.email and rec.email.lower() == low:
                    existing_match = rec
                    break

        if existing_match is not None:
            pid = existing_match.id
            dest_home = self.profile_home_dir(pid)
            if dest_home.exists():
                shutil.rmtree(dest_home, ignore_errors=True)
            dest_home.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged_home), str(dest_home))
            shutil.rmtree(staging_root, ignore_errors=True)
            existing_match.email = cleaned_email
            if tier:
                existing_match.tier = tier
            if not existing_match.name:
                existing_match.name = cleaned_email
            existing_match.signed_in = True
            self._sync_customizations_to_dir(dest_home / ".gemini")
            self._save()
            return existing_match

        display_name = cleaned_email or "Tài khoản Antigravity"
        pid = f"agy_{_slugify(cleaned_email or 'google')}_{secrets.token_hex(2)}"
        while pid in self._profiles:
            pid = f"agy_{_slugify(cleaned_email or 'google')}_{secrets.token_hex(2)}"

        dest_root = self._profiles_root / pid
        if dest_root.exists():
            shutil.rmtree(dest_root, ignore_errors=True)
        dest_root.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging_root), str(dest_root))
        self._sync_customizations_to_dir(dest_root / "home" / ".gemini")

        rec = AntigravityProfileRecord(
            id=pid,
            name=display_name,
            email=cleaned_email,
            tier=tier,
            signed_in=True,
            is_default=False,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        self._profiles[pid] = rec
        self._save()
        return rec

    def delete_profile(self, profile_id: str) -> bool:
        pid = profile_id.strip()
        if pid == DEFAULT_PROFILE_ID:
            raise ValueError("Không thể xóa tài khoản mặc định (IDE / CLI).")
        if pid not in self._profiles:
            return False
        self._profiles.pop(pid, None)
        if self._active_profile_id == pid:
            self._active_profile_id = DEFAULT_PROFILE_ID
            save_gateway_settings(self.state_dir, {"antigravity_profile_id": DEFAULT_PROFILE_ID})
        prof_dir = self._profiles_root / pid
        shutil.rmtree(prof_dir, ignore_errors=True)
        self._save()
        return True

    def set_active_profile(self, profile_id: str) -> AntigravityProfileRecord:
        pid = profile_id.strip()
        rec = self._profiles.get(pid)
        if rec is None:
            raise KeyError(f"Không tìm thấy tài khoản Antigravity: {pid}")
        if pid != DEFAULT_PROFILE_ID:
            self.prepare_profile_dir(pid)
        self._active_profile_id = pid
        save_gateway_settings(self.state_dir, {"antigravity_profile_id": pid})
        return rec

    def update_profile_metadata(
        self,
        profile_id: str,
        *,
        email: str | None = None,
        tier: str | None = None,
        signed_in: bool | None = None,
    ) -> None:
        rec = self._profiles.get(profile_id.strip())
        if rec is None:
            return
        changed = False
        if email is not None and email != rec.email:
            rec.email = email
            changed = True
        if tier is not None and tier != rec.tier:
            rec.tier = tier
            changed = True
        if signed_in is not None and signed_in != rec.signed_in:
            rec.signed_in = signed_in
            changed = True
        if changed:
            self._save()

    def clear_profile_credentials(self, profile_id: str) -> None:
        pid = profile_id.strip()
        rec = self._profiles.get(pid)
        if rec is None:
            return
        if pid != DEFAULT_PROFILE_ID:
            gem = self.profile_gemini_dir(pid)
            for sub in ("antigravity-acp", "antigravity-cli"):
                shutil.rmtree(gem / sub, ignore_errors=True)
            with suppress(OSError):
                (gem / "oauth_creds.json").unlink(missing_ok=True)
        rec.email = ""
        rec.tier = ""
        rec.signed_in = False
        self._save()

    def prepare_profile_dir(self, profile_id: str) -> Path:
        pid = profile_id.strip()
        gem = self.profile_gemini_dir(pid)
        if pid == DEFAULT_PROFILE_ID:
            return gem
        gem.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(self._profiles_root / pid, 0o700)
        self.sync_user_customizations(pid)
        return gem

    def sync_user_customizations(self, profile_id: str) -> None:
        """Inherit global rules, MCP config, and skills from real ~/.gemini into isolated profile."""
        pid = profile_id.strip()
        if pid == DEFAULT_PROFILE_ID:
            return
        self._sync_customizations_to_dir(self.profile_gemini_dir(pid))

    def _sync_customizations_to_dir(self, prof_gem: Path) -> None:
        user_gem = self.real_home / ".gemini"
        prof_gem.mkdir(parents=True, exist_ok=True)

        # Copy global rules and MCP config so isolated profile has the same tools/rules
        for rel in (Path("AGENTS.md"), Path("GEMINI.md"), Path("config") / "mcp_config.json"):
            src = user_gem / rel
            dst = prof_gem / rel
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                with suppress(OSError):
                    shutil.copy2(src, dst)

        # Reference global skill directories via config/skills.json (T3 Code pattern)
        skill_dirs = [
            user_gem / "config" / "skills",
            user_gem / "antigravity-cli" / "skills",
            self.real_home / ".agents" / "skills",
        ]
        entries = [{"path": str(d)} for d in skill_dirs if d.is_dir()]
        user_skills_json = user_gem / "config" / "skills.json"
        inherits = [{"path": str(user_skills_json)}] if user_skills_json.is_file() else []
        if entries or inherits:
            skills_cfg: dict[str, Any] = {}
            if inherits:
                skills_cfg["inherits"] = inherits
            if entries:
                skills_cfg["entries"] = entries
            dst_skills = prof_gem / "config" / "skills.json"
            dst_skills.parent.mkdir(parents=True, exist_ok=True)
            with suppress(OSError):
                dst_skills.write_text(
                    json.dumps(skills_cfg, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )

    def build_acp_command(self, agy_bin: str, profile_id: str | None = None) -> list[str]:
        if not agy_bin:
            return []
        pid = (profile_id or self.active_profile_id).strip()
        if pid == DEFAULT_PROFILE_ID:
            return [agy_bin, "acp"]
        gem = self.prepare_profile_dir(pid)
        return [agy_bin, "acp", "--gemini-dir", str(gem)]

    def build_acp_env_overrides(self, profile_id: str | None = None) -> tuple[dict[str, str], set[str]]:
        """Returns (env_overrides, keys_to_remove) for spawning `agy acp`."""
        pid = (profile_id or self.active_profile_id).strip()
        if pid == DEFAULT_PROFILE_ID:
            return {}, set()
        gem = self.prepare_profile_dir(pid)
        overrides = {
            "GEMINI_HOME": str(gem),
            "AGY_ACP_FORCE_FILE_STORAGE": "1",
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
            "SSH_CONNECTION": os.environ.get("SSH_CONNECTION") or "127.0.0.1 0 127.0.0.1 0",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
            "PYTHONUNBUFFERED": "1",
        }
        return overrides, set(_STRIPPED_ENV_KEYS)

    def build_cli_env_for_dir(self, home_dir: Path, gem: Path) -> dict[str, str]:
        base = os.environ.copy()
        env = {
            k: v
            for k, v in base.items()
            if k.upper() not in _STRIPPED_ENV_KEYS
        }
        # Preserve real mise directories on POSIX so shims keep working when HOME is overridden
        if sys.platform != "win32":
            real_home_str = str(self.real_home)
            xdg_cfg = base.get("XDG_CONFIG_HOME") or f"{real_home_str}/.config"
            xdg_data = base.get("XDG_DATA_HOME") or f"{real_home_str}/.local/share"
            env.setdefault("MISE_CONFIG_DIR", f"{xdg_cfg}/mise")
            env.setdefault("MISE_DATA_DIR", f"{xdg_data}/mise")

        env["HOME"] = str(home_dir)
        env["USERPROFILE"] = str(home_dir)
        env["GEMINI_HOME"] = str(gem)
        env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        env["SSH_CONNECTION"] = base.get("SSH_CONNECTION") or "127.0.0.1 0 127.0.0.1 0"
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        env["PYTHONUNBUFFERED"] = "1"
        env.setdefault("NO_COLOR", "1")
        env.setdefault("TERM", "dumb")
        return env

    def build_cli_env(self, profile_id: str | None = None) -> dict[str, str]:
        """Full env dict for `agy login --status`, `agy usage --json`, `agy acp --login`, `agy logout`."""
        pid = (profile_id or self.active_profile_id).strip()
        if pid == DEFAULT_PROFILE_ID:
            return os.environ.copy()
        home_dir = self.profile_home_dir(pid)
        gem = self.prepare_profile_dir(pid)
        return self.build_cli_env_for_dir(home_dir, gem)


@dataclass
class _ActiveLoginFlow:
    flow_id: str
    profile_id: str
    proc: asyncio.subprocess.Process
    authorization_url: str
    created_at: float
    expires_at: str
    output_lines: list[str]
    is_staged: bool = False
    staging_root: Path | None = None
    committed: bool = False
    reader_task: asyncio.Task[None] | None = None
    timeout_task: asyncio.Task[None] | None = None


class AntigravityRemoteLoginManager:
    """Runs `agy acp --login` in an isolated profile and bridges OAuth URL + code to mobile/desktop clients."""

    def __init__(self, profiles: AntigravityProfileManager) -> None:
        self._profiles = profiles
        self._flows: dict[str, _ActiveLoginFlow] = {}
        self._lock = asyncio.Lock()

    async def _terminate_flow(self, flow: _ActiveLoginFlow) -> None:
        if flow.timeout_task and not flow.timeout_task.done():
            flow.timeout_task.cancel()
        if flow.reader_task and not flow.reader_task.done():
            flow.reader_task.cancel()
        if flow.proc.returncode is None:
            with suppress(ProcessLookupError):
                flow.proc.terminate()
            try:
                await asyncio.wait_for(flow.proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    flow.proc.kill()
                with suppress(Exception):
                    await flow.proc.wait()
        if flow.is_staged and not flow.committed and flow.staging_root is not None:
            shutil.rmtree(flow.staging_root, ignore_errors=True)

    async def cancel_profile_flows(self, profile_id: str) -> None:
        async with self._lock:
            to_stop = [f for f in self._flows.values() if f.profile_id == profile_id]
            for f in to_stop:
                self._flows.pop(f.flow_id, None)
        for f in to_stop:
            await self._terminate_flow(f)

    async def cancel_flow(self, flow_id: str) -> bool:
        async with self._lock:
            flow = self._flows.pop(flow_id, None)
        if flow is None:
            return False
        await self._terminate_flow(flow)
        return True

    async def shutdown(self) -> None:
        async with self._lock:
            flows = list(self._flows.values())
            self._flows.clear()
        for f in flows:
            await self._terminate_flow(f)

    async def start_staged_login(self, agy_bin: str) -> dict[str, Any]:
        """Login-first ACP OAuth flow: spawns `agy acp --login` in a temporary staging dir.
        No profile is saved until Google sign-in succeeds (default name = Google email)."""
        return await self._start_login_internal(profile_id=None, agy_bin=agy_bin)

    async def start_login(self, profile_id: str, agy_bin: str) -> dict[str, Any]:
        return await self._start_login_internal(profile_id=profile_id, agy_bin=agy_bin)

    async def _start_login_internal(
        self,
        *,
        profile_id: str | None,
        agy_bin: str,
    ) -> dict[str, Any]:
        resolved_bin = (agy_bin or "").strip()
        if not resolved_bin or not Path(resolved_bin).exists():
            resolved_bin = _find_agy_binary(resolved_bin)
        if not resolved_bin:
            raise RuntimeError(
                "Không tìm thấy binary agy (Antigravity CLI) trên máy đích. "
                "Hãy cài đặt Antigravity IDE / CLI rồi thử lại."
            )

        is_staged = profile_id is None
        staging_root: Path | None = None
        if is_staged:
            staging_id, staging_root, gem_dir = self._profiles.create_staging_dir()
            target_pid = staging_id
            env = self._profiles.build_cli_env_for_dir(staging_root / "home", gem_dir)
            cmd = [resolved_bin, "acp", "--login", "--gemini-dir", str(gem_dir)]
        else:
            assert profile_id is not None
            rec = self._profiles.get_profile(profile_id)
            if rec is None:
                raise KeyError(f"Không tìm thấy tài khoản: {profile_id}")
            await self.cancel_profile_flows(rec.id)
            target_pid = rec.id
            env = self._profiles.build_cli_env(rec.id)
            cmd = [resolved_bin, "acp", "--login"]
            if rec.id != DEFAULT_PROFILE_ID:
                cmd.extend(["--gemini-dir", str(self._profiles.profile_gemini_dir(rec.id))])

        if sys.platform == "win32" and cmd[0].lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]

        sub_kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "env": env,
        }
        if _WIN_CREATE_NO_WINDOW:
            sub_kwargs["creationflags"] = _WIN_CREATE_NO_WINDOW

        try:
            proc = await asyncio.create_subprocess_exec(*cmd, **sub_kwargs)
        except Exception as exc:
            if is_staged and staging_root is not None:
                shutil.rmtree(staging_root, ignore_errors=True)
            logger.warning("Failed to spawn agy acp --login (%s): %s", resolved_bin, exc)
            raise RuntimeError(f"Không khởi chạy được agy ({resolved_bin}): {exc}") from exc

        output_lines: list[str] = []
        url_future: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def _read_stdout() -> None:
            assert proc.stdout is not None
            buf = ""
            try:
                while True:
                    chunk = await proc.stdout.read(4096)
                    if not chunk:
                        if buf.strip():
                            clean_tail = _ANSI_ESCAPE_RE.sub("", buf).strip()
                            output_lines.append(clean_tail)
                            if not url_future.done():
                                m = _AUTH_URL_RE.search(clean_tail)
                                if m:
                                    url_future.set_result(m.group(0))
                        break
                    text = _ANSI_ESCAPE_RE.sub("", chunk.decode("utf-8", errors="replace"))
                    buf += text
                    # Only resolve URL once terminated by whitespace/quote/newline so chunk splits never truncate it
                    if not url_future.done():
                        m = _AUTH_URL_TERMINATED_RE.search(buf)
                        if m:
                            url_future.set_result(m.group(1))
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        output_lines.append(line.rstrip("\r"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not url_future.done():
                    url_future.set_exception(exc)
            finally:
                if not url_future.done():
                    if buf.strip():
                        m = _AUTH_URL_RE.search(buf)
                        if m:
                            url_future.set_result(m.group(0))
                            return
                    snippet = "\n".join(output_lines[-8:]).strip()
                    url_future.set_exception(
                        RuntimeError(
                            snippet or f"agy acp --login ({resolved_bin}) đã thoát trước khi xuất liên kết đăng nhập Google."
                        )
                    )

        reader_task = asyncio.create_task(_read_stdout())
        try:
            auth_url = await asyncio.wait_for(url_future, timeout=30.0)
        except asyncio.TimeoutError as exc:
            reader_task.cancel()
            with suppress(ProcessLookupError):
                proc.terminate()
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            if is_staged and staging_root is not None:
                shutil.rmtree(staging_root, ignore_errors=True)
            snippet = "\n".join(output_lines[-6:]).strip()
            detail = (
                f"Quá thời gian chờ agy acp --login (30s). {snippet}"
                if snippet
                else f"Quá thời gian chờ agy acp --login (30s) từ '{resolved_bin}'. Hãy kiểm tra Antigravity CLI trên máy đích."
            )
            logger.warning("Antigravity start_login timeout for %s: %s", target_pid, detail)
            raise RuntimeError(detail) from exc
        except Exception as exc:
            reader_task.cancel()
            with suppress(ProcessLookupError):
                proc.terminate()
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            if is_staged and staging_root is not None:
                shutil.rmtree(staging_root, ignore_errors=True)
            detail = str(exc).strip() or type(exc).__name__
            logger.warning("Antigravity start_login failed for %s: %s", target_pid, detail)
            raise RuntimeError(f"Không lấy được liên kết đăng nhập Google: {detail}") from exc

        flow_id = f"login_{secrets.token_hex(6)}"
        expires_dt = datetime.now(timezone.utc) + timedelta(minutes=5)
        flow = _ActiveLoginFlow(
            flow_id=flow_id,
            profile_id=target_pid,
            proc=proc,
            authorization_url=auth_url,
            created_at=time.monotonic(),
            expires_at=expires_dt.isoformat(),
            output_lines=output_lines,
            is_staged=is_staged,
            staging_root=staging_root,
            reader_task=reader_task,
        )

        async def _auto_expire() -> None:
            await asyncio.sleep(300.0)
            await self.cancel_flow(flow_id)

        flow.timeout_task = asyncio.create_task(_auto_expire())
        async with self._lock:
            self._flows[flow_id] = flow

        return {
            "ok": True,
            "flow_id": flow_id,
            "profile_id": "" if is_staged else target_pid,
            "is_staged": is_staged,
            "status": "waiting",
            "authorization_url": auth_url,
            "expires_at": flow.expires_at,
            "message": "Mở liên kết Google để đăng nhập Antigravity ACP, sau đó dán mã xác nhận (hoặc nguyên URL trang đích) vào đây.",
        }

    async def complete_login(self, flow_id: str, code_or_url: str) -> dict[str, Any]:
        cleaned = code_or_url.strip()
        if not cleaned:
            raise ValueError("Cần nhập mã xác nhận hoặc URL callback từ trang Google.")

        async with self._lock:
            flow = self._flows.pop(flow_id.strip(), None)
        if flow is None:
            raise KeyError("Phiên đăng nhập đã hết hạn hoặc không tồn tại. Hãy bắt đầu đăng nhập lại.")

        if flow.timeout_task and not flow.timeout_task.done():
            flow.timeout_task.cancel()

        try:
            if flow.proc.stdin is None or flow.proc.returncode is not None:
                raise RuntimeError("Tiến trình đăng nhập đã đóng trước khi nhận mã xác nhận.")
            flow.proc.stdin.write((cleaned + "\n").encode("utf-8"))
            await flow.proc.stdin.drain()
            try:
                rc = await asyncio.wait_for(flow.proc.wait(), timeout=35.0)
            except asyncio.TimeoutError as exc:
                await self._terminate_flow(flow)
                raise RuntimeError("Quá thời gian xác thực với Google (35s). Hãy thử lại.") from exc

            if flow.reader_task and not flow.reader_task.done():
                with suppress(Exception):
                    await asyncio.wait_for(flow.reader_task, timeout=2.0)

            summary = "\n".join(flow.output_lines[-8:]).strip()
            if rc != 0:
                raise RuntimeError(summary or f"Đăng nhập thất bại (mã thoát {rc}).")

            if flow.is_staged and flow.staging_root is not None:
                # Keep staging dir intact for adapter to probe email & commit permanent profile
                flow.committed = True
                return {
                    "ok": True,
                    "is_staged": True,
                    "staging_root": str(flow.staging_root),
                    "profile_id": "",
                    "status": "succeeded",
                    "message": "Đăng nhập tài khoản Antigravity ACP thành công.",
                    "output": summary[:400],
                }

            self._profiles.update_profile_metadata(flow.profile_id, signed_in=True)
            return {
                "ok": True,
                "is_staged": False,
                "profile_id": flow.profile_id,
                "status": "succeeded",
                "message": "Đăng nhập tài khoản Antigravity thành công.",
                "output": summary[:400],
            }
        finally:
            await self._terminate_flow(flow)
