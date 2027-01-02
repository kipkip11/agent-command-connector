from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote, unquote

_VISION_IMG_RE = re.compile(r"\[HQ_VISION_IMAGE:([^\]]+)\]")
_ARTIFACT_TAG_RE = re.compile(r"\[HQ_(?:ARTIFACT|FILE):([^\]]+)\]")
_MD_LINK_RE = re.compile(r"(!?\[[^\]]*\])\(([^)\s]+(?:\s+[^)\s]+)*)\)")

_IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".bmp", ".svg", ".ico", ".tiff", ".tif",
}


def _strip_file_uri(raw: str) -> str:
    s = raw.strip()
    if s.lower().startswith("file://"):
        rest = unquote(s[7:])
        if len(rest) >= 3 and rest[0] == "/" and rest[1].isalpha() and rest[2] == ":":
            rest = rest[1:]
        return rest
    return s


def _looks_like_local_abs_path(raw: str) -> bool:
    if len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/"):
        return True
    if raw.startswith(("/Users/", "/home/", "/var/", "/private/", "/tmp/", "/opt/", "/Volumes/")):
        return True
    return False


def _artifact_markdown(raw_path: str, *, alt: str | None = None, force_image: bool = False) -> str:
    cleaned = _strip_file_uri(raw_path)
    name = Path(cleaned).name or "artifact"
    ext = Path(cleaned).suffix.lower()
    url = f"/v1/media/file?path={quote(cleaned, safe='')}"
    if force_image or ext in _IMAGE_EXTS:
        label = (alt or "").strip() or name
        return f"![{label}]({url})"
    label = (alt or "").strip() or f"📎 {name}"
    return f"[{label}]({url})"


def rewrite_agent_artifacts(text: str, cwd: str | None = None) -> str:
    """Normalizes agent-generated image/artifact tags and local file links into /v1/media/file URLs."""
    if not text:
        return text

    if "[HQ_VISION_IMAGE:" in text:
        text = _VISION_IMG_RE.sub(
            lambda m: f"\n{_artifact_markdown(m.group(1), alt='Ảnh chụp từ Agent', force_image=True)}\n"
            if m.group(1).strip()
            else m.group(0),
            text,
        )

    if "[HQ_ARTIFACT:" in text or "[HQ_FILE:" in text:
        text = _ARTIFACT_TAG_RE.sub(
            lambda m: f"\n{_artifact_markdown(m.group(1))}\n" if m.group(1).strip() else m.group(0),
            text,
        )

    if "](" in text:
        def _repl_md(match: re.Match[str]) -> str:
            prefix = match.group(1)
            target = match.group(2).strip().strip("<>")
            low = target.lower()
            if not target or low.startswith(("http://", "https://", "/v1/", "data:", "#")):
                return match.group(0)
            is_img = prefix.startswith("![")
            alt_text = prefix[2:-1] if is_img else prefix[1:-1]
            if low.startswith("file://") or _looks_like_local_abs_path(target):
                return _artifact_markdown(target, alt=alt_text, force_image=is_img)
            if cwd and not target.startswith("/"):
                try:
                    candidate = (Path(cwd) / target).resolve()
                    if candidate.is_file():
                        return _artifact_markdown(str(candidate), alt=alt_text, force_image=is_img)
                except OSError:
                    pass
            return match.group(0)

        text = _MD_LINK_RE.sub(_repl_md, text)

    return text


def _rewrite_vision_image_markers(text: str) -> str:
    return rewrite_agent_artifacts(text)

logger = logging.getLogger("agent_gateway.acp")

NotificationHandler = Callable[[str, dict[str, Any]], Awaitable[None]]
PermissionHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]

_AUTH_ERR_TOKENS = (
    "unauthenticated",
    "unauthorized",
    "401",
    "403",
    "authentication",
    "auth required",
    "not signed in",
    "not logged in",
    "login required",
    "token expired",
    "invalid token",
    "invalid_grant",
    "credential",
    "acp server exited",
    "acp connection closed",
    "failed to start antigravity",
)


