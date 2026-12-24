# Jetson Nano setup

How to set up the robot's Jetson Nano from a system image. It replaces the old `sequence.txt` notes, which
are outdated: the microphone and speakers moved to the RDK X3, so all the audio and USB setup is gone, and
Python now comes from `uv` instead of being built from source.

Base image: `jetson_llm_backup_09_06_2025.img` (Yahboom image + early setup, checked in December 2026:
clean filesystem, no damaged system files), kept compressed on the PC as
`F:\robot_system_images\jetson_llm_backup_09_06_2025.7z` (unpack it with 7-Zip first: 63 GB). The Yahboom
factory image works too, a few more steps may then be needed (autologin, VNC).

The card set up with this guide was imaged on 2026-12-06 and again on 2026-12-24 (newest):
`F:\robot_system_images\jetson_backup_24_12_2026.zip`. Writing it to a card of at least 125,671,833,600 bytes
(balenaEtcher takes the zip as it is) skips the setup; the boot files on the eMMC (next section) are still needed.

The system is Ubuntu 18.04 (L4T R32.7.5). Its own Python is 3.6, too old for `google-genai`, so the
project runs on a separate Python 3.12 in `.venv/`. The code does not use the Jetson GPU (Gemini runs in
the cloud, the camera goes through OpenCV), so a standalone Python is fine.

## How this Jetson boots (read first)

The system runs from a **microSD card in the carrier board's slot**; USB drives proved unreliable (see the
lessons at the end of step 2). The module is the eMMC version (P3448-0002, 14.7 GB eMMC, no slot of its
own), on Yahboom's carrier.

- The bootloader (U-Boot 2020.04, search order `mmc1 mmc0 usb0 nvme0 pxe dhcp`) **cannot read the carrier
  slot**, so the kernel, initrd and hardware description (dtb) load from the **eMMC** (partition 1, label
  `EMMCBOOT`, `/boot/extlinux/extlinux.conf`). Only the root filesystem is on the card.
- The carrier slot is wired to the SoC controller **SDMMC3** (`sdhci@700b0400`). NVIDIA's stock dtb for
  this module (`tegra210-p3448-0002-p3449-0000-b00.dtb`) has it switched off. NVIDIA's own board rule for
  module revision 300 and later already configures it as an SD slot (1.8/3.3 V supply, UHS modes); only
  `status` is missing. Not `sdhci@700b0000`: that is the slot on the SD-card version of the module.
- The eMMC boot entry finds the card by its partition ID (`root=PARTUUID=...`), so it does not matter
  whether Linux names it `mmcblk1` or something else. The card then runs at UHS SDR104 speed.

The eMMC part is already done on this robot (December 2026); a new card only needs steps 1 and 2. To
redo the eMMC part (new module, or eMMC wiped), see "Recreating the eMMC boot files" at the end.

## 1. Write the image

1. Write the image to the card on the PC with Win32DiskImager (run as administrator), as in the setup page
   of the website repo. Afterwards Windows cannot read the card (Linux partitions): normal, and if it
   offers to format it, say no. Win32DiskImager's "Verify" then fails for the same reason; verify on Linux.
2. Card readers: the Realtek multi-reader (`0bda:0169`) works, but in December 2026 its microSD port
   stopped detecting the card; through a microSD-to-SD adapter in its SD port it worked. **Never use the
   small `14cd:1212` reader**: it returned wrong data on the PC, and on the Jetson it wrote a USB command
   block into the card as data, which wrecked the root filesystem.
3. Grow the system partition (APP, partition 1, the last on the card) to the full card, on any Linux
   computer, e.g. the RDK X3 (`ssh root@192.168.1.10`). The partition keeps its start and its ID, which
   the boot entry needs. With the card as `/dev/sda` (check with `lsblk`: about 117 GB, model Multi-Card):
   ```bash
   umount /dev/sda1                               # the RDK X3 mounts it on its own, also after sgdisk
   sgdisk -b /root/card_gpt_backup.bin /dev/sda   # backup of the partition table
   sgdisk -e /dev/sda                             # backup GPT header to the real end of the card
   sgdisk -d 1 -n 1:28672:0 -t 1:8300 -c 1:APP -u 1:5ac80d7c-40fb-4796-bd56-4110e389819b /dev/sda
   partprobe /dev/sda; umount /dev/sda1           # it gets mounted again
   e2fsck -f -p /dev/sda1 && resize2fs /dev/sda1
   ```
   28672 is APP's start sector in the 9 June image, and the ID is its PARTUUID: check both first with
   `sgdisk -i 1 /dev/sda`. If the ID were different, the eMMC boot entry (`root=PARTUUID=...`) must be
   changed to match.

