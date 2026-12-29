#!/usr/bin/env python3
"""
Agent Command Gateway — Silent Background Watchdog & Auto-Updater (Windows / Cross-Platform).

On Windows, invoked via `.venv\\Scripts\\pythonw.exe gateway_watchdog.pyw` so ZERO black
CMD/PowerShell console window ever appears on the user's desktop.

Features:
  1. Launches `uvicorn agent_gateway.app:app` silently (`CREATE_NO_WINDOW = 0x08000000`)
     with unbuffered output (`python -u`) appended to `~/.agent-command/gateway.log`.
  2. Automatically restarts the Gateway after 3 seconds if it ever crashes/exits.
  3. Checks Hub `GET /v1/updates/latest` on startup (+15s) and every 30 minutes:
     - Compares remote `gateway.version` against local `runtime/VERSION`.
     - Downloads `AgentCommand-1Click.zip`, verifies SHA-256, checks Zip-Slip safety.
     - Backs up current `runtime/gateway` -> `runtime/gateway.bak`.
     - Replaces `gateway/` + `scripts/` + `VERSION` (runs `pip` only if `requirements.txt` changed).
     - Restarts uvicorn and checks `/health` for 15s; automatically rolls back on failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
UPDATE_CHECK_INTERVAL_SECONDS = 1800.0  # 30 minutes
INITIAL_UPDATE_DELAY_SECONDS = 15.0
HEALTH_WAIT_SECONDS = 15.0
HEALTH_POLL_INTERVAL_SECONDS = 20.0
HEALTH_STARTUP_GRACE_SECONDS = 30.0
MAX_CONSECUTIVE_HEALTH_FAILURES = 3


def _is_pid_running(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_semver(version: str) -> tuple[int, ...]:
    cleaned = (version or "").strip().lstrip("vV")
    if "+" in cleaned:
        cleaned = cleaned.split("+", 1)[0]
    if "-" in cleaned:
        cleaned = cleaned.split("-", 1)[0]
    out: list[int] = []
    for seg in cleaned.split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        out.append(int(digits) if digits else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(131072)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _read_env(env_file: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    try:
        if not env_file.is_file():
            return data
        for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.lstrip("\ufeff").strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return data


def _log(log_file: Path, msg: str) -> None:
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8", errors="replace") as f:
            f.write(f"[{_now()}] [Watchdog] {msg}\n")
    except OSError:
        pass


def _build_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    if os.name == "nt":
        userprofile = env.get("USERPROFILE", str(Path.home()))
        localappdata = env.get("LOCALAPPDATA", "")
        appdata = env.get("APPDATA", "")
        extras = [
            f"{userprofile}\\.gemini\\bin",
            f"{localappdata}\\Programs\\Antigravity IDE",
            f"{localappdata}\\Programs\\Antigravity",
            f"{appdata}\\npm",
            f"{userprofile}\\.local\\bin",
        ]
        env["PATH"] = ";".join(p for p in extras if p) + ";" + env.get("PATH", "")
    else:
        home = str(Path.home())
        extras = [
            f"{home}/.gemini/bin",
            f"{home}/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
        cur_parts = [p for p in env.get("PATH", "").split(":") if p]
        merged: list[str] = []
        for p in extras + cur_parts:
            if p and p not in merged:
                merged.append(p)
        env["PATH"] = ":".join(merged)
    return env


def _local_health_ok(port: int) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health", method="GET")
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _wait_for_health(port: int, timeout_s: float = HEALTH_WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _local_health_ok(port):
            return True
        time.sleep(0.6)
    return False


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (dest_dir / member.filename).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise RuntimeError(f"Blocked unsafe zip entry: {member.filename}")
        zf.extractall(dest_dir)
    # Locate root containing gateway/
    if (dest_dir / "gateway").is_dir():
        return dest_dir
    for child in dest_dir.iterdir():
        if child.is_dir() and (child / "gateway").is_dir():
            return child
    raise RuntimeError("Không tìm thấy thư mục gateway/ trong gói cập nhật.")


def _fetch_latest_gateway_update(env_map: dict[str, str]) -> dict[str, Any] | None:
    hub_url = (env_map.get("RELAY_HUB_URL") or "").rstrip("/")
    token = (env_map.get("RELAY_HUB_TOKEN") or env_map.get("GATEWAY_API_TOKEN") or "").strip()
    if not hub_url or not token:
        return None
    req = urllib.request.Request(
        f"{hub_url}/v1/updates/latest",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=12.0) as resp:
        if resp.status != 200:
            return None
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    gw = payload.get("gateway")
    if not isinstance(gw, dict) or not gw.get("available"):
        return None
    gw["_hub_url"] = hub_url
    gw["_token"] = token
    return gw


def _copy_tree_replace(src: Path, dst: Path, *, ignore_names: set[str]) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    # Remove old files/dirs except ignored
    for item in list(dst.iterdir()):
        if item.name in ignore_names:
            continue
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            try:
                item.unlink()
            except OSError:
                pass
    for item in src.iterdir():
        if item.name in ignore_names:
            continue
        target = dst / item.name
        if item.is_dir():
            shutil.copytree(item, target, ignore=shutil.ignore_patterns(*ignore_names))
        else:
            shutil.copy2(item, target)


def _download_and_stage_update(
    gw_info: dict[str, Any],
    *,
    stage_root: Path,
    log_file: Path,
) -> Path:
    hub_url = str(gw_info["_hub_url"]).rstrip("/")
    token = str(gw_info["_token"])
    dl_path = str(gw_info.get("download_path") or "/v1/updates/download/gateway")
    expected_sha = str(gw_info.get("sha256") or "").strip().lower()
    zip_file = stage_root / "update.zip"

    req = urllib.request.Request(
        f"{hub_url}{dl_path}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=90.0) as resp, zip_file.open("wb") as out:
        shutil.copyfileobj(resp, out)

    actual_sha = _sha256_file(zip_file).lower()
    if expected_sha and actual_sha != expected_sha:
        raise RuntimeError(f"SHA-256 mismatch: expected {expected_sha[:12]}, got {actual_sha[:12]}")

    extract_dir = stage_root / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    pkg_root = _safe_extract_zip(zip_file, extract_dir)
    _log(log_file, f"Verified Gateway update v{gw_info.get('version')} (SHA256 {actual_sha[:10]}).")
    return pkg_root


def _sync_hq_agent_binary(pkg_root: Path, state_dir: Path, log_file: Path) -> bool:
    """Sync bundled pure-Rust hq-agent binary safely (fresh inode on macOS ARM64; unlock on Windows)."""
    import platform as _plat

    bin_src_dir = pkg_root / "bin"
    if not bin_src_dir.is_dir():
        return False
    sys_name = _plat.system().lower()
    if os.name == "nt" or sys_name == "windows":
        candidates = ("hq-agent.exe", "hq-agent-windows-x64.exe")
        dst_name = "hq-agent.exe"
    elif sys_name == "darwin":
        candidates = ("hq-agent-macos-arm64", "hq-agent")
        dst_name = "hq-agent"
    else:
        candidates = ("hq-agent-linux-x64", "hq-agent")
        dst_name = "hq-agent"

    src_bin = next((bin_src_dir / c for c in candidates if (bin_src_dir / c).is_file()), None)
    if src_bin is None:
        return False

    dst_dir = state_dir / "bin"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_bin = dst_dir / dst_name
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/IM", "hq-agent.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                timeout=6,
            )
            time.sleep(0.3)
        # Always unlink existing binary first so macOS ARM64 gets a fresh inode (prevents SIGKILL 137)
        if dst_bin.exists():
            dst_bin.unlink()
        shutil.copy2(src_bin, dst_bin)
        if os.name != "nt":
            dst_bin.chmod(0o755)
        _log(log_file, f"Synced hq-agent binary -> {dst_bin}")
        return True
    except Exception as exc:
        _log(log_file, f"Warning: could not sync hq-agent binary: {exc}")
        return False


def _terminate_proc(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=8.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=4.0)
        except Exception:
            pass


def _spawn_uvicorn(
    venv_py: Path,
    gateway_dir: Path,
    log_file: Path,
    bind_host: str,
    port: int,
    env: dict[str, str],
) -> tuple[subprocess.Popen[Any], Any]:
    log_fh = log_file.open("a", encoding="utf-8", errors="replace")
    cmd = [
        str(venv_py),
        "-u",
        "-m",
        "uvicorn",
        "agent_gateway.app:app",
        "--host",
        bind_host,
        "--port",
        str(port),
    ]
    kwargs: dict[str, Any] = {
        "cwd": str(gateway_dir),
        "stdin": subprocess.DEVNULL,
        "stdout": log_fh,
        "stderr": subprocess.STDOUT,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, **kwargs)
    return proc, log_fh


def main() -> None:
    state_dir = Path.home() / ".agent-command"
    runtime_dir = state_dir / "runtime"
    gateway_dir = runtime_dir / "gateway"
    scripts_dir = runtime_dir / "scripts"
    version_file = runtime_dir / "VERSION"
    env_file = state_dir / "gateway.env"
    log_file = state_dir / "gateway.log"
    pid_file = state_dir / "gateway_watchdog.pid"

    if os.name == "nt":
        venv_py = gateway_dir / ".venv" / "Scripts" / "python.exe"
    else:
        venv_py = gateway_dir / ".venv" / "bin" / "python"

    bind_host = os.environ.get("GATEWAY_BIND_HOST", "127.0.0.1")
    port = int(os.environ.get("GATEWAY_PORT", "8765"))

    state_dir.mkdir(parents=True, exist_ok=True)
    # Single-instance guard: prevent two watchdogs from fighting over port 8765 / Relay socket
    if pid_file.is_file():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _is_pid_running(old_pid) and _local_health_ok(port):
                _log(log_file, f"Another healthy Watchdog (PID {old_pid}) is already running; exiting duplicate.")
                return
        except Exception:
            pass
    if _local_health_ok(port):
        _log(log_file, f"Another healthy Gateway is already serving port {port}; exiting duplicate Watchdog.")
        return
    try:
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass

    env = _build_env()
    cur_ver = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else "0.0.0"
    _log(log_file, f"Silent Watchdog started (PID {os.getpid()}, Gateway v{cur_ver}, hidden mode).")

    next_update_check = time.monotonic() + INITIAL_UPDATE_DELAY_SECONDS
    proc: subprocess.Popen[Any] | None = None
    log_fh: Any = None

    def _start_child() -> None:
        nonlocal proc, log_fh
        if log_fh is not None:
            try:
                log_fh.close()
            except Exception:
                pass
            log_fh = None
        proc, log_fh = _spawn_uvicorn(venv_py, gateway_dir, log_file, bind_host, port, env)
        _log(log_file, f"Started uvicorn PID {proc.pid} on {bind_host}:{port}.")

    def _try_auto_update() -> None:
        nonlocal cur_ver
        env_map = _read_env(env_file)
        if env_map.get("AUTO_UPDATE_GATEWAY", "true").strip().lower() in ("0", "false", "no"):
            return
        try:
            gw_info = _fetch_latest_gateway_update(env_map)
        except Exception as exc:
            _log(log_file, f"Update check skipped: {exc}")
            return
        if not gw_info:
            return
        remote_ver = str(gw_info.get("version") or "0.0.0").strip()
        local_ver = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else cur_ver
        if _parse_semver(remote_ver) <= _parse_semver(local_ver):
            return

        _log(log_file, f"New Gateway release detected: v{local_ver} -> v{remote_ver}. Downloading...")
        stage_root = Path(tempfile.mkdtemp(prefix="agent_gw_upd_"))
        backup_dir = runtime_dir / "gateway.bak"
        try:
            pkg_root = _download_and_stage_update(gw_info, stage_root=stage_root, log_file=log_file)
            new_gw = pkg_root / "gateway"
            new_scripts = pkg_root / "scripts"
            old_req = gateway_dir / "requirements.txt"
            new_req = new_gw / "requirements.txt"
            req_changed = (
                new_req.is_file()
                and (not old_req.is_file() or _sha256_file(old_req) != _sha256_file(new_req))
            )

            # Stop child cleanly before swapping files
            _terminate_proc(proc)
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
            _copy_tree_replace(
                gateway_dir,
                backup_dir,
                ignore_names={".venv", "__pycache__", ".pytest_cache"},
            )

            try:
                _copy_tree_replace(
                    new_gw,
                    gateway_dir,
                    ignore_names={".venv", "__pycache__", ".pytest_cache"},
                )
                if new_scripts.is_dir():
                    _copy_tree_replace(new_scripts, scripts_dir, ignore_names={"__pycache__"})
                    updated_wd = new_scripts / "gateway_watchdog.pyw"
                    if updated_wd.is_file():
                        shutil.copy2(updated_wd, state_dir / "gateway_watchdog.pyw")
                _sync_hq_agent_binary(pkg_root, state_dir, log_file)
                if req_changed:
                    _log(log_file, "requirements.txt changed; updating Python dependencies silently...")
                    pip_kwargs: dict[str, Any] = {
                        "env": env,
                        "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL,
                    }
                    if os.name == "nt":
                        pip_kwargs["creationflags"] = CREATE_NO_WINDOW
                    subprocess.run(
                        [str(venv_py), "-m", "pip", "install", "-r", str(gateway_dir / "requirements.txt"), "-q"],
                        check=True,
                        **pip_kwargs,
                    )
                version_file.write_text(remote_ver + "\n", encoding="utf-8")
                cur_ver = remote_ver
                _start_child()
                if not _wait_for_health(port, timeout_s=HEALTH_WAIT_SECONDS):
                    raise RuntimeError("New Gateway failed /health check within 15s")
                _log(log_file, f"Auto-update succeeded! Now running Gateway v{remote_ver}.")
                shutil.rmtree(backup_dir, ignore_errors=True)
            except Exception as swap_err:
                _log(log_file, f"Auto-update failed ({swap_err}); rolling back to v{local_ver}...")
                _terminate_proc(proc)
                if backup_dir.exists():
                    _copy_tree_replace(
                        backup_dir,
                        gateway_dir,
                        ignore_names={".venv", "__pycache__", ".pytest_cache"},
                    )
                    version_file.write_text(local_ver + "\n", encoding="utf-8")
                    cur_ver = local_ver
                _start_child()
        except Exception as exc:
            _log(log_file, f"Auto-update error: {exc}")
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)

    child_started_at = time.monotonic()
    next_health_check = child_started_at + HEALTH_STARTUP_GRACE_SECONDS
    consecutive_health_failures = 0

    _start_child()
    try:
        while True:
            time.sleep(2.0)
            now_mono = time.monotonic()
            if proc is None or proc.poll() is not None:
                code = proc.returncode if proc is not None else -1
                if _local_health_ok(port):
                    _log(
                        log_file,
                        f"uvicorn exited with code {code} while port {port} is already served by another Gateway; exiting duplicate Watchdog.",
                    )
                    break
                _log(log_file, f"uvicorn exited with code {code}; restarting silently in 3s...")
                time.sleep(3.0)
                if _local_health_ok(port):
                    _log(log_file, f"Port {port} became healthy externally; exiting duplicate Watchdog.")
                    break
                _start_child()
                child_started_at = time.monotonic()
                next_health_check = child_started_at + HEALTH_STARTUP_GRACE_SECONDS
                consecutive_health_failures = 0
            elif now_mono >= next_health_check:
                next_health_check = now_mono + HEALTH_POLL_INTERVAL_SECONDS
                if _local_health_ok(port):
                    consecutive_health_failures = 0
                else:
                    consecutive_health_failures += 1
                    _log(
                        log_file,
                        f"Local /health check failed ({consecutive_health_failures}/{MAX_CONSECUTIVE_HEALTH_FAILURES}).",
                    )
                    if consecutive_health_failures >= MAX_CONSECUTIVE_HEALTH_FAILURES:
                        _log(log_file, "Gateway appears hung; restarting uvicorn silently...")
                        _terminate_proc(proc)
                        time.sleep(2.0)
                        _start_child()
                        child_started_at = time.monotonic()
                        next_health_check = child_started_at + HEALTH_STARTUP_GRACE_SECONDS
                        consecutive_health_failures = 0
            if now_mono >= next_update_check:
                next_update_check = now_mono + UPDATE_CHECK_INTERVAL_SECONDS
                _try_auto_update()
    except KeyboardInterrupt:
        _terminate_proc(proc)
    finally:
        if log_fh is not None:
            try:
                log_fh.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
