#!/bin/bash
# Install (or remove) a LaunchAgent so that plugging in the XTRAINERZ
# automatically opens the podcast sync app in a Terminal window.
#
#   ./autolaunch/install.sh            install
#   ./autolaunch/install.sh --uninstall
set -euo pipefail

LABEL="com.simple-podcast-sync.autolaunch"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$REPO_DIR/autolaunch/on_mount.sh"

if [ "${1:-}" = "--uninstall" ]; then
    launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Removed $PLIST"
    exit 0
fi

if [ "$(uname)" != "Darwin" ]; then
    echo "This installer is macOS-only." >&2
    exit 1
fi

chmod +x "$SCRIPT"
mkdir -p "$HOME/Library/LaunchAgents"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$SCRIPT</string>
    </array>
    <key>StartOnMount</key>
    <true/>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

echo "Installed. Plugging in the XTRAINERZ will now open the sync app."
echo "To remove: $0 --uninstall"
