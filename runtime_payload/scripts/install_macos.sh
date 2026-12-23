#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SRC_GATEWAY_DIR="$ROOT_DIR/gateway"
SRC_SCRIPTS_DIR="$ROOT_DIR/scripts"
STATE_DIR="$HOME/.agent-command"
RUNTIME_DIR="$STATE_DIR/runtime"
GATEWAY_DIR="$RUNTIME_DIR/gateway"
SCRIPTS_DIR="$RUNTIME_DIR/scripts"
VENV_DIR="$GATEWAY_DIR/.venv"
PLIST_PATH="$HOME/Library/LaunchAgents/com.hoangquoc.agentgateway.plist"
ENV_FILE="$STATE_DIR/gateway.env"
DEFAULTS_FILE="$ROOT_DIR/hub.defaults.env"
WATCHDOG_DST="$STATE_DIR/gateway_watchdog.pyw"

mkdir -p "$STATE_DIR" "$RUNTIME_DIR" "$GATEWAY_DIR" "$SCRIPTS_DIR" "$HOME/Library/LaunchAgents"

# Sync gateway & scripts into fixed runtime folder (~/.agent-command/runtime) so auto-updater works reliably
if [ "$(cd "$SRC_GATEWAY_DIR" && pwd)" != "$(cd "$GATEWAY_DIR" && pwd)" ]; then
  rsync -a --delete \
    --exclude '.venv' \
    --exclude '__pycache__' \
    --exclude '.pytest_cache' \
    --exclude '*.pyc' \
    --exclude '.DS_Store' \
    "$SRC_GATEWAY_DIR/" "$GATEWAY_DIR/"
fi
if [ "$(cd "$SRC_SCRIPTS_DIR" && pwd)" != "$(cd "$SCRIPTS_DIR" && pwd)" ]; then
  rsync -a --delete \
    --exclude '__pycache__' \
    --exclude '.DS_Store' \
    "$SRC_SCRIPTS_DIR/" "$SCRIPTS_DIR/"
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
if [ -z "$PYTHON_BIN" ] && command -v brew >/dev/null 2>&1; then
  echo "Installing python@3.11 via Homebrew..."
  brew install python@3.11
  PYTHON_BIN="$(command -v python3.11 || command -v python3 || true)"
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "Python 3.11+ is required. Install Homebrew or Python from https://www.python.org/downloads/" >&2
  exit 1
fi

"$PYTHON_BIN" -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --upgrade pip -q
"$VENV_DIR/bin/pip" install -r "$GATEWAY_DIR/requirements.txt" -q

touch "$ENV_FILE"
chmod 600 "$ENV_FILE"

set_env_kv() {
  local key="$1"
  local val="$2"
  if grep -q "^${key}=" "$ENV_FILE"; then
    sed -i '' "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  fi
}

if [ -n "${PUBLIC_TUNNEL_URL:-}" ]; then
  set_env_kv "PUBLIC_TUNNEL_URL" "${PUBLIC_TUNNEL_URL%/}"
fi

EXISTING_PUBLIC="$(grep '^PUBLIC_TUNNEL_URL=' "$ENV_FILE" | head -n1 | cut -d= -f2- || true)"
MACHINE_NAME="${RELAY_MACHINE_NAME:-$(scutil --get ComputerName 2>/dev/null || hostname)}"

# Avoid self-relay loop if this Mac is already the main Hub Tunnel host
if [ -n "${RELAY_HUB_URL:-}" ] && [ "${RELAY_HUB_URL%/}" != "${EXISTING_PUBLIC%/}" ]; then
  if [ -n "${RELAY_HUB_TOKEN:-}" ] && [ -z "${HUB_USERNAME:-}" ]; then
    set_env_kv "RELAY_HUB_URL" "${RELAY_HUB_URL%/}"
    set_env_kv "RELAY_MACHINE_NAME" "$MACHINE_NAME"
    set_env_kv "RELAY_HUB_TOKEN" "$RELAY_HUB_TOKEN"
    if ! grep -q '^GATEWAY_API_TOKEN=' "$ENV_FILE"; then
      set_env_kv "GATEWAY_API_TOKEN" "$RELAY_HUB_TOKEN"
    fi
  elif [ -f "$SCRIPTS_DIR/enroll_device.py" ]; then
    "$VENV_DIR/bin/python" "$SCRIPTS_DIR/enroll_device.py" \
      --hub-url "${RELAY_HUB_URL%/}" \
      --machine-name "$MACHINE_NAME"
  fi
fi

# Launch via cross-platform gateway_watchdog.pyw so macOS spokes auto-update seamlessly (SHA-256 + rollback)
cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.hoangquoc.agentgateway</string>
    <key>ProgramArguments</key>
    <array>
        <string>$VENV_DIR/bin/python</string>
        <string>-u</string>
        <string>$WATCHDOG_DST</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$GATEWAY_DIR</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$HOME/.gemini/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>GATEWAY_BIND_HOST</key>
        <string>${GATEWAY_HOST:-127.0.0.1}</string>
        <key>GATEWAY_PORT</key>
        <string>${GATEWAY_PORT:-8765}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$STATE_DIR/gateway.out.log</string>
    <key>StandardErrorPath</key>
    <string>$STATE_DIR/gateway.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/com.hoangquoc.agentgateway" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"

QR_FLAGS=""
if [ "${OPEN_QR_BROWSER:-1}" = "1" ]; then QR_FLAGS="--open-browser"; fi
"$VENV_DIR/bin/python" "$SCRIPTS_DIR/print_pairing_qr.py" $QR_FLAGS "${PUBLIC_TUNNEL_URL:-}" "$MACHINE_NAME"