def _summarize_tool_preview(raw_input: Any, max_len: int = 180) -> str:
    """Extract a compact human-readable preview from ACP tool rawInput instead of storing multi-KB blobs."""
    if raw_input is None:
        return ""
    if isinstance(raw_input, dict):
        for key in ("CommandLine", "command", "cmd", "Path", "path", "file_path", "TargetFile", "query", "url", "toolSummary"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                text = " ".join(val.strip().split())
                return text[:max_len] + ("…" if len(text) > max_len else "")
        keys = [str(k) for k in list(raw_input.keys())[:4]]
        return ", ".join(keys)[:max_len]
    if isinstance(raw_input, str):
        text = " ".join(raw_input.strip().split())
        return text[:max_len] + ("…" if len(text) > max_len else "")
    return ""


def _summarize_tool_output(update: dict[str, Any], max_len: int = 360) -> tuple[str, str]:
    """Extract compact (output_preview, error_line) from ACP tool_call_update payloads."""
    err_line = str(update.get("error") or "").strip()
    raw_out = update.get("outputPreview")
    if raw_out is None:
        raw_out = update.get("rawOutput")
    if isinstance(raw_out, dict):
        raw_out = raw_out.get("output") or raw_out.get("text") or raw_out.get("error") or ""
    elif isinstance(raw_out, list):
        raw_out = extract_acp_text_blocks(raw_out)
    out_text = " ".join(str(raw_out or "").strip().split())
    if len(out_text) > max_len:
        out_text = out_text[:max_len] + "…"
    if len(err_line) > 220:
        err_line = err_line[:220] + "…"
    return out_text, err_line


def is_acp_auth_or_connection_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    if any(tok in msg for tok in _AUTH_ERR_TOKENS):
        return True
    code = getattr(exc, "code", None)
    return code in (-32000, -32001, -32002)


class AcpError(RuntimeError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class AcpSessionBusyError(AcpError):
    """Raised when a new prompt is submitted to an ACP session that is already running."""


class _AcpTurnStalledError(AcpError):
    """Raised internally when an in-flight ACP session/prompt produces no activity beyond stall_timeout_s."""

    def __init__(self, message: str, *, idle_seconds: float = 0.0) -> None:
        super().__init__(message)
        self.idle_seconds = idle_seconds


class AcpClient:
    """Async newline-delimited JSON-RPC 2.0 client for ACP v1 stdio servers."""

    def __init__(
        self,
        command: list[str],
        *,
        auth_method_id: str | None = None,
        env_overrides: dict[str, str] | None = None,
        env_removals: set[str] | None = None,
        on_notification: NotificationHandler | None = None,
        on_permission_request: PermissionHandler | None = None,
    ) -> None:
        self._command = command
        self._auth_method_id = auth_method_id
        self._env_overrides = env_overrides or {}
        self._env_removals = {k.upper() for k in (env_removals or set())}
        self._on_notification = on_notification
        self._on_permission_request = on_permission_request

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._initialized_result: dict[str, Any] = {}
        self._auth_result: dict[str, Any] = {}
        self._last_stderr: list[str] = []
        self._authenticated: bool = False

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and self._authenticated

    @property
    def auth_result(self) -> dict[str, Any]:
        return dict(self._auth_result)

    @property
    def server_info(self) -> dict[str, Any]:
        return dict(self._initialized_result.get("agentInfo") or {})

    @property
    def capabilities(self) -> dict[str, Any]:
        return dict(self._initialized_result.get("agentCapabilities") or {})

    async def ensure_started(self) -> None:
        async with self._start_lock:
            if self.is_running:
                return
            await self._start_locked()

    def reconfigure(
        self,
        *,
        command: list[str] | None = None,
        auth_method_id: str | None = None,
        env_overrides: dict[str, str] | None = None,
        env_removals: set[str] | None = None,
    ) -> None:
        if command is not None:
            self._command = list(command)
        if auth_method_id is not None:
            self._auth_method_id = auth_method_id
        if env_overrides is not None:
            self._env_overrides = dict(env_overrides)
        if env_removals is not None:
            self._env_removals = {k.upper() for k in env_removals}

    async def _start_locked(self) -> None:
        if not self._command:
            raise AcpError("ACP command is not configured")

        # Clean up any half-initialized leftover process before starting fresh.
        if self._proc is not None:
            await self.close()

        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() not in self._env_removals
        }
        env.update(self._env_overrides)

        self._last_stderr.clear()
        self._authenticated = False
        self._initialized_result = {}
        self._auth_result = {}
        cmd = list(self._command)
        if sys.platform == "win32" and cmd and cmd[0].lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]

        sub_kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": 16 * 1024 * 1024,
            "env": env,
        }
        if sys.platform == "win32":
            sub_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        self._proc = await asyncio.create_subprocess_exec(*cmd, **sub_kwargs)
        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._read_stderr_loop())

        try:
            init_result = await self.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                    },
                    "clientInfo": {"name": "agent-command-gateway", "version": "1.0.0"},
                },
                timeout=25.0,
            )
            self._initialized_result = init_result if isinstance(init_result, dict) else {}

            auth_methods = self._initialized_result.get("authMethods") or []
            chosen_auth = self._auth_method_id
            if not chosen_auth and isinstance(auth_methods, list) and auth_methods:
                first = auth_methods[0]
                if isinstance(first, dict) and first.get("id"):
                    chosen_auth = str(first["id"])

            if chosen_auth:
                auth_res = await self.request("authenticate", {"methodId": chosen_auth}, timeout=20.0)
                self._auth_result = auth_res if isinstance(auth_res, dict) else {}
            self._authenticated = True
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        self._authenticated = False
        if self._reader_task:
            self._reader_task.cancel()
        if self._stderr_task:
            self._stderr_task.cancel()
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self._proc.kill()
        self._proc = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(AcpError("ACP connection closed"))
        self._pending.clear()

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
        if not self.is_running and method not in ("initialize", "authenticate"):
            await self.ensure_started()
        if not self._proc or self._proc.returncode is not None or not self._proc.stdin:
            raise AcpError("ACP stdin is not available")

        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut

        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        await self._send_json(payload)

        try:
            if timeout <= 0:
                return await fut
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise AcpError(f"ACP request '{method}' timed out after {timeout}s") from exc

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if not self.is_running:
            return
        await self._send_json({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def _send_json(self, obj: dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            raise AcpError("ACP process not running")
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        async with self._write_lock:
            self._proc.stdin.write(line.encode("utf-8"))
            await self._proc.stdin.drain()

    async def _read_loop(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON line from ACP stdout: %s", text[:200])
                    continue

                if "id" in msg and "method" in msg:
                    asyncio.create_task(self._handle_server_request(msg))
                elif "id" in msg:
                    req_id = msg["id"]
                    fut = self._pending.pop(req_id, None)
                    if fut and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            fut.set_exception(
                                AcpError(
                                    str(err.get("message") or "ACP error"),
                                    code=err.get("code"),
                                )
                            )
                        else:
                            fut.set_result(msg.get("result"))
                elif "method" in msg and self._on_notification:
                    try:
                        await self._on_notification(str(msg["method"]), msg.get("params") or {})
                    except Exception:
                        logger.exception("Notification handler failed for %s", msg.get("method"))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("ACP stdout reader crashed")
        finally:
            stderr_tail = " | ".join(self._last_stderr[-5:])
            err_msg = f"ACP server exited ({stderr_tail})" if stderr_tail else "ACP server exited"
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(AcpError(err_msg))
            self._pending.clear()

    async def _read_stderr_loop(self) -> None:
        assert self._proc and self._proc.stderr
        try:
            while True:
                raw = await self._proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._last_stderr.append(line)
                    if len(self._last_stderr) > 30:
                        self._last_stderr.pop(0)
                    logger.debug("ACP stderr: %s", line)
        except asyncio.CancelledError:
            raise

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = str(msg["method"])
        params = msg.get("params") or {}
        try:
            if method == "session/request_permission" and self._on_permission_request:
                result = await self._on_permission_request(params)
                await self._send_json({"jsonrpc": "2.0", "id": req_id, "result": result})
                return
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unsupported client request: {method}"},
                }
            )
        except Exception as exc:
            logger.exception("Failed handling server request %s", method)
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": str(exc)},
                }
            )


def extract_acp_text_blocks(content: Any) -> str:
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        return ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return ""


