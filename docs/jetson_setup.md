# Jetson Nano setup

How to set up the robot's Jetson Nano from a system image. It replaces the old `sequence.txt` notes, which
are outdated: the microphone and speakers moved to the RDK X3, so all the audio and USB setup is gone, and
Python now comes from `uv` instead of being built from source.

Base image: `jetson_llm_backup_09_06_2025.img` (Yahboom image + early setup, checked in December 2026:
clean filesystem, no damaged system files). The Yahboom factory image works too, a few more steps may then
be needed (autologin, VNC).

The system is Ubuntu 18.04 (L4T R32.7.5). Its own Python is 3.6, too old for `google-genai`, so the
project runs on a separate Python 3.12 in `.venv/`. The code does not use the Jetson GPU (Gemini runs in
the cloud, the camera goes through OpenCV), so a standalone Python is fine.

## 1. Write the image

1. Write the image to the drive (Win32DiskImager on Windows, or `dd bs=4M conv=fsync` on Linux), as in the
   setup page of the website repo.
2. Optional: expand the APP partition (the last one on the disk) to the full size with GParted. If GParted
   offers to fix the backup GPT header, which is in the wrong place on a bigger disk, accept. Windows cannot
   do this (it cannot read the Linux partitions and offers to format the drive: say no). The image's
   partition is about 58 GB with about 23 GB used, so this can also wait and be done later on the Jetson
   itself (the root filesystem can grow while mounted).

## 2. First boot

1. **Unplug the old USB stick.** The new drive is a copy of it (same partition and filesystem IDs), so with
   both plugged in the Jetson may mount either.
2. Plug in the new drive. The SD card goes in the Realtek reader (`0bda:0169`): an older reader
   (`14cd:1212`) returned wrong data now and then. Tape the card in the reader and fix the reader, so the
   robot's vibrations cannot move it.
3. Boot, then check that the root is the new drive and has the full size:
   ```bash
   findmnt /          # /dev/sda1
   df -h /            # about 115 GB for the 128 GB card
   lsblk -o NAME,SIZE,MODEL
   ```

Learned on the first setup (December 2026):
- If the Jetson does not boot (nothing on the network after a few minutes), move the reader to another USB
  port: in the first port it hung before networking, in another it booted.
- Plug the USB devices in (arm camera included) **before** switching on, never while it runs. All the
  Jetson's USB ports share one internal hub: plugging the 16 MP camera in at runtime reset the SD reader,
  a system file failed to read and the ext4 error count went to 1 (the panel shows it).
- The root filesystem is never checked at boot (the initrd mounts it read-write before fsck could run), so
  the error count only goes back to 0 with an `e2fsck` from another Linux computer, with the drive unmounted.

## 3. Network

Wi-Fi (home network, phone hotspot): add the networks from the desktop.

Wired link to the RDK X3 (static, no gateway, so internet still goes through Wi-Fi):
```bash
nmcli connection show                              # find the wired profile, usually "Wired connection 1"
sudo nmcli connection modify "Wired connection 1" connection.id ethernet_connection
sudo nmcli connection modify ethernet_connection ipv4.method manual ipv4.addresses 192.168.10.10/24
sudo nmcli connection up ethernet_connection
ping -c 3 192.168.10.11                            # the RDK X3
```

SSH key from the PC (PowerShell), so the PC and Claude Code can log in without a password:
```powershell
type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh jetson@<jetson address> "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
```
`<jetson address>` is its Wi-Fi address, or use `-J root@192.168.1.10 jetson@192.168.10.10` through the
RDK X3.

## 4. Code

```bash
mkdir -p ~/GIT && cd ~/GIT
git clone --recursive -b claude https://github.com/marco-conciatori-public/voice_robot_interaction.git
cd voice_robot_interaction
chmod +x scripts/*.sh
```
`--recursive` also fetches the `robot_link` submodule, without it nothing runs. `-b claude` is the branch in
use; without it git takes the default branch (`master`), which is behind.

