#!/usr/bin/env bash
# Executable Asterisk 20 Local-channel e2e release gate (no external trunk or Gemini API needed).
# Prerequisites on Ubuntu 24.04 LTS:
#   sudo apt-get update && sudo apt-get install -y asterisk python3.12 python3.12-venv sox espeak-ng
# Usage:
#   bash scripts/e2e_asterisk.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3.12}"

if ! command -v asterisk >/dev/null 2>&1; then
  echo "ERROR: asterisk binary not found. Install on Ubuntu 24.04 with:" >&2
  echo "  sudo apt-get update && sudo apt-get install -y asterisk python3.12 python3.12-venv sox espeak-ng" >&2
  exit 1
fi

PYTHONPATH="$REPO_ROOT:$REPO_ROOT/src" exec "$PYTHON" "$REPO_ROOT/scripts/e2e_asterisk_driver.py"
