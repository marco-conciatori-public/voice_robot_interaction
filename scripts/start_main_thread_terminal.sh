#! /bin/bash

# This script activates the virtual environment and runs the main_thread.py script in a terminal window.
# The output is also written to output/main_thread.log (the previous run's log is kept as main_thread.log.1),
# so it can be read over SSH and survives the terminal being closed.
# At boot the main program runs as the systemd user service robot_main instead (scripts/robot_main.service):
# stop it first (systemctl --user stop robot_main), or two copies would share the arm and the links.

REPO=/home/jetson/GIT/voice_robot_interaction
LOG=$REPO/output/main_thread.log

gnome-terminal -- bash -c "source $REPO/.venv/bin/activate;
mkdir -p $REPO/output; [ -f $LOG ] && mv -f $LOG $LOG.1;
python -u $REPO/main_thread.py 2>&1 | tee $LOG;
exec bash"

wait
exit 0
