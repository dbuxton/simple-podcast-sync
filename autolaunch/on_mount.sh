#!/bin/bash
# Runs on every volume mount (launchd StartOnMount). If the XTRAINERZ just
# appeared and the sync app isn't already running, open it in a Terminal
# window.

DEVICE_PATH="${PODCAST_SYNC_DEVICE:-/Volumes/XTRAINERZ}"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# Not our device — some other volume (DMG, USB stick, …) mounted.
[ -d "$DEVICE_PATH" ] || exit 0

# Already running? Don't open a second window.
if pgrep -f "podcast_sync.py" >/dev/null 2>&1; then
    exit 0
fi

osascript <<EOF
tell application "Terminal"
    activate
    do script "cd '$REPO_DIR' && python3 podcast_sync.py"
end tell
EOF
