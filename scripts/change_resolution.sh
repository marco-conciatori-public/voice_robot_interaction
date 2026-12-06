#! /bin/bash
# Gives the desktop a usable size for VNC when no screen is attached (without one the Jetson
# starts at 640x480). With a screen connected, such as the touch panel, it does nothing, so the
# screen keeps its own mode. Started at login by ~/.config/autostart/change_resolution.desktop.

VNC_SIZE="1920x1080"

export DISPLAY="${DISPLAY:-:0}"

if xrandr --query | grep -q " connected"; then
    echo "A screen is connected, resolution left unchanged"
    exit 0
fi

xrandr --fb "$VNC_SIZE"
