#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
GATEWAY_PORT="${GATEWAY_PORT:-8765}"
LOCAL_URL="http://127.0.0.1:${GATEWAY_PORT}"

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "cloudflared not found in PATH" >&2
  exit 1
fi

# Mode 1: Named Tunnel with Cloudflare token (e.g. for your coudfast domain)
#   export CLOUDFLARED_TUNNEL_TOKEN="..."
#   export PUBLIC_TUNNEL_URL="https://agent.coudfast.com"
if [ -n "${CLOUDFLARED_TUNNEL_TOKEN:-}" ]; then
  echo "Starting Named Cloudflare Tunnel for ${PUBLIC_TUNNEL_URL:-custom coudfast domain} -> $LOCAL_URL"
  if [ -n "${PUBLIC_TUNNEL_URL:-}" ]; then
    "$ROOT_DIR/gateway/.venv/bin/python" "$ROOT_DIR/scripts/print_pairing_qr.py" "$PUBLIC_TUNNEL_URL" || true
  fi
  exec cloudflared tunnel --no-autoupdate run --token "$CLOUDFLARED_TUNNEL_TOKEN"
fi

# Mode 2: Named Tunnel via ~/.cloudflared/config.yml (e.g. TUNNEL_NAME=coudfast)
if [ -n "${TUNNEL_NAME:-}" ]; then
  echo "Starting Cloudflare Tunnel '$TUNNEL_NAME' -> $LOCAL_URL"
  if [ -n "${PUBLIC_TUNNEL_URL:-}" ]; then
    "$ROOT_DIR/gateway/.venv/bin/python" "$ROOT_DIR/scripts/print_pairing_qr.py" "$PUBLIC_TUNNEL_URL" || true
  fi
  exec cloudflared tunnel --no-autoupdate run "$TUNNEL_NAME"
fi

# Mode 3: Instant Quick Tunnel (*.trycloudflare.com, zero domain config required)
echo "Starting Cloudflare Quick Tunnel -> $LOCAL_URL"
LOG_FILE="$(mktemp -t cloudflared-quick.XXXXXX.log)"
cloudflared tunnel --no-autoupdate --url "$LOCAL_URL" 2>&1 | tee "$LOG_FILE" &
CF_PID=$!
trap 'kill "$CF_PID" 2>/dev/null || true; rm -f "$LOG_FILE"' EXIT INT TERM

for _ in $(seq 1 30); do
  URL=$(grep -Eo 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' "$LOG_FILE" | head -n 1 || true)
  if [ -n "$URL" ]; then
    "$ROOT_DIR/gateway/.venv/bin/python" "$ROOT_DIR/scripts/print_pairing_qr.py" "$URL" || true
    break
  fi
  sleep 1
done

wait "$CF_PID"
