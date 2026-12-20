#!/bin/bash
# KickDropMiner launcher for macOS (also works on Linux).
# First run: creates a virtual environment and installs the dependencies.
# Keeps the Mac awake while the miner runs (caffeinate), so it can farm overnight.
set -e
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is not installed."
  echo "Install it with Homebrew:  brew install python"
  echo "or from https://www.python.org/downloads/macos/"
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "Creating virtual environment..."
  python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate
pip install -q -r requirements.txt

export KDM_HOST="${KDM_HOST:-127.0.0.1}"
export KDM_PORT="${KDM_PORT:-8080}"
echo "KickDropMiner is starting on http://$KDM_HOST:$KDM_PORT"

if command -v caffeinate >/dev/null 2>&1; then
  # -i prevents idle sleep while the miner runs, -m keeps the disk awake
  exec caffeinate -im python -m webui.app
else
  exec python -m webui.app
fi
