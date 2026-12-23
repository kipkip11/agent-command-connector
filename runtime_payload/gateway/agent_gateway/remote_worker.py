from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import GatewayConfig, is_destructive_command

logger = logging.getLogger("agent_gateway.remote_worker")

MAX_JOB_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_CONCURRENT_JOBS = 8
MAX_STORED_JOBS = 64
MAX_CHUNK_BYTES = 6 * 1024 * 1024
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024


def _os_label() -> str:
    return {"Darwin": "macOS", "Linux": "Ubuntu/Linux", "Windows": "Windows"}.get(
        platform.system(), platform.system()
    )


def _find_tool(name: str, extra_candidates: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for raw in extra_candidates:
        expanded = os.path.expandvars(os.path.expanduser(raw))
        if Path(expanded).is_file():
            return expanded
    return None


@dataclass
class _RemoteExecJob:
    job_id: str
    command: str
    cwd: str
    shell: str
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status: str = "running"  # running | done | failed | stopped | timeout
    exit_code: int | None = None
    process: asyncio.subprocess.Process | None = None
    output: bytearray = field(default_factory=bytearray)
    base_offset: int = 0
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    runner_task: asyncio.Task[None] | None = None

    @property
    def total_bytes(self) -> int:
        return self.base_offset + len(self.output)

    @property
    def elapsed_ms(self) -> int:
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0, int((end - self.started_at) * 1000))

    def append_output(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.output.extend(chunk)
        overflow = len(self.output) - MAX_JOB_OUTPUT_BYTES
        if overflow > 0:
            del self.output[:overflow]
            self.base_offset += overflow

    def read_slice(self, offset: int = 0, max_bytes: int = 262144) -> tuple[str, int, int]:
        eff_offset = max(self.base_offset, max(0, int(offset)))
        start = eff_offset - self.base_offset
        clamped_max = max(1024, min(int(max_bytes), 1024 * 1024))
        raw = bytes(self.output[start : start + clamped_max])
        next_off = eff_offset + len(raw)
        return raw.decode("utf-8", errors="replace"), eff_offset, next_off


class RemoteWorkerService:
    """Secure admin-only remote build execution & chunked file transfer service for Hub <-> Spoke orchestration."""

    def __init__(self, config: GatewayConfig) -> None:
        self._config = config
        env_build_root = os.environ.get("AGENT_BUILD_ROOT", "").strip()
        if env_build_root:
            self.build_root = Path(env_build_root).expanduser().resolve()
        else:
            self.build_root = (Path.home() / "AgentBuilds").resolve()
        self._jobs: dict[str, _RemoteExecJob] = {}

    def allowed_roots(self) -> list[Path]:
        roots: list[Path] = [self.build_root]
        for ws in self._config.workspace_roots:
            try:
                resolved = ws.expanduser().resolve()
            except OSError:
                continue
            if resolved not in roots:
                roots.append(resolved)
        return roots

    def resolve_safe_path(self, raw_path: str, *, allow_create_build_root: bool = False) -> Path:
        cleaned = (raw_path or "").strip()
        if allow_create_build_root:
            self.build_root.mkdir(parents=True, exist_ok=True)
        if not cleaned:
            return self.build_root

        p = Path(cleaned).expanduser()
        if not p.is_absolute():
            p = self.build_root / p
        resolved = p.resolve()

        for root in self.allowed_roots():
            if resolved == root or resolved.is_relative_to(root):
                return resolved
        raise PermissionError(
            f"Đường dẫn '{raw_path}' nằm ngoài phạm vi thư mục cho phép ({self.build_root} và workspace_roots)."
        )

    def probe_capabilities(self) -> dict[str, Any]:
        is_win = sys.platform == "win32"
        tools: dict[str, str | None] = {
            "git": _find_tool("git"),
            "flutter": _find_tool(
                "flutter",
                (
                    r"%USERPROFILE%\Development\flutter\bin\flutter.bat",
                    r"C:\src\flutter\bin\flutter.bat",
                    r"C:\flutter\bin\flutter.bat",
                    "~/Development/flutter/bin/flutter",
                ),
            ),
            "dart": _find_tool("dart"),
            "python": _find_tool("python3") or _find_tool("python"),
            "pyinstaller": _find_tool("pyinstaller"),
            "node": _find_tool("node"),
            "npm": _find_tool("npm"),
            "dotnet": _find_tool("dotnet"),
            "cmake": _find_tool("cmake"),
            "cargo": _find_tool("cargo"),
            "go": _find_tool("go"),
            "pwsh": _find_tool("pwsh") or (_find_tool("powershell") if is_win else None),
            "msbuild": _find_tool(
                "msbuild",
                (
                    r"C:\Program Files\Microsoft Visual Studio\2022\Community\MSBuild\Current\Bin\MSBuild.exe",
                    r"C:\Program Files\Microsoft Visual Studio\2022\BuildTools\MSBuild\Current\Bin\MSBuild.exe",
                    r"C:\Program Files\Microsoft Visual Studio\2022\Professional\MSBuild\Current\Bin\MSBuild.exe",
                )
                if is_win
                else (),
            ),
            "iscc": _find_tool(
                "iscc",
                (
                    r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
                    r"C:\Program Files\Inno Setup 6\ISCC.exe",
                )
                if is_win
                else (),
            ),
            "xcodebuild": _find_tool("xcodebuild") if sys.platform == "darwin" else None,
        }
        return {
            "ok": True,
            "os": _os_label(),
            "platform": sys.platform,
            "arch": platform.machine(),
            "hostname": socket.gethostname(),
            "build_root": str(self.build_root),
            "workspace_roots": [str(r) for r in self.allowed_roots()],
            "tools": tools,
            "available_tools": [k for k, v in tools.items() if v],
        }

    def _prune_old_jobs(self) -> None:
        if len(self._jobs) <= MAX_STORED_JOBS:
            return
        finished = sorted(
            (j for j in self._jobs.values() if j.status != "running"),
            key=lambda j: j.finished_at or j.started_at,
        )
        while len(self._jobs) > MAX_STORED_JOBS and finished:
            old = finished.pop(0)
            self._jobs.pop(old.job_id, None)

    def _build_shell_argv(self, command: str, shell: str) -> tuple[list[str], str]:
        req_shell = (shell or "auto").strip().lower()
        if sys.platform == "win32":
            if req_shell == "cmd":
                return ["cmd.exe", "/d", "/s", "/c", command], "cmd"
            ps_exe = _find_tool("pwsh") or _find_tool("powershell") or "powershell.exe"
            wrapped = (
                "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); "
                "$OutputEncoding = New-Object System.Text.UTF8Encoding($false); "
                f"{command}"
            )
            return [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped], "powershell"
        if req_shell == "sh" or not Path("/bin/zsh").exists():
            return ["/bin/sh", "-lc", command], "sh"
        return ["/bin/zsh", "-lc", command], "zsh"

    async def start_exec(
        self,
        command: str,
        *,
        cwd: str = "",
        shell: str = "auto",
        timeout_seconds: int = 900,
        wait_seconds: float = 2.0,
        env_extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        cleaned_cmd = (command or "").strip()
        if not cleaned_cmd:
            raise ValueError("command is required")
        if is_destructive_command(cleaned_cmd):
            raise PermissionError("Lệnh bị chặn vì thuộc danh sách thao tác phá hủy hệ thống.")

        running_count = sum(1 for j in self._jobs.values() if j.status == "running")
        if running_count >= MAX_CONCURRENT_JOBS:
            raise RuntimeError(f"Đã đạt giới hạn {MAX_CONCURRENT_JOBS} tác vụ build chạy song song.")

        target_cwd = self.resolve_safe_path(cwd, allow_create_build_root=True)
        if not target_cwd.exists():
            if target_cwd == self.build_root or target_cwd.is_relative_to(self.build_root):
                target_cwd.mkdir(parents=True, exist_ok=True)
            else:
                raise FileNotFoundError(f"Thư mục làm việc không tồn tại: {target_cwd}")
        if not target_cwd.is_dir():
            raise ValueError(f"cwd không phải thư mục: {target_cwd}")

        argv, resolved_shell = self._build_shell_argv(cleaned_cmd, shell)
        clamped_timeout = max(5, min(int(timeout_seconds), 3600))
        clamped_wait = max(0.0, min(float(wait_seconds), 30.0))

        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if env_extra:
            for k, v in env_extra.items():
                key = str(k).strip()
                if key:
                    env[key] = str(v)

        sub_kwargs: dict[str, Any] = {
            "cwd": str(target_cwd),
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "env": env,
        }
        if sys.platform == "win32":
            sub_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        proc = await asyncio.create_subprocess_exec(*argv, **sub_kwargs)

        job_id = f"rjob_{secrets.token_hex(6)}"
        job = _RemoteExecJob(
            job_id=job_id,
            command=cleaned_cmd,
            cwd=str(target_cwd),
            shell=resolved_shell,
            process=proc,
        )
        self._jobs[job_id] = job
        self._prune_old_jobs()

        async def _pump() -> None:
            async def _read_stdout() -> None:
                assert proc.stdout is not None
                while True:
                    chunk = await proc.stdout.read(8192)
                    if not chunk:
                        break
                    job.append_output(chunk)

            read_task = asyncio.create_task(_read_stdout())
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=float(clamped_timeout))
                with suppress(Exception):
                    await read_task
                job.exit_code = int(rc)
                if job.status == "running":
                    job.status = "done" if rc == 0 else "failed"
            except asyncio.TimeoutError:
                job.status = "timeout"
                job.append_output(f"\n[agent-remote] Quá thời gian thực thi ({clamped_timeout}s).\n".encode("utf-8"))
                await self._terminate_process(proc)
                with suppress(Exception):
                    await asyncio.wait_for(read_task, timeout=2.0)
                job.exit_code = proc.returncode if proc.returncode is not None else -1
            except asyncio.CancelledError:
                job.status = "stopped"
                await self._terminate_process(proc)
                read_task.cancel()
            finally:
                job.finished_at = time.time()
                job.done_event.set()

        job.runner_task = asyncio.create_task(_pump())

        if clamped_wait > 0:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(job.done_event.wait(), timeout=clamped_wait)

        return self.get_job(job_id, offset=0)

    def get_job(self, job_id: str, *, offset: int = 0, max_bytes: int = 262144) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"Không tìm thấy remote job: {job_id}")
        output_text, eff_offset, next_offset = job.read_slice(offset=offset, max_bytes=max_bytes)
        return {
            "ok": True,
            "job_id": job.job_id,
            "status": job.status,
            "exit_code": job.exit_code,
            "cwd": job.cwd,
            "shell": job.shell,
            "elapsed_ms": job.elapsed_ms,
            "offset": eff_offset,
            "next_offset": next_offset,
            "total_bytes": job.total_bytes,
            "output": output_text,
        }

    async def stop_job(self, job_id: str) -> dict[str, Any]:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"Không tìm thấy remote job: {job_id}")
        if job.status == "running":
            job.status = "stopped"
            if job.process is not None:
                await self._terminate_process(job.process)
            if job.runner_task is not None and not job.runner_task.done():
                job.runner_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await job.runner_task
        return self.get_job(job_id, offset=job.total_bytes)

    async def _terminate_process(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        if sys.platform == "win32" and proc.pid:
            with suppress(Exception):
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/F", "/T", "/PID", str(proc.pid),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
                await asyncio.wait_for(killer.wait(), timeout=5.0)
                return
        with suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.5)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)

    def _compute_file_sha256(self, path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as f:
            while True:
                buf = f.read(1024 * 1024)
                if not buf:
                    break
                h.update(buf)
        return h.hexdigest()

    def _safe_extract_zip(self, zip_path: Path, dest_dir: Path) -> list[str]:
        dest_dir.mkdir(parents=True, exist_ok=True)
        resolved_dest = dest_dir.resolve()
        extracted: list[str] = []
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                member_path = (resolved_dest / info.filename).resolve()
                if member_path != resolved_dest and not member_path.is_relative_to(resolved_dest):
                    raise PermissionError(f"Chặn đường dẫn không an toàn trong file zip: {info.filename}")
                if info.is_dir():
                    member_path.mkdir(parents=True, exist_ok=True)
                else:
                    member_path.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, member_path.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(info.filename)
        return extracted

    def upload_chunk(
        self,
        raw_path: str,
        data: bytes,
        *,
        offset: int = 0,
        finish: bool = False,
        extract_zip: bool = False,
        extract_to: str | None = None,
    ) -> dict[str, Any]:
        if len(data) > MAX_CHUNK_BYTES:
            raise ValueError(f"Mỗi mảnh upload tối đa {MAX_CHUNK_BYTES} bytes.")
        if offset < 0:
            raise ValueError("offset must be >= 0")

        target = self.resolve_safe_path(raw_path, allow_create_build_root=True)
        target.parent.mkdir(parents=True, exist_ok=True)

        if offset == 0:
            with target.open("wb") as f:
                if data:
                    f.write(data)
        else:
            if not target.exists():
                raise FileNotFoundError(f"File chưa tồn tại khi ghi tiếp tại offset={offset}: {target}")
            cur_size = target.stat().st_size
            if offset > cur_size:
                raise ValueError(f"offset ({offset}) vượt quá kích thước hiện tại ({cur_size}).")
            with target.open("r+b") as f:
                f.seek(offset)
                if data:
                    f.write(data)

        size_bytes = target.stat().st_size
        resp: dict[str, Any] = {
            "ok": True,
            "path": str(target),
            "written_bytes": len(data),
            "next_offset": offset + len(data),
            "size_bytes": size_bytes,
        }
        if finish:
            resp["sha256"] = self._compute_file_sha256(target)
            if extract_zip:
                dest_dir = (
                    self.resolve_safe_path(extract_to, allow_create_build_root=True)
                    if extract_to
                    else target.parent
                )
                extracted = self._safe_extract_zip(target, dest_dir)
                resp["extracted_to"] = str(dest_dir)
                resp["extracted_files"] = len(extracted)
        return resp

    def download_chunk(
        self,
        raw_path: str,
        *,
        offset: int = 0,
        chunk_size: int = DEFAULT_CHUNK_BYTES,
    ) -> tuple[bytes, dict[str, Any]]:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        target = self.resolve_safe_path(raw_path)
        if not target.is_file():
            raise FileNotFoundError(f"Không tìm thấy tệp: {target}")

        total_size = target.stat().st_size
        clamped_chunk = max(64 * 1024, min(int(chunk_size), MAX_CHUNK_BYTES))
        with target.open("rb") as f:
            f.seek(min(offset, total_size))
            data = f.read(clamped_chunk)

        next_offset = min(offset, total_size) + len(data)
        eof = next_offset >= total_size
        meta: dict[str, Any] = {
            "path": str(target),
            "filename": target.name,
            "total_size": total_size,
            "offset": min(offset, total_size),
            "next_offset": next_offset,
            "eof": eof,
        }
        if eof:
            meta["sha256"] = self._compute_file_sha256(target)
        return data, meta

    async def shutdown(self) -> None:
        running = [j for j in self._jobs.values() if j.status == "running"]
        for job in running:
            with suppress(Exception):
                await self.stop_job(job.job_id)
