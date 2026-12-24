#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

if ! command -v flutter >/dev/null 2>&1; then
  if [ -x "/Users/hoangquoc/Development/flutter/bin/flutter" ]; then
    export PATH="/Users/hoangquoc/Development/flutter/bin:$PATH"
  fi
fi

VERSION="$(grep '^version:' pubspec.yaml | head -n1 | awk '{print $2}' | cut -d+ -f1)"
VERSION="${VERSION:-2.5.0}"
GATEWAY_SRC="${GATEWAY_SRC:-/Users/hoangquoc/Development/agent_command_ios}"
DIST_DIR="$ROOT_DIR/dist"
OUT_PKG="${1:-$DIST_DIR/AgentCommand-Connector-macOS.pkg}"

echo "==> Building Agent Command Connector GUI v${VERSION} for macOS (Release)..."
flutter pub get
flutter build macos --release

APP_PATH="$ROOT_DIR/build/macos/Build/Products/Release/HQ Node Link.app"
if [ ! -d "$APP_PATH" ]; then
  APP_PATH="$(find "$ROOT_DIR/build/macos/Build/Products/Release" -maxdepth 1 -name '*.app' | head -n 1)"
fi
if [ -z "${APP_PATH:-}" ] || [ ! -d "$APP_PATH" ]; then
  echo "Lỗi: Không tìm thấy file .app sau khi build." >&2
  exit 1
fi

mkdir -p "$DIST_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PKG_STAGE="$STAGE/payload"
PKG_SCRIPTS="$STAGE/scripts"
mkdir -p "$PKG_STAGE/Applications" "$PKG_SCRIPTS"
cp -R "$APP_PATH" "$PKG_STAGE/Applications/HQ Node Link.app"

# Embed Gateway v2.5.1 runtime_payload inside .app/Contents/Resources/runtime_payload
PAYLOAD_DST="$PKG_STAGE/Applications/HQ Node Link.app/Contents/Resources/runtime_payload"
mkdir -p "$PAYLOAD_DST/gateway" "$PAYLOAD_DST/scripts"
printf '%s\n' "$VERSION" > "$PAYLOAD_DST/VERSION"
cat > "$PAYLOAD_DST/hub.defaults.env" <<'EOF'
RELAY_HUB_URL=https://agent.hoangquoc.click
EOF

if [ -d "$ROOT_DIR/runtime_payload/gateway" ]; then
  SRC_GW="$ROOT_DIR/runtime_payload/gateway"
  SRC_SC="$ROOT_DIR/runtime_payload/scripts"
else
  SRC_GW="$GATEWAY_SRC/gateway"
  SRC_SC="$GATEWAY_SRC/scripts"
fi

rsync -a --exclude '.venv' --exclude '__pycache__' --exclude '.pytest_cache' --exclude '*.pyc' --exclude '.DS_Store' "$SRC_GW/" "$PAYLOAD_DST/gateway/"
rsync -a --exclude '__pycache__' --exclude '.DS_Store' "$SRC_SC/" "$PAYLOAD_DST/scripts/"
if [ -d "$ROOT_DIR/runtime_payload/bin" ]; then
  mkdir -p "$PAYLOAD_DST/bin"
  rsync -a --exclude '.DS_Store' "$ROOT_DIR/runtime_payload/bin/" "$PAYLOAD_DST/bin/"
  chmod +x "$PAYLOAD_DST/bin/hq-agent-macos-arm64" "$PAYLOAD_DST/bin/hq-agent-linux-x64" 2>/dev/null || true
fi
chmod +x "$PAYLOAD_DST/scripts/"*.sh "$PAYLOAD_DST/scripts/gateway_watchdog.pyw"

# Strip extended attributes & deep-sign bundle
xattr -cr "$PKG_STAGE/Applications/HQ Node Link.app" || true
codesign --force --deep --sign - "$PKG_STAGE/Applications/HQ Node Link.app"
codesign --verify --deep --strict "$PKG_STAGE/Applications/HQ Node Link.app"

cat > "$PKG_SCRIPTS/postinstall" <<'POSTEOF'
#!/bin/sh
xattr -cr "/Applications/HQ Node Link.app" 2>/dev/null || true
codesign --force --deep --sign - "/Applications/HQ Node Link.app" 2>/dev/null || true
CONSOLE_USER="$(stat -f "%Su" /dev/console 2>/dev/null || true)"
if [ -n "$CONSOLE_USER" ] && [ "$CONSOLE_USER" != "root" ] && [ "$CONSOLE_USER" != "loginwindow" ]; then
  USER_UID="$(id -u "$CONSOLE_USER" 2>/dev/null || true)"
  if [ -n "$USER_UID" ]; then
    launchctl asuser "$USER_UID" sudo -u "$CONSOLE_USER" open "/Applications/HQ Node Link.app" >/dev/null 2>&1 || true
  fi
fi
exit 0
POSTEOF
chmod 755 "$PKG_SCRIPTS/postinstall"

COMPONENT_PKG="$STAGE/connector-gui-component.pkg"
pkgbuild \
  --root "$PKG_STAGE" \
  --scripts "$PKG_SCRIPTS" \
  --identifier "com.hoangquoc.agentcommand.connector.gui" \
  --version "$VERSION" \
  --install-location "/" \
  "$COMPONENT_PKG"

cat > "$STAGE/distribution.xml" <<DISTEOF
<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="1">
  <title>HQ Node Link v${VERSION}</title>
  <options customize="never" require-scripts="false" hostArchitectures="arm64,x86_64"/>
  <choices-outline>
    <line choice="default">
      <line choice="com.hoangquoc.agentcommand.connector.gui"/>
    </line>
  </choices-outline>
  <choice id="default"/>
  <choice id="com.hoangquoc.agentcommand.connector.gui" visible="false">
    <pkg-ref id="com.hoangquoc.agentcommand.connector.gui"/>
  </choice>
  <pkg-ref id="com.hoangquoc.agentcommand.connector.gui" version="${VERSION}" onConclusion="none">connector-gui-component.pkg</pkg-ref>
</installer-gui-script>
DISTEOF

rm -f "$OUT_PKG"
productbuild \
  --distribution "$STAGE/distribution.xml" \
  --package-path "$STAGE" \
  "$OUT_PKG"

echo "✅ Đã đóng gói xong macOS Connector GUI v${VERSION}: $OUT_PKG"
ls -lh "$OUT_PKG"
