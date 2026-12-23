#!/usr/bin/env python3
"""Interactive / automated user login & per-user device enrollment for Agent Command 1-Click Installer.

Works identically on macOS, Windows, and Ubuntu inside the Gateway virtualenv.
Authenticates the user against the Hub (`POST /v1/auth/device-enroll`), obtains a
dedicated per-device token (`dev_...`), and saves it into `~/.agent-command/gateway.env`.
"""

from __future__ import annotations

import argparse
import getpass
import os
import platform
import secrets
import socket
import sys
from pathlib import Path

import httpx


def _os_label() -> str:
    s = platform.system()
    return {"Darwin": "macOS", "Linux": "Ubuntu/Linux", "Windows": "Windows"}.get(s, s)


def _read_env(env_path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not env_path.is_file():
        return data
    for raw in env_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def _write_env(env_path: Path, data: dict[str, str]) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{k}={data[k]}" for k in sorted(data.keys()) if k and data[k] is not None]
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if platform.system() != "Windows":
        try:
            os.chmod(env_path, 0o600)
        except OSError:
            pass


def _default_machine_id(existing: dict[str, str], hostname: str) -> str:
    cur = existing.get("RELAY_MACHINE_ID", "").strip()
    if cur:
        return cur
    safe_host = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in hostname.lower()).strip("-") or "machine"
    return f"{safe_host[:32]}-{secrets.token_hex(2)}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Enroll this machine to an Agent Command user account")
    parser.add_argument("--hub-url", default=os.environ.get("RELAY_HUB_URL", "https://agent.hoangquoc.click"))
    parser.add_argument("--username", default=os.environ.get("HUB_USERNAME", ""))
    parser.add_argument("--password", default=os.environ.get("HUB_PASSWORD", ""))
    parser.add_argument("--machine-name", default=os.environ.get("RELAY_MACHINE_NAME", ""))
    parser.add_argument("--force", action="store_true", help="Force re-login even if already enrolled")
    args = parser.parse_args()

    state_dir = Path.home() / ".agent-command"
    env_path = state_dir / "gateway.env"
    existing = _read_env(env_path)

    hub_url = (args.hub_url or existing.get("RELAY_HUB_URL") or "https://agent.hoangquoc.click").strip().rstrip("/")
    existing_public = existing.get("PUBLIC_TUNNEL_URL", "").strip().rstrip("/")
    if existing_public and existing_public == hub_url and not args.force:
        print(f"[Hub] Máy này đang là Hub chính ({existing_public}) — bỏ qua bước gắn Relay Spoke.")
        return 0

    hostname = socket.gethostname()
    default_name = (args.machine_name or existing.get("RELAY_MACHINE_NAME") or hostname).strip()
    existing_token = existing.get("RELAY_HUB_TOKEN", "").strip()
    existing_owner = existing.get("OWNER_USERNAME", "").strip()

    interactive = sys.stdin.isatty() and not (args.username and args.password)

    # If already enrolled with a per-user device token, allow quick keep-existing
    if existing_token.startswith("dev_") and not args.force and not (args.username and args.password):
        owner_hint = existing_owner or "tài khoản hiện tại"
        if not interactive:
            print(f"[OK] Giữ nguyên kết nối đã gắn với {owner_hint} (machine_id={existing.get('RELAY_MACHINE_ID', '')}).")
            return 0
        ans = input(f"Máy này đã gắn với tài khoản '{owner_hint}' ({default_name}). Giữ nguyên? [Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            print(f"[OK] Tiếp tục dùng tài khoản '{owner_hint}'.")
            return 0

    # If a legacy HubToken was explicitly provided non-interactively without username/password, respect it
    if not interactive and not args.username and existing_token:
        return 0

    print("")
    print("============================================================")
    print("  ĐĂNG NHẬP TÀI KHOẢN AI AGENT ĐỂ GẮN THIẾT BỊ NÀY VÀO HUB  ")
    print("============================================================")

    if interactive:
        entered_url = input(f"Hub URL [{hub_url}]: ").strip().rstrip("/")
        if entered_url:
            hub_url = entered_url

    # Check auth status on Hub
    needs_setup = False
    allow_register = True
    try:
        st_resp = httpx.get(f"{hub_url}/v1/auth/status", timeout=10.0)
        if st_resp.status_code == 200:
            st_data = st_resp.json()
            needs_setup = bool(st_data.get("needs_setup", False))
            allow_register = bool(st_data.get("allow_self_register", True))
    except Exception as exc:
        print(f"[CẢNH BÁO] Không kiểm tra được trạng thái Hub ({hub_url}): {exc}")

    username = args.username.strip()
    password = args.password
    machine_name = default_name

    for attempt in range(1, 4):
        if interactive:
            if needs_setup:
                print("\n[Thiết lập lần đầu] Hub chưa có tài khoản nào — tài khoản bạn tạo sẽ là Admin.")
            elif allow_register and attempt == 1:
                print("Mẹo: Nếu chưa có tài khoản, nhập 'new' ở dòng Tên đăng nhập để tạo tài khoản mới.")

            if not username:
                username = input("Tên đăng nhập (Username): ").strip()
            if username.lower() == "new" or needs_setup:
                if username.lower() == "new":
                    username = input("Tên đăng nhập mới (3-32 ký tự, chữ thường/số): ").strip()
                disp = input(f"Tên hiển thị [{username}]: ").strip() or username
                pwd1 = getpass.getpass("Mật khẩu mới (tối thiểu 6 ký tự): ")
                pwd2 = getpass.getpass("Nhập lại mật khẩu: ")
                if pwd1 != pwd2:
                    print("[LỖI] Mật khẩu nhập lại không khớp.\n")
                    username = ""
                    continue
                try:
                    reg = httpx.post(
                        f"{hub_url}/v1/auth/register",
                        json={
                            "username": username,
                            "password": pwd1,
                            "display_name": disp,
                            "device_name": default_name,
                            "platform": _os_label().lower(),
                        },
                        timeout=15.0,
                    )
                    if reg.status_code != 200:
                        detail = reg.json().get("detail", reg.text) if reg.headers.get("content-type", "").startswith("application/json") else reg.text
                        print(f"[LỖI] Tạo tài khoản thất bại: {detail}\n")
                        username = ""
                        continue
                    print(f"[OK] Đã tạo tài khoản '{username}' thành công!")
                    password = pwd1
                    needs_setup = False
                except Exception as exc:
                    print(f"[LỖI] Không kết nối được tới {hub_url}: {exc}\n")
                    username = ""
                    continue
            else:
                if not password:
                    password = getpass.getpass(f"Mật khẩu cho '{username}': ")

            entered_name = input(f"Tên gợi nhớ cho máy này [{machine_name}]: ").strip()
            if entered_name:
                machine_name = entered_name

        if not username or not password:
            print("[LỖI] Cần nhập đầy đủ Tên đăng nhập và Mật khẩu.")
            if not interactive:
                return 1
            username = ""
            password = ""
            continue

        mid = _default_machine_id(existing, hostname)
        try:
            resp = httpx.post(
                f"{hub_url}/v1/auth/device-enroll",
                json={
                    "username": username,
                    "password": password,
                    "machine_id": mid,
                    "machine_name": machine_name,
                    "os": _os_label(),
                    "hostname": hostname,
                    "arch": platform.machine(),
                },
                timeout=15.0,
            )
        except Exception as exc:
            print(f"[LỖI] Không thể kết nối tới Hub {hub_url}: {exc}")
            if not interactive:
                return 1
            password = ""
            continue

        if resp.status_code != 200:
            try:
                detail = resp.json().get("detail") or resp.text
            except Exception:
                detail = resp.text
            print(f"[LỖI] Đăng nhập/gắn máy thất bại ({resp.status_code}): {detail}\n")
            if not interactive:
                return 1
            username = ""
            password = ""
            continue

        body = resp.json()
        dev = body.get("device") or {}
        dev_token = str(dev.get("device_token") or "").strip()
        final_mid = str(dev.get("machine_id") or mid).strip()
        owner_username = str(dev.get("owner_username") or username).strip()

        if not dev_token:
            print("[LỖI] Hub không trả về device_token.")
            return 1

        existing["RELAY_HUB_URL"] = hub_url
        existing["RELAY_HUB_TOKEN"] = dev_token
        existing["GATEWAY_API_TOKEN"] = dev_token
        existing["RELAY_MACHINE_ID"] = final_mid
        existing["RELAY_MACHINE_NAME"] = machine_name
        existing["OWNER_USERNAME"] = owner_username
        _write_env(env_path, existing)

        print("")
        print(f"[OK] Đã gắn máy '{machine_name}' (ID: {final_mid}) vào tài khoản '{owner_username}'!")
        print(f"[OK] Mở app AI Agent trên iPhone / macOS / Windows và đăng nhập '{owner_username}' để dùng ngay.")
        return 0

    print("[LỖI] Đã vượt quá số lần thử đăng nhập.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
