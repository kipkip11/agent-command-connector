from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from .omni_router import OmniCommandRouter, classify_omni_intent, normalize_omni_text

VALID_FREEFALL_MODES = ("dry-run", "guide", "background", "drive")
_CMD_LINE_RE = re.compile(r"^\[\s*[\d.]+\]\s*(cmd\s+\S+\s+.+)$")
_RESULT_LINE_RE = re.compile(r"^\[\s*[\d.]+\]\s*result:\s*(.+)$")
_TURN_LINE_RE = re.compile(r"^\[\s*[\d.]+\]\s*(turn\s+\d+:.+)$")

# Common Vietnamese <-> English STT misrecognitions captured from device microphones
_VOICE_CORRECTION_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\b(?:tích\s*tốc|tích\s*tóc|tíc\s*tóc|tíc\s*tốc|tik\s*tốc)\b", re.I), "TikTok", "tích tốc -> TikTok"),
    (re.compile(r"\b(mở|bật|tắt|vào|xem)\s+tóc\b", re.I), r"\1 TikTok", "tóc -> TikTok"),
    (re.compile(r"\btóc\s+(đang\s+mở|đang\s+chạy|đang\s+tắt|lên)\b", re.I), r"TikTok \1", "tóc -> TikTok"),
    (re.compile(r"\b(âm\s+thanh|tiếng|video)\s+(?:của|trên|ở)\s+tóc\b", re.I), r"\1 của TikTok", "tóc -> TikTok"),
    (re.compile(r"\b(?:bởi|bật|mở)\s+lúc\s+(âm\s+thanh|tiếng)\b", re.I), r"bật nút \1", "bởi lúc -> bật nút"),
    (re.compile(r"\b(?:phây\s*búc|phây\s*bút|phây\s*book|face\s*búc)\b", re.I), "Facebook", "phây búc -> Facebook"),
    (re.compile(r"\b(mở|vào)\s+phây\b", re.I), r"\1 Facebook", "phây -> Facebook"),
    (re.compile(r"\b(?:du\s*túp|iu\s*túp|diu\s*túp|du\s*tút|you\s*túp)\b", re.I), "YouTube", "du túp -> YouTube"),
    (re.compile(r"\b(?:tê\s*lê\s*gram|te\s*le\s*gram|tê\s*lê)\b", re.I), "Telegram", "tê lê -> Telegram"),
    (re.compile(r"\b(?:da\s*lô|gia\s*lô|za\s*lô)\b", re.I), "Zalo", "da lô -> Zalo"),
    (re.compile(r"\b(?:cờ\s*rôm|chờ\s*rôm|crôm)\b", re.I), "Chrome", "cờ rôm -> Chrome"),
    (re.compile(r"\b(?:sa\s*pha\s*ri|xa\s*pha\s*ri)\b", re.I), "Safari", "sa pha ri -> Safari"),
)

_VOICE_NOISE_PHRASES = frozenset({
    "đã bỏ",
    "bỏ",
    "ừ",
    "ừm",
    "ờ",
    "à",
    "ô",
    "ơ",
    "ok",
    "okay",
    "vâng",
    "dạ",
    "alo",
})

# Curated instant Fast-Path targets (< 0.5s, 0 LLM calls)
_FAST_PATH_APPS: dict[str, dict[str, str]] = {
    "tiktok": {"label": "TikTok", "url": "https://www.tiktok.com", "mac_app": "TikTok"},
    "facebook": {"label": "Facebook", "url": "https://www.facebook.com"},
    "fb": {"label": "Facebook", "url": "https://www.facebook.com"},
    "youtube": {"label": "YouTube", "url": "https://www.youtube.com"},
    "gmail": {"label": "Gmail", "url": "https://mail.google.com"},
    "telegram": {"label": "Telegram", "mac_app": "Telegram", "win_cmd": "telegram", "linux_cmd": "telegram-desktop"},
    "zalo": {"label": "Zalo", "mac_app": "Zalo", "win_cmd": "zalo", "linux_cmd": "zalo"},
    "safari": {"label": "Safari", "mac_app": "Safari"},
    "chrome": {"label": "Google Chrome", "mac_app": "Google Chrome", "win_cmd": "chrome", "linux_cmd": "google-chrome"},
    "google chrome": {"label": "Google Chrome", "mac_app": "Google Chrome", "win_cmd": "chrome", "linux_cmd": "google-chrome"},
    "trình duyệt": {"label": "Google Chrome", "mac_app": "Google Chrome", "win_cmd": "chrome", "linux_cmd": "xdg-open https://www.google.com"},
    "calculator": {"label": "Calculator", "mac_app": "Calculator", "win_cmd": "calc", "linux_cmd": "gnome-calculator"},
    "máy tính": {"label": "Calculator", "mac_app": "Calculator", "win_cmd": "calc", "linux_cmd": "gnome-calculator"},
    "notes": {"label": "Notes", "mac_app": "Notes", "win_cmd": "notepad", "linux_cmd": "gedit"},
    "ghi chú": {"label": "Notes", "mac_app": "Notes", "win_cmd": "notepad", "linux_cmd": "gedit"},
    "finder": {"label": "Finder", "mac_app": "Finder", "win_cmd": "explorer", "linux_cmd": "nautilus"},
    "terminal": {"label": "Terminal", "mac_app": "Terminal", "win_cmd": "wt", "linux_cmd": "gnome-terminal"},
    "mail": {"label": "Mail", "mac_app": "Mail"},
    "spotify": {"label": "Spotify", "mac_app": "Spotify", "win_cmd": "spotify", "linux_cmd": "spotify"},
    "textedit": {"label": "TextEdit", "mac_app": "TextEdit", "win_cmd": "notepad", "linux_cmd": "gedit"},
}

_SIMPLE_OPEN_RE = re.compile(
    r"^(?:hãy\s+|giúp\s+(?:tôi|mình)\s+|bạn\s+)?"
    r"(?:mở|bật|chạy|vào|open|launch)\s+"
    r"(?:ứng\s+dụng\s+|app\s+|trang\s+|web\s+)?"
    r"(?P<target>[a-zA-Z0-9À-ỹ\s._-]+?)"
    r"(?:\s+(?:lên|ra|đi|nhé|nha|giúp\s+tôi|cho\s+tôi|giùm))?[.!?]*$",
    re.I,
)
_MULTI_STEP_HINTS_RE = re.compile(
    r"\b(?:đăng|gửi|nhắn|viết|tìm|search|gõ|tạo|xóa|click|bấm|nhấn|chọn|và\s+|rồi\s+|sau\s+đó|để\s+)\b",
    re.I,
)


def normalize_voice_command(text: str) -> tuple[str, list[str]]:
    """Normalize common Vietnamese/English STT misrecognitions before Freefall execution."""
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return "", []
    corrections: list[str] = []
    out = cleaned
    for pattern, repl, label in _VOICE_CORRECTION_RULES:
        new_out, count = pattern.subn(repl, out)
        if count > 0 and new_out != out:
            out = new_out
            if label not in corrections:
                corrections.append(label)
    return out.strip(), corrections


def is_accidental_voice_noise(text: str) -> bool:
    """Return True for short accidental VAD noise fragments that should not trigger actions."""
    low = re.sub(r"[.!?,;:\"'()\[\]]+", "", str(text or "").strip().lower()).strip()
    if not low:
        return True
    return low in _VOICE_NOISE_PHRASES


def _tokenize_for_memory(text: str) -> set[str]:
    low = re.sub(r"[^a-zA-Z0-9À-ỹ]+", " ", str(text or "").lower())
    stop = {"mở", "bật", "tắt", "lên", "của", "cho", "tôi", "bạn", "hãy", "vào", "và", "đang", "một", "này", "đó"}
    return {tok for tok in low.split() if len(tok) >= 2 and tok not in stop}


class FreefallBridgeError(RuntimeError):
    """Raised when a Freefall MCP or CLI operation fails."""


class FreefallBusyError(FreefallBridgeError):
    """Raised when a task is already running and replace_active is False."""


def prune_stale_freefall_tasks(db_path: Path | None = None) -> int:
    """Close leftover queued/active rows in ~/.freefall/tasks.sqlite before a new CLI run."""
    target = db_path if db_path is not None else (Path.home() / ".freefall" / "tasks.sqlite")
    if not target.is_file():
        return 0
    try:
        con = sqlite3.connect(str(target), timeout=2.0)
        try:
            cols = {row[1] for row in con.execute("PRAGMA table_info(tasks)").fetchall()}
            ts_col = "updated" if "updated" in cols else ("updated_at" if "updated_at" in cols else None)
            if ts_col:
                cur = con.execute(
                    f"UPDATE tasks SET status = 'done', {ts_col} = ? WHERE status IN ('queued', 'active')",
                    (time.time(),),
                )
            else:
                cur = con.execute(
                    "UPDATE tasks SET status = 'done' WHERE status IN ('queued', 'active')"
                )
            changed = int(cur.rowcount or 0)
            con.commit()
            return changed
        finally:
            con.close()
    except Exception:
        return 0


