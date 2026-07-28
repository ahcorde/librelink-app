#!/usr/bin/env bash
#
# Install the LibreLinkUp panel widget as a per-user autostart application,
# so it launches automatically when you log in.
#
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$(command -v python3)"
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
DESKTOP_FILE="$AUTOSTART_DIR/librelinkup-widget.desktop"

mkdir -p "$AUTOSTART_DIR"

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=LibreLinkUp Widget
Comment=Glucose value in the top panel
Exec=$PYTHON $PROJECT_DIR/widget.py
Icon=utilities-system-monitor
Terminal=false
Categories=Utility;
X-GNOME-Autostart-enabled=true
EOF

echo "Installed autostart entry: $DESKTOP_FILE"
echo "Starting the widget now…"
nohup "$PYTHON" "$PROJECT_DIR/widget.py" >/dev/null 2>&1 &
echo "Done. Look for the glucose indicator in your top panel."
echo "To remove: rm \"$DESKTOP_FILE\""
