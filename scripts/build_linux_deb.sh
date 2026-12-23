#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

VERSION="$(grep '^version:' pubspec.yaml | head -n1 | awk '{print $2}' | cut -d+ -f1)"
VERSION="${VERSION:-2.5.0}"
BUNDLE_DIR="$ROOT_DIR/build/linux/x64/release/bundle"
DIST_DIR="$ROOT_DIR/dist"
OUT_DEB="${1:-$DIST_DIR/agent-command-connector_amd64.deb}"

if [ ! -d "$BUNDLE_DIR" ]; then
  echo "Lỗi: Chưa có bundle Linux tại $BUNDLE_DIR. Hãy chạy 'flutter build linux --release' trước." >&2
  exit 1
fi

mkdir -p "$DIST_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PKG_ROOT="$STAGE/pkg"
OPT_DIR="$PKG_ROOT/opt/agent-command-connector"
BIN_DIR="$PKG_ROOT/usr/local/bin"
APP_DIR="$PKG_ROOT/usr/share/applications"
ICON_DIR="$PKG_ROOT/usr/share/icons/hicolor/64x64/apps"
DEBIAN_DIR="$PKG_ROOT/DEBIAN"

mkdir -p "$OPT_DIR" "$OPT_DIR/runtime_payload" "$BIN_DIR" "$APP_DIR" "$ICON_DIR" "$DEBIAN_DIR"
cp -a "$BUNDLE_DIR/." "$OPT_DIR/"
chmod 755 "$OPT_DIR/agent_command_connector"

if [ -d "$ROOT_DIR/runtime_payload" ]; then
  cp -a "$ROOT_DIR/runtime_payload/." "$OPT_DIR/runtime_payload/"
fi
if [ -f "$ROOT_DIR/assets/app_icon.png" ]; then
  cp "$ROOT_DIR/assets/app_icon.png" "$ICON_DIR/hq-node-link.png"
elif [ -f "$ROOT_DIR/assets/tray_icon.png" ]; then
  cp "$ROOT_DIR/assets/tray_icon.png" "$ICON_DIR/hq-node-link.png"
fi

cat > "$BIN_DIR/agent-command-connector" <<'EOF'
#!/bin/sh
exec /opt/agent-command-connector/agent_command_connector "$@"
EOF
chmod 755 "$BIN_DIR/agent-command-connector"

cat > "$APP_DIR/agent-command-connector.desktop" <<'EOF'
[Desktop Entry]
Name=HQ Node Link
Comment=Phần mềm kết nối máy AI Agent & Giám sát 3 Agent chạy ngầm (Antigravity, Hermes, Harness)
Exec=/usr/local/bin/agent-command-connector
Icon=hq-node-link
Terminal=false
Type=Application
Categories=Development;Utility;
StartupWMClass=agent_command_connector
EOF

cat > "$DEBIAN_DIR/control" <<EOF
Package: agent-command-connector
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: amd64
Depends: libgtk-3-0, libblkid1, liblzma5, libayatana-appindicator3-1 | libappindicator3-1, python3 (>= 3.10), python3-venv
Maintainer: Hoang Quoc <admin@hoangquoc.click>
Description: Agent Command Connector GUI + Headless 3-Agent Supervisor
 Native GUI + System Tray connector for macOS, Windows, and Ubuntu/Linux.
 Keeps Antigravity (ACP), Hermes Agent, and DeepSeek Harness running headless 24/7
 with automatic SHA-256 updates and Hub Relay sync.
EOF

rm -f "$OUT_DEB"
dpkg-deb --build --root-owner-group "$PKG_ROOT" "$OUT_DEB"
echo "✅ Đã đóng gói xong Ubuntu Connector GUI v${VERSION}: $OUT_DEB"
ls -lh "$OUT_DEB"
