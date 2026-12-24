#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DIST_DIR="$ROOT_DIR/dist"
VERSION="$(python3 -c 'import re; from pathlib import Path; m=re.search(r"__version__\s*=\s*\"([^\"]+)\"", Path("'"$ROOT_DIR"'/gateway/agent_gateway/__init__.py").read_text()); print(m.group(1) if m else "1.2.0")')"
OUT_ZIP="${1:-$DIST_DIR/AgentCommand-1Click.zip}"
ENV_FILE="$HOME/.agent-command/gateway.env"

mkdir -p "$DIST_DIR"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

PKG_DIR="$STAGE/AgentCommand-Installer"
mkdir -p "$PKG_DIR/gateway" "$PKG_DIR/scripts" "$PKG_DIR/bin"
printf '%s\n' "$VERSION" > "$PKG_DIR/VERSION"

# Bundle pure-Rust hq-agent binaries for macOS, Windows, and Ubuntu/Linux
HQ_DIST="/Users/hoangquoc/Development/hq_agent/dist"
if [ -d "$HQ_DIST" ]; then
  [ -f "$HQ_DIST/hq-agent-macos-arm64" ] && cp "$HQ_DIST/hq-agent-macos-arm64" "$PKG_DIR/bin/hq-agent-macos-arm64" && chmod +x "$PKG_DIR/bin/hq-agent-macos-arm64"
  [ -f "$HQ_DIST/hq-agent-windows-x64.exe" ] && cp "$HQ_DIST/hq-agent-windows-x64.exe" "$PKG_DIR/bin/hq-agent.exe"
  [ -f "$HQ_DIST/hq-agent-linux-x64" ] && cp "$HQ_DIST/hq-agent-linux-x64" "$PKG_DIR/bin/hq-agent-linux-x64" && chmod +x "$PKG_DIR/bin/hq-agent-linux-x64"
fi

# Copy gateway cleanly without local venv/caches
rsync -a \
  --exclude '.venv' \
  --exclude '__pycache__' \
  --exclude '.pytest_cache' \
  --exclude '*.pyc' \
  --exclude '.DS_Store' \
  "$ROOT_DIR/gateway/" "$PKG_DIR/gateway/"

rsync -a \
  --exclude '__pycache__' \
  --exclude '.DS_Store' \
  "$ROOT_DIR/scripts/" "$PKG_DIR/scripts/"

cp "$ROOT_DIR/scripts/CaiDat-Windows.bat" "$PKG_DIR/CaiDat-Windows.bat"
# Ensure CRLF line endings for Windows cmd.exe compatibility
python3 -c "from pathlib import Path; p=Path(r'$PKG_DIR/CaiDat-Windows.bat'); p.write_bytes(p.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n'))"
cp "$ROOT_DIR/scripts/CaiDat-Mac.command" "$PKG_DIR/CaiDat-Mac.command"
cp "$ROOT_DIR/scripts/CaiDat-Ubuntu.sh" "$PKG_DIR/CaiDat-Ubuntu.sh"
chmod +x \
  "$PKG_DIR/CaiDat-Mac.command" \
  "$PKG_DIR/CaiDat-Ubuntu.sh" \
  "$PKG_DIR/scripts/"*.sh \
  "$PKG_DIR/scripts/CaiDat-Mac.command" \
  "$PKG_DIR/scripts/CaiDat-Ubuntu.sh"

# Embed Hub Relay URL only (NO master admin token!) — installer prompts each user to sign in
# and issues a dedicated per-user device token via /v1/auth/device-enroll.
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

if [ -n "$HUB_URL" ]; then
  cat > "$PKG_DIR/hub.defaults.env" <<EOF
# Địa chỉ Hub trung tâm — bộ cài sẽ yêu cầu đăng nhập tài khoản User để gắn đúng máy
RELAY_HUB_URL=$HUB_URL
EOF
  chmod 600 "$PKG_DIR/hub.defaults.env"
fi

cat > "$PKG_DIR/HUONG_DAN_NHANH.txt" <<EOF
=== AGENT COMMAND 1-CLICK INSTALLER v${VERSION} ===

Giai nen thu muc nay, sau do bam chay dung 1 file theo may cua ban:
  1. Windows       : bam dup file  CaiDat-Windows.bat
  2. macOS         : bam dup file  CaiDat-Mac.command
  3. Ubuntu/Linux  : chay file     ./CaiDat-Ubuntu.sh

Trong luc cai dat, bo cai se hoi Ten dang nhap & Mat khau tai khoan AI Agent cua ban
(co the tao tai khoan moi ngay tai do) de gan dung may nay vao tai khoan cua ban.

Sau khi cai xong, chi can dang nhap cung tai khoan do tren:
  - App Hoang Quoc Hub (iPhone)
  - Phan mem Agent Command Desktop (macOS / Windows PC)
May vua cai se tu dong hien thi va dong bo ngay lap tuc!
EOF

rm -f "$OUT_ZIP"
(cd "$STAGE" && zip -rq "$OUT_ZIP" "AgentCommand-Installer")
echo "✅ Da dong goi xong v${VERSION}: $OUT_ZIP"
ls -lh "$OUT_ZIP"