## 2. First boot

1. **Unplug the old USB stick, for good.** The card is a copy of it, with the same partition and
   filesystem IDs, so with both plugged in the Jetson may start from either.
2. With the Jetson off, push the card into the carrier slot (contacts towards the board). Plug the USB
   devices in (arm camera included) now, never while it runs.
3. Switch on, then check:
   ```bash
   findmnt /                            # /dev/mmcblk1p1
   df -h /                              # about 115 GB
   dmesg | grep -i "mmc1: new"          # ultra high speed SDR104 SDXC card
   ```

If it stops at a `bash-4.4#` prompt (the initrd did not find the root filesystem within 10 s): type
`cat /proc/cmdline` and `dmesg | grep -i mmc | tail -n 12`. If no "mmc1: new ... SD card" line appears,
the slot does not see the card (check it is pushed in fully; the dtb on the eMMC must have SDMMC3 on).
A root drive that is visible but was too slow can be started by hand:
```bash
mount /dev/mmcblk1p1 /mnt      # or /dev/sda1 for a USB drive
cd /mnt
mount --move . /
exec chroot . /sbin/init       # switch_root does not exist in this initrd
```

Learned in December 2026:
- **USB drives as the root are unreliable on this Jetson.** At a cold start U-Boot often did not find a USB
  disk, and when U-Boot does not switch USB on, Linux sometimes sees no USB disk at all until a device is
  plugged in at runtime (the keyboard woke it up). The old USB stick also misread data (failing flash).
- Plug USB devices in (arm camera included) **before** switching on, never while it runs. All the Jetson's
  USB ports share one internal hub: plugging the 16 MP camera in at runtime reset the USB card reader that
  was the root drive then.
- The root filesystem is never checked at boot (the initrd mounts it read-write before fsck could run), so
  the ext4 error count (shown on the panel) only goes back to 0 with an `e2fsck` from another Linux
  computer, with the card unmounted.
- **Do not update the kernel packages.** `apt upgrade` would put a new kernel only in the card's `/boot`,
  while the Jetson keeps loading the old one from the eMMC, with no matching modules. Hold all the L4T
  packages once, after the first boot (they depend on each other's exact versions, and R32.7.5 is the
  last release for the Nano anyway):
  `sudo apt-mark hold $(dpkg -l "nvidia-l4t-*" | awk '/^ii/{print $2}')` (27 packages, check with
  `apt-mark showhold`). Done on this card on 2026-12-06. If a kernel update is ever needed, copy the new `/boot/Image` and
  `/boot/initrd` to the eMMC's `/boot` afterwards, and rebuild the dtb from the new stock one.

## 3. Network

Wi-Fi (home network, phone hotspot): add the networks from the desktop.

Wired link to the RDK X3 (static, no gateway, so internet still goes through Wi-Fi):
```bash
nmcli connection show                              # find the wired profile: "Wired connection 1", or
                                                   # "有线连接 1" on the Chinese-language Yahboom image
sudo nmcli connection modify "Wired connection 1" connection.id ethernet_connection
sudo nmcli connection modify ethernet_connection ipv4.method manual ipv4.addresses 192.168.10.10/24
sudo nmcli connection up ethernet_connection
ping -c 3 192.168.10.11                            # the RDK X3
```

SSH key from the PC (PowerShell), so the PC and Claude Code can log in without a password:
```powershell
type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh jetson@<jetson address> "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
```
`<jetson address>` is its Wi-Fi address (192.168.1.6 at home), or use `-J root@192.168.1.10 jetson@192.168.10.10` through the
RDK X3.

## 4. Code

```bash
mkdir -p ~/GIT && cd ~/GIT
git clone --recursive -b claude https://github.com/marco-conciatori-public/voice_robot_interaction.git
cd voice_robot_interaction
chmod +x scripts/*.sh
```
`--recursive` also fetches the two submodules: `robot_link`, without which nothing runs, and `mtg_cube_draft`,
the card drafting library. `-b claude` is the branch in
use; without it git takes the default branch (`master`), which is behind.

