#!/bin/bash
set -euo pipefail

# Ubuntu / Debian / Linux 1-command installer for Agent Command Gateway
# Mode 1 (Single Cloudflare Tunnel via Hub Relay - Recommended):
#   RELAY_HUB_URL="https://agent.hoangquoc.click" RELAY_HUB_TOKEN="<token>" ./scripts/install_ubuntu.sh
# Mode 2 (Dedicated Tunnel on this host):
#   PUBLIC_TUNNEL_URL="https://ubuntu.hoangquoc.click" ./scripts/install_ubuntu.sh

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SRC_GATEWAY_DIR="$ROOT_DIR/gateway"
SRC_SCRIPTS_DIR="$ROOT_DIR/scripts"
STATE_DIR="$HOME/.agent-command"
RUNTIME_DIR="$STATE_DIR/runtime"
GATEWAY_DIR="$RUNTIME_DIR/gateway"
SCRIPTS_DIR="$RUNTIME_DIR/scripts"
VENV_DIR="$GATEWAY_DIR/.venv"
SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_FILE="$SERVICE_DIR/agent-command-gateway.service"
DEFAULTS_FILE="$ROOT_DIR/hub.defaults.env"
WATCHDOG_DST="$STATE_DIR/gateway_watchdog.pyw"

mkdir -p "$STATE_DIR" "$RUNTIME_DIR" "$GATEWAY_DIR" "$SCRIPTS_DIR" "$SERVICE_DIR"

# Sync gateway & scripts into fixed runtime folder (~/.agent-command/runtime) for seamless auto-updates
if [ "$(cd "$SRC_GATEWAY_DIR" && pwd)" != "$(cd "$GATEWAY_DIR" && pwd)" ]; then
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete \
      --exclude '.venv' \
      --exclude '__pycache__' \
      --exclude '.pytest_cache' \
      --exclude '*.pyc' \
      "$SRC_GATEWAY_DIR/" "$GATEWAY_DIR/"
  else
    cp -a "$SRC_GATEWAY_DIR/." "$GATEWAY_DIR/"
  fi
fi
if [ "$(cd "$SRC_SCRIPTS_DIR" && pwd)" != "$(cd "$SCRIPTS_DIR" && pwd)" ]; then
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete --exclude '__pycache__' "$SRC_SCRIPTS_DIR/" "$SCRIPTS_DIR/"
  else
    cp -a "$SRC_SCRIPTS_DIR/." "$SCRIPTS_DIR/"
  fi
fi
if [ -f "$ROOT_DIR/VERSION" ]; then
  cp "$ROOT_DIR/VERSION" "$RUNTIME_DIR/VERSION"
fi
cp "$SCRIPTS_DIR/gateway_watchdog.pyw" "$WATCHDOG_DST"
chmod +x "$WATCHDOG_DST"

if [ -f "$DEFAULTS_FILE" ]; then
  while IFS='=' read -r k v; do
    k="$(printf '%s' "$k" | xargs)"
    v="$(printf '%s' "$v" | xargs)"
    [ -z "$k" ] || [ "${k#\#}" != "$k" ] && continue
    if [ "$k" = "RELAY_HUB_URL" ] && [ -z "${RELAY_HUB_URL:-}" ]; then RELAY_HUB_URL="$v"; fi
    if [ "$k" = "RELAY_HUB_TOKEN" ] && [ -z "${RELAY_HUB_TOKEN:-}" ]; then RELAY_HUB_TOKEN="$v"; fi
  done < "$DEFAULTS_FILE"
fi

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3.12 || command -v python3.11 || command -v python3 || true)}"
if [ -z "$PYTHON_BIN" ] && command -v apt-get >/dev/null 2>&1; then
  echo "Installing Python3 & venv via apt-get..."
  sudo apt-get update && sudo apt-get install -y python3 python3-venv
  PYTHON_BIN="$(command -v python3 || true)"
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "Python 3.11+ is required. Install with: sudo apt update && sudo apt install -y python3 python3-venv" >&2
  exit 1
fi

echo "Creating virtualenv with $PYTHON_BIN..."
if ! "$PYTHON_BIN" -m venv "$VENV_DIR" 2>/dev/null; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y python3-venv
    "$PYTHON_BIN" -m venv "$VENV_DIR"
  else
    exit 1
  fi
