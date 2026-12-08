#! /bin/bash
# Runs at every desktop login, started by ~/.config/autostart/robot_session_start.desktop (written by
# scripts/install_openbox_session.sh). It does for the robot what the Unity desktop used to do and the bare
# Openbox session does not:
# - keeps the screen on: with no settings daemon, X's own default blanks it after 10 minutes;
# - starts the touch panel: robot_panel hangs off graphical-session.target, which only Unity/GNOME start, so
#   it is started here, after handing the user's systemd the X server's DISPLAY and XAUTHORITY.
# Harmless under Unity: blanking is already off there and the panel already running.

export DISPLAY="${DISPLAY:-:0}"

xset s off s noblank -dpms
systemctl --user import-environment DISPLAY XAUTHORITY
systemctl --user start robot_panel
