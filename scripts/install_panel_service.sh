#! /bin/bash
# Installs and enables the touch panel's systemd user service (scripts/robot_panel.service), so the panel starts
# with the desktop session at every boot. Run as the desktop user (jetson), not with sudo:
#   bash ~/GIT/voice_robot_interaction/scripts/install_panel_service.sh
# Run it again after changing robot_panel.service. It does not start the panel now: reboot, or
#   systemctl --user start robot_panel

set -e
REPO=/home/jetson/GIT/voice_robot_interaction
UNIT_DIR="$HOME/.config/systemd/user"

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as the desktop user, without sudo" >&2
    exit 1
fi

mkdir -p "$UNIT_DIR"
cp "$REPO/scripts/robot_panel.service" "$UNIT_DIR/robot_panel.service"
systemctl --user daemon-reload
systemctl --user enable robot_panel
echo "robot_panel installed and enabled"
