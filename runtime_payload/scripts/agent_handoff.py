#!/usr/bin/env python3
"""1-Click Cross-Agent Handoff CLI for Antigravity IDE -> HQ Agent / Hermes / DeepSeek Harness.

Usage (from inside Antigravity IDE Terminal or any shell):
  agent-handoff --to hq
  agent-handoff --to hermes --continue
  agent-handoff --to harness --prompt "Tiếp tục bước 3 và chạy test"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path


def _read_gateway_env() -> dict[str, str]:
    env_file = Path.home() / ".agent-command" / "gateway.env"
    out: dict[str, str] = {}
    if not env_file.is_file():
        return out
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Bàn giao liền mạch phiên Antigravity IDE sang HQ Agent / Hermes / Harness."
    )
    parser.add_argument(
        "--to",
        dest="target_engine",
        choices=["hq", "hermes", "harness"],
        default="hq",
        help="Agent đích muốn chuyển tiếp (mặc định: hq)",
    )
    parser.add_argument("--cwd", default=os.getcwd(), help="Thư mục dự án (mặc định: thư mục hiện tại)")
    parser.add_argument("--session-id", default=None, help="Tùy chọn UUID phiên Antigravity cụ thể")
    parser.add_argument("--model", default=None, help="Tùy chọn model đích")
    parser.add_argument("--profile", default=None, help="Tùy chọn profile Hermes đích")
    parser.add_argument("--continue", dest="auto_continue", action="store_true", help="Tự động chạy tiếp ngay lập tức")
    parser.add_argument("--prompt", default=None, help="Lệnh nối tiếp gửi ngay sau khi bàn giao")
    parser.add_argument("--gateway-url", default=None, help="URL Gateway cục bộ (mặc định http://127.0.0.1:8787)")
    args = parser.parse_args()

    gw_env = _read_gateway_env()
    port = gw_env.get("GATEWAY_PORT") or gw_env.get("AGENT_GATEWAY_PORT") or gw_env.get("PORT") or "8765"
    base_url = (args.gateway_url or f"http://127.0.0.1:{port}").rstrip("/")
    token = os.environ.get("GATEWAY_API_TOKEN") or gw_env.get("GATEWAY_API_TOKEN") or gw_env.get("API_TOKEN") or ""

    payload = {
        "target_engine": args.target_engine,
        "cwd": os.path.abspath(args.cwd),
        "source_session_id": args.session_id,
        "target_model": args.model,
        "target_profile": args.profile,
        "reason": "quota_exhausted",
        "auto_continue": bool(args.auto_continue or args.prompt),
        "initial_prompt": args.prompt,
    }
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        f"{base_url}/v1/handoff/from-ide",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")
        print(f"❌ Lỗi Gateway ({e.code}): {detail}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"❌ Không kết nối được Gateway tại {base_url}: {e}", file=sys.stderr)
        print("   Hãy đảm bảo HQ Node Link / Agent Gateway đang chạy.", file=sys.stderr)
        return 1

    sess = data.get("session") or {}
    print(f"✅ Đã bàn giao liền mạch Antigravity IDE → {args.target_engine.upper()}!")
    print(f"   • Phiên nguồn : {data.get('source_session_id')}")
    print(f"   • Phiên mới   : {sess.get('session_id')} ({sess.get('title')})")
    print(f"   • Workspace   : {sess.get('cwd')}")
    print(
        f"   • Ngữ cảnh    : {data.get('turns_count')} lượt | "
        f"{data.get('artifacts_count')} artifact | "
        f"Git `{data.get('git_branch') or '-'}` ({data.get('git_changed_count')} file đổi) | "
        f"{data.get('handoff_chars')} ký tự"
    )
    if data.get("auto_started"):
        print(f"   • Đã tự động chạy tiếp (run_id={data.get('run_id')}) — mở Agent Command Desktop/iOS để xem trực tiếp!")
    else:
        print("   • Mở Agent Command Desktop hoặc Hoang Quoc Hub iOS → chọn phiên mới để chat tiếp ngay!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