fi
"$VENV_DIR/bin/pip" install --upgrade pip -q
"$VENV_DIR/bin/pip" install -r "$GATEWAY_DIR/requirements.txt" -q

ENV_FILE="$STATE_DIR/gateway.env"
touch "$ENV_FILE"
chmod 600 "$ENV_FILE"

set_env_kv() {
  local key="$1"
  local val="$2"
  if grep -q "^${key}=" "$ENV_FILE"; then
    sed -i "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  fi
}

if [ -n "${PUBLIC_TUNNEL_URL:-}" ]; then
  set_env_kv "PUBLIC_TUNNEL_URL" "${PUBLIC_TUNNEL_URL%/}"
fi
if [ -n "${RELAY_HUB_URL:-}" ]; then
  if [ -n "${RELAY_HUB_TOKEN:-}" ] && [ -z "${HUB_USERNAME:-}" ]; then
    set_env_kv "RELAY_HUB_URL" "${RELAY_HUB_URL%/}"
    set_env_kv "RELAY_MACHINE_NAME" "${RELAY_MACHINE_NAME:-$(hostname)}"
    set_env_kv "RELAY_HUB_TOKEN" "$RELAY_HUB_TOKEN"
    if ! grep -q '^GATEWAY_API_TOKEN=' "$ENV_FILE"; then
      set_env_kv "GATEWAY_API_TOKEN" "$RELAY_HUB_TOKEN"
    fi
  elif [ -f "$SCRIPTS_DIR/enroll_device.py" ]; then
    "$VENV_DIR/bin/python" "$SCRIPTS_DIR/enroll_device.py" \
      --hub-url "${RELAY_HUB_URL%/}" \
      --machine-name "${RELAY_MACHINE_NAME:-$(hostname)}"
  fi
fi

# Run via gateway_watchdog.pyw so Ubuntu/Linux spokes auto-update silently (SHA-256 + rollback)
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Agent Command Gateway Watchdog (Antigravity, Hermes, DeepSeek Harness)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$GATEWAY_DIR
Environment=PATH=$HOME/.gemini/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=GATEWAY_BIND_HOST=${GATEWAY_HOST:-127.0.0.1}
Environment=GATEWAY_PORT=${GATEWAY_PORT:-8765}
ExecStart=$VENV_DIR/bin/python -u $WATCHDOG_DST
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable --now agent-command-gateway.service
  systemctl --user restart agent-command-gateway.service || true
  echo "✅ systemd user service enabled (with auto-update watchdog): agent-command-gateway.service"
  echo "   Tip for headless servers: sudo loginctl enable-linger $USER"
else
  echo "⚠️ systemctl not found; start manually with: $VENV_DIR/bin/python -u $WATCHDOG_DST"
fi

# Best-effort Ubuntu desktop GUI automation dependencies for HQ Agent desktop_control
if command -v apt-get >/dev/null 2>&1; then
  echo "Checking Ubuntu GUI automation packages (xdotool, wmctrl, clipboard, screenshot)..."
  sudo apt-get update -qq && sudo apt-get install -y -qq xdotool wmctrl xclip wl-clipboard scrot grim \
    || echo "⚠️ Optional GUI automation packages skipped (non-fatal on headless/non-sudo hosts)"
fi

# Best-effort Freefall Voice + Screen MCP runtime setup (isolated venv, non-blocking)
if [ -f "$SCRIPTS_DIR/setup_freefall.py" ]; then
  echo "Setting up Freefall MCP runtime (Ubuntu/Linux)..."
  "$VENV_DIR/bin/python" "$SCRIPTS_DIR/setup_freefall.py" || echo "⚠️ Freefall setup skipped (non-fatal)"
fi

QR_FLAGS=""
if [ "${OPEN_QR_BROWSER:-1}" = "1" ]; then QR_FLAGS="--open-browser"; fi
"$VENV_DIR/bin/python" "$SCRIPTS_DIR/print_pairing_qr.py" $QR_FLAGS "${PUBLIC_TUNNEL_URL:-}" "${RELAY_MACHINE_NAME:-$(hostname)}"
