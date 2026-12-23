#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
GATEWAY_DIR="$ROOT_DIR/gateway"
VENV_PY="$GATEWAY_DIR/.venv/bin/python"
HOST="${GATEWAY_HOST:-127.0.0.1}"
PORT="${GATEWAY_PORT:-8765}"

if [ ! -x "$VENV_PY" ]; then
  echo "Creating Python 3.11 venv..."
  python3.11 -m venv "$GATEWAY_DIR/.venv"
  "$GATEWAY_DIR/.venv/bin/pip" install -r "$GATEWAY_DIR/requirements.txt"
fi

# Print local/public pairing info & QR before blocking on uvicorn
"$VENV_PY" "$ROOT_DIR/scripts/print_pairing_qr.py" "${PUBLIC_TUNNEL_URL:-}"

cd "$GATEWAY_DIR"
exec "$GATEWAY_DIR/.venv/bin/uvicorn" agent_gateway.app:app --host "$HOST" --port "$PORT"
