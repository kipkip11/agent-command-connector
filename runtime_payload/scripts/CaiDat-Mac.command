#!/bin/bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$BASE_DIR/scripts/install_macos.sh" ]; then
  TARGET="$BASE_DIR/scripts/install_macos.sh"
else
  TARGET="$BASE_DIR/install_macos.sh"
fi

echo "=== Agent Command Gateway - Cai dat tu dong macOS ==="
bash "$TARGET"
echo ""
read -r -p "Da xong! Nhan Enter de dong cua so..." _
