"""
Touch panel of the robot (yahboom_rdk_x3_robot docs/touch_panel_plan.md, step 5), run on the Jetson.

Shows the robot and system state and offers settings, toggles and recovery actions, with a STOP button that is
always visible. It never touches robot hardware: every action is a command to one of the two servers on the
RDK X3 (the main app's panel endpoint and the supervisor, see panel/links.py and robot_link/panel.py).

Pages: Status, Controls, Threads (main-app thread health), System (log, restart, reboot, shutdown).
Dangerous actions need a second tap within confirm_timeout seconds.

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
from robot_link.common import print_exception  # noqa: E402
from panel import ui  # noqa: E402
from panel import links  # noqa: E402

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
    panel.SUP_CMD_RESTART_MAIN_APP: 'Restart main app',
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


class JetsonStats:
    """CPU, RAM and temperature of the Jetson itself, read at most every interval seconds."""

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
        values = {'cpu_percent': None, 'ram_percent': None, 'temperature_c': None}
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

        pygame.init()
        native = (int(self.screen_size[0] * self.window_scale), int(self.screen_size[1] * self.window_scale))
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
        self.app_link = links.Link('main_app', host, parameters['panel_port'], panel.MSG_STATUS,
                                   panel.HEARTBEAT_TIMEOUT, **common)
        self.sup_link = links.Link('supervisor', host, parameters['supervisor_port'], panel.MSG_SYSTEM_STATUS,
                                   panel.SUPERVISOR_HEARTBEAT_TIMEOUT, **common)
        self.app_link.start()
        self.sup_link.start()
        self.jetson = JetsonStats(parameters['jetson_thermal_zone_type'])

        self.tab = TAB_STATUS
        self.buttons = []
        self.pressed_key = None
        self.confirm_key = None
        self.confirm_deadline = 0.0
        self.toast = None  # (text, colour, until)
        self.pending = {}  # (link name, command id) -> command name
        self.log_lines = []
        self.log_requested = False
        self.jetson_shutdown_at = None

    # ------------------------------------------------------------------ commands

    def send(self, link, name: str, args: dict = None) -> None:
        command_id = link.send(name, args)
        if command_id is None:
            self.show_toast(f'{COMMAND_LABELS.get(name, name)}: not connected', ui.RED)
            return
        self.pending[(link.name, command_id)] = name

    def show_toast(self, text: str, colour) -> None:
        self.toast = (text, colour, time.monotonic() + self.p['toast_duration'])

    def handle_results(self) -> None:
        for link in (self.app_link, self.sup_link):
            for result in link.pop_results():
                name = self.pending.pop((link.name, result.get('id')), result.get('command'))
                label = COMMAND_LABELS.get(name, name)
                if name == panel.SUP_CMD_GET_LOG:
                    if result.get('ok'):
                        self.log_lines = (result.get('data') or {}).get('lines') or []
                    else:
                        self.show_toast(f'Log: {result.get("error")}', ui.RED)
                    continue
                if not result.get('ok'):
                    self.show_toast(f'{label} failed: {result.get("error")}', ui.RED)
                    continue
                if name == panel.SUP_CMD_SHUTDOWN and self.p['shutdown_jetson_too']:
                    self.jetson_shutdown_at = time.monotonic() + self.p['jetson_shutdown_delay']
                    self.show_toast(f'RDK X3 shutting down, Jetson in {self.p["jetson_shutdown_delay"]:.0f} s',
                                    ui.YELLOW)
                elif name in (panel.SUP_CMD_REBOOT, panel.SUP_CMD_SHUTDOWN):
                    self.show_toast(f'{label}: started', ui.YELLOW)
                else:
                    self.show_toast(f'{label}: done', ui.GREEN)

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

    def shutdown_jetson_if_due(self) -> None:
        if self.jetson_shutdown_at is None or time.monotonic() < self.jetson_shutdown_at:
            return
        self.jetson_shutdown_at = None
        command = self.p['jetson_shutdown_command']
        try:
            subprocess.Popen(command)
        except Exception as e:
            print_exception(exception=e, message='Jetson shutdown failed')
            self.show_toast(f'Jetson shutdown failed: {e}', ui.RED)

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
                    try:
                        button.action()
                    except Exception as e:
                        print_exception(exception=e, message=f'Panel button "{button.key}" failed')
                self.pressed_key = None
        return True

    # ------------------------------------------------------------------ layout

    def layout(self) -> dict:
        mm = self.geometry.mm
        width, height = self.logical
        margin, gap = mm(1.5), mm(1.2)
        landscape = width > height
        stop_size = mm(14)
        top = pygame.Rect(margin, margin, width - 2 * margin, mm(8))
        if landscape:
            # STOP as a column on the right, everything else on the left
            stop = pygame.Rect(width - margin - mm(24), top.bottom + gap, mm(24), height - top.bottom - gap - margin)
            left_width = stop.left - gap - margin
        else:
            stop = pygame.Rect(margin, height - margin - stop_size, width - 2 * margin, stop_size)
            left_width = width - 2 * margin
        tabs = pygame.Rect(margin, top.bottom + gap, left_width, mm(9))
        bottom = stop.top - gap if not landscape else height - margin
        toast = pygame.Rect(margin, bottom - mm(5), left_width, mm(5))
        content = pygame.Rect(margin, tabs.bottom + gap, left_width, toast.top - gap - tabs.bottom - gap)
        return {'top': top, 'tabs': tabs, 'content': content, 'toast': toast, 'stop': stop, 'gap': gap}

    # ------------------------------------------------------------------ drawing

    def draw(self) -> None:
        mm = self.geometry.mm
        self.surface.fill(ui.BACKGROUND)
        self.buttons = []
        areas = self.layout()
        self.draw_top_bar(areas['top'])
        self.draw_tabs(areas['tabs'], areas['gap'])
        page = {TAB_STATUS: self.draw_status, TAB_CONTROLS: self.draw_controls,
                TAB_THREADS: self.draw_threads, TAB_SYSTEM: self.draw_system}[self.tab]
        page(areas['content'], areas['gap'])
        self.draw_toast(areas['toast'])
        connected = self.app_link.state() != links.STATE_DOWN
        self.buttons.append(ui.Button('stop', areas['stop'], 'STOP' if connected else 'STOP (no main app)',
                                      action=lambda: self.send(self.app_link, panel.CMD_STOP),
                                      colour=ui.STOP_RED, enabled=connected))
        radius = mm(1.2)
        for button in self.buttons:
            font = self.big_font if button.key == 'stop' else self.font
            button.draw(self.surface, font, self.small_font, button.key == self.pressed_key, radius)
        image = ui.present(self.surface, self.rotation)
        if self.window_scale != 1:
            image = pygame.transform.smoothscale(image, self.window.get_size())
        self.window.blit(image, (0, 0))
        pygame.display.flip()

    def draw_pill(self, x: int, centre_y: int, text: str, state: str) -> int:
        mm = self.geometry.mm
        colour = {links.STATE_OK: ui.GREEN, links.STATE_STALE: ui.YELLOW}.get(state, ui.RED)
        width = self.small_font.size(text)[0] + mm(3)
        rect = pygame.Rect(x, centre_y - mm(2.5), width, mm(5))
        pygame.draw.rect(self.surface, colour, rect, border_radius=mm(2.5))
        ui.draw_text(self.surface, self.small_font, text, ui.TEXT, rect.center, 'centre')
        return rect.right + mm(1.5)

    def draw_top_bar(self, area) -> None:
        app_state, sup_state = self.app_link.state(), self.sup_link.state()
        x = self.draw_pill(area.left, area.centery, 'APP', app_state)
        x = self.draw_pill(x, area.centery, 'RDK X3', sup_state)
        if app_state == links.STATE_DOWN and sup_state == links.STATE_DOWN:
            ui.draw_text(self.surface, self.small_font, 'RDK X3 unreachable', ui.RED, (x, area.centery))
        elif app_state != links.STATE_OK and sup_state == links.STATE_OK:
            ui.draw_text(self.surface, self.small_font, 'main app down', ui.YELLOW, (x, area.centery))
        voltage = get(self.app_link.status(), 'robot', 'battery_voltage')
        if voltage:
            low, high = self.p['battery_min_voltage'], self.p['battery_max_voltage']
            percent = max(0, min(100, round((voltage - low) / (high - low) * 100)))
            colour = ui.RED if percent < 20 else ui.YELLOW if percent < 40 else ui.TEXT
            text = f'{voltage:.1f} V  {percent}%'
        else:
            colour, text = ui.TEXT_DIM, f'{UNKNOWN} V'
        ui.draw_text(self.surface, self.font, text, colour, (area.right, area.centery), 'right')

    def draw_tabs(self, area, gap) -> None:
        for tab, rect in zip(TABS, ui.grid(area, len(TABS), 1, gap)):
            colour = ui.BLUE if tab == self.tab else ui.PANEL
            self.buttons.append(ui.Button('tab_' + tab, rect, tab, action=lambda t=tab: self.select_tab(t),
                                          colour=colour))

    def select_tab(self, tab: str) -> None:
        self.tab = tab
        self.confirm_key = None
        if tab == TAB_SYSTEM:
            self.request_log()

    def request_log(self) -> None:
        self.send(self.sup_link, panel.SUP_CMD_GET_LOG, {'lines': self.p['log_lines']})

    def draw_toast(self, area) -> None:
        if self.toast is None:
            return
        text, colour, until = self.toast
        if time.monotonic() > until:
            self.toast = None
            return
        ui.draw_text(self.surface, self.font, text, colour, (area.left, area.centery), max_width=area.width)

    def flow_rows(self, area, rows: list, row_height: int, column_gap: int) -> int:
        """Draw rows top to bottom, wrapping into further columns when the area is too short (landscape).
        A row is ('header', text) or (label, value[, colour]). Returns how many rows did not fit."""
        per_column = max(1, area.height // row_height)
        # a section header never ends a column: push it to the top of the next one
        placed = []
        for row in rows:
            if row[0] == 'header' and len(placed) % per_column == per_column - 1:
                placed.append(('spacer',))
            placed.append(row)
        rows = placed
        columns = max(1, min(-(-len(rows) // per_column), max(1, area.width // self.geometry.mm(38))))
        column_width = (area.width - column_gap * (columns - 1)) // columns
        label_width = int(column_width * 0.42)
        shown = 0
        for index, row in enumerate(rows[:per_column * columns]):
            column, line = divmod(index, per_column)
            x = area.left + column * (column_width + column_gap)
            y = area.top + line * row_height + row_height // 2
            if row[0] == 'spacer':
                pass
            elif row[0] == 'header':
                ui.draw_text(self.surface, self.font, row[1], ui.BLUE, (x, y), max_width=column_width)
            else:
                label, value = row[0], row[1]
                colour = row[2] if len(row) > 2 else ui.TEXT
                ui.draw_text(self.surface, self.small_font, label, ui.TEXT_DIM, (x, y), max_width=label_width)
                ui.draw_text(self.surface, self.font, value, colour, (x + label_width, y),
                             max_width=column_width - label_width)
            shown += 1
        return len(rows) - shown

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
        # related values share a row, so the whole page fits the portrait screen without scrolling
        rows = [
            ('header', 'Robot'),
            ('Mode', f'{value("mode")}' + (f' / {sub_mode}' if sub_mode else '')),
            ('Target / speed', f'{value("target")} / {value("speed_coefficient")}'),
            ('Vision model', model_name(get(robot, 'vision_model'))),
            ('ROS2 / lidar / hotspot', ' / '.join(on_off(get(robot, key))
                                                  for key in ('ros2_vr', 'lidar_listener', 'hotspot'))),
            ('Headlight / voice', f'{headlight} / {voice_text}'),
            ('Controllers / Jetson', f'{value("connected_controllers")} / '
                                     f'{on_off(get(robot, "jetson_command_link"))}'),
            ('header', 'RDK X3'),
            ('CPU / RAM / temp', f'{percent(get(system, "cpu_percent"))} / {percent(get(system, "ram", "percent"))}'
                                 f' / {celsius(get(system, "temperature_c"))}'),
            ('Disk / uptime', f'{percent(get(system, "disk", "percent"))} / {duration(get(system, "uptime"))}'),
        ]
        for interface, address in sorted((get(system, 'ips') or {}).items()):
            rows.append((interface, address))
        tailscale = get(system, 'tailscale')
        rows.append(('Tailscale', UNKNOWN if not tailscale else
                     ', '.join([str(tailscale.get('state'))] + list(tailscale.get('ips') or []))))
        main_app = get(system, 'main_app')
        if main_app:
            restarts = main_app.get('restarts')
            text = f'{main_app.get("state")}' + ('' if restarts is None else f', {restarts} restarts')
            colour = ui.GREEN if main_app.get('state') == 'active' else ui.RED
            rows.append(('Main app', text, colour))
        else:
            rows.append(('Main app', UNKNOWN))
        jetson = self.jetson.read()
        rows += [
            ('header', 'Jetson'),
            ('CPU / RAM / temp', f'{percent(jetson.get("cpu_percent"))} / {percent(jetson.get("ram_percent"))}'
                                 f' / {celsius(jetson.get("temperature_c"))}'),
        ]
        self.flow_rows(area, rows, self.geometry.mm(self.p['row_mm']), gap * 3)

    def draw_controls(self, area, gap) -> None:
        robot = get(self.app_link.status(), 'robot')
        connected = self.app_link.state() != links.STATE_DOWN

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
        # in landscape the rows are split into two blocks side by side
        min_row = self.geometry.mm(9)
        blocks = 2 if area.height < len(rows) * (min_row + gap) and area.width > area.height else 1
        per_block = -(-len(rows) // blocks)
        block_width = (area.width - gap * 3 * (blocks - 1)) // blocks
        for block in range(blocks):
            block_rows = rows[block * per_block:(block + 1) * per_block]
            block_area = pygame.Rect(area.left + block * (block_width + gap * 3), area.top, block_width,
                                     min(area.height, len(block_rows) * self.geometry.mm(14)))
            cells = ui.grid(block_area, 3, len(block_rows), gap)
            for row_index, row in enumerate(block_rows):
                for column, (key, label, sublabel, name, colour) in enumerate(row):
                    rect = cells[row_index * 3 + column]
                    if name is None:  # a value cell between its two buttons
                        ui.draw_text(self.surface, self.small_font, label, ui.TEXT_DIM,
                                     (rect.centerx, rect.top + rect.height * 0.3), 'centre', rect.width)
                        ui.draw_text(self.surface, self.font, sublabel, ui.TEXT,
                                     (rect.centerx, rect.top + rect.height * 0.65), 'centre', rect.width)
                        continue
                    self.buttons.append(ui.Button(key, rect, label, action=command(name), colour=colour,
                                                  sublabel=sublabel))

    def draw_threads(self, area, gap) -> None:
        status = self.app_link.status()
        if status is None:
            ui.draw_text(self.surface, self.font, 'Main app not connected', ui.TEXT_DIM, (area.left, area.top + 20))
            return
        # worst first (error, warning, stopped, ok), so whatever does not fit at the bottom is the healthiest
        threads = sorted(status.get('threads') or [],
                         key=lambda row: (_STATE_ORDER.get(row.get('state'), 9), row.get('name', '')))
        summary = status.get('threads_summary') or {}
        mm = self.geometry.mm
        header = '  '.join(f'{state} {summary[state]}' for state in ('error', 'warning', 'stopped', 'ok')
                           if summary.get(state))
        ui.draw_text(self.surface, self.font, header or 'no threads', ui.TEXT, (area.left, area.top + mm(2.5)))
        row_height = mm(self.p['row_mm'])
        # two columns when the area is wide (landscape)
        columns = 2 if area.width >= mm(70) and area.width > area.height else 1
        column_width = (area.width - gap * 3 * (columns - 1)) // columns
        column, top = 0, area.top + mm(6)
        y = top
        hidden = []
        for index, row in enumerate(threads):
            lines = 2 if row.get('state') != 'ok' and (row.get('reason') or row.get('last_error')) else 1
            if y + lines * row_height > area.bottom - row_height:
                if column + 1 < columns:
                    column, y = column + 1, top
                else:
                    # hide this row and every row after it: a shorter, healthier row further down must never
                    # take the place of a problem row that did not fit
                    hidden = threads[index:]
                    break
            left = area.left + column * (column_width + gap * 3)
            right = left + column_width
            centre = y + row_height // 2
            colour = ui.STATE_COLOURS.get(row.get('state'), ui.GREY)
            pygame.draw.circle(self.surface, colour, (left + mm(1.5), centre), mm(1.2))
            ui.draw_text(self.surface, self.font, row.get('name', '?'), ui.TEXT, (left + mm(4), centre),
                         max_width=column_width - mm(16))
            # time since the last beat, only where it means something: a healthy thread that waits for events
            # (a button, a connection) is legitimately silent for hours
            since = row.get('seconds_since_beat')
            if row.get('state') != 'ok' and since is not None:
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
        sup_ok = self.sup_link.state() != links.STATE_DOWN

        def danger(key, label, name, args=None):
            def action():
                if self.confirmed(key):
                    self.send(self.sup_link, name, args)
            return ui.Button(key, (0, 0, 0, 0), self.arm_label(key, label), action=action if sup_ok else None,
                             colour=ui.RED if self.confirm_key == key else ui.PANEL)

        buttons = [
            danger('restart_app', 'Restart app', panel.SUP_CMD_RESTART_MAIN_APP),
            danger('reboot', 'Reboot RDK X3', panel.SUP_CMD_REBOOT, {'confirm': True}),
            danger('shutdown', 'Shut down all' if self.p['shutdown_jetson_too'] else 'Shut down RDK X3',
                   panel.SUP_CMD_SHUTDOWN, {'confirm': True}),
            ui.Button('refresh_log', (0, 0, 0, 0), 'Refresh log', action=self.request_log if sup_ok else None),
        ]
        columns = 2 if area.width < mm(90) else 4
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
            self.shutdown_jetson_if_due()
            self.draw()
            clock.tick(self.p['fps'])
        pygame.quit()


if __name__ == '__main__':
    PanelApp(load_config()).run()
