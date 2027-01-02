from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from .config import GatewayConfig, _find_agy_binary, _find_harness_cmd, _find_hq_agent_cmd, _find_muse_cmd

logger = logging.getLogger("agent_gateway.supervisor")

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
EngineKey = str  # "antigravity" | "hermes" | "harness" | "hq" | "muse"
VALID_ENGINES: tuple[str, ...] = ("antigravity", "hermes", "harness", "hq", "muse")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def find_hermes_binary(explicit: str = "", hermes_home: Path | None = None) -> str:
    """Auto-discovers the Hermes CLI binary across macOS, Windows, and Ubuntu/Linux."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        resolved = shutil.which(explicit)
        if resolved:
            return resolved

    home = Path.home()
    h_home = (hermes_home or (home / ".hermes")).expanduser()
    exe_names = ("hermes.exe", "hermes.cmd", "hermes.bat", "hermes") if sys.platform == "win32" else ("hermes",)
    candidates: list[Path] = []
    for name in exe_names:
        candidates.extend([
            h_home / "hermes-agent" / ".hermes" / "bin" / name,
            h_home / ".hermes" / "bin" / name,
            h_home / "venv" / ("Scripts" if sys.platform == "win32" else "bin") / name,
            home / ".local" / "bin" / name,
        ])
    if sys.platform != "win32":
        candidates.extend([
            Path("/opt/homebrew/bin/hermes"),
            Path("/usr/local/bin/hermes"),
        ])
    else:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        app_data = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        candidates.extend([
            local_app / "hermes" / "bin" / "hermes.exe",
            local_app / "hermes" / "bin" / "hermes-acp.exe",
            local_app / "Programs" / "Hermes" / "hermes.exe",
            app_data / "npm" / "hermes.cmd",
        ])

    for cand in candidates:
        if cand.is_file():
            return str(cand)

    found = shutil.which("hermes")
    return found or ""


def _tail_file(path: Path, max_lines: int = 120) -> list[str]:
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        lines = raw.splitlines()
        return lines[-max_lines:]
    except OSError:
        return []


class HeadlessAgentSupervisor:
    """Headless background process & ACP daemon supervisor for Antigravity, Hermes, and DeepSeek Harness.

    Inspired by `openclaw/acpx` (persistent headless ACP sessions) and `Supervisor/supervisor`
    (lifecycle management, collision guard, exponential backoff crash-loop protection).
    Allows all 3 native engines to run 24/7 with ZERO GUI IDE or terminal windows open.
    """

    MAX_RESTARTS_PER_WINDOW = 5
    RESTART_WINDOW_SECONDS = 60.0
    POLL_INTERVAL_SECONDS = 18.0

    def __init__(
        self,
        runtime: Any,
        *,
        probe_hermes_fn: Callable[[], Awaitable[bool]] | None = None,
        spawn_hermes_fn: Callable[[str], Awaitable[Any]] | None = None,
        enable_background_loop: bool = True,
    ) -> None:
        self._rt = runtime
        self._config: GatewayConfig = runtime.config
        self._probe_hermes_fn = probe_hermes_fn
        self._spawn_hermes_fn = spawn_hermes_fn
        self._enable_background_loop = enable_background_loop

        self._started_at = time.monotonic()
        self._config_path = self._config.state_dir / "supervisor.json"
        self._logs_dir = self._config.state_dir / "logs"

        self._auto_start: dict[str, bool] = {
            "antigravity": True,
            "hermes": True,
            "harness": True,
            "hq": True,
            "muse": True,
        }
        self._overrides: dict[str, str] = {
            "agy_bin": "",
            "hermes_bin": "",
            "harness_entry": "",
            "hq_agent_bin": "",
            "muse_bin": "",
        }
        self._manually_stopped: set[str] = set()
        self._restart_timestamps: dict[str, deque[float]] = {
            eng: deque(maxlen=20) for eng in VALID_ENGINES
        }
        self._last_errors: dict[str, str] = {eng: "" for eng in VALID_ENGINES}
        self._last_started_at: dict[str, str] = {eng: "" for eng in VALID_ENGINES}
        self._event_logs: dict[str, deque[str]] = {
            eng: deque(maxlen=150) for eng in VALID_ENGINES
        }
        self._hermes_proc: Any | None = None
        self._hermes_log_fh: Any | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._engine_locks: dict[str, asyncio.Lock] = {
            eng: asyncio.Lock() for eng in VALID_ENGINES
        }
        self._hermes_bin: str = ""
        self._shutting_down = False

        self._load_persisted_config()
        self._refresh_binaries()

    def _record_event(self, engine: str, message: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] [{engine}] {message}"
        if engine in self._event_logs:
            self._event_logs[engine].append(line)
        logger.info(line)

    def _load_persisted_config(self) -> None:
        if not self._config_path.is_file():
            return
        try:
            data = json.loads(self._config_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        raw_auto = data.get("auto_start")
        if isinstance(raw_auto, dict):
            for eng in VALID_ENGINES:
                if eng in raw_auto:
                    self._auto_start[eng] = bool(raw_auto[eng])
        raw_ov = data.get("overrides")
        if isinstance(raw_ov, dict):
            for k in ("agy_bin", "hermes_bin", "harness_entry", "hq_agent_bin"):
                if isinstance(raw_ov.get(k), str):
                    self._overrides[k] = raw_ov[k].strip()

    def _save_persisted_config(self) -> None:
        self._config.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "auto_start": dict(self._auto_start),
            "overrides": dict(self._overrides),
            "updated_at": _now_iso(),
        }
        self._config_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def _refresh_binaries(self) -> None:
        # Apply saved overrides without overwriting explicit test-configured empty paths unless override is set
        if self._overrides.get("agy_bin"):
            resolved_agy = _find_agy_binary(self._overrides["agy_bin"])
            if resolved_agy:
                self._config.agy_bin = resolved_agy
                if hasattr(self._rt.antigravity, "_client"):
                    self._rt.antigravity._client.reconfigure(command=[resolved_agy, "acp"])
        elif not self._config.agy_bin and self._enable_background_loop:
            # Keep whatever GatewayConfig resolved
            pass

        if self._overrides.get("harness_entry"):
            resolved_h = _find_harness_cmd("", self._overrides["harness_entry"])
            if resolved_h:
                self._config.harness_cmd = resolved_h
                if hasattr(self._rt.harness, "_client"):
                    self._rt.harness._client.reconfigure(command=resolved_h)

        if self._overrides.get("hq_agent_bin"):
            resolved_hq = _find_hq_agent_cmd(self._overrides["hq_agent_bin"], state_dir=self._config.state_dir)
            if resolved_hq:
                self._config.hq_agent_cmd = resolved_hq
                if hasattr(self._rt, "hq") and hasattr(self._rt.hq, "_client"):
                    self._rt.hq._client.reconfigure(command=resolved_hq)

        if self._overrides.get("muse_bin"):
            resolved_muse = _find_muse_cmd(self._overrides["muse_bin"], "")
            if resolved_muse:
                self._config.muse_cmd = resolved_muse
                if hasattr(self._rt, "muse") and hasattr(self._rt.muse, "_client"):
                    self._rt.muse._client.reconfigure(command=resolved_muse)

        self._hermes_bin = find_hermes_binary(
            self._overrides.get("hermes_bin", "") or os.environ.get("HERMES_BIN", ""),
            hermes_home=self._config.hermes_home,
        )

    def _can_auto_restart(self, engine: str) -> tuple[bool, float]:
        """Crash-loop guard: allow at most MAX_RESTARTS_PER_WINDOW in RESTART_WINDOW_SECONDS."""
        now = time.monotonic()
        dq = self._restart_timestamps[engine]
        while dq and (now - dq[0]) > self.RESTART_WINDOW_SECONDS:
            dq.popleft()
        if len(dq) >= self.MAX_RESTARTS_PER_WINDOW:
            wait_s = max(5.0, self.RESTART_WINDOW_SECONDS - (now - dq[0]))
            return False, wait_s
        return True, 0.0

    def _record_restart(self, engine: str) -> None:
        self._restart_timestamps[engine].append(time.monotonic())

    async def _probe_hermes_http(self) -> bool:
        if self._probe_hermes_fn is not None:
            return await self._probe_hermes_fn()
        url = f"{self._config.hermes_base_url.rstrip('/')}/v1/capabilities"
        headers: dict[str, str] = {}
        if self._config.hermes_api_key:
            headers["Authorization"] = f"Bearer {self._config.hermes_api_key}"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=0.5, read=2.0, write=2.0, pool=1.0)) as client:
                resp = await client.get(url, headers=headers)
                return resp.status_code == 200
        except Exception:
            return False

    def _is_managed_hermes_alive(self) -> bool:
        return self._hermes_proc is not None and self._hermes_proc.poll() is None

    def _has_hermes_acp(self) -> bool:
        fb = getattr(self._rt.hermes, "_acp_fallback", None)
        return bool(fb and getattr(fb, "is_configured", False))

    def _is_hermes_acp_running(self) -> bool:
        fb = getattr(self._rt.hermes, "_acp_fallback", None)
        client = getattr(fb, "_client", None) if fb else None
        return bool(client and getattr(client, "is_running", False))

    def _hermes_api_server_enabled(self) -> bool:
        from .config import _parse_env_file

        env_path = self._config.hermes_home / ".env"
        parsed = _parse_env_file(env_path) if env_path.is_file() else {}
        val = (os.environ.get("API_SERVER_ENABLED") or parsed.get("API_SERVER_ENABLED") or "").strip().lower()
        return val in ("1", "true", "yes", "on")

    async def _start_hermes_acp_headless(self) -> bool:
        fb = getattr(self._rt.hermes, "_acp_fallback", None)
        client = getattr(fb, "_client", None) if fb else None
        if client is None:
            return False
        cmd_str = " ".join(self._config.hermes_acp_cmd)
        self._record_event("hermes", f"Khởi chạy ngầm Hermes ACP Headless ({cmd_str})...")
        await client.ensure_started()
        self._last_errors["hermes"] = ""
        self._last_started_at["hermes"] = _now_iso()
        self._record_event("hermes", "Hermes ACP Headless đã sẵn sàng chạy ngầm (không phụ thuộc Telegram / API 8642).")
        return True

    async def _spawn_hermes_process(self, hermes_bin: str) -> Any:
        if self._spawn_hermes_fn is not None:
            return await self._spawn_hermes_fn(hermes_bin)

        log_dir = self._config.hermes_home / "logs"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "gateway.log"
        except OSError:
            self._logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = self._logs_dir / "hermes.log"

        if self._hermes_log_fh is not None:
            with suppress(Exception):
                self._hermes_log_fh.close()
        self._hermes_log_fh = log_path.open("a", encoding="utf-8", errors="replace")

        env = dict(os.environ)
        env["HERMES_HOME"] = str(self._config.hermes_home)
        env["HERMES_SUPERVISED_CHILD"] = "1"
        env["PYTHONUNBUFFERED"] = "1"

        cmd = [hermes_bin, "gateway", "run", "--external-supervisor"]
        if sys.platform == "win32" and hermes_bin.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]

        cwd = str(self._config.hermes_home) if self._config.hermes_home.is_dir() else str(Path.home())
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.DEVNULL,
            "stdout": self._hermes_log_fh,
            "stderr": subprocess.STDOUT,
            "env": env,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        return subprocess.Popen(cmd, **kwargs)

    async def _terminate_managed_hermes(self) -> None:
        proc = self._hermes_proc
        self._hermes_proc = None
        if proc is not None and proc.poll() is None:
            with suppress(Exception):
                proc.terminate()
            for _ in range(15):
                if proc.poll() is not None:
                    break
                await asyncio.sleep(0.2)
            if proc.poll() is None:
                with suppress(Exception):
                    proc.kill()
        if self._hermes_log_fh is not None:
            with suppress(Exception):
                self._hermes_log_fh.close()
            self._hermes_log_fh = None

    async def start_engine(self, engine: str, *, manual: bool = True) -> dict[str, Any]:
        eng = engine.strip().lower()
        if eng not in VALID_ENGINES:
            raise ValueError(f"Engine không hợp lệ: {engine}")
        if manual:
            self._manually_stopped.discard(eng)

        async with self._engine_locks[eng]:
            if not manual:
                ok, wait_s = self._can_auto_restart(eng)
                if not ok:
                    self._last_errors[eng] = f"Tạm dừng tự khởi chạy {int(wait_s)}s để chống crash-loop."
                    return await self.get_engine_status(eng)

            if eng == "antigravity":
                if not self._config.agy_bin:
                    self._last_errors[eng] = "Chưa tìm thấy binary 'agy' trên máy này."
                    return await self.get_engine_status(eng)
                if self._rt.antigravity._client.is_running:
                    self._last_errors[eng] = ""
                    return await self.get_engine_status(eng)
                self._record_restart(eng)
                self._record_event(eng, f"Khởi chạy ngầm Antigravity ACP ({self._config.agy_bin})...")
                try:
                    await self._rt.antigravity._client.ensure_started()
                    self._last_errors[eng] = ""
                    self._last_started_at[eng] = _now_iso()
                    self._record_event(eng, "Antigravity ACP đã sẵn sàng chạy ngầm (Headless).")
                except Exception as exc:
                    self._last_errors[eng] = str(exc)[:240]
                    self._record_event(eng, f"Không thể khởi chạy ngầm Antigravity ACP: {exc}")
                return await self.get_engine_status(eng)

            if eng == "harness":
                if not self._config.harness_cmd:
                    self._last_errors[eng] = "Chưa tìm thấy DeepSeek Harness (dsh / bin.js) trên máy này."
                    return await self.get_engine_status(eng)
                if self._rt.harness._client.is_running:
                    self._last_errors[eng] = ""
                    return await self.get_engine_status(eng)
                self._record_restart(eng)
                self._record_event(eng, f"Khởi chạy ngầm DeepSeek Harness ACP ({' '.join(self._config.harness_cmd)})...")
                try:
                    await self._rt.harness._client.ensure_started()
                    self._last_errors[eng] = ""
                    self._last_started_at[eng] = _now_iso()
                    self._record_event(eng, "DeepSeek Harness ACP đã sẵn sàng chạy ngầm (Headless).")
                except Exception as exc:
                    self._last_errors[eng] = str(exc)[:240]
                    self._record_event(eng, f"Không thể khởi chạy ngầm DeepSeek Harness: {exc}")
                return await self.get_engine_status(eng)

            if eng == "hq":
                if not self._config.hq_agent_cmd:
                    self._last_errors[eng] = "Chưa tìm thấy binary 'hq-agent' trên máy này."
                    return await self.get_engine_status(eng)
                if self._rt.hq._client.is_running:
                    self._last_errors[eng] = ""
                    return await self.get_engine_status(eng)
                self._record_restart(eng)
                self._record_event(eng, f"Khởi chạy ngầm HQ Agent Rust ACP ({' '.join(self._config.hq_agent_cmd)})...")
                try:
                    await self._rt.hq._client.ensure_started()
                    self._last_errors[eng] = ""
                    self._last_started_at[eng] = _now_iso()
                    self._record_event(eng, "HQ Agent (Rust ACP) đã sẵn sàng chạy ngầm siêu nhẹ.")
                except Exception as exc:
                    self._last_errors[eng] = str(exc)[:240]
                    self._record_event(eng, f"Không thể khởi chạy ngầm HQ Agent: {exc}")
                return await self.get_engine_status(eng)

            if eng == "muse":
                if not self._config.muse_cmd:
                    if await self._rt.muse._probe_switch_google(force=True):
                        self._last_errors[eng] = ""
                        self._last_started_at[eng] = _now_iso()
                        self._record_event(eng, f"Muse AI sẵn sàng qua Switch Google ({self._rt.muse.http_base_url}).")
                        return await self.get_engine_status(eng)
                    self._last_errors[eng] = "Chưa kết nối được Switch Google (muse_web::*) hoặc Muse CLI."
                    return await self.get_engine_status(eng)
                if self._rt.muse._client.is_running:
                    self._last_errors[eng] = ""
                    return await self.get_engine_status(eng)
                self._record_restart(eng)
                self._record_event(eng, f"Khởi chạy ngầm Muse AI ACP ({' '.join(self._config.muse_cmd)})...")
                try:
                    await self._rt.muse._client.ensure_started()
                    self._last_errors[eng] = ""
                    self._last_started_at[eng] = _now_iso()
                    self._record_event(eng, "Muse AI ACP đã sẵn sàng chạy ngầm.")
                except Exception as exc:
                    self._last_errors[eng] = str(exc)[:240]
                    self._record_event(eng, f"Không thể khởi chạy ngầm Muse AI: {exc}")
                return await self.get_engine_status(eng)

            # Hermes Agent headless (prefer existing HTTP 8642, otherwise headless ACP or HTTP gateway)
            if await self._probe_hermes_http():
                self._last_errors[eng] = ""
                await self._rt.hermes.reconnect()
                return await self.get_engine_status(eng)

            if self._is_hermes_acp_running():
                self._last_errors[eng] = ""
                return await self.get_engine_status(eng)

            # When HTTP API Server isn't explicitly enabled in ~/.hermes/.env (or on Windows where
            # `hermes gateway run` fails on revoked Telegram tokens / broken uv trampolines),
            # run Hermes via its official headless ACP stdio server directly.
            if self._spawn_hermes_fn is None and self._has_hermes_acp() and not self._hermes_api_server_enabled():
                self._record_restart(eng)
                try:
                    await self._start_hermes_acp_headless()
                except Exception as exc:
                    self._last_errors[eng] = str(exc)[:240]
                    self._record_event(eng, f"Không thể khởi chạy ngầm Hermes ACP: {exc}")
                return await self.get_engine_status(eng)

            if not self._hermes_bin:
                if self._has_hermes_acp():
                    self._record_restart(eng)
                    try:
                        await self._start_hermes_acp_headless()
                    except Exception as exc:
                        self._last_errors[eng] = str(exc)[:240]
                        self._record_event(eng, f"Không thể khởi chạy ngầm Hermes ACP: {exc}")
                    return await self.get_engine_status(eng)
                self._last_errors[eng] = "Chưa tìm thấy binary 'hermes' trên máy này."
                return await self.get_engine_status(eng)

            if self._is_managed_hermes_alive():
                return await self.get_engine_status(eng)

            self._record_restart(eng)
            self._record_event(eng, f"Khởi chạy ngầm Hermes API Server ({self._hermes_bin} gateway run)...")
            try:
                self._hermes_proc = await self._spawn_hermes_process(self._hermes_bin)
                self._last_started_at[eng] = _now_iso()
                # Wait briefly for HTTP port 8642 to become ready
                ready = False
                for _ in range(16):
                    if await self._probe_hermes_http():
                        ready = True
                        break
                    if not self._is_managed_hermes_alive():
                        break
                    await asyncio.sleep(0.5)
                if ready:
                    self._last_errors[eng] = ""
                    await self._rt.hermes.reconnect()
                    self._record_event(eng, f"Hermes API Server đã lên sóng ngầm tại {self._config.hermes_base_url}.")
                elif not self._is_managed_hermes_alive():
                    code = getattr(self._hermes_proc, "returncode", "?")
                    # Automatic seamless fallback to Hermes ACP Headless if `hermes gateway run` exited early
                    if self._spawn_hermes_fn is None and self._has_hermes_acp():
                        self._record_event(
                            eng,
                            f"Hermes gateway thoát sớm (exit code {code}); tự động chuyển sang Hermes ACP Headless...",
                        )
                        try:
                            await self._start_hermes_acp_headless()
                            return await self.get_engine_status(eng)
                        except Exception as acp_exc:
                            self._last_errors[eng] = f"Hermes thoát sớm (exit {code}); ACP fallback lỗi: {acp_exc}"[:240]
                            self._record_event(eng, self._last_errors[eng])
                            return await self.get_engine_status(eng)
                    self._last_errors[eng] = f"Hermes thoát sớm (exit code {code}). Xem log Hermes để kiểm tra."
                    self._record_event(eng, self._last_errors[eng])
                else:
                    self._last_errors[eng] = "Hermes đang khởi động ngầm (chờ cổng API 8642 sẵn sàng)..."
            except Exception as exc:
                self._last_errors[eng] = str(exc)[:240]
                self._record_event(eng, f"Lỗi khởi chạy ngầm Hermes: {exc}")
            return await self.get_engine_status(eng)

    async def stop_engine(self, engine: str) -> dict[str, Any]:
        eng = engine.strip().lower()
        if eng not in VALID_ENGINES:
            raise ValueError(f"Engine không hợp lệ: {engine}")
        self._manually_stopped.add(eng)
        async with self._engine_locks[eng]:
            self._record_event(eng, "Dừng tiến trình chạy ngầm theo yêu cầu.")
            if eng == "antigravity":
                with suppress(Exception):
                    await self._rt.antigravity._client.close()
            elif eng == "harness":
                with suppress(Exception):
                    await self._rt.harness._client.close()
            elif eng == "hq":
                with suppress(Exception):
                    await self._rt.hq._client.close()
            elif eng == "muse":
                with suppress(Exception):
                    await self._rt.muse._client.close()
            elif eng == "hermes":
                await self._terminate_managed_hermes()
                fb = getattr(self._rt.hermes, "_acp_fallback", None)
                if fb is not None and getattr(fb, "_client", None) is not None:
                    with suppress(Exception):
                        await fb._client.close()
            return await self.get_engine_status(eng)

    async def restart_engine(self, engine: str) -> dict[str, Any]:
        eng = engine.strip().lower()
        if eng not in VALID_ENGINES:
            raise ValueError(f"Engine không hợp lệ: {engine}")
        await self.stop_engine(eng)
        await asyncio.sleep(0.4)
        return await self.start_engine(eng, manual=True)

    async def update_config(
        self,
        *,
        auto_start: dict[str, bool] | None = None,
        overrides: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if isinstance(auto_start, dict):
            for eng in VALID_ENGINES:
                if eng in auto_start:
                    val = bool(auto_start[eng])
                    self._auto_start[eng] = val
                    if val:
                        self._manually_stopped.discard(eng)
        if isinstance(overrides, dict):
            for key in ("agy_bin", "hermes_bin", "harness_entry", "hq_agent_bin", "muse_bin"):
                if key in overrides and overrides[key] is not None:
                    self._overrides[key] = str(overrides[key]).strip()
        self._save_persisted_config()
        self._refresh_binaries()
        return await self.get_status()

    async def get_engine_status(self, engine: str) -> dict[str, Any]:
        eng = engine.strip().lower()
        restarts = len(self._restart_timestamps.get(eng, ()))
        auto_on = self._auto_start.get(eng, True)

        if eng == "antigravity":
            installed = bool(self._config.agy_bin)
            running = bool(getattr(self._rt.antigravity, "_client", None) and self._rt.antigravity._client.is_running)
            proc = getattr(self._rt.antigravity._client, "_proc", None) if hasattr(self._rt.antigravity, "_client") else None
            pid = getattr(proc, "pid", None) if (running and proc is not None) else None
            mode = "managed_headless" if running else ("not_installed" if not installed else "stopped")
            details = "Đang chạy ngầm ACP (không cần mở Antigravity IDE)" if running else (
                "Chưa cài Antigravity CLI (agy)" if not installed else (
                    self._last_errors[eng] or "Sẵn sàng khởi chạy ngầm"
                )
            )
            return {
                "id": "antigravity",
                "name": "Antigravity IDE (ACP)",
                "installed": installed,
                "running": running,
                "mode": mode,
                "pid": pid,
                "binary_path": self._config.agy_bin or "",
                "auto_start": auto_on,
                "restart_count": restarts,
                "last_started_at": self._last_started_at[eng],
                "last_error": self._last_errors[eng],
                "details": details,
            }

        if eng == "harness":
            installed = bool(self._config.harness_cmd)
            running = bool(getattr(self._rt.harness, "_client", None) and self._rt.harness._client.is_running)
            proc = getattr(self._rt.harness._client, "_proc", None) if hasattr(self._rt.harness, "_client") else None
            pid = getattr(proc, "pid", None) if (running and proc is not None) else None
            mode = "managed_headless" if running else ("not_installed" if not installed else "stopped")
            cmd_str = " ".join(self._config.harness_cmd)
            details = "Đang chạy ngầm ACP (không cần mở Terminal Harness)" if running else (
                "Chưa tìm thấy DeepSeek Harness (dsh / bin.js)" if not installed else (
                    self._last_errors[eng] or "Sẵn sàng khởi chạy ngầm"
                )
            )
            return {
                "id": "harness",
                "name": "DeepSeek Harness (ACP)",
                "installed": installed,
                "running": running,
                "mode": mode,
                "pid": pid,
                "binary_path": cmd_str,
                "auto_start": auto_on,
                "restart_count": restarts,
                "last_started_at": self._last_started_at[eng],
                "last_error": self._last_errors[eng],
                "details": details,
            }

        if eng == "hq":
            installed = bool(self._config.hq_agent_cmd)
            running = bool(getattr(self._rt.hq, "_client", None) and self._rt.hq._client.is_running)
            proc = getattr(self._rt.hq._client, "_proc", None) if hasattr(self._rt.hq, "_client") else None
            pid = getattr(proc, "pid", None) if (running and proc is not None) else None
            mode = "managed_headless" if running else ("not_installed" if not installed else "stopped")
            cmd_str = " ".join(self._config.hq_agent_cmd)
            details = "Đang chạy ngầm HQ Agent Rust ACP (siêu nhẹ, hỗ trợ Custom API & MCP)" if running else (
                "Chưa cài binary hq-agent trên máy này" if not installed else (
                    self._last_errors[eng] or "Sẵn sàng khởi chạy ngầm"
                )
            )
            return {
                "id": "hq",
                "name": "HQ Agent (Rust ACP)",
                "installed": installed,
                "running": running,
                "mode": mode,
                "pid": pid,
                "binary_path": cmd_str,
                "auto_start": auto_on,
                "restart_count": restarts,
                "last_started_at": self._last_started_at[eng],
                "last_error": self._last_errors[eng],
                "details": details,
            }

        if eng == "muse":
            if self._config.muse_cmd:
                installed = True
                running = bool(getattr(self._rt.muse, "_client", None) and self._rt.muse._client.is_running)
                proc = getattr(self._rt.muse._client, "_proc", None) if hasattr(self._rt.muse, "_client") else None
                pid = getattr(proc, "pid", None) if (running and proc is not None) else None
                mode = "managed_headless" if running else "stopped"
                cmd_str = " ".join(self._config.muse_cmd)
                details = "Đang chạy ngầm Muse AI ACP" if running else (self._last_errors[eng] or "Sẵn sàng khởi chạy ngầm")
                name = "Muse AI (ACP)"
            else:
                http_ok = bool(getattr(self._rt.muse, "http_available", False))
                installed = http_ok
                running = http_ok
                pid = None
                mode = "switch_google_http" if http_ok else "not_installed"
                cmd_str = getattr(self._rt.muse, "http_base_url", "") or ""
                details = (
                    f"Đang kết nối Muse AI qua Switch Google ({cmd_str})"
                    if http_ok
                    else (self._last_errors[eng] or "Chưa kết nối được Switch Google (muse_web::*) hoặc Muse CLI")
                )
                name = "Muse AI (Switch Google)"
            return {
                "id": "muse",
                "name": name,
                "installed": installed,
                "running": running,
                "mode": mode,
                "pid": pid,
                "binary_path": cmd_str,
                "auto_start": auto_on,
                "restart_count": restarts,
                "last_started_at": self._last_started_at[eng],
                "last_error": self._last_errors[eng],
                "details": details,
            }

        # hermes
        http_ok = await self._probe_hermes_http()
        acp_ok = self._is_hermes_acp_running()
        managed_alive = self._is_managed_hermes_alive()
        installed = bool(self._hermes_bin) or self._has_hermes_acp() or http_ok
        bin_display = self._hermes_bin or " ".join(self._config.hermes_acp_cmd)
        if http_ok:
            mode = "managed_headless" if managed_alive else "external_running"
            pid = getattr(self._hermes_proc, "pid", None) if managed_alive else None
            details = (
                f"Đang chạy ngầm do Connector quản lý ({self._config.hermes_base_url})"
                if managed_alive
                else f"Đang chạy ngầm bởi dịch vụ hệ thống ({self._config.hermes_base_url})"
            )
        elif acp_ok:
            fb = getattr(self._rt.hermes, "_acp_fallback", None)
            acp_proc = getattr(getattr(fb, "_client", None), "_proc", None) if fb else None
            mode = "managed_headless"
            pid = getattr(acp_proc, "pid", None) if acp_proc is not None else None
            bin_display = " ".join(self._config.hermes_acp_cmd) or bin_display
            details = "Đang chạy ngầm ACP Headless (không cần mở Hermes / miễn nhiễm lỗi Telegram)"
        elif managed_alive:
            mode = "starting"
            pid = getattr(self._hermes_proc, "pid", None)
            details = "Đang khởi động ngầm cổng API 8642..."
        elif not installed:
            mode = "not_installed"
            pid = None
            details = "Chưa tìm thấy binary 'hermes' trên máy này"
        else:
            mode = "stopped"
            pid = None
            details = self._last_errors[eng] or "Sẵn sàng khởi chạy ngầm"

        return {
            "id": "hermes",
            "name": "Hermes Agent (ACP / API)",
            "installed": installed,
            "running": http_ok or acp_ok,
            "mode": mode,
            "pid": pid,
            "binary_path": bin_display,
            "auto_start": auto_on,
            "restart_count": restarts,
            "last_started_at": self._last_started_at[eng],
            "last_error": self._last_errors[eng],
            "details": details,
        }

    async def get_status(self) -> dict[str, Any]:
        from . import __version__

        engines = await asyncio.gather(*(self.get_engine_status(e) for e in VALID_ENGINES))
        spoke = self._rt.relay_spoke
        relay_connected = bool(spoke and getattr(spoke, "connected", False))
        is_hub = bool(self._config.public_tunnel_url and not self._config.relay_hub_url)
        return {
            "ok": True,
            "gateway_version": __version__,
            "uptime_seconds": int(max(0.0, time.monotonic() - self._started_at)),
            "host_os": f"{platform.system()} {platform.release()}",
            "machine_id": self._config.relay_machine_id or ("hub" if is_hub else ""),
            "machine_name": self._config.host_display_name or self._config.relay_machine_name or platform.node(),
            "is_hub": is_hub,
            "relay_hub_url": self._config.relay_hub_url or self._config.public_tunnel_url or "",
            "relay_connected": True if is_hub else relay_connected,
            "auto_start": dict(self._auto_start),
            "overrides": dict(self._overrides),
            "engines": list(engines),
        }

    def read_logs(self, source: str = "gateway", tail: int = 120) -> dict[str, Any]:
        src = (source or "gateway").strip().lower()
        limit = max(10, min(500, int(tail)))
        lines: list[str] = []

        if src == "gateway":
            for cand in (
                self._config.state_dir / "gateway.log",
                self._config.state_dir / "gateway.out.log",
                self._config.state_dir / "gateway.err.log",
            ):
                if cand.is_file():
                    lines.extend(_tail_file(cand, max_lines=limit))
            if not lines:
                lines = ["(Chưa có log Gateway cục bộ)"]
        elif src == "hermes":
            for cand in (
                self._config.hermes_home / "logs" / "gateway.log",
                self._logs_dir / "hermes.log",
            ):
                if cand.is_file():
                    lines = _tail_file(cand, max_lines=limit)
                    break
            fb = getattr(self._rt.hermes, "_acp_fallback", None)
            acp_stderr = list(getattr(getattr(fb, "_client", None), "_last_stderr", []) or []) if fb else []
            lines = (lines + acp_stderr + list(self._event_logs["hermes"]))[-limit:]
        elif src == "antigravity":
            stderr_lines = list(getattr(getattr(self._rt.antigravity, "_client", None), "_last_stderr", []) or [])
            lines = (list(self._event_logs["antigravity"]) + stderr_lines)[-limit:]
        elif src == "harness":
            stderr_lines = list(getattr(getattr(self._rt.harness, "_client", None), "_last_stderr", []) or [])
            lines = (list(self._event_logs["harness"]) + stderr_lines)[-limit:]
        elif src == "hq":
            stderr_lines = list(getattr(getattr(self._rt.hq, "_client", None), "_last_stderr", []) or [])
            lines = (list(self._event_logs["hq"]) + stderr_lines)[-limit:]
        else:
            raise ValueError(f"Nguồn log không hợp lệ: {source}")

        return {
            "ok": True,
            "source": src,
            "lines": lines[-limit:],
        }

    async def reconcile_once(self) -> None:
        """Checks all 3 engines once and ensures every auto_start-enabled installed engine is alive headless."""
        if self._shutting_down:
            return
        for eng in VALID_ENGINES:
            if self._shutting_down:
                return
            if not self._auto_start.get(eng, True) or eng in self._manually_stopped:
                continue
            if eng == "antigravity":
                if self._config.agy_bin and not self._rt.antigravity._client.is_running:
                    await self.start_engine("antigravity", manual=False)
            elif eng == "harness":
                if self._config.harness_cmd and not self._rt.harness._client.is_running:
                    await self.start_engine("harness", manual=False)
            elif eng == "hq":
                if self._config.hq_agent_cmd and not self._rt.hq._client.is_running:
                    await self.start_engine("hq", manual=False)
            elif eng == "muse":
                if self._config.muse_cmd and not self._rt.muse._client.is_running:
                    await self.start_engine("muse", manual=False)
            elif eng == "hermes":
                if (self._hermes_bin or self._has_hermes_acp()) and not self._is_managed_hermes_alive() and not self._is_hermes_acp_running():
                    if not await self._probe_hermes_http():
                        await self.start_engine("hermes", manual=False)

    def start(self) -> None:
        if not self._enable_background_loop:
            return
        if os.environ.get("AGENT_SUPERVISOR_DISABLED", "").strip().lower() in ("1", "true", "yes"):
            return
        if self._loop_task is not None and not self._loop_task.done():
            return

        async def _loop() -> None:
            # Small boot delay so uvicorn finishes binding port 8765 first
            await asyncio.sleep(2.5)
            while not self._shutting_down:
                try:
                    await self.reconcile_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Supervisor reconcile error: %s", exc)
                await asyncio.sleep(self.POLL_INTERVAL_SECONDS)

        self._loop_task = asyncio.create_task(_loop())

    async def shutdown(self) -> None:
        self._shutting_down = True
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._loop_task
        self._loop_task = None
        await self._terminate_managed_hermes()
