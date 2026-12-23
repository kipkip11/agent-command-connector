#!/usr/bin/env python3
from __future__ import annotations

import argparse
import html
import json
import os
import platform
import socket
import sys
import webbrowser
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gateway"))

import qrcode
import qrcode.image.svg as qr_svg
from agent_gateway import __version__
from agent_gateway.config import GatewayConfig, detect_lan_ip


def build_pairing_html(
    *,
    host_name: str,
    url: str,
    pair_uri: str,
    payload_json: str,
    svg_markup: str,
) -> str:
    sys_name = platform.system()
    os_label = {"Darwin": "macOS", "Linux": "Ubuntu/Linux", "Windows": "Windows"}.get(sys_name, sys_name)
    esc_name = html.escape(host_name)
    esc_os = html.escape(os_label)
    esc_ver = html.escape(__version__)
    esc_url = html.escape(url)
    esc_uri = html.escape(pair_uri)
    esc_json = html.escape(payload_json)
    return f"""<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Ghép nối Hoàng Quốc Hub — {esc_name}</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #0f1115;
      --card: #181c24;
      --border: #2a3140;
      --ink: #f3f5f8;
      --muted: #98a2b3;
      --accent: #38bdf8;
    }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: var(--bg);
      color: var(--ink);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      padding: 24px;
    }}
    .card {{
      width: min(460px, 100%);
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 28px;
      box-sizing: border-box;
      text-align: center;
    }}
    .badge {{
      display: inline-block;
      padding: 5px 12px;
      border-radius: 999px;
      background: rgba(56, 189, 248, 0.14);
      color: var(--accent);
      font-size: 12px;
      font-weight: 700;
      margin-bottom: 12px;
    }}
    h1 {{ margin: 0 0 6px; font-size: 22px; }}
    .sub {{ margin: 0 0 20px; color: var(--muted); font-size: 14px; line-height: 1.5; }}
    .qr-box {{
      display: inline-block;
      background: #ffffff;
      padding: 18px;
      border-radius: 16px;
      margin-bottom: 18px;
    }}
    .qr-box svg {{ display: block; width: 240px; height: 240px; }}
    .meta {{
      text-align: left;
      background: rgba(255,255,255,0.03);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px 14px;
      font-size: 12.5px;
      line-height: 1.55;
      word-break: break-all;
    }}
    .meta b {{ color: var(--muted); font-weight: 600; }}
    details {{ margin-top: 12px; text-align: left; font-size: 12px; color: var(--muted); }}
    pre {{
      white-space: pre-wrap;
      word-break: break-all;
      background: #0b0d11;
      padding: 10px;
      border-radius: 8px;
      color: #cbd5e1;
      font-size: 11px;
    }}
  </style>
</head>
<body>
  <main class="card">
    <div class="badge">{esc_os} · v{esc_ver} · Đã cài xong</div>
    <h1>{esc_name}</h1>
    <p class="sub">
      Mở <b>Hoàng Quốc Hub → AI Agent → chạm pill chọn máy → Quét QR thêm máy</b> rồi đưa camera vào mã bên dưới.
    </p>
    <div class="qr-box">{svg_markup}</div>
    <div class="meta">
      <div><b>Gateway URL:</b> {esc_url}</div>
      <div><b>Trạng thái:</b> Chạy nền tự động khi mở máy</div>
    </div>
    <details>
      <summary>Thông tin ghép nối thủ công</summary>
      <pre>{esc_uri}</pre>
      <pre>{esc_json}</pre>
    </details>
  </main>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Print pairing QR and optional browser HTML card.")
    parser.add_argument("positional_url", nargs="?", default="", help="Optional explicit Gateway URL")
    parser.add_argument("positional_name", nargs="?", default="", help="Optional explicit host name")
    parser.add_argument("--url", default="", help="Explicit Gateway URL")
    parser.add_argument("--name", default="", help="Explicit host name")
    parser.add_argument("--open-browser", action="store_true", help="Write SVG HTML QR and open default browser")
    args = parser.parse_args()

    cfg = GatewayConfig.from_env()
    explicit_url = (args.url or args.positional_url).strip()
    explicit_name = (args.name or args.positional_name).strip()

    fallback_url = (
        f"{cfg.relay_hub_url}/relay/m/{cfg.relay_machine_id}"
        if cfg.relay_hub_url and cfg.relay_machine_id
        else f"http://{detect_lan_ip()}:{cfg.port}"
    )
    url = (explicit_url or cfg.public_tunnel_url or fallback_url).rstrip("/")
    host_name = explicit_name or cfg.relay_machine_name or socket.gethostname()

    pair_uri = (
        f"agentcmd://pair?url={quote(url, safe='')}"
        f"&token={quote(cfg.api_token, safe='')}"
        f"&name={quote(host_name, safe='')}"
    )
    payload = json.dumps({"url": url, "token": cfg.api_token, "name": host_name}, separators=(",", ":"))

    print(f"\n=== Agent Command Pairing (Gateway v{__version__}) ===")
    print(f"Machine Name: {host_name}")
    print(f"Gateway URL : {url}")
    print(f"Pairing URI : {pair_uri}")
    print(f"Pairing JSON: {payload}\n")

    qr = qrcode.QRCode(border=1)
    qr.add_data(pair_uri)
    qr.make(fit=True)
    qr.print_ascii(invert=True)
    print()

    svg_img = qr.make_image(image_factory=qr_svg.SvgPathImage)
    svg_markup = svg_img.to_string(encoding="unicode")
    html_path = cfg.state_dir / "pairing_qr.html"
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    html_path.write_text(
        build_pairing_html(
            host_name=host_name,
            url=url,
            pair_uri=pair_uri,
            payload_json=payload,
            svg_markup=svg_markup,
        ),
        encoding="utf-8",
    )
    print(f"QR HTML Page: {html_path}")

    if args.open_browser:
        has_display = sys.platform != "linux" or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        if has_display:
            try:
                webbrowser.open(html_path.as_uri())
            except Exception:
                pass


if __name__ == "__main__":
    main()
