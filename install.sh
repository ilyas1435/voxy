#!/usr/bin/env bash
# Optional local installer for voxy (Docker and manual setup remain supported).
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

CHECK_ONLY=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [--check|--help]

Creates a local .venv, installs requirements.txt, verifies ffmpeg, and creates
example configuration files only when they do not already exist.

Options:
  --check   Validate Python and ffmpeg without installing packages.
  --help    Show this help message.

Environment:
  PYTHON_BIN      Python executable to use (default: python3)
  VOXY_VENV_DIR   Virtual environment directory (default: .venv)
  FFMPEG_BIN      Optional path to a custom ffmpeg executable
EOF
}

case "${1:-}" in
  -h|--help)
    usage
    exit 0
    ;;
  --check)
    CHECK_ONLY=1
    ;;
  "")
    ;;
  *)
    echo "Unknown option: $1" >&2
    usage >&2
    exit 2
    ;;
esac

PYTHON_BIN="${PYTHON_BIN:-python3}"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Error: Python 3.10+ is required but '$PYTHON_BIN' was not found." >&2
  exit 1
fi

if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Error: Python 3.10 or newer is required." >&2
  exit 1
fi

ffmpeg_ok() {
  if [ -n "${FFMPEG_BIN:-}" ]; then
    [ -x "$FFMPEG_BIN" ] || command -v "$FFMPEG_BIN" >/dev/null 2>&1
  else
    command -v ffmpeg >/dev/null 2>&1
  fi
}

if ! ffmpeg_ok; then
  echo "Error: ffmpeg was not found." >&2
  echo "Install it (for example: sudo apt-get update && sudo apt-get install -y ffmpeg)" >&2
  echo "or set FFMPEG_BIN=/path/to/ffmpeg, then run ./install.sh again." >&2
  exit 1
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  echo "Environment check passed."
  exit 0
fi

VENV_DIR="${VOXY_VENV_DIR:-$SCRIPT_DIR/.venv}"
if [ ! -x "$VENV_DIR/bin/python" ]; then
  echo "Creating virtual environment in $VENV_DIR..."
  if ! "$PYTHON_BIN" -m venv "$VENV_DIR"; then
    echo "Error: could not create a virtual environment. Install python3-venv or set VOXY_VENV_DIR." >&2
    exit 1
  fi
fi

echo "Installing Python dependencies..."
"$VENV_DIR/bin/python" -m pip install --upgrade pip >/dev/null
"$VENV_DIR/bin/python" -m pip install -r "$SCRIPT_DIR/requirements.txt"

ensure_config() {
  local example="$1"
  local target="$2"
  if [ ! -f "$SCRIPT_DIR/$target" ] && [ -f "$SCRIPT_DIR/$example" ]; then
    cp "$SCRIPT_DIR/$example" "$SCRIPT_DIR/$target"
    chmod 600 "$SCRIPT_DIR/$target"
    echo "Created $target from $example (edit it before use)."
  fi
}

ensure_config "api_keys.example.json" "api_keys.json"
ensure_config "telegram.example.json" "telegram.json"

mkdir -p "$SCRIPT_DIR/voxy_output" "$SCRIPT_DIR/voxy_work"

echo "Installation complete."
echo "Activate the environment: source $VENV_DIR/bin/activate"
echo "Run CLI:                 python3 -u script.py"
echo "Run bot + web UI:        python3 bot.py"
echo "Run web UI only:         python3 web.py"
echo "Docker and PM2 setups remain supported without using install.sh."