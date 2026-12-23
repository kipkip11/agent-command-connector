#!/usr/bin/env python3
"""agent-remote — Cross-Machine Build & Agent Delegation CLI over Agent Command Hub Relay.

Usage:
  agent-remote machines [--os windows|macos|linux] [--json]
  agent-remote capabilities <machine_id|windows|macos|linux|local>
  agent-remote exec <machine_id|windows|macos|linux|local> "<command>" [--cwd DIR] [--shell auto|powershell|cmd|zsh] [--timeout 900]
  agent-remote upload <machine_id|windows|macos|linux|local> <local_file_or_dir> <remote_path> [--extract] [--extract-to DIR]
  agent-remote download <machine_id|windows|macos|linux|local> <remote_path> <local_path>
  agent-remote delegate <machine_id|windows|macos|linux|local> "<prompt>" [--engine antigravity|hermes|harness] [--cwd DIR] [--timeout 600]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB chunks (safe under 16 MB WS Relay frame & Cloudflare limits)

_IGNORE_DIR_NAMES = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".dart_tool",
    "build",
    "dist",
    ".pytest_cache",
    ".mypy_cache",
}


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = raw_line.lstrip("\ufeff").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.lstrip("\ufeff").strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


def _resolve_hub_config(args: argparse.Namespace) -> tuple[str, str, str]:
    """Returns (hub_url, auth_token, source_machine_id) supporting both Hub and Spoke machines."""
    env_file = Path.home() / ".agent-command" / "gateway.env"
    parsed = _parse_env_file(env_file)
    spoke_hub_url = (os.environ.get("RELAY_HUB_URL") or parsed.get("RELAY_HUB_URL") or "").strip()
    is_spoke = bool(spoke_hub_url)

    hub_url = (
        getattr(args, "hub_url", None)
        or os.environ.get("AGENT_HUB_URL")
        or (spoke_hub_url if is_spoke else "http://127.0.0.1:8765")
    ).strip().rstrip("/")
    token = (
        getattr(args, "token", None)
        or os.environ.get("GATEWAY_API_TOKEN")
        or (parsed.get("RELAY_HUB_TOKEN") if is_spoke else parsed.get("GATEWAY_API_TOKEN"))
        or parsed.get("GATEWAY_API_TOKEN")
        or ""
    ).strip()
    source_id = (
        getattr(args, "source_machine", None)
        or os.environ.get("AGENT_SOURCE_MACHINE_ID")
        or (parsed.get("RELAY_MACHINE_ID") if is_spoke else "hub")
        or "hub"
    ).strip()
    if not token:
        print(
            "Lỗi: Không tìm thấy token kết nối Hub (kiểm tra ~/.agent-command/gateway.env hoặc truyền --token).",
            file=sys.stderr,
        )
        sys.exit(2)
    return hub_url, token, source_id


def _http_request(
    url: str,
    *,
    token: str,
    method: str = "GET",
    body: bytes | None = None,
    content_type: str | None = None,
    source_machine_id: str = "",
    timeout: float = 80.0,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    if content_type:
        headers["Content-Type"] = content_type
    if source_machine_id:
        headers["X-Source-Machine-Id"] = source_machine_id
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        err_body = err.read() if hasattr(err, "read") else b""
        return err.code, {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}, err_body


def _http_json(
    url: str,
    *,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    source_machine_id: str = "",
    timeout: float = 80.0,
) -> tuple[int, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    status, _, raw = _http_request(
        url,
        token=token,
        method=method,
        body=body,
        content_type="application/json" if body is not None else None,
        source_machine_id=source_machine_id,
        timeout=timeout,
    )
    try:
        data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    except json.JSONDecodeError:
        data = {"raw": raw.decode("utf-8", errors="replace")}
    return status, data


def _list_machines(hub_url: str, token: str) -> list[dict[str, Any]]:
    status, data = _http_json(f"{hub_url}/v1/relay/machines", token=token, timeout=20.0)
    if status != 200:
        raise RuntimeError(f"Không lấy được danh sách máy (HTTP {status}): {data}")
    return list(data.get("machines") or [])


def _resolve_target_base(
    hub_url: str,
    token: str,
    target: str,
    *,
    source_machine_id: str = "hub",
) -> tuple[str, str]:
    """Resolves a machine selector ('local', 'hub', 'windows', 'macos', 'linux', or machine_id) respecting Fleet policies."""
    t = target.strip()
    if t.lower() in ("local", "hub", "self"):
        return hub_url, "Hub chính (hub)"

    # OS alias match -> ask Hub Fleet Smart Router first so standalone/cluster policies are respected!
    if t.lower() in ("windows", "win", "macos", "mac", "darwin", "linux", "ubuntu"):
        st_r, resolved = _http_json(
            f"{hub_url}/v1/fleet/resolve-target",
            token=token,
            method="POST",
            payload={"source_machine_id": source_machine_id, "target_os": t.lower()},
            source_machine_id=source_machine_id,
            timeout=20.0,
        )
        if st_r == 200 and isinstance(resolved, dict):
            if resolved.get("ok") and isinstance(resolved.get("selected"), dict):
                sel = resolved["selected"]
                mid = str(sel.get("machine_id") or "")
                if mid == "hub" or sel.get("is_hub"):
                    return hub_url, f"{sel.get('name') or 'Hub chính'} (hub)"
                rpath = str(sel.get("relay_path") or f"/relay/m/{mid}").rstrip("/")
                reason = sel.get("match_reason") or ""
                return f"{hub_url}{rpath}", f"{sel.get('name')} ({mid}, {reason})"
            raise RuntimeError(str(resolved.get("detail") or f"Không tìm thấy máy '{t}' hợp lệ để kết hợp."))

    machines = _list_machines(hub_url, token)
    online = [m for m in machines if m.get("connected")]

    # Direct match by machine_id or name/hostname
    for m in online:
        if t.lower() in (
            str(m.get("machine_id", "")).lower(),
            str(m.get("name", "")).lower(),
            str(m.get("hostname", "")).lower(),
        ):
            rpath = str(m.get("relay_path") or f"/relay/m/{m['machine_id']}").rstrip("/")
            return f"{hub_url}{rpath}", f"{m.get('name')} ({m.get('machine_id')})"

    # Fallback OS alias if Hub < v2.0
    if t.lower() in ("windows", "win", "macos", "mac", "darwin", "linux", "ubuntu"):
        want = {
            "win": "windows",
            "windows": "windows",
            "mac": "macos",
            "macos": "macos",
            "darwin": "macos",
            "linux": "linux",
            "ubuntu": "linux",
        }[t.lower()]
        for m in online:
            os_str = str(m.get("os") or "").lower()
            if want in os_str:
                rpath = str(m.get("relay_path") or f"/relay/m/{m['machine_id']}").rstrip("/")
                return f"{hub_url}{rpath}", f"{m.get('name')} ({m.get('machine_id')})"
        raise RuntimeError(
            f"Hiện không có máy '{want}' nào đang Online trên Hub Relay. "
            f"Hãy bật máy {want} và chạy Bộ cài kết nối AI Agent."
        )

    raise RuntimeError(
        f"Không tìm thấy máy '{target}' đang online. Các máy online hiện tại: "
        + (", ".join(f"{m.get('machine_id')} [{m.get('os')}]" for m in online) or "(trống)")
    )


def _hint_if_outdated(status: int, label: str, data: Any) -> None:
    if status == 404:
        print(
            f"Lỗi: Máy {label} chưa có API Remote Build Worker (HTTP 404 — Gateway bản cũ < v1.9.0).\n"
            f"→ Hãy cập nhật Bộ cài kết nối AI Agent v1.9.0 trên máy {label} (từ https://update.hoangquoc.click),\n"
            f"  hoặc dùng lệnh 'agent-remote delegate' để giao việc trực tiếp cho AI Agent trên máy đó.",
            file=sys.stderr,
        )
    else:
        print(f"Lỗi từ {label} (HTTP {status}): {data}", file=sys.stderr)


def cmd_machines(args: argparse.Namespace) -> int:
    hub_url, token, _ = _resolve_hub_config(args)
    machines = _list_machines(hub_url, token)
    if args.os:
        want = args.os.strip().lower()
        machines = [m for m in machines if want in str(m.get("os") or "").lower()]
    if args.online_only:
        machines = [m for m in machines if m.get("connected")]
    if args.json:
        print(json.dumps({"machines": machines}, ensure_ascii=False, indent=2))
        return 0
    if not machines:
        print("(Không có máy nào khớp điều kiện)")
        return 0
    for m in machines:
        state = "ONLINE" if m.get("connected") else "OFFLINE"
        mode = m.get("collab_mode") or "mesh"
        clusters = ", ".join(m.get("cluster_names") or [])
        extra = f" | mode={mode}" + (f" ({clusters})" if clusters else "")
        print(
            f"[{state}] id={m.get('machine_id')} | name={m.get('name')} | "
            f"os={m.get('os')} ({m.get('arch')}) | ver={m.get('version')}{extra}"
        )
    return 0


def cmd_fleet(args: argparse.Namespace) -> int:
    hub_url, token, _ = _resolve_hub_config(args)
    st, data = _http_json(f"{hub_url}/v1/fleet/overview", token=token, timeout=20.0)
    if st != 200:
        print(f"Lỗi lấy thông tin Fleet (HTTP {st}): {data}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print("=== MÁY & CHẾ ĐỘ KẾT HỢP ===")
    for m in data.get("machines") or []:
        state = "ONLINE" if m.get("connected") else "OFFLINE"
        mode = m.get("collab_mode", "mesh")
        clusters = ", ".join(m.get("cluster_names") or [])
        print(
            f"  [{state}] {m.get('machine_id')} ({m.get('name')} · {m.get('os')}) "
            f"→ mode={mode}" + (f" · cụm=[{clusters}]" if clusters else "")
        )
    print("\n=== CỤM MÁY (CLUSTERS) ===")
    clusters_list = data.get("clusters") or []
    if not clusters_list:
        print("  (Chưa tạo cụm máy nào)")
    for c in clusters_list:
        print(f"  • {c.get('cluster_id')} | {c.get('name')}: {', '.join(c.get('member_machine_ids') or [])}")
    return 0


def cmd_policy(args: argparse.Namespace) -> int:
    hub_url, token, _ = _resolve_hub_config(args)
    payload: dict[str, Any] = {}
    if args.mode:
        payload["collab_mode"] = args.mode
    if args.allow_incoming is not None:
        payload["allow_incoming"] = args.allow_incoming == "true"
    if args.allow_outgoing is not None:
        payload["allow_outgoing"] = args.allow_outgoing == "true"
    st, data = _http_json(
        f"{hub_url}/v1/fleet/machines/{urllib.parse.quote(args.machine)}/policy",
        token=token,
        method="PUT",
        payload=payload,
        timeout=20.0,
    )
    if st != 200:
        print(f"Lỗi cập nhật chính sách máy (HTTP {st}): {data}", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_cluster(args: argparse.Namespace) -> int:
    hub_url, token, _ = _resolve_hub_config(args)
    if args.action == "create":
        members = [m.strip() for m in (args.members or "").split(",") if m.strip()]
        st, data = _http_json(
            f"{hub_url}/v1/fleet/clusters",
            token=token,
            method="POST",
            payload={"name": args.name or "", "description": args.description or "", "member_machine_ids": members},
            timeout=20.0,
        )
    elif args.action == "delete":
        st, data = _http_json(
            f"{hub_url}/v1/fleet/clusters/{urllib.parse.quote(args.cluster_id or '')}",
            token=token,
            method="DELETE",
            timeout=20.0,
        )
    else:
        st, data = _http_json(f"{hub_url}/v1/fleet/overview", token=token, timeout=20.0)
        if st == 200:
            data = {"clusters": data.get("clusters") or []}
    if st != 200:
        print(f"Lỗi quản lý cụm máy (HTTP {st}): {data}", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_capabilities(args: argparse.Namespace) -> int:
    hub_url, token, src_id = _resolve_hub_config(args)
    base, label = _resolve_target_base(hub_url, token, args.machine, source_machine_id=src_id)
    status, data = _http_json(
        f"{base}/v1/remote/capabilities",
        token=token,
        source_machine_id=src_id,
        timeout=30.0,
    )
    if status != 200:
        _hint_if_outdated(status, label, data)
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"Máy: {label}")
    print(f"OS: {data.get('os')} ({data.get('arch')}) | Hostname: {data.get('hostname')}")
    print(f"Build root: {data.get('build_root')}")
    print(f"Công cụ khả dụng: {', '.join(data.get('available_tools') or []) or '(chưa phát hiện)'}")
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    hub_url, token, src_id = _resolve_hub_config(args)
    base, label = _resolve_target_base(hub_url, token, args.machine, source_machine_id=src_id)
    status, data = _http_json(
        f"{base}/v1/remote/exec",
        token=token,
        method="POST",
        payload={
            "command": args.command,
            "cwd": args.cwd or "",
            "shell": args.shell,
            "timeout_seconds": args.timeout,
            "wait_seconds": 3.0,
        },
        source_machine_id=src_id,
        timeout=45.0,
    )
    if status != 200:
        _hint_if_outdated(status, label, data)
        return 1

    job_id = str(data.get("job_id") or "")
    out = str(data.get("output") or "")
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    offset = int(data.get("next_offset") or 0)
    job_status = str(data.get("status") or "running")
    exit_code = data.get("exit_code")

    deadline = time.time() + float(args.timeout) + 30.0
    while job_status == "running" and time.time() < deadline:
        time.sleep(1.5)
        st, poll = _http_json(
            f"{base}/v1/remote/exec/{urllib.parse.quote(job_id)}?offset={offset}",
            token=token,
            source_machine_id=src_id,
            timeout=30.0,
        )
        if st != 200:
            print(f"\nLỗi khi đọc log job {job_id} (HTTP {st}): {poll}", file=sys.stderr)
            return 1
        chunk = str(poll.get("output") or "")
        if chunk:
            sys.stdout.write(chunk)
            sys.stdout.flush()
        offset = int(poll.get("next_offset") or offset)
        job_status = str(poll.get("status") or "running")
        exit_code = poll.get("exit_code")

    if job_status == "done" and (exit_code == 0 or exit_code is None):
        return 0
    print(f"\n[agent-remote] Kết thúc với status={job_status}, exit_code={exit_code}", file=sys.stderr)
    return int(exit_code) if isinstance(exit_code, int) and exit_code != 0 else 1


def _zip_directory(src_dir: Path, dst_zip: Path) -> int:
    count = 0
    with zipfile.ZipFile(dst_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as zf:
        for root, dirs, files in os.walk(src_dir):
            dirs[:] = [d for d in dirs if d not in _IGNORE_DIR_NAMES]
            for fn in files:
                full = Path(root) / fn
                rel = full.relative_to(src_dir)
                zf.write(full, arcname=str(rel))
                count += 1
    return count


def cmd_upload(args: argparse.Namespace) -> int:
    hub_url, token, src_id = _resolve_hub_config(args)
    base, label = _resolve_target_base(hub_url, token, args.machine, source_machine_id=src_id)
    local_path = Path(args.local_path).expanduser().resolve()
    if not local_path.exists():
        print(f"Lỗi: Không tìm thấy đường dẫn cục bộ: {local_path}", file=sys.stderr)
        return 1

    tmp_zip: Path | None = None
    auto_extract = bool(args.extract)
    remote_path = args.remote_path
    extract_to = args.extract_to

    if local_path.is_dir():
        fd, tmp_name = tempfile.mkstemp(prefix="agent_remote_src_", suffix=".zip")
        os.close(fd)
        tmp_zip = Path(tmp_name)
        file_count = _zip_directory(local_path, tmp_zip)
        print(f"Đóng gói thư mục ({file_count} tệp, {tmp_zip.stat().st_size:,} bytes) → tải lên {label}...")
        upload_file = tmp_zip
        if not remote_path.lower().endswith(".zip"):
            extract_to = extract_to or remote_path
            trimmed_remote = remote_path.rstrip("/\\")
            remote_path = f"{trimmed_remote}.zip"
            auto_extract = True
    else:
        upload_file = local_path

    try:
        total_size = upload_file.stat().st_size
        sha = hashlib.sha256()
        offset = 0
        last_resp: dict[str, Any] = {}
        with upload_file.open("rb") as f:
            while True:
                chunk = f.read(CHUNK_SIZE)
                if chunk:
                    sha.update(chunk)
                next_off = offset + len(chunk)
                is_last = next_off >= total_size
                q_params: dict[str, str] = {
                    "path": remote_path,
                    "offset": str(offset),
                    "finish": "true" if is_last else "false",
                }
                if is_last and auto_extract:
                    q_params["extract_zip"] = "true"
                    if extract_to:
                        q_params["extract_to"] = extract_to
                url = f"{base}/v1/remote/files/upload?{urllib.parse.urlencode(q_params)}"
                st, _, raw = _http_request(
                    url,
                    token=token,
                    method="POST",
                    body=chunk,
                    content_type="application/octet-stream",
                    source_machine_id=src_id,
                    timeout=75.0,
                )
                try:
                    data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                except json.JSONDecodeError:
                    data = {"raw": raw.decode("utf-8", errors="replace")}
                if st != 200:
                    _hint_if_outdated(st, label, data)
                    return 1
                last_resp = data
                offset = next_off
                if is_last:
                    break

        expected_sha = sha.hexdigest()
        remote_sha = str(last_resp.get("sha256") or "")
        if remote_sha and remote_sha != expected_sha:
            print(f"Lỗi: SHA256 không khớp! local={expected_sha}, remote={remote_sha}", file=sys.stderr)
            return 1
        print(json.dumps(last_resp, ensure_ascii=False, indent=2))
        return 0
    finally:
        if tmp_zip is not None and tmp_zip.exists():
            tmp_zip.unlink(missing_ok=True)


def cmd_download(args: argparse.Namespace) -> int:
    hub_url, token, src_id = _resolve_hub_config(args)
    base, label = _resolve_target_base(hub_url, token, args.machine, source_machine_id=src_id)
    dst = Path(args.local_path).expanduser().resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)

    offset = 0
    sha = hashlib.sha256()
    remote_sha = ""
    total_size = 0

    with dst.open("wb") as f:
        while True:
            q = urllib.parse.urlencode(
                {"path": args.remote_path, "offset": str(offset), "chunk_size": str(CHUNK_SIZE)}
            )
            url = f"{base}/v1/remote/files/download?{q}"
            st, headers, raw = _http_request(
                url,
                token=token,
                method="GET",
                source_machine_id=src_id,
                timeout=75.0,
            )
            if st != 200:
                try:
                    err_data = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    err_data = raw.decode("utf-8", errors="replace")
                _hint_if_outdated(st, label, err_data)
                return 1
            if raw:
                f.write(raw)
                sha.update(raw)
            total_size = int(headers.get("x-file-total-size") or len(raw))
            offset = int(headers.get("x-file-next-offset") or (offset + len(raw)))
            if headers.get("x-file-sha256"):
                remote_sha = headers["x-file-sha256"]
            if headers.get("x-file-eof", "true").lower() == "true" or offset >= total_size:
                break

    local_sha = sha.hexdigest()
    if remote_sha and remote_sha != local_sha:
        print(f"Lỗi: SHA256 không khớp sau khi tải! local={local_sha}, remote={remote_sha}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "ok": True,
                "machine": label,
                "remote_path": args.remote_path,
                "local_path": str(dst),
                "size_bytes": total_size,
                "sha256": local_sha,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_delegate(args: argparse.Namespace) -> int:
    """Delegates a task directly to an AI Agent session running on the remote machine and waits for the report."""
    hub_url, token, src_id = _resolve_hub_config(args)
    base, label = _resolve_target_base(hub_url, token, args.machine, source_machine_id=src_id)
    engine = args.engine

    # 1. Resolve cwd if not provided (use remote default workspace)
    cwd = args.cwd or ""
    if not cwd:
        st_ws, ws_data = _http_json(f"{base}/v1/workspaces", token=token, source_machine_id=src_id, timeout=20.0)
        if st_ws == 200:
            ws_list = ws_data.get("workspaces") or []
            if ws_list:
                cwd = str(ws_list[0].get("path") or "")

    # 2. Create session on remote machine
    st_create, created = _http_json(
        f"{base}/v1/sessions",
        token=token,
        method="POST",
        payload={"engine": engine, "cwd": cwd, "title": f"Remote Build ({args.prompt[:40]})"},
        source_machine_id=src_id,
        timeout=35.0,
    )
    if st_create != 200:
        print(f"Lỗi tạo phiên AI trên {label} (HTTP {st_create}): {created}", file=sys.stderr)
        return 1

    sess = created.get("session") or created
    sid = str(sess.get("session_id") or "")
    if not sid:
        print(f"Lỗi: Không nhận được session_id từ {label}: {created}", file=sys.stderr)
        return 1

    print(f"[agent-remote] Đã giao việc cho {engine} trên {label} (session={sid})...", file=sys.stderr)

    # 3. Send prompt
    st_p, p_res = _http_json(
        f"{base}/v1/sessions/{engine}/{urllib.parse.quote(sid)}/prompt",
        token=token,
        method="POST",
        payload={"prompt": args.prompt, "cwd": cwd or None},
        source_machine_id=src_id,
        timeout=45.0,
    )
    if st_p != 200:
        print(f"Lỗi gửi prompt tới {label} (HTTP {st_p}): {p_res}", file=sys.stderr)
        return 1

    # 4. Poll messages until done event arrives
    after_seq = 0
    reply_chunks: list[str] = []
    deadline = time.time() + float(args.timeout)
    while time.time() < deadline:
        time.sleep(2.0)
        q = urllib.parse.urlencode({"after_seq": str(after_seq), "include_history": "false"})
        st_m, m_data = _http_json(
            f"{base}/v1/sessions/{engine}/{urllib.parse.quote(sid)}/messages?{q}",
            token=token,
            timeout=30.0,
        )
        if st_m != 200:
            continue
        events = m_data.get("events") or []
        finished = False
        for ev in events:
            seq = int(ev.get("seq") or 0)
            if seq > after_seq:
                after_seq = seq
            etype = str(ev.get("type") or "")
            edata = ev.get("data") or {}
            if etype == "message.delta":
                delta = str(edata.get("delta") or "")
                if delta:
                    reply_chunks.append(delta)
            elif etype == "message.final":
                text = str(edata.get("text") or "")
                if text and not reply_chunks:
                    reply_chunks.append(text)
            elif etype == "error":
                print(f"[remote-error] {edata.get('message')}", file=sys.stderr)
            elif etype == "done":
                finished = True
        if finished:
            print("".join(reply_chunks).strip())
            return 0

    print(f"Hết thời gian chờ ({args.timeout}s) phiên {sid} trên {label}.", file=sys.stderr)
    if reply_chunks:
        print("".join(reply_chunks).strip())
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="agent-remote",
        description="Điều phối biên dịch & giao việc chéo máy (Mac mini <-> PC Windows) qua Hub Relay.",
    )
    parser.add_argument("--hub-url", default=None, help="URL Hub Gateway (mặc định: http://127.0.0.1:8765)")
    parser.add_argument("--token", default=None, help="Bearer token (mặc định đọc từ ~/.agent-command/gateway.env)")
    parser.add_argument("--source-machine", default=None, help="Mã máy nguồn để kiểm tra chính sách cụm (mặc định: hub hoặc RELAY_MACHINE_ID)")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_f = sub.add_parser("fleet", help="Xem toàn bộ chế độ kết hợp (Độc lập / Cụm / Toàn bộ) và danh sách cụm máy")
    p_f.add_argument("--json", action="store_true")
    p_f.set_defaults(func=cmd_fleet)

    p_pol = sub.add_parser("policy", help="Đổi chế độ kết hợp của một máy (standalone | group | mesh)")
    p_pol.add_argument("machine", help="machine_id (hoặc 'hub')")
    p_pol.add_argument("--mode", choices=["standalone", "group", "mesh"], default=None)
    p_pol.add_argument("--allow-incoming", choices=["true", "false"], default=None)
    p_pol.add_argument("--allow-outgoing", choices=["true", "false"], default=None)
    p_pol.set_defaults(func=cmd_policy)

    p_cls = sub.add_parser("cluster", help="Quản lý cụm máy chỉ định (list | create | delete)")
    p_cls.add_argument("action", choices=["list", "create", "delete"])
    p_cls.add_argument("--name", default="", help="Tên cụm máy (khi create)")
    p_cls.add_argument("--description", default="", help="Mô tả cụm máy")
    p_cls.add_argument("--members", default="", help="Danh sách machine_id cách nhau bởi dấu phẩy (VD: hub,win-01)")
    p_cls.add_argument("--cluster-id", default="", help="ID cụm máy (khi delete)")
    p_cls.set_defaults(func=cmd_cluster)

    p_m = sub.add_parser("machines", help="Liệt kê các máy đã kết nối qua Hub Relay")
    p_m.add_argument("--os", default="", help="Lọc theo OS (windows, macos, linux)")
    p_m.add_argument("--online-only", action="store_true", help="Chỉ hiển thị máy đang online")
    p_m.add_argument("--json", action="store_true")
    p_m.set_defaults(func=cmd_machines)

    p_c = sub.add_parser("capabilities", help="Kiểm tra toolchain/SDK biên dịch trên máy đích")
    p_c.add_argument("machine", help="machine_id hoặc windows|macos|linux|local")
    p_c.add_argument("--json", action="store_true")
    p_c.set_defaults(func=cmd_capabilities)

    p_e = sub.add_parser("exec", help="Chạy lệnh biên dịch từ xa và stream log trực tiếp")
    p_e.add_argument("machine", help="machine_id hoặc windows|macos|linux|local")
    p_e.add_argument("command", help="Lệnh cần chạy trên máy đích")
    p_e.add_argument("--cwd", default="", help="Thư mục làm việc trên máy đích (mặc định: AgentBuilds)")
    p_e.add_argument("--shell", default="auto", choices=["auto", "powershell", "cmd", "zsh", "sh"])
    p_e.add_argument("--timeout", type=int, default=900)
    p_e.set_defaults(func=cmd_exec)

    p_u = sub.add_parser("upload", help="Đẩy file hoặc thư mục mã nguồn sang máy đích (chia mảnh 4MB + SHA256)")
    p_u.add_argument("machine", help="machine_id hoặc windows|macos|linux|local")
    p_u.add_argument("local_path", help="Đường dẫn file hoặc thư mục trên máy hiện tại")
    p_u.add_argument("remote_path", help="Đường dẫn đích trên máy từ xa (tương đối trong AgentBuilds hoặc tuyệt đối trong workspace)")
    p_u.add_argument("--extract", action="store_true", help="Tự giải nén nếu là file .zip")
    p_u.add_argument("--extract-to", default="", help="Thư mục giải nén đích")
    p_u.set_defaults(func=cmd_upload)

    p_d = sub.add_parser("download", help="Tải file thành phẩm (.exe/.zip/.msi) từ máy đích về máy hiện tại")
    p_d.add_argument("machine", help="machine_id hoặc windows|macos|linux|local")
    p_d.add_argument("remote_path", help="Đường dẫn file trên máy đích")
    p_d.add_argument("local_path", help="Đường dẫn lưu cục bộ")
    p_d.set_defaults(func=cmd_download)

    p_g = sub.add_parser("delegate", help="Giao nhiệm vụ trực tiếp cho AI Agent trên máy đích")
    p_g.add_argument("machine", help="machine_id hoặc windows|macos|linux|local")
    p_g.add_argument("prompt", help="Yêu cầu giao cho AI Agent trên máy đích")
    p_g.add_argument("--engine", default="antigravity", choices=["antigravity", "hermes", "harness"])
    p_g.add_argument("--cwd", default="", help="Thư mục dự án trên máy đích")
    p_g.add_argument("--timeout", type=int, default=600)
    p_g.set_defaults(func=cmd_delegate)

    args = parser.parse_args()
    try:
        return int(args.func(args))
    except RuntimeError as exc:
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
