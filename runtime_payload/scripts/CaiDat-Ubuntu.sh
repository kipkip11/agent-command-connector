#!/bin/bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$BASE_DIR/scripts/install_ubuntu.sh" ]; then
  TARGET="$BASE_DIR/scripts/install_ubuntu.sh"
else
  TARGET="$BASE_DIR/install_ubuntu.sh"
fi

echo "=== Agent Command Gateway - Cai dat tu dong Ubuntu / Linux ==="
bash "$TARGET"
if [ -t 0 ]; then
  echo ""
  read -r -p "Da xong! Nhan Enter de dong cua so..." _
fi
