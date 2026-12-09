"""
Touch panel of the robot, run on the Jetson (endpoints on the RDK X3: yahboom_rdk_x3_robot panel_server.py and supervisor/;
on the Jetson: the main program's status server, main_thread.py).

Shows the robot and system state and offers settings, toggles and recovery actions, with a STOP button that is
always visible. It never touches robot hardware: every action is a command to one of the two servers on the
RDK X3 (the main app's panel endpoint and the supervisor, see robot_link/status_link.py and robot_link/panel.py).

Pages: Status, Controls, Threads (thread health of both main programs, the RDK X3's and the Jetson's), System
(log, restart, reboots, shutdown).
Dangerous actions need a second tap within confirm_timeout seconds. The System page's buttons also act on the
Jetson itself (jetson_actions): Restart app restarts the main program on both boards, Reboot Jetson; with the
RDK X3 unreachable, Restart app and Shut down act on the Jetson alone.

Settings: configs/panel_app.yaml (no command-line arguments). On Windows the values under its `windows:` key
override the others, for development on the PC through an SSH tunnel to the robot (see the config).
"""

import sys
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
from panel import ui  # noqa: E402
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
TABS = (TAB_STATUS, TAB_CONTROLS, TAB_THREADS, TAB_SYSTEM)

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
    panel.CMD_LIGHTS_OFF: 'Lights off',
    panel.CMD_TOGGLE_LIDAR: 'Lidar',
    panel.CMD_TOGGLE_HOTSPOT: 'Hotspot',
    panel.CMD_TOGGLE_ROS2: 'ROS2',
    panel.SUP_CMD_RESTART_MAIN_APP: 'Restart RDK X3 app',
    panel.SUP_CMD_GET_LOG: 'Log',
    panel.SUP_CMD_REBOOT: 'Reboot RDK X3',
    panel.SUP_CMD_SHUTDOWN: 'Shut down',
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
        self.rotation = parameters['rotation']
        if self.rotation not in ui.ROTATIONS:
            raise ValueError(f'rotation must be one of {ui.ROTATIONS}, got {self.rotation}')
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

    def button_at(self, window_point: tuple):
        x, y = window_point
        point = (x / self.window_scale, y / self.window_scale)
        point = ui.to_logical(point, self.logical, self.rotation)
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
                button = self.button_at(event.pos)
                self.pressed_key = button.key if button is not None else None
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1:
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

    # ------------------------------------------------------------------ layout

    @property
    def landscape(self) -> bool:
        return self.logical[0] > self.logical[1]

    def layout(self) -> dict:
        mm = self.geometry.mm
        width, height = self.logical
        margin, gap = mm(1.5), mm(1.2)
        if self.landscape:
            # three columns, all the screen's height: links, battery and tabs on the left, STOP on the right,
            # the page in between
            side = mm(14)
            nav = pygame.Rect(margin, margin, side, height - 2 * margin)
            stop = pygame.Rect(width - margin - side, margin, side, height - 2 * margin)
            left = nav.right + gap
            content = pygame.Rect(left, margin, stop.left - gap - left, height - 2 * margin)
            return {'nav': nav, 'content': content, 'stop': stop, 'gap': gap}
        # portrait: links and battery, tabs, the page, STOP across the bottom
        top = pygame.Rect(margin, margin, width - 2 * margin, mm(8))
        stop = pygame.Rect(margin, height - margin - mm(14), width - 2 * margin, mm(14))
        tabs = pygame.Rect(margin, top.bottom + gap, top.width, mm(9))
        content = pygame.Rect(margin, tabs.bottom + gap, top.width, stop.top - gap - tabs.bottom - gap)
        return {'top': top, 'tabs': tabs, 'content': content, 'stop': stop, 'gap': gap}

    # ------------------------------------------------------------------ drawing

    def draw(self) -> None:
        mm = self.geometry.mm
        self.surface.fill(ui.BACKGROUND)
        self.buttons = []
        areas = self.layout()
        if self.landscape:
            self.draw_nav(areas['nav'], areas['gap'])
        else:
            self.draw_top_bar(areas['top'])
            self.draw_tabs(areas['tabs'], areas['gap'])
        page = {TAB_STATUS: self.draw_status, TAB_CONTROLS: self.draw_controls,
                TAB_THREADS: self.draw_threads, TAB_SYSTEM: self.draw_system}[self.tab]
        page(areas['content'], areas['gap'])
        connected = self.app_link.state() != status_link.STATE_DOWN
        self.buttons.append(ui.Button('stop', areas['stop'], 'STOP', sublabel=None if connected else 'no main app',
                                      action=lambda: self.send(self.app_link, panel.CMD_STOP),
                                      colour=ui.STOP_RED, enabled=connected))
        radius = mm(1.2)
        now = time.monotonic()
        self.flash = {key: until for key, until in self.flash.items() if until > now}
        for button in self.buttons:
            if button.key in self.flash:
                button.colour = ui.GREEN
            font = self.big_font if button.key == 'stop' else self.font
            button.draw(self.surface, font, self.small_font, button.key == self.pressed_key, radius)
        if self.landscape:
            self.draw_link_alert(areas['content'])
        self.draw_popup(areas['content'], radius)
        image = ui.present(self.surface, self.rotation)
        if self.window_scale != 1:
            image = pygame.transform.smoothscale(image, self.window.get_size())
        self.window.blit(image, (0, 0))
        pygame.display.flip()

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

    def battery(self):
        """(text, colour) of the battery voltage and percentage."""
        voltage = get(self.app_link.status(), 'robot', 'battery_voltage')
        if not voltage:
            return f'{UNKNOWN} V', ui.TEXT_DIM
        low, high = self.p['battery_min_voltage'], self.p['battery_max_voltage']
        percent = max(0, min(100, round((voltage - low) / (high - low) * 100)))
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
        """Landscape left column: the two link pills, the battery, then the tabs one under the other."""
        mm = self.geometry.mm
        y = area.top
        for text, link in (('APP', self.app_link), ('RDK X3', self.sup_link)):
            self.draw_pill(area.left, y + mm(2.5), text, link.state(), width=area.width)
            y += mm(5) + gap
        text, colour = self.battery()
        ui.draw_text(self.surface, self.font, text, colour, (area.centerx, y + mm(2.5)), 'centre', area.width)
        y += mm(5) + gap
        self.draw_tabs(pygame.Rect(area.left, y, area.width, area.bottom - y), gap, vertical=True)

    def draw_tabs(self, area, gap, vertical: bool = False) -> None:
        cells = ui.grid(area, 1, len(TABS), gap) if vertical else ui.grid(area, len(TABS), 1, gap)
        for tab, rect in zip(TABS, cells):
            colour = ui.BLUE if tab == self.tab else ui.PANEL
            self.buttons.append(ui.Button('tab_' + tab, rect, tab, action=lambda t=tab: self.select_tab(t),
                                          colour=colour))

    def select_tab(self, tab: str) -> None:
        self.tab = tab
        self.confirm_key = None
        if tab == TAB_SYSTEM:
            self.log_requested_at = None  # fetched again at once

    def refresh_log_if_due(self) -> None:
        """The RDK X3 main app log of the System page: fetched when the page opens, then every log_refresh_interval
        seconds while it is shown. Not while the supervisor is unreachable, which the page already says."""
        if self.tab != TAB_SYSTEM or self.sup_link.state() == status_link.STATE_DOWN:
            return
        now = time.monotonic()
        if self.log_requested_at is not None and now - self.log_requested_at < self.p['log_refresh_interval']:
            return
        self.log_requested_at = now
        self.send(self.sup_link, panel.SUP_CMD_GET_LOG, {'lines': self.p['log_lines']})

    def draw_link_alert(self, area) -> None:
        """Landscape has no top bar: why the link pills are red goes in a strip over the bottom of the page. It
        hides only values and buttons that are unknown or disabled anyway while a link is down."""
        alert = self.link_alert()
        if alert is None:
            return
        mm = self.geometry.mm
        strip = pygame.Rect(area.left, area.bottom - mm(6), area.width, mm(6))
        pygame.draw.rect(self.surface, ui.BACKGROUND, strip)
        ui.draw_text(self.surface, self.font, alert[0], alert[1], (strip.left, strip.centery), max_width=strip.width)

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
        rdk_x3.append(('Tailscale', UNKNOWN if not tailscale else
                       ', '.join([str(tailscale.get('state'))] + list(tailscale.get('ips') or []))))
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
        robot = get(self.app_link.status(), 'robot')
        connected = self.app_link.state() != status_link.STATE_DOWN

        def command(name):
            return (lambda: self.send(self.app_link, name)) if connected else None

        def toggle_colour(state):
            return ui.BLUE if state in ('active', True) else ui.YELLOW if state == 'processing' else ui.PANEL

        def text(*keys):
            found = get(robot, *keys)
            return UNKNOWN if found is None else str(found)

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
             ('lights_off', 'Lights off', None, panel.CMD_LIGHTS_OFF, ui.PANEL)],
        ]
        mm = self.geometry.mm

        def place(cell, rect):
            key, label, sublabel, name, colour = cell
            if name is not None:
                self.buttons.append(ui.Button(key, rect, label, action=command(name), colour=colour,
                                              sublabel=sublabel))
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
        if self.landscape and self.link_alert() is not None:
            # the link alert strip covers the bottom of the page (draw_link_alert): the Jetson rows stay above it
            area = pygame.Rect(area.left, area.top, area.width, area.height - mm(6) - gap)
        sections = self.thread_sections()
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
        left, right, column_width = area.left, area.right, area.width
        y = area.top + header_height
        hidden = []
        for index, row in enumerate(threads):
            lines = self.thread_lines(row)
            # the last row is kept for the "+N more" line, unless every thread fits
            rest = sum(self.thread_lines(other) for other in threads[index:]) * row_height
            if y + rest > area.bottom and y + lines * row_height > area.bottom - row_height:
                # hide this row and every row after it: a shorter, healthier row further down must never
                # take the place of a problem row that did not fit
                hidden = threads[index:]
                break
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
            if lines == 2:
                detail = row.get('reason') or row.get('last_error')
                ui.draw_text(self.surface, self.small_font, detail, colour,
                             (left + mm(4), centre + row_height), max_width=column_width - mm(4))
            y += lines * row_height
        if hidden:
            not_ok = sum(1 for row in hidden if row.get('state') != 'ok')
            ui.draw_text(self.surface, self.small_font,
                         f'+{len(hidden)} more, ' + (f'{not_ok} not ok' if not_ok else 'all ok'),
                         ui.YELLOW if not_ok else ui.TEXT_DIM, (area.left, area.bottom - row_height // 2))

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

    # ------------------------------------------------------------------ main loop

    def run(self) -> None:
        clock = pygame.time.Clock()
        running = True
        while running:
            running = self.handle_events()
            self.handle_results()
            self.refresh_log_if_due()
            self.handle_power_off()
            self.shutdown_jetson_if_due()
            self.draw()
            clock.tick(self.p['fps'])
        pygame.quit()


if __name__ == '__main__':
    PanelApp(load_config()).run()
