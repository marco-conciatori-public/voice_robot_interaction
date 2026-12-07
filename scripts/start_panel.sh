#! /bin/bash
# Starts the touch panel (panel/panel_app.py). Run by the systemd user service robot_panel
# (scripts/robot_panel.service, installed by scripts/install_panel_service.sh), inside the desktop session,
# whose X server the panel needs.
#
# Only when a screen is connected: without one the desktop is there for VNC, and a full screen panel would
# cover it. In that case it exits 0, so systemd does not restart it. After plugging the screen in, reboot or
# run: systemctl --user start robot_panel
#
# The output goes to the journal (journalctl --user-unit robot_panel) and to output/panel_app.log (the previous
# run's log is kept as panel_app.log.1).

REPO=/home/jetson/GIT/voice_robot_interaction
LOG=$REPO/output/panel_app.log

export DISPLAY="${DISPLAY:-:0}"

if ! xrandr --query | grep -q " connected"; then
    echo "No screen connected: touch panel not started"
    exit 0
fi

mkdir -p "$REPO/output"
[ -f "$LOG" ] && mv -f "$LOG" "$LOG.1"
exec > >(tee "$LOG") 2>&1
exec "$REPO/.venv/bin/python" -u "$REPO/panel/panel_app.py"
