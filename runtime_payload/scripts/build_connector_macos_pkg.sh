#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DIST_DIR="$ROOT_DIR/dist"
VERSION="$(python3 -c 'import re; from pathlib import Path; m=re.search(r"__version__\s*=\s*\"([^\"]+)\"", Path("'"$ROOT_DIR"'/gateway/agent_gateway/__init__.py").read_text()); print(m.group(1) if m else "2.4.0")')"
OUT_PKG="${1:-$DIST_DIR/AgentCommand-Connector-macOS.pkg}"
ENV_FILE="$HOME/.agent-command/gateway.env"

mkdir -p "$DIST_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PAYLOAD_ROOT="$STAGE/payload"
APP_SUPPORT="$PAYLOAD_ROOT/Library/Application Support/AgentCommandConnector"
USR_BIN="$PAYLOAD_ROOT/usr/local/bin"
SCRIPTS_STAGE="$STAGE/pkg_scripts"

mkdir -p "$APP_SUPPORT/gateway" "$APP_SUPPORT/scripts" "$USR_BIN" "$SCRIPTS_STAGE"
printf '%s\n' "$VERSION" > "$APP_SUPPORT/VERSION"

rsync -a \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude '*.pyc' \
  --exclude '.DS_Store' \
  "$ROOT_DIR/gateway/" "$APP_SUPPORT/gateway/"

rsync -a \
  --exclude '__pycache__' \
  --exclude '.DS_Store' \
  "$ROOT_DIR/scripts/" "$APP_SUPPORT/scripts/"

chmod +x "$APP_SUPPORT/scripts/"*.sh "$APP_SUPPORT/scripts/CaiDat-Mac.command" "$APP_SUPPORT/scripts/gateway_watchdog.pyw"

HUB_URL="${RELAY_HUB_URL:-https://agent.hoangquoc.click}"
if [ -f "$ENV_FILE" ]; then
  FILE_PUB="$(grep '^PUBLIC_TUNNEL_URL=' "$ENV_FILE" | head -n1 | cut -d= -f2- || true)"
  FILE_HUB="$(grep '^RELAY_HUB_URL=' "$ENV_FILE" | head -n1 | cut -d= -f2- || true)"
  if [ -n "$FILE_HUB" ]; then
    HUB_URL="$FILE_HUB"
  elif [ -n "$FILE_PUB" ]; then
    HUB_URL="$FILE_PUB"
  fi
fi

cat > "$APP_SUPPORT/hub.defaults.env" <<EOF
# Địa chỉ Hub trung tâm — bộ cài sẽ yêu cầu đăng nhập tài khoản User để gắn đúng máy
RELAY_HUB_URL=$HUB_URL
EOF
chmod 644 "$APP_SUPPORT/hub.defaults.env"

cat > "$USR_BIN/agent-command-connector-setup" <<'EOF'
#!/bin/bash
set -euo pipefail
exec /bin/bash "/Library/Application Support/AgentCommandConnector/scripts/install_macos.sh" "$@"
EOF
chmod 755 "$USR_BIN/agent-command-connector-setup"

cat > "$SCRIPTS_STAGE/postinstall" <<'EOF'
#!/bin/bash
set -euo pipefail

CONSOLE_USER="$(stat -f "%Su" /dev/console 2>/dev/null || true)"
if [ -z "$CONSOLE_USER" ] || [ "$CONSOLE_USER" = "root" ] || [ "$CONSOLE_USER" = "loginwindow" ]; then
  exit 0
fi

USER_HOME="$(dscl . -read "/Users/$CONSOLE_USER" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || echo "/Users/$CONSOLE_USER")"
USER_UID="$(id -u "$CONSOLE_USER" 2>/dev/null || true)"
ENV_FILE="$USER_HOME/.agent-command/gateway.env"

# If already enrolled as a spoke/hub, upgrade runtime silently and restart launchd watchdog
if [ -f "$ENV_FILE" ] && grep -q '^RELAY_HUB_TOKEN=' "$ENV_FILE"; then
  su - "$CONSOLE_USER" -c 'OPEN_QR_BROWSER=0 /usr/local/bin/agent-command-connector-setup' >/tmp/agent-connector-upgrade.log 2>&1 || true
else
  # Launch interactive Terminal setup wizard for first-time user login & device enrollment
  if [ -n "$USER_UID" ]; then
    launchctl asuser "$USER_UID" sudo -u "$CONSOLE_USER" \
      osascript -e 'tell application "Terminal" to do script "/usr/local/bin/agent-command-connector-setup"' \
      -e 'tell application "Terminal" to activate' >/dev/null 2>&1 || true
  fi
fi
exit 0
EOF
chmod 755 "$SCRIPTS_STAGE/postinstall"

COMPONENT_PKG="$STAGE/connector-component.pkg"
pkgbuild \
  --root "$PAYLOAD_ROOT" \
  --scripts "$SCRIPTS_STAGE" \
  --identifier "com.hoangquoc.agentcommand.connector" \
  --version "$VERSION" \
  --install-location "/" \
  "$COMPONENT_PKG"

cat > "$STAGE/welcome.html" <<EOF
<!DOCTYPE html>
<html><body style="font-family:-apple-system,sans-serif;font-size:13px;line-height:1.5;">
<h2>Agent Command Connector v${VERSION}</h2>
<p>Bộ cài kết nối máy macOS vào hệ thống <strong>AI Agent Hub</strong> (Antigravity, Hermes, DeepSeek Harness).</p>
<ul>
  <li>Tự động chạy nền qua <code>launchd</code> + Watchdog tự khôi phục.</li>
  <li><strong>Tự động cập nhật (Auto-Update)</strong> mỗi 30 phút với kiểm tra SHA-256 và tự rollback nếu lỗi.</li>
  <li>Hỗ trợ đăng nhập tài khoản User để đồng bộ máy tự động giữa iPhone và Desktop.</li>
</ul>
</body></html>
EOF

cat > "$STAGE/distribution.xml" <<EOF
<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="1">
  <title>Agent Command Connector v${VERSION}</title>
  <welcome file="welcome.html" mime-type="text/html"/>
  <options customize="never" require-scripts="false" hostArchitectures="arm64,x86_64"/>
  <choices-outline>
    <line choice="default">
      <line choice="com.hoangquoc.agentcommand.connector"/>
    </line>
  </choices-outline>
  <choice id="default"/>
  <choice id="com.hoangquoc.agentcommand.connector" visible="false">
    <pkg-ref id="com.hoangquoc.agentcommand.connector"/>
  </choice>
  <pkg-ref id="com.hoangquoc.agentcommand.connector" version="${VERSION}" onConclusion="none">connector-component.pkg</pkg-ref>
</installer-gui-script>
EOF

rm -f "$OUT_PKG"
productbuild \
  --distribution "$STAGE/distribution.xml" \
  --resources "$STAGE" \
  --package-path "$STAGE" \
  "$OUT_PKG"

echo "✅ Đã đóng gói xong macOS Connector Setup v${VERSION}: $OUT_PKG"
ls -lh "$OUT_PKG"
