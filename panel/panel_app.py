"""
Touch panel of the robot, run on the Jetson (endpoints on the RDK X3: yahboom_rdk_x3_robot panel_server.py and supervisor/;
on the Jetson: the main program's status server, main_thread.py).

Shows the robot and system state and offers settings, toggles and recovery actions, with a STOP button on every
page. It never touches robot hardware: every action is a command to one of the two servers on the
RDK X3 (the main app's panel endpoint and the supervisor, see robot_link/status_link.py and robot_link/panel.py).

What it shows (panel/screen_modes.py): by default the robot's face, mantis eyes whose mood follows the robot
(panel/eyes.py, panel/mood.py); or, chosen with the HUD button, the arm camera with the robot's data over it
(panel/hud.py, frames from the Jetson main program: panel/frames.py). Both take the whole screen, without STOP. A
touch opens the app's pages; 20 s without a touch bring the face back. With nothing happening for 2 minutes (the
autonomous mode counts as something happening) the eyes close and the display goes off. While the robot drafts
cards (the autonomous mode's drafting sub-mode) the drafting screen takes the place of both, with its Look button
(panel/draft_screen.py); it shows as soon as the drafting is entered, over the app's pages too, and only its X opens
them.

Pages: Status, Controls, Threads (thread health of both main programs, the RDK X3's and the Jetson's; a list
longer than the page scrolls with a finger), System (log, restart, reboots, shutdown), Wi-Fi (both boards join a
network: chosen from the list, typed on the on-screen keyboard, or read from a phone's Wi-Fi QR code by the arm
camera; panel/wifi_page.py, panel/keyboard.py, panel/qr_scanner.py). The keyboard and the QR code screen take the
whole screen but STOP, and keep the app for wifi_app_timeout seconds without a touch, not app_timeout.
The Controls page's Rotate screen turns the picture upside down, for a screen mounted the other way up, and it
stays so after a restart (rotation_memory).
Dangerous actions need a second tap within confirm_timeout seconds. The System page's buttons also act on the
Jetson itself (jetson_actions): Restart app restarts the main program on both boards, Reboot Jetson; with the
RDK X3 unreachable, Restart app and Shut down act on the Jetson alone.

Settings: configs/panel_app.yaml (no command-line arguments). On Windows the values under its `windows:` key
override the others, for development on the PC through an SSH tunnel to the robot (see the config).
"""

import os
import sys
import json
import time
import subprocess
from pathlib import Path

# the repository root holds robot_link and panel, found from this file so the working directory does not matter
PROJECT_FOLDER = Path(__file__).resolve().parents[1]
if str(PROJECT_FOLDER) not in sys.path:
    sys.path.insert(0, str(PROJECT_FOLDER))

import pygame  # noqa: E402

from robot_link import panel  # noqa: E402
from robot_link import config  # noqa: E402
from robot_link.common import print_exception, root_disk_errors  # noqa: E402
from robot_link import wifi  # noqa: E402
from panel import ui  # noqa: E402
from panel import keyboard  # noqa: E402
from panel import wifi_page  # noqa: E402
from panel.wifi_page import WifiFlow, JetsonWifi, RDK_X3, JETSON  # noqa: E402
from panel.qr_scanner import QrScanner  # noqa: E402
from panel import screen_modes  # noqa: E402
from panel import draft_screen  # noqa: E402
from panel.eyes import EyesAnimator, EyeSprites, draw_eyes, eyes_dirty  # noqa: E402
from panel.frames import FrameClient  # noqa: E402
from panel.hud import Hud, HudData, voice_bar_heights, draw_voice_bars  # noqa: E402
from panel.mood import Mood, MoodTracker, TRACKING_MAX_AGE  # noqa: E402
from panel.screen_modes import ScreenModes, EYES, HUD, APP, SLEEP  # noqa: E402
from robot_link import status_link  # noqa: E402

try:
    import psutil
except ImportError:  # Jetson stats are optional
    psutil = None

CONFIG_PATH = PROJECT_FOLDER / 'configs' / 'panel_app.yaml'

TAB_STATUS = 'Status'
TAB_CONTROLS = 'Controls'
TAB_THREADS = 'Threads'
TAB_SYSTEM = 'System'
TAB_WIFI = 'Wi-Fi'
TABS = (TAB_STATUS, TAB_CONTROLS, TAB_THREADS, TAB_SYSTEM, TAB_WIFI)

UNKNOWN = '--'

# shown in the result line after a command
COMMAND_LABELS = {
    panel.CMD_STOP: 'STOP',
    panel.CMD_NEXT_MODE: 'Mode',
    panel.CMD_NEXT_SUB_MODE: 'Sub-mode',
    panel.CMD_NEXT_TARGET: 'Target',
    panel.CMD_PREVIOUS_TARGET: 'Target',
    panel.CMD_NEXT_VISION_MODEL: 'Vision model',
    panel.CMD_PREVIOUS_VISION_MODEL: 'Vision model',
    panel.CMD_SPEED_UP: 'Speed',
    panel.CMD_SPEED_DOWN: 'Speed',
    panel.CMD_TOGGLE_HEADLIGHT: 'Headlight',
    panel.CMD_NEXT_LIGHT_EFFECT: 'Light effect',
    panel.CMD_TOGGLE_LIDAR: 'Lidar',
    panel.CMD_TOGGLE_HOTSPOT: 'Hotspot',
    panel.CMD_TOGGLE_ROS2: 'ROS2',
    panel.CMD_DRAFT_LOOK: 'Look',
    panel.CMD_DRAFT_NEW: 'New draft',
    panel.CMD_DRAFT_UNDO: 'Undo',
    panel.CMD_DRAFT_MORE_PLAYERS: 'Players',
    panel.CMD_DRAFT_FEWER_PLAYERS: 'Players',
    panel.SUP_CMD_RESTART_MAIN_APP: 'Restart RDK X3 app',
    panel.SUP_CMD_GET_LOG: 'Log',
    panel.SUP_CMD_REBOOT: 'Reboot RDK X3',
    panel.SUP_CMD_SHUTDOWN: 'Shut down',
    panel.SUP_CMD_WIFI_SCAN: 'Wi-Fi scan',
    panel.SUP_CMD_WIFI_CONNECT: 'Wi-Fi',
}

_STATE_ORDER = {'error': 0, 'warning': 1, 'stopped': 2, 'ok': 3}


def load_config(**kwargs) -> dict:
    parameters = config.import_args(yaml_path=str(CONFIG_PATH), **kwargs)
    overrides = parameters.get('windows')
    if sys.platform == 'win32' and isinstance(overrides, dict):
        parameters.update(overrides)
    return parameters


def on_off(value) -> str:
    if value is None:
        return UNKNOWN
    if isinstance(value, bool):
        return 'on' if value else 'off'
    return {'active': 'on', 'inactive': 'off', 'processing': '...'}.get(value, str(value))


def duration(seconds) -> str:
    if seconds is None:
        return UNKNOWN
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    if days:
        return f'{days}d {hours}h'
    return f'{hours}h {minutes:02d}m'


def model_name(file_name) -> str:
    """'yolo11s_640_480_edgetpu.tflite' -> 'yolo11s_640_480_edgetpu'"""
    if file_name is None:
        return UNKNOWN
    return str(file_name).rsplit('.', 1)[0]


def get(dictionary, *keys):
    """Nested lookup that returns None as soon as a level is missing."""
    for key in keys:
        if not isinstance(dictionary, dict):
            return None
        dictionary = dictionary.get(key)
    return dictionary


def disk_errors_text(errors) -> tuple:
    """(text, colour) for a disk error count as robot_link.common.root_disk_errors gives it: green 0, red count and
    date of the last error, UNKNOWN when it could not be read."""
    if not isinstance(errors, dict) or errors.get('count') is None:
        return UNKNOWN, ui.TEXT
    if errors['count'] == 0:
        return '0', ui.GREEN
    last = errors.get('last_error_time')
    when = time.strftime(', last %d/%m/%y', time.localtime(last)) if last else ''
    return f'{errors["count"]}{when}', ui.RED


class JetsonStats:
    """CPU, RAM, temperature and drive errors of the Jetson itself, read at most every interval seconds."""

    def __init__(self, thermal_zone_type: str, interval: float = 2.0):
        self.interval = interval
        self.thermal_path = None
        for zone in sorted(Path('/sys/devices/virtual/thermal').glob('thermal_zone*')):
            try:
                if (zone / 'type').read_text().strip() == thermal_zone_type:
                    self.thermal_path = zone / 'temp'
                    break
            except OSError:
                pass
        self._values = {}
        self._read_at = None
        if psutil is not None:
            psutil.cpu_percent(interval=None)

    def read(self) -> dict:
        now = time.monotonic()
        if self._read_at is not None and now - self._read_at < self.interval:
            return self._values
        self._read_at = now
        values = {'cpu_percent': None, 'ram_percent': None, 'temperature_c': None,
                  'disk_errors': root_disk_errors()}
        if psutil is not None:
            values['cpu_percent'] = psutil.cpu_percent(interval=None)
            values['ram_percent'] = psutil.virtual_memory().percent
        if self.thermal_path is not None:
            try:
                values['temperature_c'] = round(int(self.thermal_path.read_text().strip()) / 1000, 1)
            except (OSError, ValueError):
                pass
        self._values = values
        return values