def normalize_freefall_tasks(raw: Any) -> list[dict[str, Any]]:
    """Normalize MCP `freefall_tasks` output (handles 0, 1-item dict, or N-item list)."""
    if isinstance(raw, dict):
        items = [raw]
    elif isinstance(raw, list):
        items = [x for x in raw if isinstance(x, dict)]
    else:
        return []
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        tid = item.get("task_id", item.get("id", idx))
        title = str(item.get("title") or item.get("text") or f"Tác vụ #{tid}")
        raw_notes = item.get("notes")
        if isinstance(raw_notes, list):
            notes = [str(n).strip() for n in raw_notes if str(n).strip()]
        elif isinstance(raw_notes, str) and raw_notes.strip():
            notes = [raw_notes.strip()]
        else:
            notes = []
        state = str(item.get("state") or item.get("outcome") or "unknown")
        normalized.append(
            {
                **item,
                "task_id": tid,
                "id": tid,
                "title": title,
                "text": title,
                "state": state,
                "notes": notes,
            }
        )
    return normalized


def _infer_vendor_from_base_url(base_url: str, kind: str = "") -> str:
    k = str(kind or "").strip().lower()
    u = str(base_url or "").strip().lower()
    if "127.0.0.1:1234" in u or "localhost:1234" in u:
        return "lmstudio"
    if "127.0.0.1:11434" in u or "localhost:11434" in u:
        return "ollama"
    if "openrouter.ai" in u:
        return "openrouter"
    if "api.openai.com" in u or k == "openai":
        return "openai"
    if "anthropic.com" in u or k == "anthropic":
        return "anthropic"
    if "generativelanguage.googleapis.com" in u or k == "gemini":
        return "gemini"
    if "deepseek.com" in u:
        return "deepseek"
    return "openai-compatible"


def _build_provider_spec(vendor: str, model: str) -> str:
    v = str(vendor or "openai-compatible").strip().lower()
    m = str(model or "").strip()
    if ":" in m and m.split(":", 1)[0].strip().lower() in (
        "openai-compatible",
        "lmstudio",
        "ollama",
        "openai",
        "anthropic",
        "gemini",
        "openrouter",
        "deepseek",
        "vllm",
        "vercel",
    ):
        return m
    if not m:
        m = "AI" if v == "openai-compatible" else "default"
    return f"{v}:{m}"