The Gemini API key is not in git. Copy it from the PC (PowerShell, in the repo folder):
```powershell
scp google_ai_studio/gemini_api_key.txt jetson@<jetson address>:GIT/voice_robot_interaction/google_ai_studio/
```

## 5. Python with uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source $HOME/.local/bin/env                        # puts ~/.local/bin (uv) on the PATH
cd ~/GIT/voice_robot_interaction
uv venv .venv --python 3.12                        # downloads a ready-made Python, no build
source .venv/bin/activate
uv pip install --only-binary :all: pyyaml numpy opencv-python google-genai pygame psutil
uv pip install smbus                               # no ready-made package exists, it compiles (a few seconds)
python -c "import yaml, numpy, cv2, google.genai, pygame, psutil, smbus; print('all imports OK')"
```

Why `--only-binary :all:`: Ubuntu 18.04 has glibc 2.27, and the newest versions of some packages only ship
ready-made ARM builds for glibc 2.28 or newer. With this option uv picks the newest version that has a
build for this system, instead of compiling it from source, which on the Nano can take hours or fail.

If a package has no usable build for 3.12, try an older Python: delete `.venv` and repeat with
`--python 3.11` (or 3.10). If it still fails, see "Fallback" below.

`smbus` needs a C compiler; if `gcc` is missing: `sudo apt install build-essential`.

Tried on 2026-12-05 (Jetson on the 9 June 2025 image): all ready-made, no fallback needed. uv 0.13.13,
CPython 3.12.16, numpy 2.5.5, opencv-python 5.1.0.95, google-genai 3.7.0, pygame 2.6.1, psutil 7.2.2,
smbus 1.1.post2 (compiled in about 20 s). The repo tests pass on the Jetson with these
(`uv pip install pytest`, then `SDL_VIDEODRIVER=dummy python -m pytest -q tests`).

## 6. Check that it works

With the RDK X3 on and its main app running:
```bash
cd ~/GIT/voice_robot_interaction && source .venv/bin/activate
python scripts/camera_preview.py                   # arm camera
python panel/panel_app.py                          # touch panel, from the desktop (it needs the X server)
bash scripts/start_main_thread_terminal.sh         # main program, log in output/main_thread.log
```
Voice interaction uses the Gemini free tier (about 20 requests a day): one short voice test is enough.

## 7. Start at boot

The desktop logs in automatically (check under Settings > Users) and Startup Applications starts the
programs. Add:

| Name | Command |
|------|---------|
| Robot main thread | `bash /home/jetson/GIT/voice_robot_interaction/scripts/start_main_thread_terminal.sh` |
| Touch panel | `/home/jetson/GIT/voice_robot_interaction/.venv/bin/python /home/jetson/GIT/voice_robot_interaction/panel/panel_app.py` |

`scripts/change_resolution.sh` (`xrandr --fb 1920x1080`) is only for using the desktop over VNC with no
screen attached. Do not add it while the touch panel is connected: it would fight the panel's 720x1280.

## What was dropped from the old notes

| Old step | Why it is gone |
|----------|----------------|
| Build Python 3.9 from source (2 hours) + local apt repository | uv downloads a ready-made Python |
| `portaudio19-dev`, `sounddevice`, `pyaudio`, `python3-pyaudio` | no local audio, the mic and speakers are on the RDK X3. `python3-pyaudio` also broke the network |
| `pyusb`, udev rule for `2886:0018`, `plugdev` group | that was the ReSpeaker microphone, now on the RDK X3 |
| `~/.asoundrc` | no local audio |

## Fallback: Python 3.9 built from source

Only if uv does not work. JetsonHacks' `build_python` builds Python 3.9 packages
(https://jetsonhacks.com/2023/06/12/upgrade-python-on-jetson-nano-tutorial/):
```bash
cd ~/GIT && git clone https://github.com/JetsonHacksNano/build_python.git && cd build_python
bash ./build_python3.sh -v 3.9                     # about 2 hours
bash ./make_apt_repository.sh -v 3.9
sudo apt install python3.9-full python3.9-dev
```
Then in the repo `python3.9 -m venv .venv` and the same `pip install` list as in step 5.
