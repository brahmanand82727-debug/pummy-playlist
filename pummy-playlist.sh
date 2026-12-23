#!/usr/bin/env bash
# Pummy Playlist Builder — one-command launcher (auto-installs dependencies).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$DIR/.venv"
PY="$VENV/bin/python"

# The GTK GUI runs on system Python (GTK/PyGObject is a system package).
# The TUI/headless runs in the isolated .venv (textual is pip-only).
if [ "${1:-}" != "--tui" ] && python3 - <<'PY' 2>/dev/null
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: F401
import mutagen, PIL, yt_dlp
PY
then
  exec python3 "$DIR/pummy_playlist.py" "$@"
fi

if [ ! -x "$PY" ]; then
  echo "→ Creating isolated environment (first run only) …"
  python3 -m venv "$VENV"
fi

if ! "$PY" -c "import textual, mutagen, PIL, yt_dlp" >/dev/null 2>&1; then
  echo "→ Installing dependencies (first run only, about a minute) …"
  "$VENV/bin/pip" install --upgrade pip -q
  "$VENV/bin/pip" install -r "$DIR/requirements.txt"
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "! ffmpeg not found — installing via apt (you may be asked for your password)"
  sudo apt-get update -qq && sudo apt-get install -y ffmpeg
fi

exec "$PY" "$DIR/pummy_playlist.py" "$@"