#! /bin/bash
# Switches the desktop that logs in automatically from Unity to a bare Openbox session (no panel, dock or
# desktop icons), which leaves about 0.5 GB more of the RAM the GPU shares. The login manager (gdm3) and its
# automatic login stay, so the session is still the active one that may power the Jetson off without sudo.
# Run as the desktop user (jetson), not with sudo; it asks for the sudo password once, to change the session:
#   bash ~/GIT/voice_robot_interaction/scripts/install_openbox_session.sh
# Takes effect at the next login: reboot. Safe to run again.
#
# Back to Unity (the autostart entries written here work under Unity too, so they can stay), then reboot:
#   sudo dbus-send --system --print-reply --dest=org.freedesktop.Accounts /org/freedesktop/Accounts/User1000 \
#       org.freedesktop.Accounts.User.SetXSession string:unity

set -e
REPO=/home/jetson/GIT/voice_robot_interaction
AUTOSTART="$HOME/.config/autostart"
SESSION=ux-openbox
# tray applets: Openbox has no tray to show them in. Hidden only under Openbox (NotShowIn), not under Unity
TRAY_APPLETS="nm-applet blueman print-applet clipit-startup fcitx-qimpanel-autostart snap-userd-autostart spice-vdagent"

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as the desktop user, without sudo" >&2
    exit 1
fi
if [ ! -f "/usr/share/xsessions/$SESSION.desktop" ]; then
    echo "Session $SESSION not installed (/usr/share/xsessions/$SESSION.desktop)" >&2
    exit 1
fi

mkdir -p "$AUTOSTART"
cat > "$AUTOSTART/robot_session_start.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Robot session start
Comment=Screen blanking off, touch panel started (scripts/session_start.sh)
Exec=bash $REPO/scripts/session_start.sh
X-GNOME-Autostart-enabled=true
EOF
echo "Written $AUTOSTART/robot_session_start.desktop"

for name in $TRAY_APPLETS; do
    src="/etc/xdg/autostart/$name.desktop"
    [ -f "$src" ] || continue
    if grep -q '^NotShowIn=' "$src"; then
        sed -E '/^NotShowIn=/{s/;*$//; s/$/;OPENBOX;/}' "$src" > "$AUTOSTART/$name.desktop"
    else
        sed '/^\[Desktop Entry\]/a NotShowIn=OPENBOX;' "$src" > "$AUTOSTART/$name.desktop"
    fi
done
echo "Tray applets hidden under Openbox: $TRAY_APPLETS"

# gdm3 starts the session the user's AccountsService record names; set it through the daemon, which would
# overwrite a hand edit of /var/lib/AccountsService/users/
sudo dbus-send --system --print-reply=literal --dest=org.freedesktop.Accounts \
    "/org/freedesktop/Accounts/User$(id -u)" org.freedesktop.Accounts.User.SetXSession "string:$SESSION" > /dev/null
grep '^XSession=' "/var/lib/AccountsService/users/$USER"
echo "Done: $SESSION starts at the next login (reboot)"