class FreefallBridge:
    """Cross-OS on-demand Freefall controller for macOS, Windows, and Ubuntu.

    Architecture:
    - Screen preview (`observe`) & quick `act` lines run through an on-demand
      `freefall mcp` stdio child process (auto-shutdown after idle -> 0 MB RAM).
    - Natural-language tasks (`run_task`) run through a managed `freefall run
      --capture-backend mss` subprocess so BOTH `dry-run` AND real `drive`
      (`--live --yes-live --no-confirm`, with `--no-tap` on macOS/Linux to
      prevent IME/CGEvent self-interrupt) work reliably cross-OS while
      streaming progress notes and freeing RAM immediately on completion.
    - Full Vision LLM & Voice configuration is persisted in
      `~/.agent-command/freefall_studio.json` and synced to
      `~/.config/freefall/config.toml` with zero secrets on disk in TOML.
    """

    def __init__(
        self,
        resolve_cmd: Callable[[], tuple[str, list[str]] | None],
        *,
        state_dir: Path | None = None,
        freefall_toml_path: Path | None = None,
        freefall_data_dir: Path | None = None,
        fast_path_executor: Callable[[str, dict[str, Any]], Awaitable[str | None]] | None = None,
        omni_router: OmniCommandRouter | None = None,
        idle_timeout_sec: float = 300.0,
        rpc_timeout_sec: float = 25.0,
    ) -> None:
        self._resolve_cmd = resolve_cmd
        self._state_dir = Path(state_dir) if state_dir is not None else (Path.home() / ".agent-command")
        self._config_path = self._state_dir / "freefall_studio.json"
        self._memory_path = self._state_dir / "freefall_memory.json"
        self._hq_config_path = self._state_dir / "hq_agent.json"
        self._freefall_data_dir = (
            Path(freefall_data_dir)
            if freefall_data_dir is not None
            else (
                self._state_dir / "freefall_data"
                if state_dir is not None
                else (Path.home() / ".freefall")
            )
        )
        self._app_notes_path = self._freefall_data_dir / "app-notes.json"
        self._fast_path_executor = fast_path_executor
        self.omni = omni_router if omni_router is not None else OmniCommandRouter(
            reports_dir=(self._state_dir / "reports") if state_dir is not None else None
        )
        if freefall_toml_path is not None:
            self._freefall_toml_path = Path(freefall_toml_path)
        elif os.name == "nt":
            appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
            self._freefall_toml_path = Path(appdata) / "freefall" / "config.toml"
        else:
            self._freefall_toml_path = Path.home() / ".config" / "freefall" / "config.toml"

        self._idle_timeout_sec = max(10.0, float(idle_timeout_sec))
        self._rpc_timeout_sec = max(5.0, float(rpc_timeout_sec))
        self._lock = asyncio.Lock()

        # On-demand MCP stdio process (for observe / act)
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._last_used_mono = 0.0
        self._idle_task: asyncio.Task[None] | None = None

        # Managed CLI task runner (for real dry-run & live drive execution)
        self._run_proc: asyncio.subprocess.Process | None = None
        self._run_watcher: asyncio.Task[None] | None = None
        self._run_tasks: list[dict[str, Any]] = []
        self._next_task_id = 1

        cfg = self._load_studio_config()
        self._current_mode: str = str(cfg.get("default_mode") or "dry-run")
        if self._current_mode not in VALID_FREEFALL_MODES:
            self._current_mode = "dry-run"
        self._last_app_label: str = ""
        self._last_error: str = ""

    def _creation_flags(self) -> int:
        if os.name == "nt":
            return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        return 0

    def _is_proc_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def _is_run_alive(self) -> bool:
        return self._run_proc is not None and self._run_proc.returncode is None

    def is_installed(self) -> bool:
        return self._resolve_cmd() is not None

    def _resolve_cli_cmd(self, subcommand: list[str]) -> tuple[str, list[str]] | None:
        resolved = self._resolve_cmd()
        if resolved is None:
            return None
        cmd, args = resolved
        base_args = list(args)
        if base_args and base_args[-1] == "mcp":
            base_args = base_args[:-1]
        return cmd, [*base_args, *subcommand]

    # --- Studio Freefall Config Management ---

    def _read_hq_providers(self) -> tuple[str, list[dict[str, Any]]]:
        if not self._hq_config_path.is_file():
            return "", []
        try:
            raw = json.loads(self._hq_config_path.read_text(encoding="utf-8"))
        except Exception:
            return "", []
        if not isinstance(raw, dict):
            return "", []
        active_id = str(raw.get("active_provider_id") or "").strip()
        providers = [p for p in (raw.get("providers") or []) if isinstance(p, dict)]
        return active_id, providers

    def _default_studio_config(self) -> dict[str, Any]:
        active_id, providers = self._read_hq_providers()
        chosen = next((p for p in providers if str(p.get("id") or "") == active_id), None)
        if chosen is None and providers:
            chosen = providers[0]
        base_url = str((chosen or {}).get("base_url") or "https://toke.hoangquoc.click/v1").strip().rstrip("/")
        kind = str((chosen or {}).get("kind") or "").strip()
        vendor = _infer_vendor_from_base_url(base_url, kind)
        model = str((chosen or {}).get("model") or "").strip() or "AI"
        return {
            "provider_source": "hq" if chosen is not None else "custom",
            "hq_provider_id": str((chosen or {}).get("id") or ""),
            "vendor": vendor,
            "model": model,
            "base_url": base_url,
            "provider_spec": _build_provider_spec(vendor, model),
            "custom_api_key": "",
            "decider": "local",
            "gate_profile": "floor",
            "default_mode": "dry-run",
            "capture_backend": "mss",
            "max_turns": 10,
            "disable_tap_on_macos": True,
            "execution_engine": "omni",
            "fast_path_enabled": True,
            "memory_enabled": True,
            "voice_locale": "vi-VN",
            "voice_auto_run": True,
            "voice_speak_replies": True,
        }

    def _load_studio_config(self) -> dict[str, Any]:
        base = self._default_studio_config()
        if not self._config_path.is_file():
            return base
        try:
            saved = json.loads(self._config_path.read_text(encoding="utf-8"))
        except Exception:
            return base
        if not isinstance(saved, dict):
            return base
        merged = {**base, **saved}
        vendor = str(merged.get("vendor") or _infer_vendor_from_base_url(str(merged.get("base_url") or ""))).strip()
        model = str(merged.get("model") or "AI").strip()
        merged["vendor"] = vendor
        merged["model"] = model
        merged["provider_spec"] = _build_provider_spec(vendor, model)
        merged["max_turns"] = max(1, min(30, int(merged.get("max_turns") or 10)))
        if str(merged.get("capture_backend") or "mss") not in ("mss", "auto", "sck"):
            merged["capture_backend"] = "mss"
        if str(merged.get("default_mode") or "dry-run") not in VALID_FREEFALL_MODES:
            merged["default_mode"] = "dry-run"
        return merged

    def _write_freefall_toml(self, cfg: dict[str, Any]) -> None:
        self._freefall_toml_path.parent.mkdir(parents=True, exist_ok=True)
        provider_spec = str(cfg.get("provider_spec") or "openai-compatible:AI").replace('"', '\\"')
        decider = str(cfg.get("decider") or "local").replace('"', '\\"')
        gate_profile = str(cfg.get("gate_profile") or "floor").strip().lower()
        if gate_profile not in ("floor", "main"):
            gate_profile = "floor"
        dry_run = "false" if str(cfg.get("default_mode") or "dry-run") == "drive" else "true"
        vendor = str(cfg.get("vendor") or "openai-compatible").strip().lower()
        base_url = str(cfg.get("base_url") or "https://toke.hoangquoc.click/v1").strip().rstrip("/")

        base_urls = {
            "openai-compatible": base_url if vendor == "openai-compatible" else "https://toke.hoangquoc.click/v1",
            "lmstudio": base_url if vendor == "lmstudio" else "http://127.0.0.1:1234/v1",
            "ollama": base_url if vendor == "ollama" else "http://127.0.0.1:11434/v1",
        }
        if vendor not in base_urls and base_url:
            base_urls[vendor] = base_url

        lines = [
            "# Managed by HQ AI Studio (no API keys stored on disk; keys injected at runtime)",
            f'provider = "{provider_spec}"',
            f'decider = "{decider}"',
            f'gate_profile = "{gate_profile}"',
            f"dry_run = {dry_run}",
            "",
            "[base_urls]",
        ]
        for k, v in base_urls.items():
            safe_v = str(v).replace('"', '\\"')
            lines.append(f'{k} = "{safe_v}"')
        self._freefall_toml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _resolve_api_key_for_config(self, cfg: dict[str, Any]) -> str:
        custom_key = str(cfg.get("custom_api_key") or "").strip()
        if str(cfg.get("provider_source") or "") == "custom" and custom_key:
            return custom_key
        hq_pid = str(cfg.get("hq_provider_id") or "").strip()
        _, providers = self._read_hq_providers()
        if hq_pid:
            match = next((p for p in providers if str(p.get("id") or "") == hq_pid), None)
            if match and str(match.get("api_key") or "").strip():
                return str(match["api_key"]).strip()
        target_url = str(cfg.get("base_url") or "").strip().rstrip("/")
        if target_url:
            match = next(
                (p for p in providers if str(p.get("base_url") or "").strip().rstrip("/") == target_url),
                None,
            )
            if match and str(match.get("api_key") or "").strip():
                return str(match["api_key"]).strip()
        return custom_key

    def _build_env(self, cfg: dict[str, Any] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.setdefault("FREEFALL_PORT", "8769")
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if sys.platform == "darwin":
            env.setdefault("FREEFALL_MAC_SCREENCAPTURE", "1")
        active_cfg = cfg if cfg is not None else self._load_studio_config()
        vendor = str(active_cfg.get("vendor") or "openai-compatible").strip().lower()
        key = self._resolve_api_key_for_config(active_cfg)
        if key:
            env["OPENAI_COMPATIBLE_API_KEY"] = key
            vendor_env_map = {
                "openai": "OPENAI_API_KEY",
                "anthropic": "ANTHROPIC_API_KEY",
                "gemini": "GEMINI_API_KEY",
                "openrouter": "OPENROUTER_API_KEY",
                "deepseek": "DEEPSEEK_API_KEY",
            }
            target_env = vendor_env_map.get(vendor)
            if target_env:
                env[target_env] = key
        return env

    def get_config(self) -> dict[str, Any]:
        cfg = self._load_studio_config()
        active_hq_id, hq_providers = self._read_hq_providers()
        available: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for p in hq_providers:
            pid = str(p.get("id") or "").strip()
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            burl = str(p.get("base_url") or "").strip().rstrip("/")
            vendor = _infer_vendor_from_base_url(burl, str(p.get("kind") or ""))
            available.append(
                {
                    "id": pid,
                    "source": "hq",
                    "name": str(p.get("name") or pid),
                    "vendor": vendor,
                    "base_url": burl,
                    "model": str(p.get("model") or "").strip(),
                    "has_key": bool(str(p.get("api_key") or "").strip()),
                    "is_hq_active": pid == active_hq_id,
                }
            )
        # Ensure LM Studio & Ollama local options are always offered cleanly
        if not any("1234" in p["base_url"] for p in available):
            available.append(
                {
                    "id": "local-lmstudio",
                    "source": "lmstudio",
                    "name": "LM Studio (Local)",
                    "vendor": "lmstudio",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "model": "",
                    "has_key": True,
                    "is_hq_active": False,
                }
            )
        if not any("11434" in p["base_url"] for p in available):
            available.append(
                {
                    "id": "local-ollama",
                    "source": "ollama",
                    "name": "Ollama (Local)",
                    "vendor": "ollama",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "",
                    "has_key": True,
                    "is_hq_active": False,
                }
            )

        sanitized = {k: v for k, v in cfg.items() if k != "custom_api_key"}
        sanitized["has_api_key"] = bool(self._resolve_api_key_for_config(cfg))
        return {
            "ok": True,
            "installed": self.is_installed(),
            "engine": {
                "name": "Freefall v0.4.0",
                "role": "Direct Vision Computer-Use LLM (độc lập với Agent chat)",
                "provider_spec": cfg["provider_spec"],
                "base_url": cfg["base_url"],
                "decider": cfg["decider"],
            },
            "config": sanitized,
            "available_providers": available,
        }

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Payload cấu hình không hợp lệ.")
        current = self._load_studio_config()
        updated = dict(current)

        source = str(payload.get("provider_source") or updated.get("provider_source") or "hq").strip().lower()
        updated["provider_source"] = source

        if "hq_provider_id" in payload:
            updated["hq_provider_id"] = str(payload.get("hq_provider_id") or "").strip()

        # If selecting an HQ provider, auto-populate base_url & vendor unless explicitly overridden
        if source == "hq" and updated.get("hq_provider_id"):
            _, hq_providers = self._read_hq_providers()
            match = next((p for p in hq_providers if str(p.get("id") or "") == updated["hq_provider_id"]), None)
            if match is not None:
                if not str(payload.get("base_url") or "").strip():
                    updated["base_url"] = str(match.get("base_url") or updated["base_url"]).strip().rstrip("/")
                if not str(payload.get("vendor") or "").strip():
                    updated["vendor"] = _infer_vendor_from_base_url(
                        updated["base_url"],
                        str(match.get("kind") or ""),
                    )

        if "base_url" in payload and str(payload.get("base_url") or "").strip():
            updated["base_url"] = str(payload["base_url"]).strip().rstrip("/")

        if "vendor" in payload and str(payload.get("vendor") or "").strip():
            updated["vendor"] = str(payload["vendor"]).strip().lower()
        else:
            updated["vendor"] = _infer_vendor_from_base_url(str(updated.get("base_url") or ""))

        if "model" in payload and str(payload.get("model") or "").strip():
            updated["model"] = str(payload["model"]).strip()

        if "api_key" in payload:
            new_key = str(payload.get("api_key") or "").strip()
            if new_key:
                updated["custom_api_key"] = new_key
            elif payload.get("clear_api_key") is True:
                updated["custom_api_key"] = ""

        if "decider" in payload:
            dec = str(payload.get("decider") or "local").strip()
            updated["decider"] = dec or "local"

        if "gate_profile" in payload:
            gp = str(payload.get("gate_profile") or "floor").strip().lower()
            updated["gate_profile"] = gp if gp in ("floor", "main") else "floor"

        if "default_mode" in payload:
            dm = str(payload.get("default_mode") or "dry-run").strip().lower()
            if dm not in VALID_FREEFALL_MODES:
                raise ValueError(f"Chế độ mặc định không hợp lệ: {dm!r}")
            updated["default_mode"] = dm
            self._current_mode = dm

        if "capture_backend" in payload:
            cb = str(payload.get("capture_backend") or "mss").strip().lower()
            if cb not in ("mss", "auto", "sck"):
                raise ValueError(f"Capture backend không hợp lệ: {cb!r}")
            updated["capture_backend"] = cb

        if "max_turns" in payload:
            updated["max_turns"] = max(1, min(30, int(payload["max_turns"])))

        if "disable_tap_on_macos" in payload:
            updated["disable_tap_on_macos"] = bool(payload["disable_tap_on_macos"])

        if "execution_engine" in payload:
            eng = str(payload.get("execution_engine") or "omni").strip().lower()
            updated["execution_engine"] = eng if eng in ("omni", "freefall") else "omni"

        if "fast_path_enabled" in payload:
            updated["fast_path_enabled"] = bool(payload["fast_path_enabled"])

        if "memory_enabled" in payload:
            updated["memory_enabled"] = bool(payload["memory_enabled"])

        if "voice_locale" in payload:
            loc = str(payload.get("voice_locale") or "vi-VN").strip()
            updated["voice_locale"] = loc or "vi-VN"

        if "voice_auto_run" in payload:
            updated["voice_auto_run"] = bool(payload["voice_auto_run"])

        if "voice_speak_replies" in payload:
            updated["voice_speak_replies"] = bool(payload["voice_speak_replies"])

        updated["provider_spec"] = _build_provider_spec(updated["vendor"], updated["model"])

        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._config_path.write_text(
            json.dumps(updated, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(self._config_path, 0o600)

        self._write_freefall_toml(updated)
        return self.get_config()

    def list_provider_models(
        self,
        *,
        base_url: str = "",
        hq_provider_id: str = "",
        api_key: str = "",
    ) -> dict[str, Any]:
        cfg = self._load_studio_config()
        target_url = str(base_url or cfg.get("base_url") or "").strip().rstrip("/")
        if not target_url:
            return {"ok": False, "models": [], "error": "Chưa có Base URL để tải danh sách model."}
        key = str(api_key or "").strip()
        if not key:
            tmp_cfg = {**cfg, "base_url": target_url}
            if hq_provider_id:
                tmp_cfg["hq_provider_id"] = hq_provider_id
            key = self._resolve_api_key_for_config(tmp_cfg)

        models_url = target_url if target_url.endswith("/models") else f"{target_url}/models"
        headers = {
            "Accept": "application/json",
            "User-Agent": "HQ-AI-Studio/2.9",
        }
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(models_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            raw_list = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            models: list[str] = []
            for item in raw_list or []:
                mid = item.get("id") if isinstance(item, dict) else str(item)
                if mid and str(mid).strip() not in models:
                    models.append(str(mid).strip())
            return {"ok": True, "models": models, "base_url": target_url}
        except Exception as exc:
            return {"ok": False, "models": [], "base_url": target_url, "error": str(exc)}

    async def test_provider(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = self._load_studio_config()
        if isinstance(payload, dict) and payload:
            # Apply temporary overrides & sync TOML if user passed unsaved values
            if payload.get("save") is True:
                self.save_config(payload)
                cfg = self._load_studio_config()
            else:
                vendor = str(payload.get("vendor") or cfg["vendor"]).strip().lower()
                model = str(payload.get("model") or cfg["model"]).strip()
                base_url = str(payload.get("base_url") or cfg["base_url"]).strip().rstrip("/")
                cfg = {
                    **cfg,
                    "vendor": vendor,
                    "model": model,
                    "base_url": base_url,
                    "provider_spec": _build_provider_spec(vendor, model),
                    "hq_provider_id": str(payload.get("hq_provider_id") or cfg.get("hq_provider_id") or ""),
                }
                if str(payload.get("api_key") or "").strip():
                    cfg["custom_api_key"] = str(payload["api_key"]).strip()
                    cfg["provider_source"] = "custom"
                self._write_freefall_toml(cfg)

        cli = self._resolve_cli_cmd(
            [
                "run",
                "--capture-backend",
                str(cfg.get("capture_backend") or "mss"),
                "--dry-run",
                "--max-turns",
                "1",
                "--provider",
                str(cfg["provider_spec"]),
                "--decider",
                str(cfg.get("decider") or "local"),
                "--text",
                "Mô tả ngắn 1 câu màn hình đang mở gì rồi kết thúc",
            ]
        )
        if cli is None:
            return {
                "ok": False,
                "error": "Chưa cài đặt Freefall trên máy này.",
                "provider_spec": cfg["provider_spec"],
            }
        cmd, args = cli
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "env": self._build_env(cfg),
        }
        flags = self._creation_flags()
        if flags:
            kwargs["creationflags"] = flags
        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(cmd, *args, **kwargs)
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=45.0)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            output = stdout.decode("utf-8", errors="replace").strip()
            rc = int(proc.returncode or 0)
            reply = ""
            error_msg = ""
            for line in output.splitlines():
                m_res = _RESULT_LINE_RE.match(line.strip())
                if m_res:
                    val = m_res.group(1).strip()
                    if val.lower().startswith("error"):
                        error_msg = val
                    else:
                        reply = val
            ok = rc == 0 and not error_msg
            return {
                "ok": ok,
                "latency_ms": elapsed_ms,
                "provider_spec": cfg["provider_spec"],
                "base_url": cfg["base_url"],
                "reply": reply or (output.splitlines()[-1] if output else ""),
                "error": error_msg or ("" if ok else (output[-400:] if output else f"Mã thoát {rc}")),
            }
        except (asyncio.TimeoutError, TimeoutError):
            return {
                "ok": False,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "provider_spec": cfg["provider_spec"],
                "base_url": cfg["base_url"],
                "reply": "",
                "error": "Quá thời gian phản hồi Vision LLM (45s). Hãy thử đổi sang model nhanh hơn.",
            }
        except OSError as exc:
            return {
                "ok": False,
                "latency_ms": 0,
                "provider_spec": cfg["provider_spec"],
                "base_url": cfg["base_url"],
                "reply": "",
                "error": f"Không chạy được Freefall test: {exc}",
            }

    # --- Idle Watchdog & Subprocess Lifecycle ---

    def _touch_idle_watchdog(self) -> None:
        self._last_used_mono = time.monotonic()
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
        try:
            loop = asyncio.get_running_loop()
            self._idle_task = loop.create_task(self._idle_watchdog())
        except RuntimeError:
            self._idle_task = None

    async def _idle_watchdog(self) -> None:
        try:
            await asyncio.sleep(self._idle_timeout_sec)
            async with self._lock:
                if (
                    self._is_proc_alive()
                    and (time.monotonic() - self._last_used_mono) >= self._idle_timeout_sec - 0.5
                ):
                    await self._terminate_proc_locked()
        except asyncio.CancelledError:
            return

    async def _terminate_subprocess(self, proc: asyncio.subprocess.Process | None) -> None:
        if proc is None:
            return
        with suppress(Exception):
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
        if proc.returncode is None:
            with suppress(ProcessLookupError, PermissionError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except (asyncio.TimeoutError, TimeoutError):
                with suppress(ProcessLookupError, PermissionError, OSError):
                    proc.kill()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def _terminate_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if self._idle_task is not None and not self._idle_task.done():
            current = asyncio.current_task()
            if self._idle_task is not current:
                self._idle_task.cancel()
        self._idle_task = None
        await self._terminate_subprocess(proc)

    async def _terminate_run_locked(self, reason: str = "Đã dừng theo yêu cầu người dùng.") -> None:
        proc = self._run_proc
        self._run_proc = None
        watcher = self._run_watcher
        self._run_watcher = None
        if proc is not None:
            await self._terminate_subprocess(proc)
        if watcher is not None and not watcher.done():
            current = asyncio.current_task()
            if watcher is not current:
                watcher.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await watcher
        for t in self._run_tasks:
            if t.get("state") in ("running", "active", "queued"):
                t["state"] = "stopped"
                t["outcome"] = "stopped"
                notes = t.setdefault("notes", [])
                if reason and (not notes or notes[-1] != reason):
                    notes.append(reason)

    async def _send_json_locked(self, payload: dict[str, Any]) -> None:
        if not self._is_proc_alive() or self._proc is None or self._proc.stdin is None:
            raise FreefallBridgeError("Tiến trình Freefall MCP không hoạt động.")
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(raw)
        await self._proc.stdin.drain()

    async def _rpc_locked(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not self._is_proc_alive() or self._proc is None or self._proc.stdout is None:
            raise FreefallBridgeError("Tiến trình Freefall MCP chưa khởi động.")
        req_id = self._next_id
        self._next_id += 1
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            req["params"] = params
        await self._send_json_locked(req)

        wait_sec = timeout if timeout is not None else self._rpc_timeout_sec
        deadline = time.monotonic() + wait_sec
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise FreefallBridgeError(f"Freefall MCP quá thời gian phản hồi ({method}).")
            line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=rem)
            if not line:
                stderr_tail = ""
                if self._proc.stderr is not None:
                    with suppress(Exception):
                        err_bytes = await asyncio.wait_for(self._proc.stderr.read(4096), timeout=0.5)
                        stderr_tail = err_bytes.decode("utf-8", errors="replace").strip()
                await self._terminate_proc_locked()
                detail = f": {stderr_tail[:300]}" if stderr_tail else ""
                raise FreefallBridgeError(f"Freefall MCP đóng kết nối đột ngột{detail}")
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                if isinstance(err, dict):
                    raise FreefallBridgeError(str(err.get("message") or err))
                raise FreefallBridgeError(str(err))
            return msg.get("result") if isinstance(msg.get("result"), dict) else {"value": msg.get("result")}

    async def _ensure_started_locked(self) -> None:
        if self._is_proc_alive():
            self._touch_idle_watchdog()
            return
        resolved = self._resolve_cmd()
        if resolved is None:
            raise FreefallBridgeError(
                "Chưa cài đặt Freefall trên máy này (chạy scripts/setup_freefall.py để cài)."
            )
        cmd, args = resolved
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": self._build_env(),
            "limit": 16 << 20,
        }
        flags = self._creation_flags()
        if flags:
            kwargs["creationflags"] = flags
        try:
            self._proc = await asyncio.create_subprocess_exec(cmd, *args, **kwargs)
        except OSError as exc:
            self._proc = None
            raise FreefallBridgeError(f"Không thể khởi chạy Freefall ({cmd}): {exc}") from exc

        try:
            await self._rpc_locked(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "hq-ai-studio-gateway", "version": "1.0.0"},
                },
                timeout=15.0,
            )
            await self._send_json_locked({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            await self._terminate_proc_locked()
            raise
        self._touch_idle_watchdog()

    async def _call_tool_locked(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        await self._ensure_started_locked()
        res = await self._rpc_locked(
            "tools/call",
            {"name": tool_name, "arguments": arguments or {}},
            timeout=timeout,
        )
        self._touch_idle_watchdog()
        content = res.get("content") if isinstance(res.get("content"), list) else []
        texts: list[str] = []
        image_b64: str | None = None
        image_mime: str | None = None
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
            elif itype == "image" and isinstance(item.get("data"), str):
                image_b64 = item["data"]
                image_mime = str(item.get("mimeType") or "image/jpeg")

        if res.get("isError"):
            err_msg = "\n".join(t for t in texts if t.strip()) or f"Lỗi khi gọi {tool_name}"
            self._last_error = err_msg
            raise FreefallBridgeError(err_msg)

        parsed: Any = None
        if len(texts) == 1:
            try:
                parsed = json.loads(texts[0])
            except json.JSONDecodeError:
                parsed = texts[0]
        elif len(texts) > 1:
            parsed_items: list[Any] = []
            for t in texts:
                try:
                    parsed_items.append(json.loads(t))
                except json.JSONDecodeError:
                    parsed_items.append(t)
            parsed = parsed_items

        self._last_error = ""
        out: dict[str, Any] = {"ok": True, "data": parsed, "raw_text": "\n".join(texts)}
        if image_b64 is not None:
            out["image_base64"] = image_b64
            out["image_mime"] = image_mime or "image/jpeg"
        return out

    async def _watch_run_process(
        self,
        task: dict[str, Any],
        proc: asyncio.subprocess.Process,
    ) -> None:
        raw_lines: list[str] = []
        result_summary = ""
        has_error = False
        try:
            assert proc.stdout is not None
            while True:
                line_bytes = await proc.stdout.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                raw_lines.append(line)
                m_res = _RESULT_LINE_RE.match(line)
                if m_res:
                    result_summary = m_res.group(1).strip()
                    lower_res = result_summary.lower()
                    if lower_res.startswith(
                        ("error", "stopped", "max_turns", "timeout", "no_effect", "stuck", "unverified")
                    ):
                        has_error = True
                    task["notes"].append(result_summary)
                    continue
                m_cmd = _CMD_LINE_RE.match(line)
                if m_cmd:
                    task["notes"].append(m_cmd.group(1).strip())
                    continue
                m_turn = _TURN_LINE_RE.match(line)
                if m_turn and len(task["notes"]) < 24:
                    task["notes"].append(m_turn.group(1).strip())
            rc = await proc.wait()
            if task.get("state") == "stopped":
                return
            if rc == 0 and not has_error:
                task["state"] = "done"
                task["outcome"] = "completed"
                if not task["notes"]:
                    task["notes"].append("Hoàn tất tác vụ.")
                with suppress(Exception):
                    self._record_episode(
                        intent=str(task.get("title") or ""),
                        summary=str(task["notes"][-1] if task["notes"] else "Hoàn tất tác vụ."),
                        app=str(self._last_app_label or ""),
                        mode=str(task.get("mode") or "drive"),
                        steps=[n for n in task["notes"] if n.startswith("cmd ")][:5],
                    )
            else:
                task["state"] = "failed"
                task["outcome"] = "failed"
                if not result_summary:
                    tail = next((x for x in reversed(raw_lines) if x), f"Mã thoát {rc}")
                    task["notes"].append(tail[:280])
                self._last_error = task["notes"][-1] if task["notes"] else f"Freefall thoát với mã {rc}"
        except asyncio.CancelledError:
            return
        except Exception as exc:
            task["state"] = "failed"
            task["outcome"] = "failed"
            task["notes"].append(str(exc))
            self._last_error = str(exc)
        finally:
            if self._run_proc is proc:
                self._run_proc = None

    async def get_status(self, *, refresh_tasks: bool = True) -> dict[str, Any]:
        resolved = self._resolve_cmd()
        installed = resolved is not None
        cfg = self._load_studio_config()
        mcp_tasks: list[dict[str, Any]] = []
        async with self._lock:
            mcp_alive = self._is_proc_alive()
            run_alive = self._is_run_alive()
            if mcp_alive and refresh_tasks and not self._run_tasks:
                try:
                    res = await self._call_tool_locked("freefall_tasks", timeout=8.0)
                    mcp_tasks = normalize_freefall_tasks(res.get("data"))
                except Exception as exc:
                    self._last_error = str(exc)
                    mcp_alive = self._is_proc_alive()
            tasks = list(self._run_tasks) if self._run_tasks else mcp_tasks
        return {
            "ok": True,
            "installed": installed,
            "active": mcp_alive or run_alive,
            "running": run_alive,
            "mode": self._current_mode,
            "provider_spec": cfg["provider_spec"],
            "base_url": cfg["base_url"],
            "app_label": self._last_app_label,
            "tasks": tasks,
            "last_error": self._last_error,
            "platform": sys.platform,
            "command": f"{resolved[0]} {' '.join(resolved[1])}".strip() if resolved else "",
        }

    async def observe(self) -> dict[str, Any]:
        async with self._lock:
            res = await self._call_tool_locked("freefall_observe", timeout=20.0)
            tasks = list(self._run_tasks)
        meta = res.get("data") if isinstance(res.get("data"), dict) else {}
        if isinstance(meta.get("label"), str):
            self._last_app_label = meta["label"]
        if not tasks:
            tasks = normalize_freefall_tasks(meta.get("tasks"))
        return {
            "ok": True,
            "active": True,
            "running": self._is_run_alive(),
            "mode": self._current_mode,
            "app_label": self._last_app_label,
            "meta": meta,
            "tasks": tasks,
            "image_base64": res.get("image_base64") or "",
            "image_mime": res.get("image_mime") or "image/jpeg",
        }

    async def set_mode(self, mode: str) -> dict[str, Any]:
        normalized = str(mode or "").strip().lower()
        if normalized not in VALID_FREEFALL_MODES:
            raise ValueError(
                f"Chế độ không hợp lệ: {mode!r}. Hợp lệ: {', '.join(VALID_FREEFALL_MODES)}"
            )
        if not self.is_installed():
            raise FreefallBridgeError(
                "Chưa cài đặt Freefall trên máy này (chạy scripts/setup_freefall.py để cài)."
            )
        async with self._lock:
            self._current_mode = normalized
            active = self._is_proc_alive() or self._is_run_alive()
        return {
            "ok": True,
            "active": active,
            "mode": self._current_mode,
            "result": {"mode": self._current_mode},
        }

    # --- Per-App Notes (~/.freefall/app-notes.json) & Episodic Memory ---

    def _read_app_notes_raw(self) -> dict[str, list[str]]:
        if not self._app_notes_path.is_file():
            return {}
        try:
            raw = json.loads(self._app_notes_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return {}
        apps = raw.get("apps") if isinstance(raw, dict) else None
        if not isinstance(apps, dict):
            return {}
        out: dict[str, list[str]] = {}
        for app_name, lines in apps.items():
            if not isinstance(app_name, str) or not app_name.strip() or not isinstance(lines, list):
                continue
            cleaned_lines = [str(x).strip()[:200] for x in lines if str(x).strip()][:5]
            if cleaned_lines:
                out[app_name.strip()] = cleaned_lines
        return out

    def _write_app_notes_raw(self, apps: dict[str, list[str]]) -> None:
        self._app_notes_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "apps": apps}
        self._app_notes_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(self._app_notes_path, 0o600)

    def _read_episodes(self) -> list[dict[str, Any]]:
        if not self._memory_path.is_file():
            return []
        try:
            raw = json.loads(self._memory_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        items = raw.get("episodes") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        return [x for x in items if isinstance(x, dict)]

    def _write_episodes(self, episodes: list[dict[str, Any]]) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "episodes": episodes[-100:],
        }
        self._memory_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with suppress(OSError):
            os.chmod(self._memory_path, 0o600)

    def _record_episode(
        self,
        *,
        intent: str,
        summary: str,
        app: str = "",
        mode: str = "drive",
        steps: list[str] | None = None,
    ) -> dict[str, Any] | None:
        clean_intent = " ".join(str(intent or "").strip().split())
        clean_summary = " ".join(str(summary or "").strip().split())
        if not clean_intent or not clean_summary:
            return None
        key_src = clean_intent.lower()
        ep_id = hashlib.sha1(key_src.encode("utf-8")).hexdigest()[:10]
        episodes = self._read_episodes()
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = next((e for e in episodes if str(e.get("id") or "") == ep_id), None)
        clean_steps = [str(s).strip()[:160] for s in (steps or []) if str(s).strip()][:5]
        if existing is not None:
            existing["lesson"] = clean_summary[:260]
            if app:
                existing["app"] = app[:80]
            if clean_steps:
                existing["steps"] = clean_steps
            existing["mode"] = mode
            existing["success_count"] = int(existing.get("success_count") or 1) + 1
            existing["last_used_at"] = now_iso
            episodes = [e for e in episodes if str(e.get("id") or "") != ep_id]
            episodes.append(existing)
            self._write_episodes(episodes)
            return existing
        entry: dict[str, Any] = {
            "id": ep_id,
            "intent": clean_intent[:200],
            "app": app[:80],
            "lesson": clean_summary[:260],
            "steps": clean_steps,
            "mode": mode,
            "success_count": 1,
            "last_used_at": now_iso,
        }
        episodes.append(entry)
        self._write_episodes(episodes)
        return entry

    def _retrieve_relevant_memories(self, query: str, *, limit: int = 2) -> list[dict[str, Any]]:
        q_tokens = _tokenize_for_memory(query)
        if not q_tokens:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        for ep in self._read_episodes():
            ep_tokens = _tokenize_for_memory(
                f"{ep.get('intent', '')} {ep.get('app', '')} {ep.get('lesson', '')}"
            )
            overlap = q_tokens & ep_tokens
            if not overlap:
                continue
            score = len(overlap) / max(1, len(q_tokens)) + min(0.3, 0.05 * int(ep.get("success_count") or 1))
            if score >= 0.35:
                scored.append((score, ep))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [ep for _, ep in scored[:limit]]

    def get_memory(self) -> dict[str, Any]:
        app_notes = self._read_app_notes_raw()
        episodes = list(reversed(self._read_episodes()))
        return {
            "ok": True,
            "app_notes": app_notes,
            "episodes": episodes[:40],
            "counts": {
                "apps": len(app_notes),
                "app_notes": sum(len(v) for v in app_notes.values()),
                "episodes": len(episodes),
            },
        }

    def add_app_note(self, app: str, note: str) -> dict[str, Any]:
        clean_app = str(app or "").strip()
        clean_note = " ".join(str(note or "").strip().split())
        if not clean_app:
            raise ValueError("Cần nhập tên ứng dụng (ví dụ: TikTok, Safari, Telegram).")
        if not clean_note:
            raise ValueError("Cần nhập nội dung ghi chú/quy tắc cho ứng dụng.")
        if len(clean_note) > 200:
            raise ValueError("Mỗi ghi chú tối đa 200 ký tự.")
        apps = self._read_app_notes_raw()
        existing_key = next((k for k in apps if k.casefold() == clean_app.casefold()), clean_app)
        if existing_key not in apps and len(apps) >= 10:
            raise ValueError("Freefall hỗ trợ tối đa 10 ứng dụng trong AppNotes.")
        lines = list(apps.get(existing_key, []))
        if clean_note not in lines:
            if len(lines) >= 5:
                raise ValueError(f"Ứng dụng '{existing_key}' đã đạt tối đa 5 quy tắc.")
            lines.append(clean_note)
        apps[existing_key] = lines
        self._write_app_notes_raw(apps)
        return self.get_memory()

    def delete_app_note(self, app: str, index: int) -> dict[str, Any]:
        clean_app = str(app or "").strip()
        apps = self._read_app_notes_raw()
        existing_key = next((k for k in apps if k.casefold() == clean_app.casefold()), None)
        if existing_key is None:
            raise ValueError(f"Không tìm thấy ứng dụng '{clean_app}'.")
        lines = list(apps[existing_key])
        if index < 0 or index >= len(lines):
            raise ValueError("Chỉ số ghi chú không hợp lệ.")
        lines.pop(index)
        if lines:
            apps[existing_key] = lines
        else:
            apps.pop(existing_key, None)
        self._write_app_notes_raw(apps)
        return self.get_memory()

    def delete_episode(self, episode_id: str) -> dict[str, Any]:
        episodes = [e for e in self._read_episodes() if str(e.get("id") or "") != str(episode_id)]
        self._write_episodes(episodes)
        return self.get_memory()

    def clear_memory(self, *, include_app_notes: bool = False) -> dict[str, Any]:
        self._write_episodes([])
        if include_app_notes:
            self._write_app_notes_raw({})
        return self.get_memory()

    # --- Instant Cross-OS Fast-Path Executor (< 0.5s, 0 LLM calls) ---

    def _detect_fast_path_action(self, text: str) -> tuple[str, dict[str, Any]] | None:
        clean = " ".join(str(text or "").strip().split())
        low = clean.lower()
        if not low:
            return None

        # 1. Audio / Volume / Media quick commands
        wants_media_key = any(
            kw in low for kw in ("tiktok", "youtube", "video", "nút âm thanh", "đang mở", "đang phát", "trình phát")
        )
        if re.search(r"\b(?:bật|mở)\s+(?:lại\s+)?(?:nút\s+)?(?:âm\s+thanh|tiếng|loa)\b|\bunmute\b", low):
            return ("audio_unmute", {"send_media_m": wants_media_key, "raw": clean})
        if re.search(r"\b(?:tắt|ngắt)\s+(?:nút\s+)?(?:âm\s+thanh|tiếng|loa)\b|\bmute\b|\bim\s+lặng\b", low):
            return ("audio_mute", {"send_media_m": wants_media_key, "raw": clean})
        if re.search(r"\b(?:tăng|to|lớn)\s+(?:âm\s+lượng|âm\s+thanh|tiếng|loa)\b|\bvolume\s+up\b", low):
            return ("audio_up", {"raw": clean})
        if re.search(r"\b(?:giảm|nhỏ|hạ)\s+(?:âm\s+lượng|âm\s+thanh|tiếng|loa)\b|\bvolume\s+down\b", low):
            return ("audio_down", {"raw": clean})
        if re.search(r"\b(?:tạm\s+dừng|dừng|phát\s+tiếp|tiếp\s+tục)\s+(?:video|nhạc|phim)\b", low):
            return ("media_toggle", {"raw": clean})

        # 2. Single-intent app / site launch (never intercept multi-step commands!)
        if not _MULTI_STEP_HINTS_RE.search(low):
            m = _SIMPLE_OPEN_RE.match(clean)
            if m:
                target_key = " ".join(m.group("target").strip().lower().split())
                spec = _FAST_PATH_APPS.get(target_key)
                if spec is not None:
                    return ("open_target", {"spec": spec, "target_key": target_key, "raw": clean})
        return None

    async def _run_os_cmd(self, cmd: list[str], *, timeout: float = 8.0) -> tuple[int, str]:
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
        }
        flags = self._creation_flags()
        if flags:
            kwargs["creationflags"] = flags
        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return int(proc.returncode or 0), out.decode("utf-8", errors="replace").strip()

    async def _execute_fast_path(self, kind: str, data: dict[str, Any]) -> str | None:
        if self._fast_path_executor is not None:
            return await self._fast_path_executor(kind, data)

        if kind == "open_target":
            spec = data["spec"]
            label = spec["label"]
            url = spec.get("url")
            if sys.platform == "darwin":
                mac_app = spec.get("mac_app")
                if mac_app:
                    app_exists = (
                        Path(f"/Applications/{mac_app}.app").exists()
                        or Path(f"/System/Applications/{mac_app}.app").exists()
                        or Path(f"/System/Library/CoreServices/{mac_app}.app").exists()
                        or (Path.home() / "Applications" / f"{mac_app}.app").exists()
                    )
                    if app_exists:
                        rc, _ = await self._run_os_cmd(["open", "-a", mac_app])
                        if rc == 0:
                            self._last_app_label = label
                            return f"Đã mở {label} ngay lập tức."
                if url:
                    rc, _ = await self._run_os_cmd(["open", url])
                    if rc == 0:
                        self._last_app_label = label
                        return f"Đã mở {label} trên trình duyệt."
                return None
            if os.name == "nt":
                target = url or spec.get("win_cmd") or ""
                if not target:
                    return None
                rc, _ = await self._run_os_cmd(["cmd", "/c", "start", "", target])
                if rc == 0:
                    self._last_app_label = label
                    return f"Đã mở {label} ngay lập tức."
                return None
            # Linux / Ubuntu
            target = url or spec.get("linux_cmd") or ""
            if not target:
                return None
            cmd = ["xdg-open", url] if url else target.split()
            if shutil.which(cmd[0]):
                rc, _ = await self._run_os_cmd(cmd)
                if rc == 0:
                    self._last_app_label = label
                    return f"Đã mở {label} ngay lập tức."
            return None

        if kind in ("audio_unmute", "audio_mute", "audio_up", "audio_down", "media_toggle"):
            if sys.platform == "darwin":
                if kind == "audio_unmute":
                    script = (
                        "set v to output volume of (get volume settings)\n"
                        "set volume without output muted\n"
                        "if v < 50 then set volume output volume 60\n"
                    )
                    await self._run_os_cmd(["osascript", "-e", script])
                    if data.get("send_media_m"):
                        await self._run_os_cmd(
                            ["osascript", "-e", 'tell application "System Events" to keystroke "m"']
                        )
                        return "Đã bật âm thanh hệ thống và gửi phím M bật tiếng trình phát."
                    return "Đã bật âm thanh hệ thống (60%)."
                if kind == "audio_mute":
                    await self._run_os_cmd(["osascript", "-e", "set volume with output muted"])
                    if data.get("send_media_m"):
                        await self._run_os_cmd(
                            ["osascript", "-e", 'tell application "System Events" to keystroke "m"']
                        )
                    return "Đã tắt âm thanh hệ thống."
                if kind == "audio_up":
                    script = (
                        "set v to output volume of (get volume settings)\n"
                        "set volume without output muted\n"
                        "set volume output volume (v + 15)\n"
                    )
                    await self._run_os_cmd(["osascript", "-e", script])
                    return "Đã tăng âm lượng lên thêm 15%."
                if kind == "audio_down":
                    script = (
                        "set v to output volume of (get volume settings)\n"
                        "set volume output volume (v - 15)\n"
                    )
                    await self._run_os_cmd(["osascript", "-e", script])
                    return "Đã giảm âm lượng xuống 15%."
                if kind == "media_toggle":
                    await self._run_os_cmd(
                        ["osascript", "-e", 'tell application "System Events" to key code 49']
                    )
                    return "Đã chuyển trạng thái phát/tạm dừng video."
            elif os.name == "nt":
                ps_map = {
                    "audio_unmute": "(New-Object -ComObject WScript.Shell).SendKeys([char]175)",
                    "audio_mute": "(New-Object -ComObject WScript.Shell).SendKeys([char]173)",
                    "audio_up": "(New-Object -ComObject WScript.Shell).SendKeys([char]175)",
                    "audio_down": "(New-Object -ComObject WScript.Shell).SendKeys([char]174)",
                    "media_toggle": "(New-Object -ComObject WScript.Shell).SendKeys(' ')",
                }
                ps_cmd = ps_map.get(kind)
                if ps_cmd:
                    rc, _ = await self._run_os_cmd(["powershell", "-NoProfile", "-Command", ps_cmd])
                    if rc == 0:
                        return "Đã điều chỉnh âm thanh ngay lập tức."
            else:
                if shutil.which("pactl"):
                    if kind == "audio_unmute":
                        await self._run_os_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "0"])
                        return "Đã bật âm thanh hệ thống."
                    if kind == "audio_mute":
                        await self._run_os_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1"])
                        return "Đã tắt âm thanh hệ thống."
                    if kind == "audio_up":
                        await self._run_os_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", "+15%"])
                        return "Đã tăng âm lượng thêm 15%."
                    if kind == "audio_down":
                        await self._run_os_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", "-15%"])
                        return "Đã giảm âm lượng xuống 15%."
        return None

    async def run_task(
        self,
        *,
        text: str = "",
        lines: list[str] | None = None,
        mode: str | None = None,
        provider: str | None = None,
        decider: str | None = None,
        replace_active: bool = False,
        from_voice: bool = False,
        engine: str | None = None,
    ) -> dict[str, Any]:
        clean_lines = [str(x).strip() for x in (lines or []) if str(x).strip()]
        raw_text = str(text or "").strip()
        clean_text, corrections = normalize_voice_command(raw_text)
        clean_text, omni_corr = normalize_omni_text(clean_text)
        for c in omni_corr:
            if c not in corrections:
                corrections.append(c)
        if not clean_lines and not clean_text:
            raise ValueError("Cần nhập yêu cầu (text) hoặc danh sách lệnh (lines) cho Freefall.")
        if from_voice and not clean_lines and is_accidental_voice_noise(clean_text):
            raise ValueError(f"Đã bỏ qua âm nhiễu ngắn ('{clean_text}'). Hãy nói rõ lệnh muốn thực hiện.")

        req_mode = self._current_mode
        if mode is not None and str(mode).strip():
            req_mode = str(mode).strip().lower()
            if req_mode not in VALID_FREEFALL_MODES:
                raise ValueError(
                    f"Chế độ không hợp lệ: {mode!r}. Hợp lệ: {', '.join(VALID_FREEFALL_MODES)}"
                )

        cfg = self._load_studio_config()
        effective_engine = str(engine or cfg.get("execution_engine") or "omni").strip().lower()
        if effective_engine not in ("omni", "freefall"):
            effective_engine = "omni"

        async with self._lock:
            if clean_lines:
                res = await self._call_tool_locked(
                    "freefall_act",
                    {"lines": clean_lines[:12]},
                    timeout=30.0,
                )
                return {
                    "ok": True,
                    "kind": "act",
                    "lane": "desktop_gui",
                    "active": True,
                    "mode": self._current_mode,
                    "result": res.get("data"),
                }

            if self._is_run_alive():
                if replace_active:
                    await self._terminate_run_locked("Đã dừng để chuyển sang tác vụ mới.")
                else:
                    active_task = next(
                        (t for t in reversed(self._run_tasks) if t.get("state") in ("running", "active")),
                        None,
                    )
                    label = (
                        f"#{active_task['task_id']} ({active_task['title']})"
                        if active_task
                        else "trước đó"
                    )
                    raise FreefallBusyError(
                        f"Freefall đang chạy tác vụ {label}. Chờ hoàn tất hoặc bấm 'Dừng khẩn cấp' rồi thử lại."
                    )

            is_live = req_mode in ("drive", "background")

            # Lane 1: Instant Fast-Path (< 0.5s, 0 LLM calls) for crisp single-intent commands in Live mode
            fp_match = self._detect_fast_path_action(clean_text) if (is_live and bool(cfg.get("fast_path_enabled", True))) else None
            if fp_match is not None:
                fp_kind, fp_data = fp_match
                fp_summary = await self._execute_fast_path(fp_kind, fp_data)
                if fp_summary:
                    tid = self._next_task_id
                    self._next_task_id += 1
                    self._current_mode = req_mode
                    self._last_error = ""
                    notes = []
                    if corrections:
                        notes.append(f"Chuẩn hóa lệnh thoại: {clean_text}")
                    notes.append(f"[Fast-Path] {fp_summary}")
                    task: dict[str, Any] = {
                        "task_id": tid,
                        "id": tid,
                        "title": clean_text,
                        "text": clean_text,
                        "mode": req_mode,
                        "lane": "fast_path",
                        "live": True,
                        "fast_path": True,
                        "provider_spec": "fast-path:os",
                        "state": "done",
                        "outcome": "completed",
                        "artifacts": [],
                        "notes": notes,
                        "started_at": datetime.now(timezone.utc).isoformat(),
                    }
                    self._run_tasks.append(task)
                    if len(self._run_tasks) > 20:
                        self._run_tasks = self._run_tasks[-20:]
                    with suppress(Exception):
                        self._record_episode(
                            intent=clean_text,
                            summary=fp_summary,
                            app=str(self._last_app_label or ""),
                            mode="fast-path",
                            steps=[fp_kind],
                        )
                    return {
                        "ok": True,
                        "kind": "task",
                        "lane": "fast_path",
                        "fast_path": True,
                        "active": self._is_proc_alive(),
                        "running": False,
                        "mode": self._current_mode,
                        "provider_spec": str(provider or cfg.get("provider_spec") or ""),
                        "normalized_text": clean_text,
                        "corrections": corrections,
                        "artifacts": [],
                        "result": dict(task),
                    }

            # Lane 2 & 3 (Omni-Command Orchestrator): Office Reports (.xlsx/.docx/.pptx) & Direct Browser Search/URL
            route_decision = classify_omni_intent(clean_text, has_fast_path_match=False)
            if effective_engine == "omni" and route_decision.lane == "office_report":
                office_res = await self.omni.execute_office_report(
                    clean_text,
                    route_decision.office_formats,
                    is_live=is_live,
                    base_url=str(cfg.get("base_url") or ""),
                    api_key=self._resolve_api_key_for_config(cfg),
                    model=str(cfg.get("model") or ""),
                )
                tid = self._next_task_id
                self._next_task_id += 1
                self._current_mode = req_mode
                self._last_error = ""
                notes = []
                if corrections:
                    notes.append(f"Chuẩn hóa lệnh thoại: {clean_text}")
                notes.append(f"[Văn phòng] {office_res['summary']}")
                task = {
                    "task_id": tid,
                    "id": tid,
                    "title": clean_text,
                    "text": clean_text,
                    "mode": req_mode,
                    "lane": "office_report",
                    "live": is_live,
                    "fast_path": True,
                    "provider_spec": f"omni-office:{cfg.get('model') or 'local'}",
                    "state": "done",
                    "outcome": "completed",
                    "artifacts": office_res.get("artifacts") or [],
                    "notes": notes,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
                self._run_tasks.append(task)
                if len(self._run_tasks) > 20:
                    self._run_tasks = self._run_tasks[-20:]
                with suppress(Exception):
                    self._record_episode(
                        intent=clean_text,
                        summary=str(office_res.get("summary") or ""),
                        app="Office Studio",
                        mode="office_report",
                        steps=[f"office:{f}" for f in route_decision.office_formats],
                    )
                return {
                    "ok": True,
                    "kind": "task",
                    "lane": "office_report",
                    "fast_path": True,
                    "active": self._is_proc_alive(),
                    "running": False,
                    "mode": self._current_mode,
                    "provider_spec": str(provider or cfg.get("provider_spec") or ""),
                    "normalized_text": clean_text,
                    "corrections": corrections,
                    "artifacts": office_res.get("artifacts") or [],
                    "result": dict(task),
                }

            if effective_engine == "omni" and route_decision.lane == "browser_web" and route_decision.browser_url:
                web_res = await self.omni.execute_browser_direct(
                    route_decision.browser_url,
                    clean_text,
                    is_live=is_live,
                )
                tid = self._next_task_id
                self._next_task_id += 1
                self._current_mode = req_mode
                self._last_error = ""
                notes = []
                if corrections:
                    notes.append(f"Chuẩn hóa lệnh thoại: {clean_text}")
                notes.append(f"[Trình duyệt] {web_res['summary']}")
                task = {
                    "task_id": tid,
                    "id": tid,
                    "title": clean_text,
                    "text": clean_text,
                    "mode": req_mode,
                    "lane": "browser_web",
                    "live": is_live,
                    "fast_path": True,
                    "provider_spec": "omni-browser:direct",
                    "state": "done" if web_res.get("ok") else "failed",
                    "outcome": "completed" if web_res.get("ok") else "failed",
                    "artifacts": [],
                    "notes": notes,
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
                self._run_tasks.append(task)
                if len(self._run_tasks) > 20:
                    self._run_tasks = self._run_tasks[-20:]
                if web_res.get("ok"):
                    with suppress(Exception):
                        self._record_episode(
                            intent=clean_text,
                            summary=str(web_res.get("summary") or ""),
                            app="Browser",
                            mode="browser_web",
                            steps=[f"open_url:{route_decision.browser_url}"],
                        )
                return {
                    "ok": bool(web_res.get("ok")),
                    "kind": "task",
                    "lane": "browser_web",
                    "fast_path": True,
                    "active": self._is_proc_alive(),
                    "running": False,
                    "mode": self._current_mode,
                    "provider_spec": str(provider or cfg.get("provider_spec") or ""),
                    "normalized_text": clean_text,
                    "corrections": corrections,
                    "artifacts": [],
                    "result": dict(task),
                }

            max_turns = int(cfg.get("max_turns") or 10)
            capture_backend = str(cfg.get("capture_backend") or "mss")
            effective_provider = str(provider or cfg.get("provider_spec") or "").strip()
            effective_decider = str(decider or cfg.get("decider") or "local").strip()

            # Inject compact learned episodic hints when memory is enabled
            prompt_for_cli = clean_text
            used_memories: list[dict[str, Any]] = []
            if bool(cfg.get("memory_enabled", True)):
                used_memories = self._retrieve_relevant_memories(clean_text, limit=2)
                if used_memories:
                    hints = "; ".join(
                        f"{m.get('intent', '')} => {m.get('lesson', '')}"
                        for m in used_memories
                    )[:360]
                    prompt_for_cli = f"{clean_text} (Gợi ý từ lần chạy thành công trước: {hints})"

            cli_args = [
                "run",
                "--capture-backend",
                capture_backend,
                *(
                    ["--live", "--yes-live", "--no-confirm", "--max-turns", str(max_turns)]
                    if is_live
                    else ["--dry-run", "--max-turns", str(min(max_turns, 6))]
                ),
            ]
            # macOS/Linux: avoid IME/CGEvent synthetic keystrokes self-interrupting typing
            if is_live and sys.platform != "win32" and bool(cfg.get("disable_tap_on_macos", True)):
                cli_args.append("--no-tap")
            if effective_provider:
                cli_args.extend(["--provider", effective_provider])
            if effective_decider:
                cli_args.extend(["--decider", effective_decider])
            cli_args.extend(["--text", prompt_for_cli])

            cli = self._resolve_cli_cmd(cli_args)
            if cli is None:
                raise FreefallBridgeError(
                    "Chưa cài đặt Freefall trên máy này (chạy scripts/setup_freefall.py để cài)."
                )
            cmd, args = cli
            run_env = self._build_env(cfg)
            if is_live and str(cfg.get("gate_profile") or "floor") == "floor":
                run_env["FREEFALL_STUDIO_ALLOW_UNKNOWN_FOCUS_RETURN"] = "1"
            if effective_decider.strip().lower() == "local":
                run_env["FREEFALL_STUDIO_ACCEPT_LOCAL_DONE"] = "1"
            prune_stale_freefall_tasks(self._freefall_data_dir / "tasks.sqlite")
            kwargs: dict[str, Any] = {
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.STDOUT,
                "env": run_env,
                "limit": 4 << 20,
            }
            flags = self._creation_flags()
            if flags:
                kwargs["creationflags"] = flags
            try:
                proc = await asyncio.create_subprocess_exec(cmd, *args, **kwargs)
            except OSError as exc:
                raise FreefallBridgeError(f"Không thể chạy Freefall ({cmd}): {exc}") from exc

            tid = self._next_task_id
            self._next_task_id += 1
            self._current_mode = req_mode
            self._last_error = ""
            initial_notes: list[str] = []
            if corrections:
                initial_notes.append(f"Chuẩn hóa lệnh thoại: {clean_text}")
            if used_memories:
                initial_notes.append(f"Đã nạp {len(used_memories)} kinh nghiệm từ Trí nhớ Freefall")
            task = {
                "task_id": tid,
                "id": tid,
                "title": clean_text,
                "text": clean_text,
                "mode": req_mode,
                "live": is_live,
                "provider_spec": effective_provider,
                "state": "running",
                "outcome": None,
                "notes": initial_notes,
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            self._run_tasks.append(task)
            if len(self._run_tasks) > 20:
                self._run_tasks = self._run_tasks[-20:]
            self._run_proc = proc
            self._run_watcher = asyncio.create_task(self._watch_run_process(task, proc))

            return {
                "ok": True,
                "kind": "task",
                "active": True,
                "running": True,
                "mode": self._current_mode,
                "provider_spec": effective_provider,
                "normalized_text": clean_text,
                "corrections": corrections,
                "result": dict(task),
            }

    async def stop(self, *, force: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {"stopped": True}
        async with self._lock:
            if self._is_run_alive():
                await self._terminate_run_locked("Đã dừng khẩn cấp.")
                result["run_terminated"] = True
            if self._is_proc_alive():
                if not force:
                    try:
                        await self._call_tool_locked("freefall_stop", timeout=5.0)
                    except Exception:
                        await self._terminate_proc_locked()
                        result["mcp_terminated"] = True
                else:
                    await self._terminate_proc_locked()
                    result["mcp_terminated"] = True
            active = self._is_proc_alive() or self._is_run_alive()
        return {
            "ok": True,
            "active": active,
            "running": self._is_run_alive(),
            "mode": self._current_mode,
            "result": result,
        }

    async def run_doctor(self) -> dict[str, Any]:
        cli = self._resolve_cli_cmd(["doctor"])
        if cli is None:
            return {
                "ok": False,
                "installed": False,
                "exit_code": 127,
                "output": "Chưa cài đặt Freefall trên máy này. Chạy `python3 scripts/setup_freefall.py` để cài đặt.",
            }
        cmd, args = cli
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "env": self._build_env(),
        }
        flags = self._creation_flags()
        if flags:
            kwargs["creationflags"] = flags
        try:
            proc = await asyncio.create_subprocess_exec(cmd, *args, **kwargs)
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            output = stdout.decode("utf-8", errors="replace").strip()
            code = int(proc.returncode or 0)
            return {
                "ok": code == 0,
                "installed": True,
                "exit_code": code,
                "output": output,
            }
        except (asyncio.TimeoutError, TimeoutError):
            return {
                "ok": False,
                "installed": True,
                "exit_code": 124,
                "output": "Lệnh `freefall doctor` quá thời gian chờ (20s).",
            }
        except OSError as exc:
            return {
                "ok": False,
                "installed": False,
                "exit_code": 1,
                "output": f"Không chạy được Freefall doctor: {exc}",
            }

    async def shutdown(self) -> None:
        async with self._lock:
            await self._terminate_run_locked("Gateway đang tắt.")
            await self._terminate_proc_locked()
