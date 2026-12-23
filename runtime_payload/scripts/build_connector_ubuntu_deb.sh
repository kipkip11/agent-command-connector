#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DIST_DIR="$ROOT_DIR/dist"
VERSION="$(python3 -c 'import re; from pathlib import Path; m=re.search(r"__version__\s*=\s*\"([^\"]+)\"", Path("'"$ROOT_DIR"'/gateway/agent_gateway/__init__.py").read_text()); print(m.group(1) if m else "2.4.0")')"
OUT_DEB="${1:-$DIST_DIR/agent-command-connector_amd64.deb}"

mkdir -p "$DIST_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PKG_ROOT="$STAGE/pkg"
OPT_DIR="$PKG_ROOT/opt/agent-command-connector"
BIN_DIR="$PKG_ROOT/usr/local/bin"
APP_DIR="$PKG_ROOT/usr/share/applications"
DEBIAN_DIR="$PKG_ROOT/DEBIAN"

mkdir -p "$OPT_DIR/gateway" "$OPT_DIR/scripts" "$BIN_DIR" "$APP_DIR" "$DEBIAN_DIR"
printf '%s\n' "$VERSION" > "$OPT_DIR/VERSION"

rsync -a \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude '*.pyc' \
  --exclude '.DS_Store' \
  "$ROOT_DIR/gateway/" "$OPT_DIR/gateway/"

rsync -a \
  --exclude '__pycache__' \
  --exclude '.DS_Store' \
  "$ROOT_DIR/scripts/" "$OPT_DIR/scripts/"

chmod +x "$OPT_DIR/scripts/"*.sh "$OPT_DIR/scripts/gateway_watchdog.pyw"

HUB_URL="${RELAY_HUB_URL:-https://agent.hoangquoc.click}"
cat > "$OPT_DIR/hub.defaults.env" <<EOF
# Địa chỉ Hub trung tâm — bộ cài sẽ yêu cầu đăng nhập tài khoản User để gắn đúng máy
RELAY_HUB_URL=$HUB_URL
EOF

cat > "$BIN_DIR/agent-command-connector-setup" <<'EOF'
#!/bin/bash
set -euo pipefail
exec /bin/bash /opt/agent-command-connector/scripts/install_ubuntu.sh "$@"
EOF
chmod 755 "$BIN_DIR/agent-command-connector-setup"

cat > "$APP_DIR/agent-command-connector.desktop" <<'EOF'
[Desktop Entry]
Name=Agent Command Connector Setup
Comment=Kết nối máy Ubuntu vào hệ thống AI Agent Hub (tự động cập nhật)
Exec=agent-command-connector-setup
Terminal=true
Type=Application
Categories=Development;Utility;
EOF

cat > "$DEBIAN_DIR/control" <<EOF
Package: agent-command-connector
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.10), python3-venv, rsync | coreutils
Maintainer: Hoang Quoc <admin@hoangquoc.click>
Description: Agent Command Connector (AI Agent Gateway + Auto-Update Watchdog)
 Connects an Ubuntu/Debian machine to the Agent Command Hub Relay with
 per-user device enrollment, systemd user service, and automatic SHA-256 updates.
EOF

cat > "$DEBIAN_DIR/postinst" <<'EOF'
#!/bin/bash
set -e
TARGET_USER="${SUDO_USER:-}"
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ]; then
  USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6 || true)"
  if [ -n "$USER_HOME" ] && [ -f "$USER_HOME/.agent-command/gateway.env" ] && grep -q '^RELAY_HUB_TOKEN=' "$USER_HOME/.agent-command/gateway.env"; then
    echo ">>> Đang tự động nâng cấp Agent Command Connector cho user $TARGET_USER..."
    su - "$TARGET_USER" -c 'OPEN_QR_BROWSER=0 /usr/local/bin/agent-command-connector-setup' || true
    exit 0
  fi
fi
echo ""
echo "================================================================"
echo "  Agent Command Connector đã cài vào /opt/agent-command-connector"
echo "  Chạy lệnh sau (KHÔNG dùng sudo) để đăng nhập & bật chạy nền:"
echo ""
echo "      agent-command-connector-setup"
echo "================================================================"
echo ""
EOF
chmod 755 "$DEBIAN_DIR/postinst"

rm -f "$OUT_DEB"
dpkg-deb --build --root-owner-group "$PKG_ROOT" "$OUT_DEB"
echo "✅ Đã đóng gói xong Ubuntu Connector Setup v${VERSION}: $OUT_DEB"
ls -lh "$OUT_DEB"