def map_choice_to_acp_outcome(choice: str, options: list[dict[str, Any]]) -> dict[str, Any]:
    if choice == "deny":
        for opt in options:
            kind = str(opt.get("kind") or "")
            opt_id = str(opt.get("optionId") or "")
            if "reject" in kind or "deny" in opt_id or "reject" in opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
        return {"outcome": {"outcome": "cancelled"}}

    preferred_kinds = {
        "once": ["allow_once", "allow-once", "once"],
        "session": ["allow_session", "allow_always", "allow_once"],
        "always": ["allow_always", "allow_session", "allow_once"],
    }.get(choice, ["allow_once"])

    for target in preferred_kinds:
        for opt in options:
            kind = str(opt.get("kind") or "")
            opt_id = str(opt.get("optionId") or "")
            if kind == target or opt_id == target or target.replace("_", "-") == opt_id:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}

    if options:
        first_allow = next(
            (o for o in options if "reject" not in str(o.get("kind") or "")),
            options[0],
        )
        return {"outcome": {"outcome": "selected", "optionId": str(first_allow.get("optionId") or "allow-once")}}
    return {"outcome": {"outcome": "cancelled"}}


class AcpAdapterBase:
    """Shared ACP session/prompt/approval lifecycle for Antigravity and DeepSeek Harness."""

    engine_id: str
    engine_name: str
    engine_subtitle: str

    def __init__(
        self,
        command: list[str],
        bus: Any,
        *,
        auth_method_id: str | None = None,
        env_overrides: dict[str, str] | None = None,
        approval_decider: Callable[[str, str], bool] | None = None,
        memory_hub: Any | None = None,
    ) -> None:
        self._command = command
        self._bus = bus
        self._approval_decider = approval_decider
        self._memory_hub = memory_hub
        self._client = AcpClient(
            command,
            auth_method_id=auth_method_id,
            env_overrides=env_overrides,
            on_notification=self._on_notification,
            on_permission_request=self._on_permission_request,
        )
        self._sessions: dict[str, dict[str, Any]] = {}
        self._fresh_unseeded_sessions: set[str] = set()
        self._session_aliases: dict[str, str] = {}
        self._reverse_aliases: dict[str, str] = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._turn_metrics: dict[str, dict[str, int]] = {}
        self._turn_activity: dict[str, dict[str, Any]] = {}
        self._pending_futures: dict[str, tuple[asyncio.Future[str], list[dict[str, Any]], str]] = {}
        self._list_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._shutting_down: bool = False
        self._user_cancelled_sessions: set[str] = set()
        self.max_empty_turn_retries: int = 2
        self.heartbeat_interval_s: float = 20.0
        self.stall_timeout_s: float = 150.0
        self.tool_stall_timeout_s: float = 420.0
        self.max_stall_recoveries: int = 1

    @property
    def is_configured(self) -> bool:
        return bool(self._command)

    def is_session_running(self, session_id: str) -> bool:
        task = self._active_tasks.get(session_id)
        return task is not None and not task.done()

    def invalidate_sessions_cache(self) -> None:
        self._list_cache = None

    async def reconnect(self) -> None:
        """Close the running ACP subprocess and clear session/alias caches (e.g. after account switch)."""
        await self._client.close()
        self._sessions.clear()
        self._session_aliases.clear()
        self._reverse_aliases.clear()
        self._list_cache = None

    async def shutdown(self) -> None:
        self._shutting_down = True
        tasks = list(self._active_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        await self._client.close()

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        raw_sid = str(params.get("sessionId") or "")
        session_id = self._reverse_aliases.get(raw_sid, raw_sid)
        update = params.get("update") or {}
        if not session_id or not isinstance(update, dict):
            return

        kind = str(update.get("sessionUpdate") or "")
        metrics = self._turn_metrics.get(session_id)
        activity = self._turn_activity.get(session_id)
        if activity is not None:
            activity["last_event_at"] = time.monotonic()
        if kind == "agent_message_chunk":
            text = extract_acp_text_blocks(update.get("content"))
            if text:
                sess_meta = self._sessions.get(session_id) or {}
                text = rewrite_agent_artifacts(text, cwd=sess_meta.get("cwd"))
                if metrics is not None and text.strip():
                    n = len(text.strip())
                    metrics["assistant_chars"] = metrics.get("assistant_chars", 0) + n
                    metrics["chars_since_last_tool"] = metrics.get("chars_since_last_tool", 0) + n
                await self._bus.publish(session_id, self.engine_id, "message.delta", {"delta": text})
        elif kind == "agent_thought_chunk":
            text = extract_acp_text_blocks(update.get("content"))
            if text:
                if metrics is not None and text.strip():
                    metrics["thought_chars"] = metrics.get("thought_chars", 0) + len(text.strip())
                await self._bus.publish(session_id, self.engine_id, "thought.delta", {"delta": text})
        elif kind in ("tool_call", "tool_call_update"):
            if metrics is not None:
                if kind == "tool_call":
                    metrics["tool_calls"] = metrics.get("tool_calls", 0) + 1
                elif metrics.get("tool_calls", 0) == 0:
                    metrics["tool_calls"] = 1
                metrics["chars_since_last_tool"] = 0
            tool_id = str(update.get("toolCallId") or "")
            title = str(update.get("title") or update.get("name") or "Tool")
            status = str(update.get("status") or ("running" if kind == "tool_call" else "updated"))
            ev_type = "tool.started" if kind == "tool_call" else ("tool.completed" if status in ("completed", "failed", "error") else "tool.updated")
            if activity is not None:
                if ev_type == "tool.started":
                    activity["active_tools"] = int(activity.get("active_tools") or 0) + 1
                    activity["last_tool_title"] = title
                elif ev_type == "tool.completed":
                    activity["active_tools"] = max(0, int(activity.get("active_tools") or 0) - 1)
                elif title and title != "Tool":
                    activity["last_tool_title"] = title
            preview = _summarize_tool_preview(update.get("rawInput"))
            payload: dict[str, Any] = {
                "tool_call_id": tool_id,
                "title": title,
                "status": status,
                "kind": update.get("kind"),
            }
            if preview:
                payload["preview"] = preview
            out_preview, err_line = _summarize_tool_output(update)
            if out_preview:
                payload["output_preview"] = out_preview
            if err_line:
                payload["error"] = err_line
            if update.get("exitCode") is not None:
                payload["exit_code"] = update.get("exitCode")
            if update.get("durationMs") is not None:
                payload["duration_ms"] = update.get("durationMs")
            await self._bus.publish(
                session_id,
                self.engine_id,
                ev_type,
                payload,
            )
        elif kind == "session_info_update":
            title = update.get("title")
            if title and session_id in self._sessions:
                self._sessions[session_id]["title"] = str(title)
            await self._bus.publish(session_id, self.engine_id, "status", {"title": title})
        elif kind == "usage_update":
            await self._bus.publish(session_id, self.engine_id, "usage", update)
        elif kind == "autonomy_decision":
            summary = str(update.get("summary") or update.get("kind") or "Đang xử lý tự chủ…").strip()
            status_payload: dict[str, Any] = {
                "status": "running",
                "message": summary,
                "autonomy_kind": str(update.get("kind") or ""),
            }
            if update.get("step") is not None:
                status_payload["step"] = update.get("step")
            if update.get("maxSteps") is not None:
                status_payload["max_steps"] = update.get("maxSteps")
            await self._bus.publish(
                session_id,
                self.engine_id,
                "status",
                status_payload,
            )

    async def _on_permission_request(self, params: dict[str, Any]) -> dict[str, Any]:
        from .models import PendingApproval

        raw_sid = str(params.get("sessionId") or "")
        session_id = self._reverse_aliases.get(raw_sid, raw_sid)
        tool_call = params.get("toolCall") or {}
        options = params.get("options") or []
        req_id = f"apr_{uuid.uuid4().hex[:12]}"

        title = str(tool_call.get("title") or params.get("title") or "Permission Required")
        command_str = ""
        raw_input = tool_call.get("rawInput")
        if isinstance(raw_input, dict):
            command_str = str(raw_input.get("command") or raw_input.get("cmd") or json.dumps(raw_input, ensure_ascii=False))
        elif raw_input:
            command_str = str(raw_input)

        choices = ["once", "deny"]
        if any("session" in str(o.get("kind") or "") for o in options):
            choices = ["once", "session", "deny"]
        if any("always" in str(o.get("kind") or "") for o in options):
            choices = ["once", "session", "always", "deny"]

        if self._approval_decider and self._approval_decider(command_str, title):
            logger.info("Auto-approving %s permission request '%s'", self.engine_id, title)
            await self._bus.publish(
                session_id,
                self.engine_id,
                "approval.resolved",
                {"request_id": req_id, "choice": "always", "auto": True, "title": title},
            )
            return map_choice_to_acp_outcome("always", options)

        approval = PendingApproval(
            request_id=req_id,
            session_id=session_id,
            engine=self.engine_id,  # type: ignore[arg-type]
            title=title,
            command=command_str,
            description=str(params.get("description") or f"{self.engine_name} requests permission to proceed."),
            choices=choices,
        )
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._pending_futures[req_id] = (fut, options, session_id)
        await self._bus.add_approval(approval)
        await self._bus.publish(session_id, self.engine_id, "approval.request", approval.model_dump())

        act = self._turn_activity.get(session_id)
        if act is not None:
            act["waiting_approval"] = True
            act["last_event_at"] = time.monotonic()
        try:
            choice = await asyncio.wait_for(fut, timeout=600.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await self._bus.resolve_approval(req_id)
            await self._bus.publish(
                session_id,
                self.engine_id,
                "approval.resolved",
                {"request_id": req_id, "choice": "deny", "expired": True},
            )
            choice = "deny"
        finally:
            self._pending_futures.pop(req_id, None)
            if act is not None:
                act["waiting_approval"] = False
                act["last_event_at"] = time.monotonic()

        return map_choice_to_acp_outcome(choice, options)

    async def respond_approval(self, request_id: str, choice: str) -> bool:
        entry = self._pending_futures.get(request_id)
        if not entry:
            return False
        fut, _, session_id = entry
        await self._bus.resolve_approval(request_id)
        if not fut.done():
            fut.set_result(choice)
        await self._bus.publish(
            session_id,
            self.engine_id,
            "approval.resolved",
            {"request_id": request_id, "choice": choice},
        )
        return True

    async def list_sessions(self, cwd: str | None = None) -> list[dict[str, Any]]:
        if not self.is_configured:
            return []
        now = time.monotonic()
        if cwd is None and self._list_cache and (now - self._list_cache[0]) < 15.0:
            raw_sessions = self._list_cache[1]
        else:
            await self._client.ensure_started()
            params: dict[str, Any] = {}
            if cwd:
                params["cwd"] = cwd
            res = await self._client.request("session/list", params, timeout=20.0)
            raw_sessions = (res or {}).get("sessions") or []
            if cwd is None:
                self._list_cache = (now, raw_sessions)
        results: list[dict[str, Any]] = []
        for s in raw_sessions:
            sid = str(s.get("sessionId") or "")
            if not sid:
                continue
            cached = self._sessions.get(sid, {})
            results.append(
                {
                    "session_id": sid,
                    "engine": self.engine_id,
                    "title": str(s.get("title") or cached.get("title") or f"{self.engine_name} Session"),
                    "cwd": str(s.get("cwd") or cached.get("cwd") or ""),
                    "status": "running" if sid in self._active_tasks and not self._active_tasks[sid].done() else "idle",
                    "updated_at": str(s.get("updatedAt") or cached.get("updated_at") or ""),
                    "model": cached.get("model"),
                }
            )
        return results

    async def create_session(
        self,
        cwd: str,
        *,
        title: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        self.invalidate_sessions_cache()
        try:
            await self._client.ensure_started()
            res = await self._client.request("session/new", {"cwd": cwd, "mcpServers": []}, timeout=30.0)
        except Exception as exc:
            if not is_acp_auth_or_connection_error(exc):
                raise
            logger.warning("ACP create_session auth/connection failure on %s, reconnecting: %s", self.engine_id, exc)
            await self.reconnect()
            await self._client.ensure_started()
            res = await self._client.request("session/new", {"cwd": cwd, "mcpServers": []}, timeout=30.0)
        sid = str((res or {}).get("sessionId") or "")
        if not sid:
            raise AcpError(f"{self.engine_name} did not return a sessionId")

        if model:
            await self._apply_model_config(sid, model, reasoning_effort)
        elif reasoning_effort:
            await self._apply_reasoning_config(sid, reasoning_effort)

        session_meta = {
            "session_id": sid,
            "engine": self.engine_id,
            "title": title or f"{self.engine_name} ({os.path.basename(cwd) or cwd})",
            "cwd": cwd,
            "status": "idle",
            "model": model,
        }
        self._sessions[sid] = session_meta
        self._fresh_unseeded_sessions.add(sid)
        return session_meta, self._extract_models(res or {})

    async def resume_session(self, session_id: str, cwd: str) -> dict[str, Any]:
        await self._client.ensure_started()
        res = await self._client.request("session/resume", {"sessionId": session_id, "cwd": cwd, "mcpServers": []}, timeout=8.0)
        actual_sid = str((res or {}).get("sessionId") or session_id)
        bridged = bool(actual_sid and actual_sid != session_id)
        if bridged:
            self._session_aliases[session_id] = actual_sid
            self._reverse_aliases[actual_sid] = session_id
        meta = {
            "session_id": actual_sid,
            "engine": self.engine_id,
            "title": (self._sessions.get(session_id) or {}).get("title") or f"{self.engine_name} Session",
            "cwd": cwd,
            "status": "idle",
        }
        self._sessions[actual_sid] = meta
        return {
            "session": meta,
            "models": self._extract_models(res or {}),
            "actual_session_id": actual_sid,
            "bridged": bridged,
        }

    async def load_session(self, session_id: str, cwd: str) -> dict[str, Any]:
        await self._client.ensure_started()
        res = await self._client.request("session/load", {"sessionId": session_id, "cwd": cwd, "mcpServers": []}, timeout=8.0)
        actual_sid = str((res or {}).get("sessionId") or session_id)
        bridged = bool(actual_sid and actual_sid != session_id)
        if bridged:
            self._session_aliases[session_id] = actual_sid
            self._reverse_aliases[actual_sid] = session_id
        meta = {
            "session_id": actual_sid,
            "engine": self.engine_id,
            "title": (self._sessions.get(session_id) or {}).get("title") or f"{self.engine_name} Session",
            "cwd": cwd,
            "status": "idle",
        }
        self._sessions[actual_sid] = meta
        return {
            "session": meta,
            "models": self._extract_models(res or {}),
            "actual_session_id": actual_sid,
            "bridged": bridged,
        }

    async def _build_context_seed(self, session_id: str) -> str:
        """Supply compact historical turns + cross-engine workspace memory when bridging a session."""
        if self._memory_hub is not None:
            try:
                cwd = str((self._sessions.get(session_id) or {}).get("cwd") or "")
                return str(
                    await asyncio.to_thread(
                        self._memory_hub.build_handoff_seed,
                        session_id,
                        cwd=cwd,
                        engine=self.engine_id,
                    )
                    or ""
                )
            except Exception:
                return ""
        return ""

    async def _bridge_to_fresh_session(
        self,
        session_id: str,
        prompt: str,
        *,
        resume_cwd: str,
        model: str | None,
        reasoning_effort: str | None,
    ) -> tuple[str, str]:
        seed = await self._build_context_seed(session_id)
        new_meta, _ = await AcpAdapterBase.create_session(
            self,
            resume_cwd,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        target_sid = str(new_meta["session_id"])
        self._fresh_unseeded_sessions.discard(target_sid)
        self._session_aliases[session_id] = target_sid
        self._reverse_aliases[target_sid] = session_id
        effective_prompt = f"{seed}\n\n[Yêu cầu tiếp theo từ người dùng:]\n{prompt}" if seed else prompt
        return target_sid, effective_prompt

    async def _prepare_target_session(
        self,
        session_id: str,
        prompt: str,
        *,
        resume_cwd: str,
        model: str | None,
        reasoning_effort: str | None,
    ) -> tuple[str, str]:
        await self._client.ensure_started()
        target_sid = self._session_aliases.get(session_id, session_id)
        effective_prompt = prompt

        if target_sid not in self._sessions:
            resumed = False
            bridged_on_resume = False
            try:
                r_res = await self.resume_session(target_sid, resume_cwd)
                actual_sid = str(r_res.get("actual_session_id") or target_sid)
                if actual_sid != target_sid:
                    target_sid = actual_sid
                    self._session_aliases[session_id] = target_sid
                    self._reverse_aliases[target_sid] = session_id
                    bridged_on_resume = True
                resumed = True
            except AcpError:
                try:
                    l_res = await self.load_session(target_sid, resume_cwd)
                    actual_sid = str(l_res.get("actual_session_id") or target_sid)
                    if actual_sid != target_sid:
                        target_sid = actual_sid
                        self._session_aliases[session_id] = target_sid
                        self._reverse_aliases[target_sid] = session_id
                        bridged_on_resume = True
                    resumed = True
                except AcpError:
                    resumed = False

            if not resumed:
                # Session belongs to Desktop IDE or another account's store: bridge cleanly onto a fresh ACP session.
                target_sid, effective_prompt = await self._bridge_to_fresh_session(
                    session_id,
                    prompt,
                    resume_cwd=resume_cwd,
                    model=model,
                    reasoning_effort=reasoning_effort,
                )
            elif bridged_on_resume:
                # ACP server created a new session because the old ID wasn't in RAM: seed prior context seamlessly.
                seed = await self._build_context_seed(session_id)
                if seed:
                    effective_prompt = f"{seed}\n\n[Yêu cầu tiếp theo từ người dùng:]\n{prompt}"

        if model:
            await self._apply_model_config(target_sid, model, reasoning_effort)
        elif reasoning_effort:
            await self._apply_reasoning_config(target_sid, reasoning_effort)

        # Priority 1: Explicit Cross-Agent Handoff Packet saved in SQLite `pending_handoffs`
        # (e.g., Antigravity out of quota -> HQ Agent / Hermes / Harness). Consumed exactly once!
        consumed_handoff = False
        if self._memory_hub is not None and effective_prompt == prompt:
            try:
                handoff_seed = await asyncio.to_thread(
                    self._memory_hub.consume_pending_handoff,
                    session_id,
                )
                if not handoff_seed and target_sid != session_id:
                    handoff_seed = await asyncio.to_thread(
                        self._memory_hub.consume_pending_handoff,
                        target_sid,
                    )
                if handoff_seed:
                    effective_prompt = f"{handoff_seed}\n\n[Yêu cầu tiếp theo từ người dùng:]\n{prompt}"
                    consumed_handoff = True
                    self._fresh_unseeded_sessions.discard(target_sid)
            except Exception:
                pass

        # Priority 2: On the very first substantive prompt of a brand-new session (non-handoff),
        # inject compact cross-engine workspace episodes from MemoryHub so switching engines never
        # causes amnesia — while skipping trivial greetings ("hi", "ok"...) so they stay 0-overhead
        # and lazily recalling on the next substantive turn.
        if not consumed_handoff and target_sid in self._fresh_unseeded_sessions:
            from .aios_hub import AiosHub

            if AiosHub.classify_aios_intent(prompt).get("tier") != "bypass":
                self._fresh_unseeded_sessions.discard(target_sid)
                if self._memory_hub is not None and effective_prompt == prompt and resume_cwd:
                    try:
                        ws_seed = await asyncio.to_thread(
                            self._memory_hub.build_workspace_recall_seed,
                            resume_cwd,
                            exclude_session_id=session_id,
                            exclude_engine="hq" if self.engine_id == "hq" else None,
                        )
                        if ws_seed:
                            effective_prompt = f"{ws_seed}\n\n[Yêu cầu hiện tại của người dùng:]\n{prompt}"
                    except Exception:
                        pass

        return target_sid, effective_prompt

    async def _prompt_with_watchdog(
        self,
        session_id: str,
        target_sid: str,
        run_id: str,
        prompt_text: str,
    ) -> Any:
        """Run ACP `session/prompt` with live progress heartbeats and an inactivity stall guard."""
        now = time.monotonic()
        act = self._turn_activity.setdefault(
            session_id,
            {
                "last_event_at": now,
                "active_tools": 0,
                "last_tool_title": "",
                "waiting_approval": False,
            },
        )
        act["last_event_at"] = now
        act["active_tools"] = 0
        act["waiting_approval"] = False

        prompt_task = asyncio.create_task(
            self._client.request(
                "session/prompt",
                {
                    "sessionId": target_sid,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
                timeout=0.0,
            )
        )
        hb_interval = max(0.05, float(self.heartbeat_interval_s))
        poll_step = min(hb_interval, 5.0)
        last_hb_at = now
        try:
            while not prompt_task.done():
                done, _ = await asyncio.wait({prompt_task}, timeout=poll_step)
                if done:
                    break
                cur = time.monotonic()
                if act.get("waiting_approval"):
                    act["last_event_at"] = cur
                    last_hb_at = cur
                    continue
                idle_s = max(0.0, cur - float(act.get("last_event_at") or cur))
                in_tool = int(act.get("active_tools") or 0) > 0
                limit = float(self.tool_stall_timeout_s if in_tool else self.stall_timeout_s)
                if limit > 0 and idle_s >= limit:
                    logger.warning(
                        "ACP %s session %s stalled after %.1fs of silence (in_tool=%s, tool=%s); cancelling stuck prompt",
                        self.engine_id,
                        session_id,
                        idle_s,
                        in_tool,
                        act.get("last_tool_title") or "",
                    )
                    with contextlib.suppress(Exception):
                        await self._client.notify("session/cancel", {"sessionId": target_sid})
                    prompt_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await prompt_task
                    raise _AcpTurnStalledError(
                        f"{self.engine_name} im lặng quá {int(idle_s)}s không phản hồi.",
                        idle_seconds=idle_s,
                    )
                if (cur - last_hb_at) >= hb_interval and idle_s >= hb_interval:
                    last_hb_at = cur
                    tool_label = str(act.get("last_tool_title") or "").strip()
                    hb_msg = (
                        f"Đang chạy công cụ '{tool_label[:48]}' ({int(idle_s)}s)…"
                        if in_tool and tool_label
                        else (
                            f"Đang chờ công cụ hoàn tất ({int(idle_s)}s)…"
                            if in_tool
                            else f"Đang chờ {self.engine_name} phản hồi ({int(idle_s)}s)…"
                        )
                    )
                    await self._bus.publish(
                        session_id,
                        self.engine_id,
                        "status",
                        {
                            "status": "running",
                            "run_id": run_id,
                            "heartbeat": True,
                            "idle_seconds": int(idle_s),
                            "message": hb_msg,
                        },
                    )
            return await prompt_task
        except asyncio.CancelledError:
            if not prompt_task.done():
                prompt_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await prompt_task
            raise

    async def start_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        cwd: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        if self.is_session_running(session_id):
            raise AcpSessionBusyError(
                "Phiên AI đang xử lý tác vụ trước đó. Hãy chờ hoàn tất hoặc bấm Dừng trước khi gửi lệnh mới."
            )
        self.invalidate_sessions_cache()
        resume_cwd = cwd or (self._sessions.get(self._session_aliases.get(session_id, session_id)) or {}).get("cwd") or os.getcwd()

        run_id = f"acp_{uuid.uuid4().hex[:12]}"
        initial_stage = "Đang gửi yêu cầu…" if self._client.is_running else "Đang khởi động kết nối ACP…"
        await self._bus.publish(
            session_id,
            self.engine_id,
            "status",
            {"status": "running", "run_id": run_id, "message": initial_stage},
        )

        async def _drive() -> None:
            self._user_cancelled_sessions.discard(session_id)
            self._turn_metrics[session_id] = {
                "assistant_chars": 0,
                "chars_since_last_tool": 0,
                "tool_calls": 0,
                "thought_chars": 0,
            }
            try:
                if not self._client.is_running:
                    await self._bus.publish(
                        session_id,
                        self.engine_id,
                        "status",
                        {"status": "running", "run_id": run_id, "message": "Đang khởi động ACP & xác thực…"},
                    )
                try:
                    target_sid, effective_prompt = await self._prepare_target_session(
                        session_id,
                        prompt,
                        resume_cwd=resume_cwd,
                        model=model,
                        reasoning_effort=reasoning_effort,
                    )
                except Exception as exc:
                    if not is_acp_auth_or_connection_error(exc):
                        raise
                    logger.warning("ACP auth/connection failure on %s, reconnecting cleanly: %s", self.engine_id, exc)
                    await self._bus.publish(
                        session_id,
                        self.engine_id,
                        "status",
                        {"status": "running", "run_id": run_id, "message": "Đang kết nối lại ACP…"},
                    )
                    await self.reconnect()
                    target_sid, effective_prompt = await self._prepare_target_session(
                        session_id,
                        prompt,
                        resume_cwd=resume_cwd,
                        model=model,
                        reasoning_effort=reasoning_effort,
                    )

                await self._bus.publish(
                    session_id,
                    self.engine_id,
                    "status",
                    {"status": "running", "run_id": run_id, "message": "Đang suy nghĩ…"},
                )

                current_prompt = effective_prompt
                stop_reason = "end_turn"
                usage: dict[str, Any] = {}
                max_retries = max(0, int(self.max_empty_turn_retries))
                max_stall_rec = max(0, int(self.max_stall_recoveries))
                stall_recoveries = 0
                recovered_missing_session = False

                attempt = 0
                while attempt <= max_retries:
                    try:
                        res = await self._prompt_with_watchdog(
                            session_id,
                            target_sid,
                            run_id,
                            current_prompt,
                        )
                    except _AcpTurnStalledError as stall_exc:
                        if stall_recoveries < max_stall_rec:
                            stall_recoveries += 1
                            await self._bus.publish(
                                session_id,
                                self.engine_id,
                                "status",
                                {
                                    "status": "running",
                                    "run_id": run_id,
                                    "message": (
                                        f"⚠️ {self.engine_name} im lặng quá {int(stall_exc.idle_seconds)}s — "
                                        f"đang tự động nối tiếp ({stall_recoveries}/{max_stall_rec})…"
                                    ),
                                },
                            )
                            orig_hint = " ".join((prompt or "").strip().split())[:220]
                            anchor = f' (Yêu cầu gốc: "{orig_hint}")' if orig_hint else ""
                            current_prompt = (
                                f"Lượt trước bị chậm/treo kết nối không có phản hồi{anchor}. "
                                "Hãy kiểm tra nhanh trạng thái hiện tại, hoàn tất nốt phần việc còn dở (nếu có) và trả lời ngắn gọn."
                            )
                            continue
                        raise AcpError(
                            f"{self.engine_name} bị treo quá {int(stall_exc.idle_seconds)}s không có phản hồi "
                            "và đã tự hủy để tránh quay vòng vô hạn. Bạn có thể gửi lại hoặc đổi model nhanh hơn."
                        ) from stall_exc
                    except AcpError as prompt_exc:
                        err_lower = str(prompt_exc).lower()
                        is_missing_session = any(
                            tok in err_lower
                            for tok in ("not found", "no such session", "unknown session", "expired")
                        )
                        if is_missing_session and not recovered_missing_session:
                            recovered_missing_session = True
                            logger.warning(
                                "ACP %s session %s (target=%s) missing on prompt; auto-bridging fresh session with context",
                                self.engine_id,
                                session_id,
                                target_sid,
                            )
                            self._sessions.pop(target_sid, None)
                            await self._bus.publish(
                                session_id,
                                self.engine_id,
                                "status",
                                {"status": "running", "run_id": run_id, "message": "Đang khôi phục mạch phiên làm việc…"},
                            )
                            target_sid, current_prompt = await self._bridge_to_fresh_session(
                                session_id,
                                prompt,
                                resume_cwd=resume_cwd,
                                model=model,
                                reasoning_effort=reasoning_effort,
                            )
                            res = await self._prompt_with_watchdog(
                                session_id,
                                target_sid,
                                run_id,
                                current_prompt,
                            )
                        else:
                            raise
                    stop_reason = (res or {}).get("stopReason") or "end_turn"
                    usage = (
                        (res or {}).get("usage")
                        or (((res or {}).get("_meta") or {}).get("antigravity") or {}).get("turnUsage")
                        or {}
                    )
                    metrics = self._turn_metrics.get(session_id) or {}
                    has_any_reply = metrics.get("assistant_chars", 0) > 0
                    had_tools = metrics.get("tool_calls", 0) > 0
                    has_reply_after_tools = metrics.get("chars_since_last_tool", 0) > 0
                    needs_final_report = (not has_any_reply) or (had_tools and not has_reply_after_tools)
                    if not needs_final_report:
                        break
                    # If the engine explicitly exhausted max_turn_requests, it already emitted a
                    # structured progress summary — never force redundant "write final report" loops.
                    if stop_reason == "max_turn_requests":
                        break
                    if stop_reason not in ("end_turn", "max_tokens"):
                        break
                    if attempt >= min(max_retries, 1):
                        break
                    attempt += 1

                    logger.warning(
                        "ACP %s session %s stopped without final report (stop_reason=%s, tools=%d, chars=%d, post_tool_chars=%d, thought=%d); auto-continuing (%d/%d)",
                        self.engine_id,
                        session_id,
                        stop_reason,
                        metrics.get("tool_calls", 0),
                        metrics.get("assistant_chars", 0),
                        metrics.get("chars_since_last_tool", 0),
                        metrics.get("thought_chars", 0),
                        attempt + 1,
                        min(max_retries, 1),
                    )
                    await self._bus.publish(
                        session_id,
                        self.engine_id,
                        "status",
                        {
                            "status": "running",
                            "run_id": run_id,
                            "message": (
                                "AI đang hoàn tất kết quả sau lệnh vừa chạy…"
                                if had_tools and has_any_reply
                                else "AI đang tiếp tục hoàn tất phản hồi…"
                            ),
                        },
                    )
                    orig_hint = " ".join((prompt or "").strip().split())[:220]
                    anchor = f" (Yêu cầu gốc: \"{orig_hint}\")" if orig_hint else ""
                    if had_tools and has_any_reply:
                        current_prompt = (
                            f"Bạn vừa chạy xong công cụ nhưng chưa xuất kết quả trả lời cuối cùng{anchor}. "
                            "Nếu tác vụ còn bước dở hãy thực hiện nốt; nếu đã xong hãy trình bày ngắn gọn kết quả thật và bằng chứng kiểm chứng."
                        )
                    else:
                        current_prompt = (
                            f"Phản hồi vừa rồi bị ngắt trước khi hoàn tất{anchor}. "
                            "Hãy tiếp tục hoàn thành yêu cầu trên bằng công cụ thực tế nếu cần và trả lời rõ ràng."
                        )

                final_metrics = self._turn_metrics.get(session_id) or {}
                final_missing_reply = (
                    final_metrics.get("assistant_chars", 0) == 0
                    or (
                        final_metrics.get("tool_calls", 0) > 0
                        and final_metrics.get("chars_since_last_tool", 0) == 0
                    )
                )
                if final_missing_reply and stop_reason in (
                    "end_turn",
                    "max_tokens",
                ):
                    fallback_notice = (
                        "Phiên vừa chạy xong công cụ nhưng model hiện tại không trả văn bản cuối cùng. "
                        "Tiến độ công cụ vẫn được lưu — hãy thử đổi model mạnh hơn hoặc gửi yêu cầu tiếp theo."
                        if final_metrics.get("tool_calls", 0) > 0 and final_metrics.get("assistant_chars", 0) > 0
                        else (
                            "Model hiện tại trả phản hồi rỗng sau khi tự động nối tiếp. "
                            "Hãy thử kiểm tra lại API proxy/model đang chọn."
                        )
                    )
                    await self._bus.publish(
                        session_id,
                        self.engine_id,
                        "error",
                        {"message": fallback_notice},
                    )
                    await self._bus.publish(
                        session_id,
                        self.engine_id,
                        "done",
                        {"stop_reason": "empty_turn", "usage": usage},
                    )
                else:
                    await self._bus.publish(
                        session_id,
                        self.engine_id,
                        "done",
                        {"stop_reason": stop_reason, "usage": usage},
                    )
            except asyncio.CancelledError:
                if self._shutting_down:
                    logger.info(
                        "ACP %s session %s interrupted by gateway shutdown; preserving running state for auto-resume",
                        self.engine_id,
                        session_id,
                    )
                    return
                was_user_cancel = session_id in self._user_cancelled_sessions
                self._user_cancelled_sessions.discard(session_id)
                cancel_metrics = self._turn_metrics.get(session_id) or {}
                prefix = "\n\n" if cancel_metrics.get("chars_since_last_tool", 0) > 0 else ""
                stop_notice = (
                    f"{prefix}⏹ Phiên làm việc đã được dừng theo yêu cầu."
                    if was_user_cancel
                    else f"{prefix}⚠️ Phiên làm việc đã bị gián đoạn trước khi hoàn tất."
                )
                await self._bus.publish(session_id, self.engine_id, "message.delta", {"delta": stop_notice})
                await self._bus.publish(session_id, self.engine_id, "done", {"stop_reason": "cancelled"})
            except Exception as exc:
                msg = str(exc)
                low = msg.lower()
                is_true_auth = any(
                    tok in low
                    for tok in (
                        "unauthenticated",
                        "unauthorized",
                        "401",
                        "403",
                        "auth required",
                        "not signed in",
                        "not logged in",
                        "login required",
                        "token expired",
                        "invalid token",
                        "invalid_grant",
                    )
                )
                proc_dead = not self._client.is_running or "acp server exited" in low or "acp connection closed" in low
                if proc_dead or is_true_auth:
                    logger.warning("ACP runtime auth/connection error for %s, resetting client: %s", self.engine_id, exc)
                    await self.reconnect()
                    if is_true_auth:
                        msg = (
                            f"Lỗi xác thực {self.engine_name} ({msg}). "
                            f"Hãy kiểm tra đăng nhập/API key của {self.engine_name}."
                        )
                    else:
                        msg = (
                            f"Tiến trình {self.engine_name} đã thoát hoặc mất kết nối ({msg}). "
                            "Hệ thống đã đặt lại kết nối ACP — bạn có thể gửi lại lệnh."
                        )
                await self._bus.publish(session_id, self.engine_id, "error", {"message": msg})
                await self._bus.publish(session_id, self.engine_id, "done", {"stop_reason": "error"})
            finally:
                self._user_cancelled_sessions.discard(session_id)
                self._turn_metrics.pop(session_id, None)
                self._turn_activity.pop(session_id, None)
                self._active_tasks.pop(session_id, None)

        task = asyncio.create_task(_drive())
        self._active_tasks[session_id] = task
        return run_id

    async def cancel_session(self, session_id: str) -> None:
        self._user_cancelled_sessions.add(session_id)
        target_sid = self._session_aliases.get(session_id, session_id)
        if self._client.is_running:
            with contextlib.suppress(Exception):
                await self._client.notify("session/cancel", {"sessionId": target_sid})
        task = self._active_tasks.get(session_id) or self._active_tasks.get(target_sid)
        if task and not task.done():
            task.cancel()

    async def _apply_model_config(self, session_id: str, model: str, reasoning_effort: str | None) -> None:
        # Subclasses override or fallback gracefully if config option isn't used
        try:
            await self._client.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": model},
                timeout=10.0,
            )
        except AcpError:
            try:
                await self._client.request(
                    "session/set_model",
                    {"sessionId": session_id, "modelId": model},
                    timeout=10.0,
                )
            except AcpError:
                pass
        if reasoning_effort:
            await self._apply_reasoning_config(session_id, reasoning_effort)

    async def _apply_reasoning_config(self, session_id: str, reasoning_effort: str) -> None:
        try:
            await self._client.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "reasoning_effort", "value": reasoning_effort},
                timeout=10.0,
            )
        except AcpError:
            pass

    def _extract_models(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        models: list[dict[str, Any]] = []
        avail = ((payload.get("models") or {}).get("availableModels")) or []
        for item in avail:
            if isinstance(item, dict) and item.get("modelId"):
                models.append({"id": str(item["modelId"]), "name": str(item.get("name") or item["modelId"])})

        for opt in payload.get("configOptions") or []:
            if not isinstance(opt, dict) or opt.get("id") != "model":
                continue
            for entry in opt.get("options") or []:
                if isinstance(entry, dict) and "options" in entry:
                    group_name = str(entry.get("name") or entry.get("group") or "")
                    for sub in entry.get("options") or []:
                        if isinstance(sub, dict) and sub.get("value"):
                            models.append(
                                {
                                    "id": str(sub["value"]),
                                    "name": str(sub.get("name") or sub["value"]),
                                    "group": group_name,
                                    "description": sub.get("description"),
                                }
                            )
                elif isinstance(entry, dict) and entry.get("value"):
                    models.append({"id": str(entry["value"]), "name": str(entry.get("name") or entry["value"])})
        return models