class PanelApp:
    def __init__(self, parameters: dict):
        self.p = parameters
        self.verbose = parameters['verbose']
        if parameters['rotation'] not in ui.ROTATIONS:
            raise ValueError(f'rotation must be one of {ui.ROTATIONS}, got {parameters["rotation"]}')
        self.rotation = self.remembered_rotation()
        self.screen_size = tuple(parameters['screen_size'])
        self.logical = ui.logical_size(self.screen_size, self.rotation)
        self.window_scale = parameters['window_scale']
        self.geometry = ui.Geometry(parameters['px_per_mm'])
        mm = self.geometry.mm

        # only the modules the panel uses: pygame.init() would also open the mixer, which keeps a stream of silence
        # playing and cost ~25% of a core in PulseAudio
        pygame.display.init()
        pygame.font.init()
        native =(int(self.screen_size[0] * self.window_scale), int(self.screen_size[1] * self.window_scale))
        flags = pygame.FULLSCREEN if parameters['fullscreen'] else 0
        self.window = pygame.display.set_mode(native, flags)
        pygame.display.set_caption('Robot panel')
        if parameters['hide_cursor']:
            pygame.mouse.set_visible(False)
        self.surface = pygame.Surface(self.logical)

        self.font = pygame.font.Font(None, mm(parameters['font_mm']))
        self.small_font = pygame.font.Font(None, mm(parameters['small_font_mm']))
        self.big_font = pygame.font.Font(None, mm(parameters['big_font_mm']))
        self.medium_font = pygame.font.Font(None, mm(parameters['medium_font_mm']))
        self.tiny_font = pygame.font.Font(None, mm(parameters['tiny_font_mm']))

        host = parameters['rdk_x3_host']
        common = {'retry_interval': parameters['retry_interval'], 'connect_timeout': parameters['connect_timeout'],
                  'verbose': self.verbose}
        self.app_link = status_link.Link('main_app', host, parameters['panel_port'], panel.MSG_STATUS,
                                   panel.HEARTBEAT_TIMEOUT, **common)
        # set by the supervisor link's thread when the RDK X3 shuts the robot down, read by the UI loop
        self.power_off_notice = None
        self.sup_link = status_link.Link('supervisor', host, parameters['supervisor_port'], panel.MSG_SYSTEM_STATUS,
                                   panel.SUPERVISOR_HEARTBEAT_TIMEOUT,
                                   on_message={panel.MSG_POWER_OFF: self.on_power_off}, **common)
        # the Jetson main program, on this machine: its thread health (Threads page)
        self.jetson_link = status_link.Link('jetson_app', parameters['jetson_app_host'], parameters['jetson_app_port'],
                                            panel.MSG_JETSON_APP_STATUS, panel.JETSON_APP_HEARTBEAT_TIMEOUT,
                                            **common)
        self.app_link.start()
        self.sup_link.start()
        self.jetson_link.start()
        self.jetson = JetsonStats(parameters['jetson_thermal_zone_type'])

        self.tab = TAB_STATUS
        self.buttons = []
        self.pressed_key = None
        self.confirm_key = None
        self.confirm_deadline = 0.0
        self.popup = None  # (text, colour, until): failures and notices, over the middle of the page
        self.flash = {}  # button key -> until: the button turns green when its command succeeded
        self.action_key = None  # key of the button whose action is running
        self.pending = {}  # (link name, command id) -> (command name, key of the button that sent it)
        self.log_lines = []
        self.log_requested_at = None
        self.jetson_shutdown_at = None
        self.thread_scroll = {}  # Threads page: section title -> pixels its rows are scrolled by
        self.thread_lists = {}  # section title -> (its rect, how far its rows can scroll), as last drawn
        self.drag = None  # a finger dragging a thread list: (section title, start y, its scroll at the start)

        # the face and the HUD
        now = time.monotonic()
        self.eyes_colour = tuple(parameters['eyes_colour'])
        self.screen = ScreenModes(parameters['start_screen'], parameters['app_timeout'], parameters['sleep_after'],
                                  parameters['sleep_animation'], now)
        self.eyes = EyesAnimator(now)
        self.eye_sprites = EyeSprites()
        self.moods = MoodTracker(happy_time=parameters['happy_time'], mirror_target=parameters['eyes_mirror_target'],
                                 speech_latency=parameters['speech_latency'])
        self.mood = Mood('idle')
        self.shutting_down = False
        self.hud = Hud(self.geometry, self.font, self.small_font, self.big_font, self.eyes_colour, self.eye_sprites)
        self.frames = FrameClient(parameters['jetson_frame_host'], parameters['jetson_frame_port'],
                                  retry_interval=parameters['retry_interval'],
                                  connect_timeout=parameters['connect_timeout'],
                                  darken=parameters['hud_camera_darken'], verbose=self.verbose)
        self.frames.start()
        # the drafting's frames (the mat with the cards outlined), whole and undarkened: the cards are the point
        self.draft_frames = FrameClient(parameters['jetson_frame_host'], parameters['jetson_frame_port'],
                                        retry_interval=parameters['retry_interval'],
                                        connect_timeout=parameters['connect_timeout'], darken=1.0, fit='contain',
                                        verbose=self.verbose)
        self.draft_frames.start()
        # the Wi-Fi page: the RDK X3 through its supervisor, the Jetson here; the arm camera for the QR code screen,
        # whole and undarkened, each JPEG kept for the QR code reader
        boards = [RDK_X3] + ([JETSON] if parameters['jetson_actions'] else [])
        self.wifi = WifiFlow(boards, join_timeout=parameters['wifi_join_timeout'])
        self.jetson_wifi = JetsonWifi(parameters['jetson_wifi_interface'], enabled=JETSON in boards,
                                      status_interval=parameters['wifi_status_interval'])
        self.jetson_wifi.start()
        self.qr_frames = FrameClient(parameters['jetson_frame_host'], parameters['jetson_frame_port'],
                                     retry_interval=parameters['retry_interval'],
                                     connect_timeout=parameters['connect_timeout'], darken=1.0, fit='contain',
                                     keep_jpeg=True, focus_sweep=True, verbose=self.verbose)
        self.qr_frames.start()
        self.qr = QrScanner(self.qr_frames, interval=parameters['qr_scan_interval'], verbose=self.verbose)
        self.qr.start()
        self.qr_surface = None
        self.qr_frame_time = None
        self.draft_surface = None
        self.draft_names = False  # the card names written on the drafting picture, toggled by a tap on it
        self.work_bar = None  # where the drafting screen's bar moves while the robot works, None while it does not
        self.was_drafting = None  # at the last robot status, None before the first: entering it shows its screen
        self.draft_frame_time = None
        self.frame_surface = None  # the last arm camera frame, converted for fast blits
        self.frame_time = None
        self.drawn_key = None  # what the last frame showed: a frame equal to it is not drawn again
        self.face_moving = True  # the last eyes or HUD frame changed something: the next one is likely to as well
        self.display_error_reported = False
        self._face_rects = None

    # ------------------------------------------------------------------ commands

    def send(self, link, name: str, args: dict = None) -> None:
        command_id = link.send(name, args)
        if command_id is None:
            self.show_popup(f'{COMMAND_LABELS.get(name, name)}: not connected', ui.RED)
            return
        self.pending[(link.name, command_id)] = (name, self.action_key)

    def show_popup(self, text: str, colour) -> None:
        self.popup = (text, colour, time.monotonic() + self.p['popup_duration'])

    def handle_results(self) -> None:
        for link in (self.app_link, self.sup_link):
            for result in link.pop_results():
                name, key = self.pending.pop((link.name, result.get('id')), (result.get('command'), None))
                label = COMMAND_LABELS.get(name, name)
                if name in (panel.SUP_CMD_WIFI_SCAN, panel.SUP_CMD_WIFI_CONNECT):
                    scan = name == panel.SUP_CMD_WIFI_SCAN
                    data = result.get('data') or {}
                    found = data.get('networks' if scan else 'status')
                    self.wifi_result(RDK_X3, 'scan' if scan else 'connect', bool(result.get('ok')),
                                     found if result.get('ok') else result.get('error'), result.get('id'))
                    continue
                if name == panel.SUP_CMD_GET_LOG:
                    if result.get('ok'):
                        self.log_lines = (result.get('data') or {}).get('lines') or []
                    else:
                        self.show_popup(f'Log: {result.get("error")}', ui.RED)
                    continue
                if not result.get('ok'):
                    self.show_popup(f'{label} failed: {result.get("error")}', ui.RED)
                    continue
                if name == panel.SUP_CMD_SHUTDOWN:
                    continue  # the supervisor's MSG_POWER_OFF, just before this result, says it (handle_power_off)
                if name == panel.SUP_CMD_REBOOT:
                    self.show_popup(f'{label}: started', ui.YELLOW)
                elif name == panel.CMD_DRAFT_NEW:
                    # the strip only empties, which is easy to miss: say it
                    self.show_popup('New draft: the next look is pack 1, pick 1', ui.GREEN)
                elif key is not None:
                    self.flash[key] = time.monotonic() + self.p['flash_duration']

    def confirmed(self, key: str) -> bool:
        """First tap arms the button, a second tap within confirm_timeout confirms it."""
        now = time.monotonic()
        if self.confirm_key == key and now < self.confirm_deadline:
            self.confirm_key = None
            return True
        self.confirm_key = key
        self.confirm_deadline = now + self.p['confirm_timeout']
        return False

    def arm_label(self, key: str, label: str) -> str:
        if self.confirm_key == key and time.monotonic() < self.confirm_deadline:
            return 'Tap again'
        return label

    def on_power_off(self, message_args: dict) -> None:
        # link thread: only hand it over to the UI loop
        self.power_off_notice = message_args

    def handle_power_off(self) -> None:
        """The RDK X3 is shutting the robot down (Shut down here, or the body buttons held together): the Jetson
        follows after jetson_shutdown_delay. The Jetson main app powers it off too (main_thread.py), so it goes
        down even without the panel."""
        notice, self.power_off_notice = self.power_off_notice, None
        if notice is None:
            return
        reason = notice.get('reason')
        if self.verbose >= 1:
            print(f'RDK X3 shutting the robot down (asked by: {reason})')
        # the eyes close, on a screen woken up for it if it was asleep
        self.shutting_down = True
        self.screen.note_activity(time.monotonic())
        if self.p['shutdown_jetson_too']:
            if self.jetson_shutdown_at is None:
                self.jetson_shutdown_at = time.monotonic() + self.p['jetson_shutdown_delay']
            self.show_popup(f'Shutting down: RDK X3 now, Jetson in {self.p["jetson_shutdown_delay"]:.0f} s',
                            ui.YELLOW)
        else:
            self.show_popup('RDK X3 shutting down', ui.YELLOW)

    def shut_down_jetson_alone(self) -> None:
        """Shut down with the RDK X3 off or unreachable: the Jetson powers off at once (shutdown_jetson_if_due)."""
        if self.verbose >= 1:
            print('Shutting the Jetson down (RDK X3 unreachable)')
        self.jetson_shutdown_at = time.monotonic()
        self.show_popup('Shutting down the Jetson', ui.YELLOW)

    def shutdown_jetson_if_due(self) -> None:
        if self.jetson_shutdown_at is None or time.monotonic() < self.jetson_shutdown_at:
            return
        self.jetson_shutdown_at = None
        self.start_on_jetson(self.p['jetson_shutdown_command'], 'Jetson shutdown')

    def reboot_jetson(self) -> None:
        if self.verbose >= 1:
            print('Rebooting the Jetson')
        self.show_popup('Rebooting the Jetson', ui.YELLOW)
        self.start_on_jetson(self.p['jetson_reboot_command'], 'Jetson reboot')

    def start_on_jetson(self, command: list, what: str) -> None:
        """Start a command on the Jetson, the machine the panel runs on, without waiting for it."""
        try:
            subprocess.Popen(command)
        except Exception as e:
            print_exception(exception=e, message=f'{what} failed')
            self.show_popup(f'{what} failed: {e}', ui.RED)

    def restart_apps(self) -> None:
        """Restart app: the main program of each board the panel can reach, the RDK X3's through its supervisor.
        The Jetson's links to the RDK X3 reconnect on their own, so either may restart without the other."""
        if self.sup_link.state() != status_link.STATE_DOWN:
            self.send(self.sup_link, panel.SUP_CMD_RESTART_MAIN_APP)
        if self.p['jetson_actions']:
            self.restart_jetson_app()

    def restart_jetson_app(self) -> None:
        # quick (restart --no-block does not wait for the program), so it runs right here, in the UI loop
        for command in self.p['jetson_app_restart_commands']:
            try:
                subprocess.run(command, check=True, timeout=10, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except Exception as e:
                # systemctl says why on stderr (e.g. the unit is not installed), clearer than the exit status
                error = (getattr(e, 'stderr', None) or b'').decode(errors='replace').strip() or str(e)
                print_exception(exception=e, message=f'Jetson app restart failed: {error}')
                self.show_popup(f'Restart Jetson app failed: {error}', ui.RED)
                return
        if self.action_key is not None:
            self.flash[self.action_key] = time.monotonic() + self.p['flash_duration']

    # ------------------------------------------------------------------ input

    def logical_point(self, window_point: tuple) -> tuple:
        x, y = window_point
        return ui.to_logical((x / self.window_scale, y / self.window_scale), self.logical, self.rotation)

    def button_at(self, window_point: tuple):
        point = self.logical_point(window_point)
        for button in self.buttons:
            if button.hit(point):
                return button
        return None

    def handle_events(self) -> bool:
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                return False
            if event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE and self.p['escape_quits']:
                return False
            if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                now = time.monotonic()
                self.drag = None
                if self.screen.touched(now):
                    # it only wakes the screen up: asleep, nothing under the finger was meant to be tapped
                    self.pressed_key = None
                    continue
                button = self.button_at(event.pos)
                if button is None and self.screen.mode in screen_modes.IDLE_DISPLAYS:
                    # a touch on the face or the HUD (not on a popup) opens the app; its release then finds no
                    # pressed button, so it does not tap whatever is under the finger in the app. Not on the drafting
                    # screen, which has an X for it: the app's STOP lies where its buttons are, so of two quick taps,
                    # one beside a button and the next left the drafting (at the robot, 2026-12-21)
                    if not self.drafting():
                        self.screen.open_app(now)
                elif button is None and self.screen.mode == APP:
                    self.start_drag(self.logical_point(event.pos))
                self.pressed_key = button.key if button is not None else None
            elif event.type == pygame.MOUSEMOTION and self.drag is not None:
                if not event.buttons[0]:
                    self.drag = None  # the release was lost
                    continue
                self.screen.touched(time.monotonic())  # a long drag is a touch too: the app stays
                self.continue_drag(self.logical_point(event.pos))
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
                self.drag = None
                button = self.button_at(event.pos)
                if button is not None and button.key == self.pressed_key:
                    self.action_key = button.key
                    try:
                        button.action()
                    except Exception as e:
                        print_exception(exception=e, message=f'Panel button "{button.key}" failed')
                    finally:
                        self.action_key = None
                self.pressed_key = None
        return True

    def start_drag(self, point: tuple) -> None:
        """A finger down on a thread list of the Threads page: moving it scrolls the list (continue_drag)."""
        if self.tab != TAB_THREADS:
            return
        for title, (rect, limit) in self.thread_lists.items():
            if limit and rect.collidepoint(point):
                self.drag = (title, point[1], self.thread_scroll.get(title, 0))
                return

    def continue_drag(self, point: tuple) -> None:
        title, start_y, start = self.drag
        if self.screen.mode != APP or self.tab != TAB_THREADS or title not in self.thread_lists:
            self.drag = None
            return
        # the rows follow the finger: up shows the ones below
        self.thread_scroll[title] = max(0, min(self.thread_lists[title][1], start + start_y - point[1]))

    # ------------------------------------------------------------------ rotation

    def rotation_memory(self):
        """The file Rotate screen is remembered in, None when it is not (rotation_memory empty in the config)."""
        path = self.p['rotation_memory']
        return PROJECT_FOLDER / path if path else None

    def remembered_rotation(self) -> int:
        """The rotation Rotate screen left, the config's when it was never used. The file says which config value it
        turned, so a rotation changed in the config since then wins over it."""
        configured, path = self.p['rotation'], self.rotation_memory()
        if path is None:
            return configured
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
            turned = record['configured'] == configured and record['upside_down'] is True
        except FileNotFoundError:
            return configured
        except (OSError, ValueError, KeyError, TypeError) as e:
            print_exception(exception=e, message=f'The screen rotation could not be read from {path}')
            return configured
        return (configured + 180) % 360 if turned else configured

    def rotate_screen(self) -> None:
        """Turn the picture, and the touch with it, by 180 degrees. The logical surface keeps its size, so nothing
        else changes; the app's pages are presented whole at every frame."""
        self.rotation = (self.rotation + 180) % 360
        if self.verbose >= 1:
            print(f'Screen rotated to {self.rotation} degrees')
        path = self.rotation_memory()
        if path is None:
            return
        record = {'configured': self.p['rotation'], 'upside_down': self.rotation != self.p['rotation']}
        temporary = path.with_name(path.name + '.tmp')
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(record), encoding='utf-8')
            os.replace(temporary, path)  # whole or not at all
        except OSError as e:
            print_exception(exception=e, message=f'The screen rotation could not be kept in {path}')
            self.show_popup('Rotated, but only until the panel restarts', ui.YELLOW)

    # ------------------------------------------------------------------ layout

    @property
    def landscape(self) -> bool:
        return self.logical[0] > self.logical[1]

    def layout(self) -> dict:
        mm = self.geometry.mm
        width, height = self.logical
        margin, gap = mm(1.5), mm(1.2)
        if self.landscape:
            # three columns, all the screen's height: links, the Eyes and HUD buttons and the tabs on the left,
            # STOP on the right, the page in between
            side = mm(14)
            nav = pygame.Rect(margin, margin, side, height - 2 * margin)
            stop = pygame.Rect(width - margin - side, margin, side, height - 2 * margin)
            left = nav.right + gap
            content = pygame.Rect(left, margin, stop.left - gap - left, height - 2 * margin)
            return {'nav': nav, 'content': content, 'stop': stop, 'gap': gap}
        # portrait: links and battery, tabs, the page, the Eyes and HUD buttons and STOP across the bottom
        top = pygame.Rect(margin, margin, width - 2 * margin, mm(8))
        bottom = pygame.Rect(margin, height - margin - mm(14), width - 2 * margin, mm(14))
        displays = pygame.Rect(bottom.left, bottom.top, 2 * mm(13) + gap, bottom.height)
        stop = pygame.Rect(displays.right + gap, bottom.top, bottom.right - displays.right - gap, bottom.height)
        tabs = pygame.Rect(margin, top.bottom + gap, top.width, mm(9))
        content = pygame.Rect(margin, tabs.bottom + gap, top.width, stop.top - gap - tabs.bottom - gap)
        return {'top': top, 'tabs': tabs, 'content': content, 'stop': stop, 'displays': displays, 'gap': gap}

    def face_area(self):
        """The face's and the HUD's area: the whole screen (STOP is on the app's pages only)."""
        return pygame.Rect((0, 0), self.logical)

    # ------------------------------------------------------------------ drawing

    def draw(self) -> None:
        """Draw what the screen shows now. The face and the HUD draw a frame only when something changed, and
        rotate onto the display only the part that changed."""
        mode = self.screen.mode
        if mode == APP:
            self.draw_app()
        elif mode in screen_modes.IDLE_DISPLAYS and self.drafting():
            self.draw_draft_screen()
        elif mode == HUD:
            self.draw_hud_screen()
        elif mode == EYES or self.screen.display_on:  # asleep, the display still on: the eyes are closing
            self.draw_face()
        else:
            self.draw_dark()

    def present_full(self) -> None:
        image = ui.present(self.surface, self.rotation)
        if self.window_scale != 1:
            image = pygame.transform.smoothscale(image, self.window.get_size())
        self.window.blit(image, (0, 0))
        pygame.display.flip()

    def present_areas(self, rects: list) -> None:
        """Only these rectangles of the logical surface changed."""
        if self.window_scale != 1:
            self.present_full()  # PC development: a scaled window, simpler in one piece
            return
        changed = [ui.present_area(self.window, self.surface, rect, self.rotation) for rect in rects]
        pygame.display.update([rect for rect in changed if rect is not None])

    def stop_button(self, rect) -> ui.Button:
        connected = self.app_link.state() != status_link.STATE_DOWN
        return ui.Button('stop', rect, 'STOP', sublabel=None if connected else 'no main app',
                         action=lambda: self.send(self.app_link, panel.CMD_STOP), colour=ui.STOP_RED,
                         enabled=connected)

    def draw_buttons(self) -> None:
        radius = self.geometry.mm(1.2)
        now = time.monotonic()
        self.flash = {key: until for key, until in self.flash.items() if until > now}
        for button in self.buttons:
            if button.key in self.flash:
                button.colour = ui.GREEN
            if button.key == 'stop':
                font = self.big_font
            elif button.key.startswith('key_') and len(button.label) == 1:
                font = self.medium_font  # a character on the keyboard
            else:
                font = self.font
            button.draw(self.surface, font, self.small_font, button.key == self.pressed_key, radius)

    def draw_app(self) -> None:
        self.drawn_key = (APP,)
        self.surface.fill(ui.BACKGROUND)
        self.buttons = []
        areas = self.layout()
        whole = self.wifi.input is not None or self.wifi.qr_open
        if whole:
            # the keyboard or the QR code screen: everything but STOP
            if self.wifi.input is not None:
                self.draw_wifi_keyboard(self.whole_page_area(areas), areas['gap'])
            else:
                self.draw_wifi_qr(self.qr_areas(areas), areas['gap'])
        else:
            if self.landscape:
                self.draw_nav(areas['nav'], areas['gap'])
            else:
                self.draw_top_bar(areas['top'])
                self.draw_tabs(areas['tabs'], areas['gap'])
                self.add_display_buttons(areas['displays'], areas['gap'])
            page = {TAB_STATUS: self.draw_status, TAB_CONTROLS: self.draw_controls, TAB_THREADS: self.draw_threads,
                    TAB_SYSTEM: self.draw_system, TAB_WIFI: self.draw_wifi}[self.tab]
            page(areas['content'], areas['gap'])
        self.buttons.append(self.stop_button(areas['stop']))
        self.draw_buttons()
        if self.landscape and not whole:
            self.draw_link_alert(areas['content'])
        self.draw_popup(areas['content'], self.geometry.mm(1.2))
        self.present_full()

    # ------------------------------------------------------------------ face, HUD, sleep

    def screen_state(self) -> tuple:
        """What the face and the HUD show over themselves, a popup: when it changes, the whole screen is presented
        again (otherwise only the parts that changed)."""
        popup = self.popup[:2] if self.popup is not None and time.monotonic() <= self.popup[2] else None
        return (popup,)

    def face_texts(self):
        """(footer, alert): the robot's mode and battery, and what is wrong (a link down, threads in error)."""
        robot = get(self.app_link.status(), 'robot')
        words = ['MANTIS']
        if robot is not None:
            words.append(str(robot.get('mode') or '').replace('_', ' '))
            if robot.get('sub_mode'):
                words.append(str(robot['sub_mode']).replace('_', ' '))
        battery = self.battery_values()
        if battery is not None:
            words.append(f'{battery[0]:.1f} V {battery[1]}%')
        footer = ' · '.join(word for word in words if word)
        alert = self.link_alert()
        if alert is None and self.jetson_link.state() == status_link.STATE_DOWN:
            alert = 'Jetson main program down', ui.YELLOW
        if alert is None:
            errors = sum((get(link.status(), 'threads_summary') or {}).get('error', 0)
                         for link in (self.app_link, self.jetson_link))
            if errors:
                alert = f'{errors} thread error' + ('s' if errors > 1 else ''), ui.RED
        return footer, alert

    def alerts(self) -> dict:
        """{key: caption} of what is wrong now, for the eyes' surprise (MoodTracker.choose): a link or the Jetson
        main program down, each thread in error (a new one surprises them again)."""
        found = {}
        alert = self.link_alert()
        if alert is not None:
            found['link'] = alert[0].upper()
        if self.jetson_link.state() == status_link.STATE_DOWN:
            found['jetson_app'] = 'JETSON MAIN PROGRAM DOWN'
        for board, link in (('RDK X3', self.app_link), ('Jetson', self.jetson_link)):
            for row in get(link.status(), 'threads') or []:
                if row.get('state') == 'error':
                    found[(board, row.get('name'))] = f'{str(row.get("name")).upper()} ERROR'
        return found

    def face_eyes_colour(self):
        return ui.GREY if self.mood.name == 'offline' else self.eyes_colour

    def face_rects(self) -> dict:
        """Where the face's parts go (fixed for the screen, so worked out once)."""
        if self._face_rects is None:
            mm = self.geometry.mm
            area = self.face_area()
            inner = area.inflate(-2 * mm(2.5), -2 * mm(2))
            caption_band, footer_band, bars_band = mm(4), mm(5), mm(8)
            eyes = pygame.Rect(inner.left, inner.top + caption_band, inner.width,
                               inner.height - caption_band - footer_band - bars_band)
            bars = pygame.Rect(0, 0, inner.width * 6 // 10, bars_band - mm(2))
            bars.midtop = (inner.centerx, eyes.bottom + mm(1))
            self._face_rects = {'area': area, 'inner': inner, 'eyes': eyes, 'bars': bars,
                                'caption': pygame.Rect(inner.left, inner.top, inner.width // 2 + mm(1), caption_band),
                                'footer': pygame.Rect(inner.left, inner.bottom - footer_band, inner.width,
                                                      footer_band)}
        return self._face_rects

    def draw_face(self) -> None:
        """The eyes, the mood's caption, the voice bars and a footer. Only what changed is presented: most
        frames only the eyes, or just their pupils."""
        mm = self.geometry.mm
        now = time.monotonic()
        rects = self.face_rects()
        inner = rects['inner']
        colour = self.face_eyes_colour()
        footer, alert = self.face_texts()
        caption = self.mood.caption if self.mood.name != 'offline' else ''  # offline: the footer's alert says why
        whole = (EYES, self.screen_state(), colour)
        parts = {'caption': caption, 'footer': (footer, alert), 'bars': voice_bar_heights(self.mood, now),
                 'eyes': self.eyes.signature()}
        previous = self.drawn_key if isinstance(self.drawn_key, dict) and self.drawn_key.get('whole') == whole \
            else None
        if previous is not None and all(previous[name] == value for name, value in parts.items()):
            self.face_moving = False
            return
        self.face_moving = True

        surface = self.surface
        surface.fill(ui.FACE_BACKGROUND)
        drawn_eyes = draw_eyes(surface, rects['eyes'], self.eyes.drawn_look(), self.eyes.squash, colour,
                               ui.FACE_BACKGROUND, self.eye_sprites)
        if parts['bars']:
            bars_colour = ui.AMBER if self.mood.bars == 'listening' else self.eyes_colour
            draw_voice_bars(surface, rects['bars'], parts['bars'], bars_colour)
        if caption:
            ui.draw_text(surface, self.font, caption, colour, (inner.left, rects['caption'].centery),
                         max_width=rects['caption'].width)
        footer_y = rects['footer'].centery
        if alert is not None:
            right = ui.draw_text(surface, self.font, alert[0], alert[1], (inner.right, footer_y), 'right',
                                 inner.width // 2).left - mm(3)
        else:
            right = ui.draw_text(surface, self.small_font, 'tap for the panel', ui.FACE_DIM,
                                 (inner.right, footer_y), 'right').left - mm(3)
        ui.draw_text(surface, self.small_font, footer, ui.FACE_DIM, (inner.left, footer_y),
                     max_width=max(mm(5), right - inner.left))
        self.buttons = []
        self.draw_popup(rects['area'].inflate(-2 * mm(6), -2 * mm(6)), mm(1.2))
        if previous is None:
            self.present_full()
        else:
            dirty = []
            if previous['eyes'] != parts['eyes']:
                dirty += eyes_dirty(previous['drawn_eyes'], drawn_eyes, rects['eyes'])
            for name in ('bars', 'caption', 'footer'):
                if previous[name] != parts[name]:
                    dirty.append(rects[name])
            if dirty:
                self.present_areas(dirty)
        self.drawn_key = dict(parts, whole=whole, drawn_eyes=drawn_eyes)

    def hud_data(self) -> HudData:
        frame = self.frames.latest()
        if frame is None:
            self.frame_surface, self.frame_time = None, None
        elif frame[1] != self.frame_time:
            self.frame_surface, self.frame_time = frame[0].convert(), frame[1]
        rate = self.frames.frame_rate()
        if self.frame_surface is not None and rate is not None:
            note = f'{rate:.0f} FPS'
        else:
            note = self.frames.error or 'connecting'
        return HudData(robot=get(self.app_link.status(), 'robot'), system=self.sup_link.status(),
                       jetson=self.jetson.read(), voice=get(self.jetson_link.status(), 'voice'), mood=self.mood,
                       look=self.eyes.drawn_look(), squash=self.eyes.squash, battery=self.battery_values(),
                       frame=self.frame_surface, frame_note=note, alert=self.link_alert())

    def draw_hud_screen(self) -> None:
        """The HUD, drawn whole at every frame; presented whole only when the camera's image changed, otherwise
        only its parts that changed (the radar's sweep, the voice bars, a gauge)."""
        mm = self.geometry.mm
        now = time.monotonic()
        area = self.face_area()
        screen = (HUD, area, self.screen_state())
        self.surface.fill(ui.FACE_BACKGROUND)
        data = self.hud_data()
        parts = self.hud.draw(self.surface, area, data, now)
        self.buttons = []
        self.draw_popup(area.inflate(-2 * mm(6), -2 * mm(6)), mm(1.2))
        previous = self.drawn_key if isinstance(self.drawn_key, dict) and self.drawn_key.get('screen') == screen \
            else None
        if previous is None:
            self.present_full()
            self.face_moving = True
        elif previous['frame'] != self.frame_time:
            self.present_areas([area])
            self.face_moving = True
        else:
            dirty = [rect for name, (rect, content) in parts.items() if previous['parts'].get(name) != (rect, content)]
            if dirty:
                self.present_areas(dirty)
            self.face_moving = bool(dirty)
        self.drawn_key = {'screen': screen, 'frame': self.frame_time, 'parts': parts}

    # ------------------------------------------------------------------ drafting

    def drafting(self) -> bool:
        """The robot is in the autonomous mode's drafting sub-mode: the drafting screen replaces the eyes and HUD."""
        robot = get(self.app_link.status(), 'robot')
        return (isinstance(robot, dict) and robot.get('mode') == panel.MODE_AUTONOMOUS
                and robot.get('sub_mode') == panel.SUB_MODE_DRAFTING)

    def draw_draft_screen(self) -> None:
        """The mat as the drafting last saw it, and the strip: state, Look, the last look. Drawn again only when
        something in it changed; while the robot works, only its bar otherwise."""
        mm = self.geometry.mm
        area = self.face_area()
        rects = draft_screen.layout(area, mm)
        draft = get(self.jetson_link.status(), 'draft')
        robot = get(self.app_link.status(), 'robot') or {}
        links = {'jetson_up': self.jetson_link.state() != status_link.STATE_DOWN,
                 'command_link': robot.get('jetson_command_link')}
        state_text, state_colour, can_look = draft_screen.describe(draft, **links)
        working = draft_screen.working(draft, **links)
        line = draft_screen.summary(draft)
        pick = draft_screen.pick(draft)
        position = draft_screen.position(draft)
        note = draft_screen.note(draft)
        players = draft_screen.players(draft)
        new_label = self.arm_label(draft_screen.NEW_DRAFT_KEY, draft_screen.NEW_DRAFT_LABEL)
        undo_label = self.arm_label(draft_screen.UNDO_KEY, draft_screen.UNDO_LABEL)
        undoable = draft_screen.undoable(draft)
        spots = draft_screen.spots(draft)
        frame = self.draft_frames.latest()
        if frame is None:
            self.draft_surface, self.draft_frame_time = None, None
        elif frame[1] != self.draft_frame_time:
            self.draft_surface, self.draft_frame_time = frame[0].convert(), frame[1]
        now = time.monotonic()
        self.flash = {key: until for key, until in self.flash.items() if until > now}
        if self.popup is not None and now > self.popup[2]:
            self.popup = None
        key = ('draft', area.size, self.draft_frame_time, state_text, can_look, working, line, pick, position, note,
               players, new_label, undo_label, undoable, tuple(spots), self.draft_names,
               self.pressed_key, tuple(sorted(self.flash)), self.popup, self.screen_state())
        if key == self.drawn_key:
            if self.work_bar is not None and self.popup is None:  # a popup may lie over it
                self.draw_work_bar(now)
                self.present_areas([self.work_bar])
            return

        surface = self.surface
        surface.fill(ui.FACE_BACKGROUND)
        mat = rects['mat']
        picture = mat
        if self.draft_surface is not None:
            picture = self.draft_surface.get_rect(center=mat.center)
            surface.blit(self.draft_surface, picture)
        else:
            ui.draw_text(surface, self.font, 'the camera shows here in a moment', ui.FACE_DIM, mat.center,
                         'centre', mat.width - 2 * mm(3))
        if spots and self.draft_surface is not None:
            if self.draft_names:
                self.draw_card_names(picture, spots)
            else:
                self.draw_on_picture([draft_screen.NAMES_HINT], ui.FACE_DIM,
                                     (picture.left + mm(2), picture.bottom - mm(2)), 'bottom left')
        strip = rects['strip'].inflate(-2 * mm(1.5), -2 * mm(2))
        y = strip.top + mm(3)
        # the strip is a fifth of the screen in landscape: the big font only where the title fits whole
        # the X at the title's right opens the app, as a tap on the picture did before it toggled the names; on the
        # picture's corner it would hide a card, being more than the corner marker's white patch there
        close = pygame.Rect(strip.right - mm(6), strip.top, mm(6), mm(6))
        title_room = close.left - mm(0.5) - strip.left
        title_font = self.big_font if self.big_font.size('DRAFTING')[0] <= title_room else self.font
        ui.draw_text(surface, title_font, 'DRAFTING', ui.FACE_TEXT, (strip.left, y), max_width=title_room)
        y += mm(6)
        # while parking the state is an instruction, the longest of them four lines in the landscape strip
        for text in ui.wrap_text(self.font, state_text, strip.width, max_lines=4):
            ui.draw_text(surface, self.font, text, state_colour, (strip.left, y), max_width=strip.width)
            y += self.font.get_linesize()
        # LOOK the largest target on the screen still, but short enough to leave the pick room
        look = pygame.Rect(strip.left, y + mm(2), strip.width, mm(13))
        # at the strip's foot, away from LOOK: NEW DRAFT empties the robot's pool, and UNDO, once there is a look to
        # take back (mtg_cube_draft PLAN 3.4), takes it back; each loses state, so a second tap confirms it, as on
        # the System page. Side by side where both labels fit, armed or not (the portrait strip); stacked in the
        # landscape one, NEW DRAFT the lower, furthest from LOOK. Before the first look there is no UNDO, and the
        # players' - and + have its room.
        new_draft = pygame.Rect(strip.left, strip.bottom - mm(8), strip.width, mm(8))
        undo = None
        if undoable:
            label_room = max(self.small_font.size(label)[0] for label in (draft_screen.NEW_DRAFT_LABEL, 'Tap again'))
            half = (strip.width - mm(1)) // 2
            if half >= label_room + 2 * mm(1.2):
                undo = pygame.Rect(strip.left, new_draft.top, half, new_draft.height)
                new_draft.width, new_draft.left = half, strip.right - half
            else:
                # a little lower than alone, for the pick's room above: 6 mm is still an easy target at the edge
                new_draft = pygame.Rect(strip.left, strip.bottom - mm(6), strip.width, mm(6))
                undo = pygame.Rect(strip.left, new_draft.top - mm(1) - mm(6), strip.width, mm(6))
        foot = undo.top if undo is not None else new_draft.top  # the text above stops short of it

        def ask_new_draft():
            if self.confirmed(draft_screen.NEW_DRAFT_KEY):
                self.send(self.app_link, panel.CMD_DRAFT_NEW)

        def ask_undo():
            if self.confirmed(draft_screen.UNDO_KEY):
                self.send(self.app_link, panel.CMD_DRAFT_UNDO)

        armed = new_label != draft_screen.NEW_DRAFT_LABEL
        undo_armed = undo_label != draft_screen.UNDO_LABEL
        self.buttons = [ui.Button(draft_screen.LOOK_KEY, look, 'LOOK', colour=ui.BLUE, enabled=can_look,
                                  action=lambda: self.send(self.app_link, panel.CMD_DRAFT_LOOK)),
                        ui.Button(draft_screen.NEW_DRAFT_KEY, new_draft, new_label, enabled=can_look,
                                  colour=ui.RED if armed else ui.PANEL, action=ask_new_draft)]
        if undo is not None:
            self.buttons.append(ui.Button(draft_screen.UNDO_KEY, undo, undo_label, enabled=can_look,
                                          colour=ui.RED if undo_armed else ui.PANEL, action=ask_undo))
        y = look.bottom + mm(4)
        if players is not None:
            # until the first look: which pack is due back follows from it (mtg_cube_draft PLAN 3.3)
            ui.draw_text(surface, self.small_font, 'Players at the table', ui.FACE_DIM, (strip.left, y),
                         max_width=strip.width)
            y += self.small_font.get_linesize() // 2 + mm(1)
            side = min(mm(10), strip.width // 3)
            row = pygame.Rect(strip.left, y, strip.width, mm(7))
            fewer = pygame.Rect(row.left, row.top, side, row.height)
            more = pygame.Rect(row.right - side, row.top, side, row.height)
            # the one that can go no further, grey: '-' with the robot alone, '+' at the most the draft takes
            limit = {'1': fewer, str(draft_screen.MAX_PLAYERS): more}.get(players)
            self.buttons += [
                ui.Button(draft_screen.FEWER_PLAYERS_KEY, fewer, '-', enabled=can_look and limit is not fewer,
                          action=lambda: self.send(self.app_link, panel.CMD_DRAFT_FEWER_PLAYERS)),
                ui.Button(draft_screen.MORE_PLAYERS_KEY, more, '+', enabled=can_look and limit is not more,
                          action=lambda: self.send(self.app_link, panel.CMD_DRAFT_MORE_PLAYERS))]
            ui.draw_text(surface, self.medium_font, players, ui.FACE_TEXT, row.center, 'centre', row.width - 2 * side)
            y = row.bottom + mm(2)
        self.buttons.append(ui.Button(draft_screen.CLOSE_KEY, close, 'X',
                                      action=lambda: self.screen.open_app(time.monotonic())))
        self.draw_buttons()
        # along the foot of LOOK, grey meanwhile: where one looks for whether it can be tapped, under its label
        self.work_bar = pygame.Rect(look.left + mm(1.5), look.bottom - mm(3), look.width - 2 * mm(1.5),
                                    mm(1.5)) if working else None
        if working:
            self.draw_work_bar(now)
        if spots and self.draft_surface is not None:
            # the picture itself, not drawn: listed after the X, which takes a tap on its corner first
            self.buttons.append(ui.Button(draft_screen.NAMES_KEY, picture, '', action=self.toggle_card_names))
        if position is not None:
            # the pick below belongs to this pack: the table checks the robot is where the draft is
            ui.draw_text(surface, self.font, position, ui.FACE_TEXT, (strip.left, y), max_width=strip.width)
            y += self.font.get_linesize() + mm(1)
        if pick is not None:
            text, colour, large = pick
            small = self.small_font.get_linesize()

            def fitting(font, most, under):
                """(font, lines of it that fit above the foot, at most most) with under lines of the note below."""
                height = font.get_linesize()
                room = foot - mm(1) - (y - small // 2)  # y is the middle of a small line where the text starts
                if under:
                    room -= height // 2 - small // 2 + mm(2) + under * small  # the gap after the text, as below
                return font, min(most, room // height)

            noted = len(ui.wrap_text(self.small_font, note, strip.width, max_lines=2)) if note else 0
            # the name as large as the strip holds it whole, above the note (the big font is about ten letters a
            # line in landscape; the small one for the longest names); a doubt runs to a few sentences, in the
            # small type if the usual one cannot hold it whole, and before the note if both cannot: the notice
            # said says what to do too
            if large:
                choices = [fitting(font, most, noted) for font, most in
                           ((self.big_font, 3), (self.medium_font, 3), (self.font, 4), (self.small_font, 4))]
            else:
                choices = [fitting(font, 99, noted) for font in (self.font, self.small_font)]
                if note and not draft_screen.holds_whole(choices, text, strip.width):
                    note = None
                    choices = [fitting(font, 99, 0) for font in (self.font, self.small_font)]
            # a font with no line left out; none left, one line of the smallest, cut
            choices = [choice for choice in choices if choice[1] >= 1] or [(self.small_font, 1)]
            font, lines = draft_screen.wrap_in_largest(choices, text, strip.width)
            y += font.get_linesize() // 2 - self.small_font.get_linesize() // 2  # draw_text's y is a line's middle
            for text_line in lines:
                ui.draw_text(surface, font, text_line, colour, (strip.left, y), max_width=strip.width)
                y += font.get_linesize()
            y += mm(2)
        if note is not None and y + self.small_font.get_linesize() // 2 <= foot - mm(1):
            for text in ui.wrap_text(self.small_font, note, strip.width, max_lines=2):
                ui.draw_text(surface, self.small_font, text, ui.FACE_DIM, (strip.left, y), max_width=strip.width)
                y += self.small_font.get_linesize()
            y += mm(1)
        if line and y + self.small_font.get_linesize() <= foot - mm(1):
            for text in draft_screen.wrap_parts(self.small_font, line.split(' · '), strip.width, max_lines=2):
                ui.draw_text(surface, self.small_font, text, ui.FACE_DIM, (strip.left, y), max_width=strip.width)
                y += self.small_font.get_linesize()
        self.draw_popup(area.inflate(-2 * mm(6), -2 * mm(6)), mm(1.2))
        self.present_full()
        self.drawn_key = key

    def draw_work_bar(self, now: float) -> None:
        radius = self.work_bar.height // 2
        pygame.draw.rect(self.surface, ui.PANEL, self.work_bar, border_radius=radius)
        pygame.draw.rect(self.surface, ui.YELLOW, draft_screen.work_bar_lit(self.work_bar, now), border_radius=radius)

    def toggle_card_names(self) -> None:
        self.draft_names = not self.draft_names

    def draw_card_names(self, picture, spots) -> None:
        """Each card's name on it in the drafting picture (draft_screen.spots), in the colour of its outline, on a
        dark band so it reads over the artwork: up to three lines a little wider than the card, into the gap
        between two, in the small font, or the tiny one where a word does not fit (the portrait picture's cards)."""
        for text, colour, x, y, width in spots:
            room = max(self.geometry.mm(6), round(1.1 * width * picture.width))
            font, lines = draft_screen.wrap_in_largest([(self.small_font, 3), (self.tiny_font, 3)], text, room)
            self.draw_on_picture(lines, colour, (picture.left + x * picture.width, picture.top + y * picture.height),
                                 'centre', font=font)

    def draw_on_picture(self, lines, colour, point, anchor: str, font=None) -> None:
        """Lines of font (the small one by default) on a dark, partly see-through band: centred on point, or with
        the band's bottom left corner there."""
        mm = self.geometry.mm
        font = font or self.small_font
        line_height = font.get_linesize()
        width = max(font.size(line)[0] for line in lines) + 2 * mm(0.6)
        height = line_height * len(lines) + mm(0.4)
        band = pygame.Rect(0, 0, width, height)
        if anchor == 'centre':
            band.center = (round(point[0]), round(point[1]))
        else:
            band.bottomleft = (round(point[0]), round(point[1]))
        shade = pygame.Surface(band.size, pygame.SRCALPHA)
        shade.fill((0, 0, 0, 170))
        self.surface.blit(shade, band.topleft)
        y = band.top + mm(0.2) + line_height // 2
        for line in lines:
            ui.draw_text(self.surface, font, line, colour, (band.centerx, y), 'centre', band.width)
            y += line_height

    def draw_dark(self) -> None:
        """Asleep with the display off: one black frame, then nothing until it wakes up."""
        self.buttons = []
        if self.drawn_key == (SLEEP,):
            return
        self.surface.fill((0, 0, 0))
        self.present_full()
        self.drawn_key = (SLEEP,)

    # ------------------------------------------------------------------ screen modes

    def update_screen(self) -> None:
        """Robot activity, the timers of the screen modes, the display's power, the mood and the eyes."""
        now = time.monotonic()
        robot = get(self.app_link.status(), 'robot')
        voice = get(self.jetson_link.status(), 'voice')
        if robot is not None:
            since_command = robot.get('seconds_since_command')
            if isinstance(since_command, (int, float)):
                self.screen.note_activity(now - since_command)
            vision = robot.get('vision') or {}
            if robot.get('moving') or (vision.get('num_targets') and (vision.get('age') or 0) <= TRACKING_MAX_AGE):
                self.screen.note_activity(now)
            if robot.get('mode') == panel.MODE_AUTONOMOUS:
                self.screen.note_activity(now)  # awake for as long as the robot drives itself, or drafts
            drafting = self.drafting()
            if drafting and self.was_drafting is False and self.screen.mode == APP:
                # entered from the Controls page: what to do next, the parking, is on the drafting screen
                self.show_display(self.screen.idle_display)
            self.was_drafting = drafting
        if isinstance(voice, dict) and voice.get('state') not in (None, 'idle'):
            self.screen.note_activity(now)
        if self.mood.bars == 'speaking':
            self.screen.note_activity(now)
        # typing a password, holding a phone up to the camera or waiting for a join: the app stays longer
        hold = self.wifi.input is not None or self.wifi.qr_open or self.wifi.joining()
        for change in self.screen.update(now, app_timeout=self.p['wifi_app_timeout'] if hold else None):
            self.set_display_power(change == screen_modes.DISPLAY_ON)
        if self.screen.mode != APP and (self.wifi.input is not None or self.wifi.qr_open):
            # left alone even so: what was typed goes
            self.wifi.close_input()
            self.wifi.close_qr()
        qr = self.screen.mode == APP and self.wifi.qr_open
        self.qr_frames.set_wanted(qr, size=self.qr_areas()['picture'].size)
        self.qr.set_active(qr)
        drafting = self.screen.mode in screen_modes.IDLE_DISPLAYS and self.drafting()
        self.frames.set_wanted(self.screen.mode == HUD and not drafting, size=self.face_area().size)
        self.draft_frames.set_wanted(drafting, size=draft_screen.layout(self.face_area(), self.geometry.mm)['mat'].size)

        battery = self.battery_values()
        if self.app_link.state() == status_link.STATE_DOWN and self.sup_link.state() == status_link.STATE_DOWN:
            offline_text = 'RDK X3 UNREACHABLE'
        else:
            offline_text = 'MAIN APP DOWN'
        self.mood = self.moods.choose(now, robot, voice, battery_percent=battery[1] if battery else None,
                                      idle_for=self.screen.idle_for(now), sleepy_after=self.p['sleepy_after'] or None,
                                      shutting_down=self.shutting_down, offline_text=offline_text,
                                      alerts=self.alerts())
        if self.screen.mode == SLEEP:
            self.mood = Mood('asleep')
        self.eyes.update(now, self.mood.name, self.mood.gaze, self.mood.level)

    def set_display_power(self, on: bool) -> None:
        """Switch the display off (asleep) or on again, with the configured commands (X's DPMS on the Jetson). A
        touch also switches it on by itself (X does it), and the panel wakes up with it."""
        commands = self.p['display_on_commands' if on else 'display_off_commands'] or []
        if self.verbose >= 1:
            print(f'Display {"on" if on else "off"}')
        for command in commands:
            try:
                subprocess.run(command, check=True, timeout=5, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except Exception as e:
                if not self.display_error_reported:
                    print_exception(exception=e, message=f'Display power command {command} failed')
                    self.display_error_reported = True
                return

    def draw_pill(self, x: int, centre_y: int, text: str, state: str, width: int = None) -> int:
        mm = self.geometry.mm
        colour = {status_link.STATE_OK: ui.GREEN, status_link.STATE_STALE: ui.YELLOW}.get(state, ui.RED)
        width = width or self.small_font.size(text)[0] + mm(3)
        rect = pygame.Rect(x, centre_y - mm(2.5), width, mm(5))
        pygame.draw.rect(self.surface, colour, rect, border_radius=mm(2.5))
        ui.draw_text(self.surface, self.small_font, text, ui.TEXT, rect.center, 'centre')
        return rect.right + mm(1.5)

    def link_alert(self):
        """(text, colour) explaining red link pills, or None."""
        app_state, sup_state = self.app_link.state(), self.sup_link.state()
        if app_state == status_link.STATE_DOWN and sup_state == status_link.STATE_DOWN:
            return 'RDK X3 unreachable', ui.RED
        if app_state != status_link.STATE_OK and sup_state == status_link.STATE_OK:
            return 'main app down', ui.YELLOW
        return None

    def battery_values(self):
        """(voltage, percentage) of the RDK X3 battery, None if unknown. Both come from the RDK X3, smoothed, the
        percentage from a LiPo discharge curve (robot_link/battery.py)."""
        robot = get(self.app_link.status(), 'robot')
        voltage, percent = get(robot, 'battery_voltage'), get(robot, 'battery_percent')
        if voltage is None or percent is None:
            return None
        return voltage, percent

    def battery(self):
        """(text, colour) of the battery voltage and percentage."""
        values = self.battery_values()
        if values is None:
            return f'{UNKNOWN} V', ui.TEXT_DIM
        voltage, percent = values
        colour = ui.RED if percent < 20 else ui.YELLOW if percent < 40 else ui.TEXT
        return f'{voltage:.1f} V  {percent}%', colour

    def draw_top_bar(self, area) -> None:
        x = self.draw_pill(area.left, area.centery, 'APP', self.app_link.state())
        x = self.draw_pill(x, area.centery, 'RDK X3', self.sup_link.state())
        alert = self.link_alert()
        if alert:
            ui.draw_text(self.surface, self.small_font, alert[0], alert[1], (x, area.centery))
        text, colour = self.battery()
        ui.draw_text(self.surface, self.font, text, colour, (area.right, area.centery), 'right')

    def draw_nav(self, area, gap) -> None:
        """Landscape left column: the two link pills, the Eyes and HUD buttons, then the tabs one under the other
        (the battery is on the Status page)."""
        mm = self.geometry.mm
        y = area.top
        for text, link in (('APP', self.app_link), ('RDK X3', self.sup_link)):
            self.draw_pill(area.left, y + mm(2.5), text, link.state(), width=area.width)
            y += mm(5) + gap
        self.add_display_buttons(pygame.Rect(area.left, y, area.width, mm(9)), gap)
        y += mm(9) + gap
        self.draw_tabs(pygame.Rect(area.left, y, area.width, area.bottom - y), gap, vertical=True)

    def add_display_buttons(self, area, gap) -> None:
        """The Eyes and HUD buttons: the face or the HUD becomes what the screen shows when idle, at once. Plain
        buttons, not toggles: in the app neither is showing, a highlight would look stuck."""
        cells = ui.grid(area, 2, 1, gap)
        for key, display, icon, rect in (('show_eyes', EYES, self.draw_eyes_icon, cells[0]),
                                         ('show_hud', HUD, self.draw_hud_icon, cells[1])):
            self.buttons.append(ui.Button(key, rect, display, action=lambda d=display: self.show_display(d),
                                          icon=icon))

    def show_display(self, display: str) -> None:
        self.screen.show(display, time.monotonic())
        self.confirm_key = None

    def draw_eyes_icon(self, surface, rect, background) -> None:
        mm = self.geometry.mm
        draw_eyes(surface, rect.inflate(-mm(1), -mm(1)), self.eyes.drawn_look(), self.eyes.squash,
                  self.eyes_colour, background, self.eye_sprites, glow=False)

    def draw_hud_icon(self, surface, rect, background) -> None:
        """A reticle on a horizon line."""
        mm = self.geometry.mm
        centre = rect.center
        radius = min(rect.width, rect.height) * 0.26
        width = max(2, mm(0.25))
        pygame.draw.circle(surface, self.eyes_colour, centre, radius, width)
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
            start = (centre[0] + dx * radius * 0.55, centre[1] + dy * radius * 0.55)
            end = (centre[0] + dx * radius * 1.45, centre[1] + dy * radius * 1.45)
            pygame.draw.line(surface, self.eyes_colour, start, end, width)
        pygame.draw.circle(surface, self.eyes_colour, centre, max(2, mm(0.35)))

    def draw_tabs(self, area, gap, vertical: bool = False) -> None:
        cells = ui.grid(area, 1, len(TABS), gap) if vertical else ui.grid(area, len(TABS), 1, gap)
        for tab, rect in zip(TABS, cells):
            colour = ui.BLUE if tab == self.tab else ui.PANEL
            self.buttons.append(ui.Button('tab_' + tab, rect, tab, action=lambda t=tab: self.select_tab(t),
                                          colour=colour))

    def select_tab(self, tab: str) -> None:
        self.tab = tab
        self.confirm_key = None
        if tab == TAB_THREADS:
            self.thread_scroll = {}  # opens at the top, where the problems are
        if tab == TAB_SYSTEM:
            self.log_requested_at = None  # fetched again at once
        if tab == TAB_WIFI:
            self.open_wifi_page()

    def refresh_log_if_due(self) -> None:
        """The RDK X3 main app log of the System page: fetched when the page opens, then every log_refresh_interval
        seconds while it is shown. Not while the supervisor is unreachable, which the page already says."""
        if self.screen.mode != APP or self.tab != TAB_SYSTEM or self.sup_link.state() == status_link.STATE_DOWN:
            return
        now = time.monotonic()
        if self.log_requested_at is not None and now - self.log_requested_at < self.p['log_refresh_interval']:
            return
        self.log_requested_at = now
        self.send(self.sup_link, panel.SUP_CMD_GET_LOG, {'lines': self.p['log_lines']})

    def draw_link_alert(self, area) -> None:
        """Landscape has no top bar: why the link pills are red goes in a strip over the bottom of the page. It
        hides only values and buttons that are unknown or disabled anyway while a link is down; the pages with
        something else there stay above it (above_link_alert)."""
        alert = self.link_alert()
        if alert is None:
            return
        mm = self.geometry.mm
        strip = pygame.Rect(area.left, area.bottom - mm(6), area.width, mm(6))
        pygame.draw.rect(self.surface, ui.BACKGROUND, strip)
        ui.draw_text(self.surface, self.font, alert[0], alert[1], (strip.left, strip.centery), max_width=strip.width)

    def above_link_alert(self, area, gap):
        """The page's area without the link alert's strip (draw_link_alert), while there is one."""
        if not self.landscape or self.link_alert() is None:
            return area
        return pygame.Rect(area.left, area.top, area.width, area.height - self.geometry.mm(6) - gap)

    def draw_popup(self, area, radius: int) -> None:
        """A failure or a notice, over the middle of the page (never over STOP), for popup_duration seconds.
        Tapping it closes it, and the tap does not reach the button under it."""
        if self.popup is not None and time.monotonic() > self.popup[2]:
            self.popup = None
        if self.popup is None:
            return
        mm = self.geometry.mm
        text, colour, _ = self.popup
        padding = mm(3)
        width = area.width - 2 * mm(6)
        lines = ui.wrap_text(self.font, text, width - 2 * padding, max_lines=3)
        line_height = self.font.get_linesize()
        rect = pygame.Rect(0, 0, width, len(lines) * line_height + 2 * padding)
        rect.center = area.center
        pygame.draw.rect(self.surface, ui.PANEL, rect, border_radius=radius)
        pygame.draw.rect(self.surface, colour, rect, width=max(2, mm(0.6)), border_radius=radius)
        for index, line in enumerate(lines):
            ui.draw_text(self.surface, self.font, line, ui.TEXT,
                         (rect.centerx, rect.top + padding + line_height * index + line_height // 2), 'centre')
        # first in the list, so it takes the tap; not drawn as a button
        self.buttons.insert(0, ui.Button('popup', rect, '', action=self.close_popup))

    def close_popup(self) -> None:
        self.popup = None

    def draw_value(self, text, colour, position: tuple, max_width: int, align: str = 'left') -> None:
        """A value in the normal font, or in the small one when it does not fit, cut only as a last resort."""
        font = self.font if self.font.size(str(text))[0] <= max_width else self.small_font
        ui.draw_text(self.surface, font, text, colour, position, align, max_width)

    def draw_row_columns(self, area, columns: list, row_height: int, column_gap: int) -> None:
        """Draw label / value rows in the given columns. A row is ('header', text), ('spacer',) or
        (label, value[, colour]); a value given as a list of lines takes one row per line. Each column gets the
        width its labels and values need; when they do not all fit, the values shrink (small font, then cut).
        Rows below the area are not drawn."""
        mm = self.geometry.mm

        def lines(value):
            return [str(line) for line in value] if isinstance(value, (list, tuple)) else [str(value)]

        label_widths, natural = [], []
        for rows in columns:
            pairs = [row for row in rows if len(row) > 1 and row[0] != 'header']
            headers = [self.font.size(row[1])[0] for row in rows if row[0] == 'header']
            label_width = max([self.small_font.size(row[0])[0] for row in pairs] or [0]) + mm(1.5)
            value_width = max([self.font.size(line)[0] for row in pairs for line in lines(row[1])] or [0])
            label_widths.append(label_width)
            natural.append(max([label_width + value_width] + headers))
        available = area.width - column_gap * (len(columns) - 1)
        total = sum(natural)
        if total <= available:
            widths = [width + (available - total) // len(columns) for width in natural]
        else:
            widths = [width * available // total for width in natural]
        per_column = max(1, area.height // row_height)
        x = area.left
        for rows, width, label_width in zip(columns, widths, label_widths):
            line = 0
            for row in rows:
                row_lines = lines(row[1]) if len(row) > 1 and row[0] != 'header' else [None]
                if line + len(row_lines) > per_column:
                    break
                y = area.top + line * row_height + row_height // 2
                line += len(row_lines)
                if row[0] == 'spacer':
                    continue
                if row[0] == 'header':
                    ui.draw_text(self.surface, self.font, row[1], ui.BLUE, (x, y), max_width=width)
                    continue
                colour = row[2] if len(row) > 2 else ui.TEXT
                ui.draw_text(self.surface, self.small_font, row[0], ui.TEXT_DIM, (x, y),
                             max_width=label_width - mm(1))
                for index, text in enumerate(row_lines):
                    self.draw_value(text, colour, (x + label_width, y + index * row_height), width - label_width)
            x += width + column_gap

    # ------------------------------------------------------------------ pages

    def draw_status(self, area, gap) -> None:
        status = self.app_link.status()
        system = self.sup_link.status()
        robot = get(status, 'robot')

        def value(*keys):
            found = get(robot, *keys)
            return UNKNOWN if found is None else found

        def percent(number):
            return UNKNOWN if number is None else f'{number:.0f}%'

        def celsius(number):
            return UNKNOWN if number is None else f'{number:.0f}°C'

        sub_mode = get(robot, 'sub_mode')
        voice = get(robot, 'voice_session_active')
        headlight = on_off(get(robot, 'headlight_on')) if robot else UNKNOWN
        voice_text = UNKNOWN if voice is None else (
            'talking ({})'.format(get(robot, 'voice_session_source')) if voice else 'idle')
        jetson_link = on_off(get(robot, 'jetson_command_link'))

        rdk_x3 = [
            ('header', 'RDK X3'),
            ('CPU / RAM / temp', f'{percent(get(system, "cpu_percent"))} / {percent(get(system, "ram", "percent"))}'
                                 f' / {celsius(get(system, "temperature_c"))}'),
            ('Disk / uptime', f'{percent(get(system, "disk", "percent"))} / {duration(get(system, "uptime"))}'),
        ]
        jetson = self.jetson.read()
        rdk_x3_errors = disk_errors_text(get(system, 'disk_errors'))
        jetson_errors = disk_errors_text(jetson.get('disk_errors'))
        if self.landscape:
            rdk_x3.append(('Disk errors',) + rdk_x3_errors)
        for interface, address in sorted((get(system, 'ips') or {}).items()):
            rdk_x3.append((interface, address))
        tailscale = get(system, 'tailscale')
        # IPv4 only: the IPv6 address is long enough to squeeze the robot's column, and rarely needed
        ipv4 = [str(address) for address in (get(tailscale, 'ips') or []) if ':' not in str(address)]
        rdk_x3.append(('Tailscale', UNKNOWN if not tailscale else ', '.join([str(tailscale.get('state'))] + ipv4)))
        main_app = get(system, 'main_app')
        if main_app:
            restarts = main_app.get('restarts')
            text = f'{main_app.get("state")}' + ('' if restarts is None else f', {restarts} restarts')
            colour = ui.GREEN if main_app.get('state') == 'active' else ui.RED
            rdk_x3.append(('Main app', text, colour))
        else:
            rdk_x3.append(('Main app', UNKNOWN))
        jetson_rows = [
            ('header', 'Jetson'),
            ('CPU / RAM / temp', f'{percent(jetson.get("cpu_percent"))} / {percent(jetson.get("ram_percent"))}'
                                 f' / {celsius(jetson.get("temperature_c"))}'),
            ('Disk errors',) + jetson_errors,
        ]
        if not self.landscape:
            # the portrait page is full: no Jetson header, and one row for both error counts
            both = f'{rdk_x3_errors[0]} / {jetson_errors[0]}'
            colour = ui.RED if ui.RED in (rdk_x3_errors[1], jetson_errors[1]) else (
                ui.GREEN if rdk_x3_errors[1] == jetson_errors[1] == ui.GREEN else ui.TEXT)
            jetson_rows = [('Jetson CPU / RAM / temp', jetson_rows[1][1]), ('Disk errors X3 / Jetson', both, colour)]

        if self.landscape:
            # two columns: the robot on the left, one value per row; the two computers on the right
            robot_rows = [
                ('header', 'Robot'),
                ('Battery',) + self.battery(),
                ('Mode', value('mode')),
                ('Sub-mode', value('sub_mode')),
                ('Target', value('target')),
                ('Speed', value('speed_coefficient')),
                # on two lines, so the long model name does not make the whole column wide
                ('Model', ui.split_in_two(self.font, model_name(get(robot, 'vision_model')))),
                ('ROS2 / VR', on_off(get(robot, 'ros2_vr'))),
                ('Lidar', on_off(get(robot, 'lidar_listener'))),
                ('Hotspot', on_off(get(robot, 'hotspot'))),
                ('Headlight', headlight),
                ('Voice', voice_text),
                ('Controllers', value('connected_controllers')),
            ]
            columns = [robot_rows, rdk_x3 + jetson_rows + [('Link', jetson_link)]]
        else:
            # related values share a row, so the whole page fits the portrait screen without scrolling
            robot_rows = [
                ('header', 'Robot'),
                ('Mode', f'{value("mode")}' + (f' / {sub_mode}' if sub_mode else '')),
                ('Target / speed', f'{value("target")} / {value("speed_coefficient")}'),
                ('Vision model', model_name(get(robot, 'vision_model'))),
                ('ROS2 / lidar / hotspot', ' / '.join(on_off(get(robot, key))
                                                      for key in ('ros2_vr', 'lidar_listener', 'hotspot'))),
                ('Headlight / voice', f'{headlight} / {voice_text}'),
                ('Controllers / Jetson', f'{value("connected_controllers")} / {jetson_link}'),
            ]
            columns = [robot_rows + rdk_x3 + jetson_rows]
        self.draw_row_columns(area, columns, self.geometry.mm(self.p['row_mm']), gap * 3)

    def draw_controls(self, area, gap) -> None:
        area = self.above_link_alert(area, gap)  # Rotate screen works with the RDK X3 unreachable too
        robot = get(self.app_link.status(), 'robot')
        connected = self.app_link.state() != status_link.STATE_DOWN

        def command(name):
            return (lambda: self.send(self.app_link, name)) if connected else None

        def toggle_colour(state):
            return ui.BLUE if state in ('active', True) else ui.YELLOW if state == 'processing' else ui.PANEL

        def text(*keys):
            found = get(robot, *keys)
            return UNKNOWN if found is None else str(found)

        # (key, label, value, command, colour): no command, a value between its two buttons; a function in its place,
        # something the panel does by itself, robot connected or not
        rows = [
            [('mode', 'Mode >', text('mode'), panel.CMD_NEXT_MODE, ui.PANEL),
             ('sub_mode', 'Sub-mode >', text('sub_mode'), panel.CMD_NEXT_SUB_MODE, ui.PANEL),
             ('headlight', 'Headlight', on_off(get(robot, 'headlight_on')), panel.CMD_TOGGLE_HEADLIGHT,
              toggle_colour(get(robot, 'headlight_on')))],
            [('target_prev', '<', None, panel.CMD_PREVIOUS_TARGET, ui.PANEL),
             ('target', 'Target', text('target'), None, ui.BACKGROUND),
             ('target_next', '>', None, panel.CMD_NEXT_TARGET, ui.PANEL)],
            [('model_prev', '<', None, panel.CMD_PREVIOUS_VISION_MODEL, ui.PANEL),
             ('model', 'Vision model', model_name(get(robot, 'vision_model')), None, ui.BACKGROUND),
             ('model_next', '>', None, panel.CMD_NEXT_VISION_MODEL, ui.PANEL)],
            [('speed_down', '-', None, panel.CMD_SPEED_DOWN, ui.PANEL),
             ('speed', 'Speed', text('speed_coefficient'), None, ui.BACKGROUND),
             ('speed_up', '+', None, panel.CMD_SPEED_UP, ui.PANEL)],
            [('lidar', 'Lidar', on_off(get(robot, 'lidar_listener')), panel.CMD_TOGGLE_LIDAR,
              toggle_colour(get(robot, 'lidar_listener'))),
             ('hotspot', 'Hotspot', on_off(get(robot, 'hotspot')), panel.CMD_TOGGLE_HOTSPOT,
              toggle_colour(get(robot, 'hotspot'))),
             ('ros2', 'ROS2 / VR', on_off(get(robot, 'ros2_vr')), panel.CMD_TOGGLE_ROS2,
              toggle_colour(get(robot, 'ros2_vr')))],
            [('light_effect', 'Light effect', text('internal_light_effect'), panel.CMD_NEXT_LIGHT_EFFECT, ui.PANEL),
             ('rotate_screen', 'Rotate screen', '180°', self.rotate_screen, ui.PANEL)],
        ]
        mm = self.geometry.mm

        def place(cell, rect):
            key, label, sublabel, name, colour = cell
            if name is not None:
                self.buttons.append(ui.Button(key, rect, label, action=name if callable(name) else command(name),
                                              colour=colour, sublabel=sublabel))
                return
            # a value cell between its two buttons; a long value goes small, then on two lines
            ui.draw_text(self.surface, self.small_font, label, ui.TEXT_DIM,
                         (rect.centerx, rect.top + rect.height * 0.3), 'centre', rect.width)
            if self.small_font.size(sublabel)[0] <= rect.width:
                self.draw_value(sublabel, ui.TEXT, (rect.centerx, rect.top + rect.height * 0.65), rect.width,
                                'centre')
                return
            line_height = self.small_font.get_linesize()
            for index, line in enumerate(ui.wrap_text(self.small_font, sublabel, rect.width)):
                ui.draw_text(self.surface, self.small_font, line, ui.TEXT,
                             (rect.centerx, rect.top + rect.height * 0.55 + index * line_height), 'centre')

        if not self.landscape:
            cells = ui.grid(pygame.Rect(area.left, area.top, area.width, min(area.height, len(rows) * mm(14))),
                            3, len(rows), gap)
            for row_index, row in enumerate(rows):
                for column, cell in enumerate(row):
                    place(cell, cells[row_index * 3 + column])
            return
        # landscape: the three < value > rows on the left, the toggles in two columns on the right
        steppers = rows[1:4]
        toggles = rows[0] + rows[4] + rows[5]
        right = pygame.Rect(area.right - mm(32), area.top, mm(32), area.height)
        left = pygame.Rect(area.left, area.top, right.left - gap * 3 - area.left, area.height)
        arrow = mm(9)
        for row, row_rect in zip(steppers, ui.grid(left, 1, len(steppers), gap)):
            rects = [pygame.Rect(row_rect.left, row_rect.top, arrow, row_rect.height),
                     pygame.Rect(row_rect.left + arrow + gap, row_rect.top, row_rect.width - 2 * (arrow + gap),
                                 row_rect.height),
                     pygame.Rect(row_rect.right - arrow, row_rect.top, arrow, row_rect.height)]
            for cell, rect in zip(row, rects):
                place(cell, rect)
        for cell, rect in zip(toggles, ui.grid(right, 2, -(-len(toggles) // 2), gap)):
            place(cell, rect)

    def thread_sections(self) -> list:
        """(title, threads sorted worst first, summary, unavailable) for the two main programs, the RDK X3's and
        the Jetson's. unavailable is (text, colour) when a program cannot be read: one line saying why, instead
        of a list of guessed rows (its thread names are not even known if the panel never reached it)."""
        sections = []
        for title, link in (('RDK X3', self.app_link), ('Jetson', self.jetson_link)):
            status = link.status()
            unavailable = None
            if status is None:
                if link is self.jetson_link:
                    unavailable = ('main program not running', ui.RED)
                elif self.sup_link.state() == status_link.STATE_DOWN:
                    unavailable = ('unreachable', ui.RED)
                else:
                    unavailable = ('main app down', ui.YELLOW)
            # worst first (error, warning, stopped, ok), so whatever does not fit at the bottom is the healthiest
            threads = sorted((status or {}).get('threads') or [],
                             key=lambda row: (_STATE_ORDER.get(row.get('state'), 9), row.get('name', '')))
            sections.append((title, threads, (status or {}).get('threads_summary') or {}, unavailable))
        return sections

    @staticmethod
    def thread_lines(row: dict) -> int:
        """Rows of text a thread takes: a second one for why it is not ok."""
        return 2 if row.get('state') != 'ok' and (row.get('reason') or row.get('last_error')) else 1

    def draw_threads(self, area, gap) -> None:
        mm = self.geometry.mm
        area = self.above_link_alert(area, gap)  # the Jetson rows are known with the RDK X3 unreachable too
        sections = self.thread_sections()
        self.thread_lists = {}
        row_height = mm(self.p['row_mm'])
        header_height = mm(6)
        if area.width >= mm(70) and area.width > area.height:
            # landscape: one column per board
            width = (area.width - gap * 3) // 2
            rects = [pygame.Rect(area.left, area.top, width, area.height),
                     pygame.Rect(area.right - width, area.top, width, area.height)]
        else:
            # portrait: one board under the other, the height shared in proportion to what each needs
            needs = [header_height + (0 if unavailable else sum(self.thread_lines(row) for row in threads)
                                      * row_height) for _, threads, _, unavailable in sections]
            first = needs[0] if sum(needs) <= area.height else area.height * needs[0] // sum(needs)
            first = max(first, min(needs[0], header_height + 2 * row_height))
            rects = [pygame.Rect(area.left, area.top, area.width, first),
                     pygame.Rect(area.left, area.top + first + gap, area.width, area.height - first - gap)]
        for rect, (title, threads, summary, unavailable) in zip(rects, sections):
            self.draw_thread_section(rect, title, threads, summary, unavailable, header_height, row_height)

    def draw_thread_section(self, area, title: str, threads: list, summary: dict, unavailable, header_height: int,
                            row_height: int) -> None:
        mm = self.geometry.mm
        centre = area.top + header_height // 2
        ui.draw_text(self.surface, self.font, title, ui.BLUE, (area.left, centre))
        x = area.left + self.font.size(title)[0] + mm(2)
        if unavailable is not None:
            ui.draw_text(self.surface, self.font, unavailable[0], unavailable[1], (x, centre),
                         max_width=area.right - x)
            return
        header = '  '.join(f'{state} {summary[state]}' for state in ('error', 'warning', 'stopped', 'ok')
                           if summary.get(state))
        ui.draw_text(self.surface, self.font, header or 'no threads', ui.TEXT, (x, centre), max_width=area.right - x)
        rows = pygame.Rect(area.left, area.top + header_height, area.width, area.height - header_height)
        heights = [self.thread_lines(row) * row_height for row in threads]
        total = sum(heights)
        if total <= rows.height:
            view, limit = rows, 0
        else:
            # too many to fit: they scroll under a finger (start_drag), with a scroll bar on the right, and the
            # bottom row says what is further down. Worst first, so the problems are at the top, where it opens.
            view = pygame.Rect(rows.left, rows.top, rows.width - mm(2.5), rows.height - row_height)
            limit = total - view.height
        scroll = max(0, min(limit, self.thread_scroll.get(title, 0)))
        self.thread_scroll[title] = scroll
        self.thread_lists[title] = (area, limit)
        previous_clip = self.surface.get_clip()
        self.surface.set_clip(view.clip(previous_clip))
        y = view.top - scroll
        below = []
        for row, height in zip(threads, heights):
            if y + height > view.bottom:
                below.append(row)
            if y + height > view.top and y < view.bottom:
                self.draw_thread_row(view, y, row, row_height)
            y += height
        self.surface.set_clip(previous_clip)
        if not limit:
            return
        track = pygame.Rect(rows.right - mm(1), view.top, mm(1), view.height)
        thumb = pygame.Rect(track.left, 0, track.width, max(mm(4), view.height * view.height // total))
        thumb.top = track.top + (track.height - thumb.height) * scroll // limit
        pygame.draw.rect(self.surface, ui.PANEL, track, border_radius=track.width // 2)
        pygame.draw.rect(self.surface, ui.TEXT_DIM, thumb, border_radius=track.width // 2)
        hint_y = rows.bottom - row_height // 2
        if below:
            not_ok = sum(1 for row in below if row.get('state') != 'ok')
            ui.draw_text(self.surface, self.small_font,
                         f'+{len(below)} more below, ' + (f'{not_ok} not ok' if not_ok else 'all ok') + ' · drag up',
                         ui.YELLOW if not_ok else ui.TEXT_DIM, (rows.left, hint_y), max_width=rows.width)
        else:
            ui.draw_text(self.surface, self.small_font, f'end of the list, {len(threads)} threads', ui.TEXT_DIM,
                         (rows.left, hint_y), max_width=rows.width)

    def draw_thread_row(self, view, y: int, row: dict, row_height: int) -> None:
        """One thread at y in view: its state, name, and for a problem the time since its last beat and why."""
        mm = self.geometry.mm
        left, right, column_width = view.left, view.right, view.width
        centre = y + row_height // 2
        colour = ui.STATE_COLOURS.get(row.get('state'), ui.GREY)
        pygame.draw.circle(self.surface, colour, (left + mm(1.5), centre), mm(1.2))
        # time since the last beat, only where it means something: a healthy thread that waits for events
        # (a button, a connection) is legitimately silent for hours
        since = row.get('seconds_since_beat')
        show_since = row.get('state') != 'ok' and since is not None
        ui.draw_text(self.surface, self.font, row.get('name', '?'), ui.TEXT, (left + mm(4), centre),
                     max_width=column_width - mm(4) - (mm(8) if show_since else 0))
        if show_since:
            ui.draw_text(self.surface, self.small_font, f'{since:.0f}s', ui.TEXT_DIM, (right, centre), 'right')
        if self.thread_lines(row) == 2:
            detail = row.get('reason') or row.get('last_error')
            ui.draw_text(self.surface, self.small_font, detail, colour,
                         (left + mm(4), centre + row_height), max_width=column_width - mm(4))

    def draw_system(self, area, gap) -> None:
        mm = self.geometry.mm
        sup_ok = self.sup_link.state() != status_link.STATE_DOWN
        jetson = self.p['jetson_actions']

        def danger(key, label, run, sublabel=None, enabled=sup_ok):
            def action():
                if self.confirmed(key):
                    run()
            return ui.Button(key, (0, 0, 0, 0), self.arm_label(key, label), action=action if enabled else None,
                             colour=ui.RED if self.confirm_key == key else ui.PANEL, sublabel=sublabel)

        def supervisor(name, args=None):
            return lambda: self.send(self.sup_link, name, args)

        if sup_ok or not jetson:
            shutdown = danger('shutdown', 'Shut down', supervisor(panel.SUP_CMD_SHUTDOWN, {'confirm': True}),
                              'all' if self.p['shutdown_jetson_too'] else 'RDK X3')
        else:
            # the RDK X3 is off or unreachable, so it cannot shut the robot down: the Jetson alone can still go.
            # Its own key, so a tap armed here never confirms the shutdown of both if the link comes back.
            shutdown = danger('shutdown_jetson', 'Shut down', self.shut_down_jetson_alone, 'Jetson', enabled=True)
        restart_on = 'both' if sup_ok and jetson else 'Jetson' if jetson else 'RDK X3'
        buttons = [
            danger('restart_app', 'Restart app', self.restart_apps, restart_on, enabled=sup_ok or jetson),
            danger('reboot', 'Reboot', supervisor(panel.SUP_CMD_REBOOT, {'confirm': True}), 'RDK X3'),
            danger('reboot_jetson', 'Reboot', self.reboot_jetson, 'Jetson', enabled=jetson),
            shutdown,
        ]
        # one row of four in landscape, so the log gets the height
        columns = 4 if self.landscape else 2
        rows = -(-len(buttons) // columns)
        button_area = pygame.Rect(area.left, area.top, area.width, rows * mm(11) + (rows - 1) * gap)
        for button, rect in zip(buttons, ui.grid(button_area, columns, rows, gap)):
            button.rect = rect
            self.buttons.append(button)

        log_area = pygame.Rect(area.left, button_area.bottom + gap * 2, area.width,
                               area.bottom - button_area.bottom - gap * 2)
        pygame.draw.rect(self.surface, ui.PANEL, log_area, border_radius=mm(1))
        line_height = self.small_font.get_linesize()
        visible = max(0, (log_area.height - mm(2)) // line_height)
        lines = [self.short_log_line(line) for line in self.log_lines][-visible:] if visible else []
        if not lines:
            lines = ['(no log)' if sup_ok else '(RDK X3 not connected)']
        for index, line in enumerate(lines):
            ui.draw_text(self.surface, self.small_font, line, ui.TEXT,
                         (log_area.left + mm(1), log_area.top + mm(1) + index * line_height + line_height // 2),
                         max_width=log_area.width - mm(2))

    @staticmethod
    def short_log_line(line: str) -> str:
        """'Nov 28 23:50:11 ubuntu bash[14514]: text' -> '23:50:11 text', to save width."""
        parts = line.split(' ', 3)
        if len(parts) == 4 and ']: ' in parts[3]:
            return parts[2] + ' ' + parts[3].split(']: ', 1)[1]
        return line

    # ------------------------------------------------------------------ Wi-Fi

    def open_wifi_page(self) -> None:
        """The Wi-Fi tab: the last join's outcome goes (it was seen), the boards scan again if the last scan is
        old, and the Jetson's network is read."""
        now = time.monotonic()
        self.wifi.first = 0
        if not self.wifi.joining():
            self.wifi.job = None
        last = self.wifi.last_scan()
        if not self.wifi.scanning() and (last is None or now - last > self.p['wifi_rescan_after']):
            self.wifi_scan()
        self.jetson_wifi.want_status(now)

    def wifi_status(self, board: str):
        """A board's network (robot_link.wifi.status()), None when not known."""
        return get(self.sup_link.status(), 'wifi') if board == RDK_X3 else self.jetson_wifi.status

    def wifi_scan(self) -> None:
        """Both boards scan: the RDK X3 through its supervisor, the Jetson here. The answers: wifi_result."""
        now = time.monotonic()
        self.wifi.first = 0
        for board in self.wifi.boards:
            if board == RDK_X3:
                command_id = self.sup_link.send(panel.SUP_CMD_WIFI_SCAN)
                self.wifi.scan_started(board, now, command_id)
                if command_id is None:
                    self.wifi.scan_failed(board, 'not reachable')
            else:
                self.wifi.scan_started(board, now)
                self.jetson_wifi.scan()

    def wifi_connect(self, ssid: str, password: str, security, hidden: bool, saved: bool = False) -> None:
        """Both boards join the network: the RDK X3 through its supervisor (unless unreachable: then it is left as
        it is, and says so), the Jetson here. saved: each with the password it has saved for it. Not with the RDK
        X3's hotspot on: it has its own button."""
        robot = get(self.app_link.status(), 'robot')
        if get(robot, 'hotspot') == 'active' or get(self.wifi_status(RDK_X3), 'mode') == wifi.MODE_HOTSPOT:
            self.show_popup("The RDK X3's hotspot is on: turn it off first (Controls)", ui.YELLOW)
            return
        arguments = {'ssid': ssid, 'password': password, 'security': security, 'hidden': hidden, 'saved': saved}
        parts = {}
        for board in self.wifi.boards:
            if board == RDK_X3:
                command_id = self.sup_link.send(panel.SUP_CMD_WIFI_CONNECT, arguments)
                parts[board] = ((wifi_page.JOINING, command_id) if command_id is not None
                                else (wifi_page.SKIPPED, 'not reachable, not changed'))
            else:
                self.jetson_wifi.connect(**arguments)
                parts[board] = (wifi_page.JOINING, None)
        if self.verbose >= 1:
            print(f'Joining the Wi-Fi network "{ssid}" on: {", ".join(self.wifi.boards)}')
        self.wifi.job_started(ssid, parts, time.monotonic(), saved=saved)
        if not self.wifi.joining():
            self.end_wifi_job()

    def wifi_result(self, board: str, kind: str, ok: bool, data, command_id) -> None:
        """A board's answer to a scan or a join: data is its networks or its status, or the reason it failed."""
        if kind == 'scan':
            if ok:
                self.wifi.scan_done(board, data, command_id)
            elif self.wifi.scan_failed(board, data, command_id):
                self.show_popup(f'{board} scan: {data}', ui.YELLOW)
            return
        if self.wifi.job_result(board, ok, data, command_id):
            self.end_wifi_job()

    def end_wifi_job(self) -> None:
        text, joined = self.wifi.job_summary()
        if self.verbose >= 1:
            print(f'Wi-Fi: {text}')
        self.show_popup(text, ui.GREEN if joined else ui.RED)

    def handle_wifi(self) -> None:
        """The Jetson's answers, a join without an answer for too long, a QR code read by the camera, the Jetson's
        network read again while the page shows."""
        now = time.monotonic()
        for kind, ok, data in self.jetson_wifi.results():
            self.wifi_result(JETSON, kind, ok, data, None)
        if self.wifi.job_expired(now):
            self.end_wifi_job()
        if self.screen.mode == APP and self.tab == TAB_WIFI:
            self.jetson_wifi.want_status(now)
        text = self.qr.found()
        if text is None or not self.wifi.qr_open:
            return
        found = self.wifi.qr_read(text)
        if found is None:
            return
        problem = wifi_page.unsupported(self.wifi.input.security)
        if problem is not None:
            self.wifi.close_input()
            self.show_popup(f'{found["ssid"]}: {problem}', ui.RED)
        else:
            self.show_popup(f'QR code read: {found["ssid"]}', ui.GREEN)

    def choose_network(self, network: dict) -> None:
        """A network tapped in the list: its password on the keyboard, or, open or saved on every board, a second tap
        joins it."""
        problem = wifi_page.unsupported(network['security'])
        if problem is not None:
            self.show_popup(f'{network["ssid"]}: {problem}', ui.YELLOW)
            return
        saved = self.wifi.use_saved(network)
        if not network['security'] or saved:
            if self.confirmed('wifi_net_' + network['ssid']):
                self.wifi_connect(network['ssid'], '', network['security'], False, saved=saved)
            return
        self.wifi.open_password(network['ssid'], network['security'])
        self.confirm_key = None

    def submit_wifi_input(self) -> None:
        join = self.wifi.submit()
        if join is not None:
            self.wifi_connect(*join)

    def open_wifi_qr(self) -> None:
        self.qr_surface, self.qr_frame_time = None, None
        self.confirm_key = None
        self.wifi.open_qr()

    def whole_page_area(self, areas: dict):
        """The screen less STOP (and, in portrait, less the bottom row STOP is in)."""
        if self.landscape:
            nav = areas['nav']
            return pygame.Rect(nav.left, nav.top, areas['stop'].left - areas['gap'] - nav.left, nav.height)
        top = areas['top']
        return pygame.Rect(top.left, top.top, top.width, areas['stop'].top - areas['gap'] - top.top)

    def qr_areas(self, areas: dict = None) -> dict:
        """The QR code screen: the camera's picture and the side with what to do (below it in portrait)."""
        areas = areas or self.layout()
        whole = self.whole_page_area(areas)
        mm, gap = self.geometry.mm, areas['gap']
        if self.landscape:
            side = pygame.Rect(whole.right - mm(34), whole.top, mm(34), whole.height)
            picture = pygame.Rect(whole.left, whole.top, side.left - gap - whole.left, whole.height)
        else:
            side = pygame.Rect(whole.left, whole.bottom - mm(42), whole.width, mm(42))
            picture = pygame.Rect(whole.left, whole.top, whole.width, side.top - gap - whole.top)
        return {'picture': picture, 'side': side}

    def wifi_board_line(self, board: str) -> tuple:
        """(text, colour) of a board's row: its part of the join in progress, or of the last one if it did not
        join; otherwise the network it is on."""
        reachable = board != RDK_X3 or self.sup_link.state() != status_link.STATE_DOWN
        live, kind = wifi_page.describe_status(self.wifi_status(board), reachable=reachable)
        job = self.wifi.job
        part = job['boards'].get(board) if job is not None else None
        if part is not None and part['state'] == wifi_page.JOINING:
            return f'joining {job["ssid"]}...', ui.YELLOW
        if part is not None and part['state'] in (wifi_page.FAILED, wifi_page.SKIPPED):
            colour = ui.RED if part['state'] == wifi_page.FAILED else ui.TEXT_DIM
            return f'{job["ssid"]}: {part["text"] or part["state"]} · now {live}', colour
        if part is not None:
            return live, ui.GREEN  # it has just joined
        return live, {'ok': ui.TEXT, 'warning': ui.YELLOW}.get(kind, ui.TEXT_DIM)

    def draw_wifi(self, area, gap) -> None:
        """The Wi-Fi page: each board's network (or its part of a join), the networks the boards found, and
        Scan again, QR code, Other network."""
        mm = self.geometry.mm
        if self.landscape and self.link_alert() is not None:
            area = pygame.Rect(area.left, area.top, area.width, area.height - mm(6) - gap)
        row_height = mm(self.p['row_mm'])
        label_width = max(self.small_font.size(board)[0] for board in self.wifi.boards) + mm(2)
        y = area.top
        for board in self.wifi.boards:
            text, colour = self.wifi_board_line(board)
            centre = y + row_height // 2
            ui.draw_text(self.surface, self.small_font, board, ui.TEXT_DIM, (area.left, centre))
            self.draw_value(text, colour, (area.left + label_width, centre), area.width - label_width)
            y += row_height
        y += gap
        joining, scanning = self.wifi.joining(), self.wifi.scanning()
        networks = self.wifi.networks({board: self.wifi_status(board) for board in self.wifi.boards})
        # the list as wide as the page, its buttons in a row under it
        bar = pygame.Rect(area.left, area.bottom - mm(10), area.width, mm(10))
        listing = pygame.Rect(area.left, y, area.width, bar.top - gap - y)
        cells = ui.grid(bar, 5, 1, gap)
        row = mm(8)
        shown = max(1, (listing.height + gap) // (row + gap))
        self.wifi.first = max(0, min(self.wifi.first, len(networks) - shown))
        first = self.wifi.first
        for index, network in enumerate(networks[first:first + shown]):
            key = 'wifi_net_' + network['ssid']
            rect = pygame.Rect(listing.left, listing.top + index * (row + gap), listing.width, row)
            self.buttons.append(ui.Button(key, rect, '', action=lambda n=network: self.choose_network(n),
                                          enabled=not joining,
                                          icon=lambda s, r, b, n=network, k=key: self.draw_network_row(s, r, n, k)))
        if not networks:
            errors = [f'{board}: {scan["error"]}' for board, scan in self.wifi.scans.items() if scan['error']]
            if scanning:
                note = 'Scanning...'
            elif errors:
                note = '; '.join(errors)
            elif self.wifi.last_scan() is not None:
                note = 'No networks found'
            else:
                note = 'Scan to see the networks'
            for index, line in enumerate(ui.wrap_text(self.font, note, listing.width, max_lines=3)):
                ui.draw_text(self.surface, self.font, line, ui.TEXT_DIM,
                             (listing.centerx, listing.top + mm(8) + index * self.font.get_linesize()), 'centre')
        more_above, more_below = first > 0, first + shown < len(networks)
        self.buttons += [
            ui.Button('wifi_scan', cells[0], 'Scanning' if scanning else 'Scan', action=self.wifi_scan,
                      enabled=not scanning and not joining),
            ui.Button('wifi_qr', cells[1], 'QR code', action=self.open_wifi_qr, enabled=not joining),
            # a network not in the list (a hidden one): its name typed too
            ui.Button('wifi_other', cells[2], 'Other', action=self.wifi.open_ssid, enabled=not joining),
            ui.Button('wifi_up', cells[3], 'up', action=lambda: self.wifi.scroll(-shown, shown), enabled=more_above,
                      icon=lambda s, r, b, on=more_above: self.draw_triangle(s, r, -1, on)),
            ui.Button('wifi_down', cells[4], 'down', action=lambda: self.wifi.scroll(shown, shown),
                      enabled=more_below, icon=lambda s, r, b, on=more_below: self.draw_triangle(s, r, 1, on)),
        ]

    def draw_triangle(self, surface, rect, direction: int, enabled: bool) -> None:
        """An arrow head for the list's up (direction -1) and down (1) buttons."""
        size = min(rect.width, rect.height) * 0.22
        x, y = rect.center
        points = [(x - size, y - direction * size * 0.6), (x + size, y - direction * size * 0.6),
                  (x, y + direction * size * 0.6)]
        pygame.draw.polygon(surface, ui.TEXT if enabled else ui.TEXT_DIM, points)

    def draw_network_row(self, surface, rect, network: dict, key: str) -> None:
        """A network in the list: its name, which boards are on it (or the second tap an open one asks for), its
        signal and security on the right."""
        mm = self.geometry.mm
        inner = rect.inflate(-2 * mm(1.5), 0)
        security = network['security'] or 'open'
        signal = f'{network["signal"]}%'
        top, bottom = rect.top + rect.height * 0.33, rect.top + rect.height * 0.72
        ui.draw_text(surface, self.font, signal, ui.TEXT, (inner.right, top), 'right')
        ui.draw_text(surface, self.small_font, security, ui.TEXT_DIM, (inner.right, bottom), 'right')
        width = inner.width - max(self.font.size(signal)[0], self.small_font.size(security)[0]) - mm(2)
        if self.confirm_key == key and time.monotonic() < self.confirm_deadline:
            note = ('Tap again to join (' + ('saved password' if network['security'] else 'open network') + ')',
                    ui.YELLOW)
        elif self.wifi.joining() and network['ssid'] == self.wifi.job['ssid']:
            note = ('joining...', ui.YELLOW)
        elif network['on']:
            note = (' + '.join(network['on']) + ' on it', ui.GREEN)
        else:
            note = None
        ui.draw_text(surface, self.font, network['ssid'], ui.TEXT, (inner.left, top if note else rect.centery),
                     max_width=width)
        if note:
            ui.draw_text(surface, self.small_font, note[0], note[1], (inner.left, bottom), max_width=width)

    def draw_wifi_keyboard(self, area, gap) -> None:
        """The keyboard: what it is for, what is typed (Show / Hide for a password), Cancel and Connect (Next after
        a network's name), and the keys."""
        mm = self.geometry.mm
        entry = self.wifi.input
        board = entry.keyboard
        password = entry.what == wifi_page.INPUT_PASSWORD
        problem = entry.problem()
        if password:
            title = 'Password of ' + entry.ssid + (' (hidden network)' if entry.hidden else '')
        else:
            title = 'Name of the network'
        if problem:
            hint, hint_colour = problem, ui.YELLOW if board.text else ui.TEXT_DIM
        elif password and not board.text:
            hint, hint_colour = 'empty: an open network', ui.TEXT_DIM
        else:
            hint, hint_colour = '', ui.TEXT_DIM
        title_row = pygame.Rect(area.left, area.top, area.width, mm(6))
        right = title_row.right
        if hint:
            right = ui.draw_text(self.surface, self.small_font, hint, hint_colour,
                                 (title_row.right, title_row.centery), 'right', title_row.width // 2).left - mm(2)
        ui.draw_text(self.surface, self.font, title, ui.TEXT, (title_row.left, title_row.centery),
                     max_width=right - title_row.left)

        field_row = pygame.Rect(area.left, title_row.bottom + gap, area.width, mm(10))
        # the buttons beside the field, or in a row of their own under it where the screen is narrow (portrait)
        narrow = area.width < mm(90)
        action_row = pygame.Rect(area.left, field_row.bottom + gap, area.width, mm(10)) if narrow else field_row
        actions = []
        if password:
            actions.append(('wifi_show', 'Hide' if entry.shown else 'Show', self.toggle_wifi_shown, ui.PANEL, True))
        actions += [('wifi_cancel', 'Cancel', self.wifi.close_input, ui.PANEL, True),
                    ('wifi_submit', 'Connect' if password else 'Next', self.submit_wifi_input, ui.BLUE,
                     problem is None)]
        if narrow:
            rects = ui.grid(action_row, len(actions), 1, gap)
            x = field_row.right + gap
        else:
            rects = [pygame.Rect(field_row.right - (len(actions) - index) * (mm(16) + gap) + gap, field_row.top,
                                 mm(16), field_row.height) for index in range(len(actions))]
            x = rects[0].left
        for (key, label, action, colour, enabled), rect in zip(actions, rects):
            self.buttons.append(ui.Button(key, rect, label, action=action, colour=colour, enabled=enabled))
        field = pygame.Rect(field_row.left, field_row.top, x - gap - field_row.left, field_row.height)
        radius = mm(1.2)
        pygame.draw.rect(self.surface, ui.PANEL, field, border_radius=radius)
        pygame.draw.rect(self.surface, ui.BLUE, field, width=max(2, mm(0.3)), border_radius=radius)
        text = board.text if entry.shown or not password else '*' * len(board.text)
        text = ui.fit_text_tail(self.medium_font, text, field.width - 2 * mm(2) - mm(1))
        caret_x = field.left + mm(2)
        if text:
            caret_x = ui.draw_text(self.surface, self.medium_font, text, ui.TEXT, (caret_x, field.centery)).right
        caret_height = self.medium_font.get_height() * 0.8
        pygame.draw.rect(self.surface, ui.TEXT, (caret_x + mm(0.3), field.centery - caret_height / 2,
                                                 max(2, mm(0.3)), caret_height))

        keys = pygame.Rect(area.left, action_row.bottom + 2 * gap, area.width,
                           area.bottom - action_row.bottom - 2 * gap)
        for index, (key, label, rect) in enumerate(keyboard.layout(board.rows(), keys, mm(0.8))):
            colour = ui.PANEL
            if key == keyboard.SHIFT and board.shift:
                colour = ui.BLUE
            elif key in keyboard.SPECIAL:
                colour = ui.PANEL_PRESSED
            self.buttons.append(ui.Button(f'key_{index}', rect, label, action=lambda k=key: board.press(k),
                                          colour=colour))

    def toggle_wifi_shown(self) -> None:
        if self.wifi.input is not None:
            self.wifi.input.shown = not self.wifi.input.shown

    def draw_wifi_qr(self, areas: dict, gap) -> None:
        """The QR code screen: the arm camera, what to do, Cancel. A Wi-Fi QR code read opens the keyboard, filled in
        (handle_wifi)."""
        mm = self.geometry.mm
        picture, side = areas['picture'], areas['side']
        frame = self.qr_frames.latest()
        if frame is None:
            self.qr_surface, self.qr_frame_time = None, None
        elif frame[1] != self.qr_frame_time:
            self.qr_surface, self.qr_frame_time = frame[0].convert(), frame[1]
        pygame.draw.rect(self.surface, ui.FACE_BACKGROUND, picture)
        if self.qr_surface is not None:
            self.surface.blit(self.qr_surface, self.qr_surface.get_rect(center=picture.center))
        else:
            if self.drafting():
                note = 'the drafting has the camera'
            else:
                note = self.qr.error or self.qr_frames.error or 'connecting to the camera'
            ui.draw_text(self.surface, self.font, note, ui.TEXT_DIM, picture.center, 'centre',
                         picture.width - 2 * mm(3))
        cancel = pygame.Rect(side.left, side.bottom - mm(10), side.width, mm(10))
        self.buttons.append(ui.Button('wifi_qr_cancel', cancel, 'Cancel', action=self.wifi.close_qr))
        y = side.top + mm(3)
        ui.draw_text(self.surface, self.font, 'Wi-Fi QR code', ui.TEXT, (side.left, y), max_width=side.width)
        y += mm(6)
        line_height = self.small_font.get_linesize()
        for paragraph in self.p['wifi_qr_hints']:
            for line in ui.wrap_text(self.small_font, paragraph, side.width, max_lines=6):
                if y + line_height // 2 > cancel.top - gap:
                    return
                ui.draw_text(self.surface, self.small_font, line, ui.TEXT_DIM, (side.left, y), max_width=side.width)
                y += line_height
            y += mm(1.5)

    # ------------------------------------------------------------------ main loop

    def run(self) -> None:
        # the display may still be off from a panel that stopped while asleep: this one starts awake
        self.set_display_power(True)
        clock = pygame.time.Clock()
        running = True
        while running:
            running = self.handle_events()
            self.handle_results()
            self.handle_wifi()
            self.refresh_log_if_due()
            self.handle_power_off()
            self.shutdown_jetson_if_due()
            self.update_screen()
            self.draw()
            clock.tick(self.frame_rate())
        pygame.quit()

    def frame_rate(self) -> float:
        mode = self.screen.mode
        if mode == APP:
            if self.drag is not None:
                return self.p['scroll_fps']
            return self.p['keyboard_fps'] if self.wifi.input is not None else self.p['fps']
        if mode in screen_modes.IDLE_DISPLAYS and self.drafting():
            return self.p['fps']  # drawn only when something changed
        if mode == HUD:
            # with no camera and no lidar, the HUD can be still for a long time
            return self.p['hud_fps'] if self.face_moving else self.p['face_idle_fps']
        if mode == EYES or self.screen.display_on:
            # slower while the eyes are still, at the cost of starting a blink or a glance up to 1/face_idle_fps late
            return self.p['face_fps'] if self.face_moving else self.p['face_idle_fps']
        return self.p['sleep_fps']


if __name__ == '__main__':
    PanelApp(load_config()).run()
