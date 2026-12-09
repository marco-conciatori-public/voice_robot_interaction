# Standalone scripts (`scripts/`)

Not part of `main_thread.py`. Each runs on its own from the IDE Run button with no CLI arguments, takes its
config from `configs/<script_name>.yaml`, and bootstraps `sys.path` with a `find_project_root()` walk-up,
because Python puts `scripts/` on the path rather than the repo root.

On the Jetson, run them **from the venv** (`source ~/GIT/voice_robot_interaction/.venv/bin/activate`, or the
IDE Run button with the venv interpreter). The system `python3` finds the vendor OpenCV in
`/usr/lib/python3.6/dist-packages`, whose `libopencv_video.so.4.1` has an invalid ELF header, so `import cv2`
dies there.

## Camera / mat photo tools (Jetson, with `main_thread.py` stopped: `/dev/video` only opens once)

- `capture_mat_photos.py`: photo session with the arm camera for the sibling project `mtg_cube_draft`
  (task 0.7: ~20 labelled photographs of card packs on a printed ArUco mat). It plans the session as shots
  grouped into card layouts, measures each frame as it is taken (markers found, mat coverage, focus,
  brightness, glare), offers a retake, and writes `session.json` plus one `layout_NN.cards.txt` per layout
  into `data/mat_photos/<session>/`. Without a `DISPLAY` the prompt drives it instead of a preview window,
  so a plain ssh session is enough. Its shot plan is validated by `tests/test_configs.py`, which reads the
  YAML rather than importing the script (the dev machine has no OpenCV).
- `aim_camera.py`: the same camera, live, with the mat measurements drawn over it, for pointing the robot at
  the mat before a session. Photographs and writes nothing. Camera and mat settings come from
  `capture_mat_photos.yaml`, so the aim is measured under the settings the session will use;
  `configs/aim_camera.yaml` holds only the aiming targets and the choice of view. Headless, it serves the
  view as MJPEG at `http://<jetson>:8080/`; with a display it opens an OpenCV window; `output: text` needs
  neither.
- `camera_preview.py`: the old bare preview loop, the shortest way to check the camera is alive. It was
  called `test_camera.py` until pytest collected it at the repo root and broke the suite on the dev machine
  (no cv2): never give a script a `test_` prefix.

## Dev machine only

- `create_message_audio.py`: records one TTS notice clip into `assets/` (needs the Gemini API key and
  `google-genai`). Clips are bare PCM, mono 16 bit 24 kHz, listed in `audio_notices` of
  `configs/service_interface.yaml`.

## Jetson setup scripts (run as the desktop user `jetson`, not sudo)

- `install_openbox_session.sh`: switches the auto-login desktop from Unity to a bare Openbox session (frees
  ~0.5 GB of shared GPU RAM) and writes the autostart entry for `session_start.sh`.
- `session_start.sh`: runs at every desktop login; keeps the screen on and starts the `robot_panel` user
  service (under Openbox `graphical-session.target` never starts it on its own).
- `install_services.sh`: installs/enables the systemd user units `robot_main.service` (main program) and
  `robot_panel.service` (touch panel), and removes the old autostart entry of the main program.
- `start_main_thread_background.sh`: launches `main_thread.py` in the venv; what `robot_main` runs.
- `start_main_thread_terminal.sh`: the same in a terminal window, by hand, with `robot_main` stopped.