The Gemini API key is not in git. Copy it from the PC (PowerShell, in the repo folder):
```powershell
scp google_ai_studio/gemini_api_key.txt jetson@<jetson address>:GIT/voice_robot_interaction/google_ai_studio/
```

Neither is the card drafting's hash database, nor the draft model it picks with (CubeCobra's draftbot cut down to
the cube), which are built on the PC. Copy both from the `mtg_cube_draft` repo folder there (PowerShell), and again
whenever they are rebuilt (with every new cube list); without either the drafting does not start:
```powershell
ssh jetson@<jetson address> mkdir -p GIT/voice_robot_interaction/mtg_cube_draft/data/cube
scp data/cube/hash_database.npz data/cube/draft_model.npz jetson@<jetson address>:GIT/voice_robot_interaction/mtg_cube_draft/data/cube/
```

Nor are the clips the drafting says its picks with, and its fixed notices such as "I can't read every card"
(`offline/record_card_clips.py` records them on the PC, a few dozen a day). Copy them the same way whenever new
ones are recorded; a card with no clip on the robot is shown and not said, and clips copied in during a draft are
said from the next pick:
```powershell
ssh jetson@<jetson address> mkdir -p GIT/voice_robot_interaction/mtg_cube_draft/data/voice
scp -r data/voice/cards data/voice/notices jetson@<jetson address>:GIT/voice_robot_interaction/mtg_cube_draft/data/voice/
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
(`uv pip install pytest`, then `SDL_VIDEODRIVER=dummy python -m pytest -q tests`), and so do the card drafting
library's, from inside its folder (`cd mtg_cube_draft && python -m pytest -q`; the one test that needs `pypdf`
skips itself).

## 6. Check that it works

With the RDK X3 on and its main app running:
```bash
cd ~/GIT/voice_robot_interaction && source .venv/bin/activate
python scripts/camera_preview.py                   # arm camera
python panel/panel_app.py                          # touch panel, from the desktop (it needs the X server)
bash scripts/start_main_thread_terminal.sh         # main program, log in output/main_thread.log
```
(Once installed as a service, section 7, stop it first, `systemctl --user stop robot_main`, before running
the main program by hand.)
Voice interaction uses the Gemini free tier (about 20 requests a day): one short voice test is enough.

## 7. Start at boot

The desktop logs in automatically (check under Settings > Users) and Startup Applications starts the
programs (each entry is a `.desktop` file in `~/.config/autostart/`, which can also be written by hand,
e.g. `change_resolution.desktop` with `Exec=bash /home/jetson/GIT/voice_robot_interaction/scripts/change_resolution.sh`).
Add:

| Name | Command |
|------|---------|
| Change resolution | `bash /home/jetson/GIT/voice_robot_interaction/scripts/change_resolution.sh` |

`scripts/change_resolution.sh` makes the desktop 1920x1080 for VNC when no screen is attached (otherwise it
starts at 640x480). With a screen connected, such as the touch panel, it does nothing, so it is safe at every
login. It only looks at login: after unplugging the screen, run it again by hand (over SSH:
`DISPLAY=:0 bash ~/GIT/voice_robot_interaction/scripts/change_resolution.sh`); after plugging one in, reboot.

The main program and the touch panel are not Startup Applications entries but systemd user services:
`robot_main` (`scripts/robot_main.service`, `main_thread.py`, like the RDK X3's `robot_control`) starts with
the user's systemd at login, `robot_panel` (`scripts/robot_panel.service`) with the desktop session. Both are
restarted if they crash; the panel's Restart app restarts `robot_main` (with the RDK X3 main app). Install
them once, as the `jetson` user (no sudo); it also removes the old `robot_main_thread.desktop` entry, which
ran the main program in a terminal:

```bash
bash ~/GIT/voice_robot_interaction/scripts/install_services.sh
systemctl --user status robot_main           # restart / stop / start; robot_panel likewise
journalctl --user-unit robot_main -f         # live output, also in output/main_thread.log (previous run: .log.1)
journalctl --user-unit robot_panel -f        # live output, also in output/panel_app.log
```

`robot_main` stops retrying after 5 crashes in 5 minutes; Restart app on the panel, or
`systemctl --user reset-failed robot_main && systemctl --user start robot_main`, starts it again.

It starts the panel only when a screen is connected at login, so without the screen the VNC desktop stays
usable; after plugging the screen in, reboot or `systemctl --user start robot_panel`. Over SSH, `systemctl
--user` needs `export XDG_RUNTIME_DIR=/run/user/$(id -u)` first.

### Bare Openbox session instead of Unity

The desktop that logs in is a bare Openbox session, not Unity: about 0.5 GB more of the RAM the GPU shares.
Set it up once, as the `jetson` user (it asks for the sudo password once), then reboot:

```bash
bash ~/GIT/voice_robot_interaction/scripts/install_openbox_session.sh
```

It keeps gdm3 and the automatic login, and only changes the session. It adds
`~/.config/autostart/robot_session_start.desktop` (`scripts/session_start.sh`), which does what Unity did
for the robot: keeps X from blanking the screen and starts `robot_panel` (Openbox does not start
`graphical-session.target`). The panel switches the screen off itself, through DPMS, when the robot has been idle
for `sleep_after` seconds (`configs/panel_app.yaml`), and on again at a touch or when the robot is used. It also hides the tray applets (Wi-Fi, Bluetooth, printer, clipboard, input
method) under Openbox, which has no tray. The other autostart entries (resolution, VNC) run as before.

Over VNC without the screen attached, the desktop is a plain background:
right-click it for the Openbox menu (terminal), Alt+Tab switches windows, Wi-Fi is `nmcli` or
`nm-connection-editor`. Back to Unity: see the top of the script.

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

## Recreating the eMMC boot files

Only needed for a new module or a wiped eMMC. Run on the Jetson started from any root drive (or adapt
the paths on another Linux computer), from the card system's own `/boot`:

```bash
# eMMC partition 1 as ext4 that U-Boot can read: no 64bit / metadata_csum (newer mke2fs defaults)
sudo mkfs.ext4 -L EMMCBOOT -O ^64bit,^metadata_csum /dev/mmcblk0p1   # only if it has no filesystem yet
sudo mkdir -p /mnt/emmc && sudo mount /dev/mmcblk0p1 /mnt/emmc
sudo mkdir -p /mnt/emmc/boot/extlinux
sudo cp /boot/Image /boot/initrd /mnt/emmc/boot/

