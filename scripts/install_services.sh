#! /bin/bash
# Installs and enables the Jetson's systemd user services: robot_main (main_thread.py, scripts/robot_main.service)
# and robot_panel (the touch panel, scripts/robot_panel.service). Both then start at every boot, with the
# desktop session that logs in automatically. Run as the desktop user (jetson), not with sudo:
#   bash ~/GIT/voice_robot_interaction/scripts/install_services.sh
# Run it again after changing a .service file. Safe to run again. It starts nothing now: reboot, or
#   systemctl --user start robot_main robot_panel
# (the old Startup Applications entry of the main program, if still running, must be stopped first: reboot)

set -e
REPO=/home/jetson/GIT/voice_robot_interaction
UNIT_DIR="$HOME/.config/systemd/user"
SERVICES="robot_main robot_panel"

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as the desktop user, without sudo" >&2
    exit 1
fi

mkdir -p "$UNIT_DIR"
for name in $SERVICES; do
    cp "$REPO/scripts/$name.service" "$UNIT_DIR/$name.service"
done
systemctl --user daemon-reload
systemctl --user enable $SERVICES
echo "Installed and enabled: $SERVICES"

# the main program used to be a Startup Applications entry, in a terminal: with the service too it would run twice
OLD_AUTOSTART="$HOME/.config/autostart/robot_main_thread.desktop"
if [ -f "$OLD_AUTOSTART" ]; then
    rm "$OLD_AUTOSTART"
    echo "Removed $OLD_AUTOSTART (the main program is the robot_main service now)"
fi