# dtb: the stock one with the carrier slot (SDMMC3) switched on and marked as a fixed card
D=/mnt/emmc/boot/tegra210-p3448-0002-p3449-0000-b00-sdmmc3.dtb
sudo cp /boot/tegra210-p3448-0002-p3449-0000-b00.dtb $D
sudo fdtput -t s $D /sdhci@700b0400 status okay
sudo fdtput $D /sdhci@700b0400 non-removable        # empty property: no card-detect pin defined
```

`/mnt/emmc/boot/extlinux/extlinux.conf` (the PARTUUID is the card's APP partition, `sudo blkid`):
```
TIMEOUT 50
DEFAULT sdcard

LABEL sdcard
      MENU LABEL 1. SD card in the carrier slot (SDMMC3)
      LINUX /boot/Image
      INITRD /boot/initrd
      FDT /boot/tegra210-p3448-0002-p3449-0000-b00-sdmmc3.dtb
      APPEND ${cbootargs} quiet root=PARTUUID=5ac80d7c-40fb-4796-bd56-4110e389819b rw rootwait rootfstype=ext4 console=ttyS0,115200n8 console=tty0 fbcon=map:0 net.ifnames=0

LABEL usb
      MENU LABEL 2. Old USB drive (sda1), original hardware description
      LINUX /boot/Image
      INITRD /boot/initrd
      APPEND ${cbootargs} quiet root=/dev/sda1 rw rootwait rootfstype=ext4 console=ttyS0,115200n8 console=tty0 fbcon=map:0 net.ifnames=0
```
Check after a reboot: `cat /proc/device-tree/sdhci@700b0400/status` gives `okay`. Copies of the dtb
and of this file are kept on the PC in `F:\robot_system_images\jetson_boot_sdslot\`.

Yahboom's own guide does the same in principle ("Jetson Nano SUB TF card startup and scaling",
yahboom.net/study/jetson-nano, with their `Nano-dtb-SDMMC.zip` for JetPack 4.6.1).
