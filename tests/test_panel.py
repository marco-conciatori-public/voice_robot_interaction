"""
Tests of the touch panel (panel/) that run without the robot: the rotation maths, the link states against a fake
server on localhost, and a headless drawing pass over every page (SDL's dummy video driver, no window).
"""

import os
import json
import time
import socket
import threading
import subprocess

import pytest

os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
pygame = pytest.importorskip('pygame')

from robot_link import panel, protocol  # noqa: E402
from robot_link import status_link  # noqa: E402
from panel import ui  # noqa: E402
from panel import panel_app  # noqa: E402
from panel.frames import FrameClient  # noqa: E402
from panel.qr_scanner import QrScanner  # noqa: E402
from panel.wifi_page import JetsonWifi  # noqa: E402
from panel.screen_modes import EYES, HUD, APP, SLEEP  # noqa: E402


# ---------------------------------------------------------------------- rotation

@pytest.mark.parametrize('rotation', ui.ROTATIONS)
def test_to_logical_inverts_present(rotation):
    pygame.init()
    logical = ui.logical_size((7, 13), rotation)
    for point in [(0, 0), (3, 5), (logical[0] - 1, logical[1] - 1), (logical[0] - 1, 0)]:
        surface = pygame.Surface(logical)
        surface.fill((0, 0, 0))
        surface.set_at(point, (255, 255, 255))
        shown = ui.present(surface, rotation)
        assert shown.get_size() == (7, 13)
        native = [(x, y) for x in range(7) for y in range(13) if shown.get_at((x, y))[0] == 255]
        assert len(native) == 1
        assert ui.to_logical(native[0], logical, rotation) == point


def test_logical_size_swaps_for_landscape():
    assert ui.logical_size((720, 1280), 0) == (720, 1280)
    assert ui.logical_size((720, 1280), 90) == (1280, 720)


def tap_rotate_screen(app):
    """Tap Rotate screen where the picture shows it, as a finger does."""
    app.tab = panel_app.TAB_CONTROLS
    app.draw()
    centre = {button.key: button for button in app.buttons}['rotate_screen'].rect.center
    pygame.event.clear()
    touch(app, pygame.MOUSEBUTTONDOWN, centre, button=1)
    touch(app, pygame.MOUSEBUTTONUP, centre, button=1)
    app.handle_events()


@pytest.mark.parametrize('rotation', ui.ROTATIONS)
@pytest.mark.parametrize('connected', [True, False])
def test_rotate_screen_turns_the_picture_and_the_touch(rotation, connected):
    # the robot's links have no part in it: it works with the RDK X3 off too
    app = make_app(rotation, connected)
    tap_rotate_screen(app)
    assert app.rotation == (rotation + 180) % 360
    tap_rotate_screen(app)  # found under the finger again, on the turned screen
    assert app.rotation == rotation


def test_the_link_alert_does_not_cover_rotate_screen():
    app = make_app(270, connected=False)
    app.tab = panel_app.TAB_CONTROLS
    app.draw()
    button = {button.key: button for button in app.buttons}['rotate_screen']
    assert button.enabled
    assert button.rect.bottom <= app.layout()['content'].bottom - app.geometry.mm(6)


def test_rotate_screen_is_remembered(tmp_path):
    memory = str(tmp_path / 'output' / 'panel_rotation.json')
    assert make_app(270, rotation_memory=memory).rotation == 270  # never used: the config's
    tap_rotate_screen(make_app(270, rotation_memory=memory))
    assert make_app(270, rotation_memory=memory).rotation == 90
    # the screen mounted another way and the config changed for it: the config wins
    assert make_app(90, rotation_memory=memory).rotation == 90
    assert make_app(0, rotation_memory=memory).rotation == 0
    tap_rotate_screen(make_app(270, rotation_memory=memory))
    assert make_app(270, rotation_memory=memory).rotation == 270


@pytest.mark.parametrize('content', ['', '[]', '{"configured": 270}', 'half a fi'])
def test_an_unreadable_rotation_file_leaves_the_configs(tmp_path, content):
    memory = tmp_path / 'panel_rotation.json'
    memory.write_text(content, encoding='utf-8')
    assert make_app(270, rotation_memory=str(memory)).rotation == 270


# ---------------------------------------------------------------------- links

class FakeServer:
    """Accepts one panel, sends a status every interval and answers each command with a result."""

    def __init__(self, status_message, interval=0.05):
        self.status_message = status_message
        self.interval = interval
        self.sending = True
        self.commands = []
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        connection, _ = self.listener.accept()
        self.connection = connection

        def receive():
            while True:
                try:
                    message = protocol.recv_command(connection)
                except OSError:  # the test closed the connection on purpose
                    return
                if message is None:
                    return
                self.commands.append(message)
                protocol.send_command(connection, panel.MSG_COMMAND_RESULT,
                                      {'id': message['args'].get('id'), 'command': message['name'], 'ok': True,
                                       'error': None, 'data': None})
        threading.Thread(target=receive, daemon=True).start()
        seq = 0
        while True:
            if self.sending:
                seq += 1
                try:
                    protocol.send_command(connection, self.status_message, {'seq': seq})
                except OSError:
                    return
            time.sleep(self.interval)


def wait_for(condition, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_link_states_and_commands():
    server = FakeServer(panel.MSG_STATUS)
    link = status_link.Link('test', '127.0.0.1', server.port, panel.MSG_STATUS, heartbeat_timeout=0.3,
                      retry_interval=0.1)
    assert link.state() == status_link.STATE_DOWN and link.send('stop') is None
    link.start()
    assert wait_for(lambda: link.state() == status_link.STATE_OK)
    assert link.status()['seq'] >= 1

    command_id = link.send(panel.CMD_STOP)
    assert wait_for(lambda: server.commands)
    assert server.commands[0] == {'name': 'stop', 'args': {'id': command_id}}
    assert wait_for(lambda: link._results.qsize() > 0)
    assert link.pop_results()[0]['id'] == command_id

    server.sending = False  # connected but silent: the server hangs
    assert wait_for(lambda: link.state() == status_link.STATE_STALE)
    assert link.status() is None  # never a stale value

    # shutdown first: on Linux a plain close() does not end the connection while the fake server's receive
    # thread is still blocked reading from it, so the link would never see it go
    server.connection.shutdown(socket.SHUT_RDWR)
    server.connection.close()
    assert wait_for(lambda: link.state() == status_link.STATE_DOWN)


def test_link_passes_other_messages_to_on_message():
    server = FakeServer(panel.MSG_SYSTEM_STATUS)
    received = []
    link = status_link.Link('test', '127.0.0.1', server.port, panel.MSG_SYSTEM_STATUS, heartbeat_timeout=0.3,
                      retry_interval=0.1, on_message={panel.MSG_POWER_OFF: received.append})
    link.start()
    assert wait_for(lambda: link.state() == status_link.STATE_OK)
    protocol.send_command(server.connection, panel.MSG_POWER_OFF, {'reason': panel.POWER_OFF_REASON_BUTTONS})
    assert wait_for(lambda: received)
    assert received == [{'reason': panel.POWER_OFF_REASON_BUTTONS}]
    assert link.state() == status_link.STATE_OK  # still connected, statuses still read
    server.connection.shutdown(socket.SHUT_RDWR)
    server.connection.close()


# ---------------------------------------------------------------------- drawing

ROBOT_STATUS = {
    'seq': 1, 'time': 0, 'uptime': 100,
    'robot': {'mode': 'user_controlled', 'sub_mode': 'wheels', 'modes': [], 'target': 'person', 'targets': [],
              'vision_model': 'yolov8s_640x480_bernoulli2_nv12.bin', 'vision_models': [], 'speed_coefficient': 0.8,
              'battery_voltage': 7.5, 'battery_percent': 25, 'connected_controllers': 1, 'ros2_vr': 'inactive',
              'lidar_listener': 'processing', 'hotspot': 'inactive', 'headlight_on': True,
              'internal_light_effect': 0, 'voice_session_active': False, 'voice_session_source': None,
              'jetson_command_link': True},
    'threads': [{'name': 'task_%02d' % i, 'state': 'ok', 'reason': '', 'seconds_since_beat': 0.1,
                 'last_error': None} for i in range(16)]
    + [{'name': 'task_serial_receive', 'state': 'error', 'reason': 'thread died: Serial receive error: boom',
        'seconds_since_beat': 30.0, 'last_error': 'boom'}],
    'threads_summary': {'ok': 16, 'error': 1},
}
SYSTEM_STATUS = {
    'seq': 1, 'time': 0, 'uptime': 4000, 'cpu_percent': 5.0, 'load_average': [0.5, 0.5, 0.5],
    'ram': {'used_mb': 900, 'total_mb': 3900, 'percent': 23.0}, 'disk': {'used_gb': 15, 'total_gb': 115, 'percent': 13},
    'disk_errors': {'count': 0, 'last_error_time': None},
    'temperature_c': 39.3, 'ips': {'eth0': '192.168.10.11', 'wlan0': '192.168.1.10'},
    'tailscale': {'state': 'NeedsLogin', 'ips': []},
    'main_app': {'state': 'active', 'sub_state': 'running', 'pid': 1, 'restarts': 0, 'cpu_percent': 10, 'ram_mb': 300},
    'fan': {'state': 'active'},
}

JETSON_THREAD_NAMES = ('ethernet_client', 'ethernet_client_receiver', 'ethernet_client_sender', 'frame_streamer',
                       'link_power_off', 'main_loop', 'microphone_listener', 'panel_status_server',
                       'reasoning_service', 'tts_service', 'usb_camera')
JETSON_STATUS = {
    'seq': 1, 'time': 0, 'uptime': 100,
    'threads': [{'name': name, 'state': 'ok', 'reason': '', 'seconds_since_beat': 0.1, 'last_error': None}
                for name in JETSON_THREAD_NAMES],
    'threads_summary': {'ok': len(JETSON_THREAD_NAMES)},
}


class FakeLink:
    def __init__(self, name, status):
        self.name = name
        self._status = status
        self.sent = []

    def state(self):
        return status_link.STATE_OK if self._status else status_link.STATE_DOWN

    def status(self):
        return self._status

    def pop_results(self):
        return []

    def send(self, name, args=None):
        self.sent.append((name, args))
        return len(self.sent)


class FakeSubprocess:
    """Records the commands the panel would run on the Jetson instead of running them: the real ones reboot or
    power off the machine."""
    PIPE = None

    def __init__(self):
        self.ran = []
        self.fail = None  # a command that fails like systemctl does

    def Popen(self, command, **kwargs):
        self.ran.append(command)

    def run(self, command, **kwargs):
        self.ran.append(command)
        if command == self.fail:
            raise subprocess.CalledProcessError(1, command, stderr=b'Unit robot_main.service not loaded.')


@pytest.fixture(autouse=True)
def fake_subprocess(monkeypatch):
    fake = FakeSubprocess()
    monkeypatch.setattr(panel_app, 'subprocess', fake)
    return fake


def make_app(rotation, connected=True, jetson_app=True, mode=APP, rotation_memory=''):
    """The panel with fake links, showing mode: the app's pages unless told otherwise (it starts on the eyes)."""
    parameters = panel_app.load_config(rotation=rotation, rotation_memory=rotation_memory, fullscreen=False,
                                       window_scale=1.0)
    app = panel_app.PanelApp.__new__(panel_app.PanelApp)
    # build it without starting the real network links, nor the threads that run nmcli or OpenCV
    starts = [(cls, cls.start) for cls in (status_link.Link, FrameClient, JetsonWifi, QrScanner)]
    for cls, _ in starts:
        cls.start = lambda self: None
    try:
        app.__init__(parameters)
    finally:
        for cls, start in starts:
            cls.start = start
    app.app_link = FakeLink('main_app', ROBOT_STATUS if connected else None)
    app.sup_link = FakeLink('supervisor', SYSTEM_STATUS if connected else None)
    app.jetson_link = FakeLink('jetson_app', JETSON_STATUS if jetson_app else None)
    app.log_lines = ['Nov 28 23:50:11 ubuntu bash[1]: Panel server listening on 192.168.10.11:65436'] * 50
    if mode == APP:
        app.screen.open_app(time.monotonic())
    elif mode == SLEEP:
        app.screen.mode, app.screen.asleep_since = SLEEP, time.monotonic()
    else:
        app.screen.show(mode, time.monotonic())
    return app


@pytest.mark.parametrize('rotation', [0, 90])
@pytest.mark.parametrize('connected', [True, False])
def test_every_page_draws(rotation, connected):
    app = make_app(rotation, connected)
    for tab in panel_app.TABS:
        app.tab = tab
        app.draw()
        keys = [button.key for button in app.buttons]
        assert 'stop' in keys
        width, height = app.logical
        for button in app.buttons:  # every button inside the screen
            assert button.rect.left >= 0 and button.rect.top >= 0, button.key
            assert button.rect.right <= width and button.rect.bottom <= height, button.key


def test_stop_and_confirmation():
    app = make_app(0)
    app.tab = panel_app.TAB_SYSTEM
    app.draw()
    buttons = {button.key: button for button in app.buttons}
    buttons['stop'].action()
    assert app.app_link.sent == [(panel.CMD_STOP, None)]

    buttons['reboot'].action()  # first tap only arms it
    assert not [sent for sent in app.sup_link.sent if sent[0] == panel.SUP_CMD_REBOOT]
    buttons['reboot'].action()
    assert (panel.SUP_CMD_REBOOT, {'confirm': True}) in app.sup_link.sent


@pytest.mark.parametrize('shutdown_jetson_too', [True, False])
def test_power_off_notice_shuts_the_jetson_down_after_the_delay(shutdown_jetson_too):
    # however the robot shutdown was asked (here, or the robot's body buttons), the supervisor's notice decides
    app = make_app(0)
    app.p['shutdown_jetson_too'] = shutdown_jetson_too
    app.handle_power_off()
    assert app.jetson_shutdown_at is None and app.popup is None  # nothing announced yet
    app.on_power_off({'reason': panel.POWER_OFF_REASON_BUTTONS})
    app.handle_power_off()
    assert (app.jetson_shutdown_at is not None) == shutdown_jetson_too
    assert app.popup is not None and 'shutting down' in app.popup[0].lower()
    assert app.power_off_notice is None  # handled once


def system_page(app) -> dict:
    """Draw the System page and return its buttons by key."""
    app.tab = panel_app.TAB_SYSTEM
    app.draw()
    return {button.key: button for button in app.buttons}


def tap(app, key: str) -> None:
    """A tap on a System page button, as a press on the screen runs it (action_key set)."""
    app.action_key = key
    try:
        system_page(app)[key].action()
    finally:
        app.action_key = None


def tap_twice(app, key: str) -> None:
    """A dangerous button's two taps: the first arms it, the second runs it."""
    tap(app, key)
    tap(app, key)


@pytest.mark.parametrize('connected', [True, False])
@pytest.mark.parametrize('jetson_actions', [True, False])
def test_system_buttons_say_which_board_they_act_on(connected, jetson_actions):
    app = make_app(90, connected=connected)
    app.p['jetson_actions'] = jetson_actions  # on the PC (windows: section) the config turns it off
    app.p['shutdown_jetson_too'] = True
    buttons = system_page(app)
    shown = {key: (button.sublabel, button.enabled) for key, button in buttons.items()
             if key in ('restart_app', 'reboot', 'reboot_jetson', 'shutdown', 'shutdown_jetson')}
    expected = {
        # (RDK X3 reachable, panel on the Jetson)
        (True, True): {'restart_app': ('both', True), 'reboot': ('RDK X3', True),
                       'reboot_jetson': ('Jetson', True), 'shutdown': ('all', True)},
        (False, True): {'restart_app': ('Jetson', True), 'reboot': ('RDK X3', False),
                        'reboot_jetson': ('Jetson', True), 'shutdown_jetson': ('Jetson', True)},
        (True, False): {'restart_app': ('RDK X3', True), 'reboot': ('RDK X3', True),
                        'reboot_jetson': ('Jetson', False), 'shutdown': ('all', True)},
        (False, False): {'restart_app': ('RDK X3', False), 'reboot': ('RDK X3', False),
                         'reboot_jetson': ('Jetson', False), 'shutdown': ('all', False)},
    }[(connected, jetson_actions)]
    assert shown == expected
    assert 'refresh_log' not in buttons  # the log refreshes itself


def test_restart_app_restarts_both_main_programs(fake_subprocess):
    app = make_app(90)
    app.p['jetson_actions'] = True
    tap(app, 'restart_app')  # first tap only arms it
    assert app.sup_link.sent == [] and fake_subprocess.ran == []
    tap(app, 'restart_app')
    assert app.sup_link.sent == [(panel.SUP_CMD_RESTART_MAIN_APP, None)]
    # reset-failed before the restart, so a main program systemd gave up on comes back too
    assert fake_subprocess.ran == app.p['jetson_app_restart_commands']
    assert [command[2] for command in fake_subprocess.ran] == ['reset-failed', 'restart']
    assert 'restart_app' in app.flash and app.popup is None


def test_restart_app_with_the_rdk_x3_unreachable_restarts_the_jetson_alone(fake_subprocess):
    app = make_app(90, connected=False)
    app.p['jetson_actions'] = True
    tap_twice(app, 'restart_app')
    assert app.sup_link.sent == [] and app.popup is None  # no "not connected" for the RDK X3 half
    assert fake_subprocess.ran == app.p['jetson_app_restart_commands']


def test_a_failed_jetson_app_restart_says_why(fake_subprocess):
    app = make_app(90)
    app.p['jetson_actions'] = True
    fake_subprocess.fail = app.p['jetson_app_restart_commands'][0]
    tap_twice(app, 'restart_app')
    assert fake_subprocess.ran == [fake_subprocess.fail]  # stops at the first failure
    assert app.popup is not None and 'not loaded' in app.popup[0]
    assert 'restart_app' not in app.flash


def test_reboot_jetson(fake_subprocess):
    app = make_app(90)
    app.p['jetson_actions'] = True
    tap(app, 'reboot_jetson')  # first tap only arms it
    assert fake_subprocess.ran == []
    tap(app, 'reboot_jetson')
    assert fake_subprocess.ran == [app.p['jetson_reboot_command']] and app.sup_link.sent == []
    assert 'jetson' in app.popup[0].lower()


def test_shutdown_with_the_rdk_x3_unreachable_powers_off_the_jetson_alone():
    app = make_app(90, connected=False)
    app.p['jetson_actions'] = True
    button = system_page(app)['shutdown_jetson']
    button.action()  # first tap only arms it
    assert app.jetson_shutdown_at is None
    button.action()
    assert app.jetson_shutdown_at is not None and app.sup_link.sent == []
    assert 'jetson' in app.popup[0].lower()


def test_shutdown_armed_for_the_jetson_alone_does_not_confirm_the_robot_shutdown():
    # the link comes back between the two taps: the second tap only arms the shutdown of both boards
    app = make_app(90, connected=False)
    app.p['jetson_actions'] = True
    system_page(app)['shutdown_jetson'].action()
    app.sup_link = FakeLink('supervisor', SYSTEM_STATUS)
    system_page(app)['shutdown'].action()
    assert app.sup_link.sent == [] and app.jetson_shutdown_at is None


def test_the_log_refreshes_itself_only_while_the_system_page_is_shown(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(panel_app.time, 'monotonic', lambda: now[0])
    app = make_app(90)

    def requests():
        return sum(1 for name, _ in app.sup_link.sent if name == panel.SUP_CMD_GET_LOG)

    app.refresh_log_if_due()
    assert requests() == 0  # Status page
    app.select_tab(panel_app.TAB_SYSTEM)
    app.refresh_log_if_due()
    app.refresh_log_if_due()
    assert requests() == 1  # at once when the page opens, then not again before the interval
    now[0] += app.p['log_refresh_interval']
    app.refresh_log_if_due()
    assert requests() == 2
    app.select_tab(panel_app.TAB_STATUS)
    now[0] += app.p['log_refresh_interval']
    app.refresh_log_if_due()
    assert requests() == 2
    app.select_tab(panel_app.TAB_SYSTEM)  # back on the page: fetched at once again
    app.refresh_log_if_due()
    assert requests() == 3
    app.sup_link = FakeLink('supervisor', None)
    now[0] += app.p['log_refresh_interval']
    app.refresh_log_if_due()
    assert app.sup_link.sent == [] and app.popup is None  # no "not connected" popup every few seconds


def test_status_is_json_shaped():
    # the fixtures above mirror the server messages; keep them serialisable like the real ones
    json.dumps(ROBOT_STATUS)
    json.dumps(SYSTEM_STATUS)


def draw_threads_page(app, monkeypatch) -> list:
    """Draw the Threads page; return every text drawn, with its position."""
    drawn = []
    original = ui.draw_text

    def spy(surface, font, text, colour, position, *args, **kwargs):
        drawn.append((str(text), position))
        return original(surface, font, text, colour, position, *args, **kwargs)

    monkeypatch.setattr(ui, 'draw_text', spy)
    app.tab = panel_app.TAB_THREADS
    app.draw()
    return drawn


@pytest.mark.parametrize('rotation', [0, 90])
def test_threads_page_shows_both_main_programs(monkeypatch, rotation):
    texts = [text for text, _ in draw_threads_page(make_app(rotation), monkeypatch)]
    assert 'RDK X3' in texts and 'Jetson' in texts
    assert 'task_serial_receive' in texts  # the RDK X3 problem row, first of its section
    assert 'ethernet_client' in texts  # the first Jetson row


@pytest.mark.parametrize('rotation', [0, 90])
def test_the_jetson_threads_stay_on_screen_with_the_rdk_x3_unreachable(monkeypatch, rotation):
    app = make_app(rotation, connected=False)
    drawn = draw_threads_page(app, monkeypatch)
    texts = [text for text, _ in drawn]
    assert 'unreachable' in texts
    assert not [text for text in texts if text.startswith('task_')]  # no guessed RDK X3 rows
    jetson_rows = [(text, position) for text, position in drawn if text in JETSON_THREAD_NAMES]
    assert len(jetson_rows) >= 4
    if rotation == 90:
        # landscape: none under the "RDK X3 unreachable" strip over the bottom of the page
        strip_top = app.layout()['content'].bottom - app.geometry.mm(6)
        assert all(position[1] < strip_top for _, position in jetson_rows)


@pytest.mark.parametrize('connected, expected', [(True, 'main app down'), (False, 'unreachable')])
def test_the_rdk_x3_section_says_why_it_is_empty(monkeypatch, connected, expected):
    app = make_app(90)
    app.app_link = FakeLink('main_app', None)  # the supervisor (RDK X3 pill) still answers when connected
    app.sup_link = FakeLink('supervisor', SYSTEM_STATUS if connected else None)
    assert expected in [text for text, _ in draw_threads_page(app, monkeypatch)]


def test_the_jetson_section_says_when_its_program_is_not_running(monkeypatch):
    texts = [text for text, _ in draw_threads_page(make_app(90, jetson_app=False), monkeypatch)]
    assert 'main program not running' in texts and 'task_serial_receive' in texts


def test_threads_page_never_hides_a_problem_behind_a_healthy_thread():
    app = make_app(0)
    app.tab = panel_app.TAB_THREADS
    many_problems = [{'name': 'bad_%02d' % i, 'state': 'error', 'reason': 'thread died: boom',
                      'seconds_since_beat': 9.0, 'last_error': 'boom'} for i in range(12)]
    status = dict(ROBOT_STATUS, threads=ROBOT_STATUS['threads'] + many_problems)
    app.app_link = FakeLink('main_app', status)
    drawn = []
    original = panel_app.ui.draw_text

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    panel_app.ui.draw_text = spy
    try:
        app.draw()
    finally:
        panel_app.ui.draw_text = original
    names = [text for text in drawn if text.startswith(('bad_', 'task_'))]
    # every problem row shown comes before any healthy one, and the summary says problems are hidden
    first_ok = next((i for i, name in enumerate(names) if name.startswith('task_')), len(names))
    assert all(name.startswith('bad_') for name in names[:first_ok])
    assert not any(name.startswith('bad_') for name in names[first_ok:])
    assert any('not ok' in text for text in drawn)


def touch(app, kind, logical_point, **extra):
    """A touch event at a point of the logical surface, as the display reports it."""
    native = ui.native_rect((logical_point[0], logical_point[1], 1, 1), app.logical, app.rotation).topleft
    native = (round(native[0] * app.window_scale), round(native[1] * app.window_scale))
    pygame.event.post(pygame.event.Event(kind, pos=native, **extra))


def drag(app, start, end, steps=4):
    pygame.event.clear()
    touch(app, pygame.MOUSEBUTTONDOWN, start, button=1)
    for step in range(1, steps + 1):
        point = (start[0] + (end[0] - start[0]) * step // steps, start[1] + (end[1] - start[1]) * step // steps)
        touch(app, pygame.MOUSEMOTION, point, rel=(0, 0), buttons=(1, 0, 0))
    touch(app, pygame.MOUSEBUTTONUP, end, button=1)
    app.handle_events()


def drawn_texts(app, monkeypatch) -> list:
    drawn = []
    original = ui.draw_text

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    monkeypatch.setattr(ui, 'draw_text', spy)
    app.draw()
    monkeypatch.setattr(ui, 'draw_text', original)
    return drawn


@pytest.mark.parametrize('rotation', [0, 90])
def test_a_long_thread_list_scrolls_under_a_finger(monkeypatch, rotation):
    app = make_app(rotation)
    app.select_tab(panel_app.TAB_THREADS)
    many = [{'name': 'zz_task_%02d' % i, 'state': 'ok', 'reason': '', 'seconds_since_beat': 0.1, 'last_error': None}
            for i in range(30)]
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, threads=ROBOT_STATUS['threads'] + many))
    texts = drawn_texts(app, monkeypatch)
    assert 'task_serial_receive' in texts and 'zz_task_29' not in texts
    assert any(text.startswith('+') and 'more below' in text for text in texts)
    rect, limit = app.thread_lists['RDK X3']
    assert limit > 0
    # the finger up, by more than the whole list: its end, no further
    start = (rect.centerx, rect.bottom - app.geometry.mm(8))
    drag(app, start, (start[0], start[1] - 3 * limit))
    assert app.thread_scroll['RDK X3'] == limit and app.drag is None
    texts = drawn_texts(app, monkeypatch)
    assert 'zz_task_29' in texts and 'task_serial_receive' not in texts
    assert any(text.startswith('end of the list') for text in texts)
    # and back down: the top again, where the problems are
    drag(app, start, (start[0], start[1] + 3 * limit))
    assert app.thread_scroll['RDK X3'] == 0
    assert 'task_serial_receive' in drawn_texts(app, monkeypatch)


def test_a_thread_list_that_fits_does_not_scroll(monkeypatch):
    app = make_app(90)
    app.select_tab(panel_app.TAB_THREADS)
    app.draw()
    rect, limit = app.thread_lists['Jetson']
    assert limit == 0
    drag(app, rect.center, (rect.centerx, rect.top))
    assert app.thread_scroll.get('Jetson', 0) == 0


def test_the_threads_page_opens_at_the_top_and_a_drag_elsewhere_scrolls_nothing(monkeypatch):
    app = make_app(90)
    app.select_tab(panel_app.TAB_THREADS)
    app.draw()
    app.thread_scroll['RDK X3'] = 30
    app.select_tab(panel_app.TAB_STATUS)
    app.select_tab(panel_app.TAB_THREADS)
    assert app.thread_scroll == {}
    app.draw()
    stop = {button.key: button for button in app.buttons}['stop'].rect
    drag(app, stop.center, (stop.centerx, stop.top))
    assert app.drag is None and app.thread_scroll['RDK X3'] == 0


@pytest.mark.parametrize('shutdown_jetson_too', [True, False])
def test_landscape_cuts_no_text(monkeypatch, shutdown_jetson_too):
    """Landscape is the mounting: with ordinary values no page shortens a text with '...'."""
    app = make_app(90)
    app.p['shutdown_jetson_too'] = shutdown_jetson_too
    app.log_lines = ['Nov 30 10:12:01 ubuntu bash[1]: short line']
    cut = []
    original = ui.fit_text

    def spy(font, text, max_width):
        result = original(font, text, max_width)
        if result != text:
            cut.append(text)
        return result

    monkeypatch.setattr(ui, 'fit_text', spy)
    for robot in (ROBOT_STATUS['robot'], dict(ROBOT_STATUS['robot'], mode='autonomous', sub_mode='drafting')):
        app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=robot))
        for tab in panel_app.TABS:
            app.tab = tab
            app.draw()
    # an exception message can be any length: only its start is shown
    reasons = {row['reason'] for row in ROBOT_STATUS['threads']}
    cut = [text for text in cut if text not in reasons]
    assert not cut, cut


@pytest.mark.parametrize('rotation', [0, 90])
@pytest.mark.parametrize('rdk_x3_count, jetson_count, portrait, landscape', [
    (0, 396, ['0 / 396, last '], ['0', '396, last ']),
    (7, 0, ['7, last ', ' / 0'], ['7, last ', '0']),
    (None, 0, ['-- / 0'], ['--', '0'])])
def test_status_shows_disk_errors_in_full(monkeypatch, rotation, rdk_x3_count, jetson_count, portrait, landscape):
    """Both drive error counts are on the Status page in both layouts, red when above 0, and not shortened."""
    def errors(count):
        return None if count is None else {'count': count, 'last_error_time': 1796163258 if count else None}

    monkeypatch.setattr(panel_app, 'root_disk_errors', lambda: errors(jetson_count))
    app = make_app(rotation)
    app.sup_link = FakeLink('supervisor', dict(SYSTEM_STATUS, disk_errors=errors(rdk_x3_count)))
    app.jetson._read_at = None
    drawn, cut = [], []
    original_fit, original_draw = ui.fit_text, ui.draw_text

    def fit_spy(font, text, max_width):
        result = original_fit(font, text, max_width)
        if result != text:
            cut.append(text)
        return result

    def draw_spy(surface, font, text, colour, *args, **kwargs):
        drawn.append((str(text), colour))
        return original_draw(surface, font, text, colour, *args, **kwargs)

    monkeypatch.setattr(ui, 'fit_text', fit_spy)
    monkeypatch.setattr(ui, 'draw_text', draw_spy)
    app.tab = panel_app.TAB_STATUS
    app.draw()
    texts = [text for text, _ in drawn]
    labels = ['Disk errors X3 / Jetson'] if rotation == 0 else ['Disk errors', 'Disk errors']
    assert [text for text in texts if text.startswith('Disk errors')] == labels, texts
    assert not [text for text in cut if 'Disk' in text or 'last' in text], cut
    # the value drawn right after each label
    values = [texts[i + 1] for i, text in enumerate(texts[:-1]) if text.startswith('Disk errors')]
    for value, expected in zip(values * 2 if rotation == 0 else values, portrait if rotation == 0 else landscape):
        assert expected in value, (expected, values)
    colours = {text: colour for text, colour in drawn}
    any_errors = bool(rdk_x3_count) or bool(jetson_count)
    assert any(colours[value] == ui.RED for value in values) == any_errors, values


def test_disk_errors_text():
    assert panel_app.disk_errors_text(None) == (panel_app.UNKNOWN, ui.TEXT)
    assert panel_app.disk_errors_text({'count': 0, 'last_error_time': None}) == ('0', ui.GREEN)
    text, colour = panel_app.disk_errors_text({'count': 2, 'last_error_time': 1796163258})
    assert text.startswith('2, last ') and colour == ui.RED


def test_landscape_status_shows_the_model_on_two_lines_and_every_row():
    app = make_app(90)
    app.tab = panel_app.TAB_STATUS
    drawn = []
    original = panel_app.ui.draw_text

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    panel_app.ui.draw_text = spy
    try:
        app.draw()
    finally:
        panel_app.ui.draw_text = original
    assert 'yolov8s_640x480_' in drawn and 'bernoulli2_nv12' in drawn
    assert 'Controllers' in drawn and 'Link' in drawn  # the extra line pushes no row off the page


def test_a_tailscale_ipv6_address_does_not_squeeze_the_robot_column():
    app = make_app(90)
    app.tab = panel_app.TAB_STATUS
    system = dict(SYSTEM_STATUS, tailscale={'state': 'Running',
                                            'ips': ['100.70.196.68', 'fd7a:115c:a1e0::6a01:c444']})
    app.sup_link = FakeLink('supervisor', system)
    drawn = []
    original = panel_app.ui.draw_text

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    panel_app.ui.draw_text = spy
    try:
        app.draw()
    finally:
        panel_app.ui.draw_text = original
    assert 'Running, 100.70.196.68' in drawn and 'user_controlled' in drawn


def test_split_in_two():
    pygame.font.init()
    font = pygame.font.Font(None, 30)
    assert ui.split_in_two(font, 'yolov8s_640x480_bernoulli2_nv12') == ['yolov8s_640x480_', 'bernoulli2_nv12']
    assert ui.split_in_two(font, 'person') == ['person']


def press(app, key):
    """Tap the button with this key, as handle_events does."""
    button = next(button for button in app.buttons if button.key == key)
    app.action_key = button.key
    try:
        button.action()
    finally:
        app.action_key = None


def test_success_flashes_the_button_and_failure_shows_a_popup():
    app = make_app(90)
    app.tab = panel_app.TAB_CONTROLS
    app.draw()
    press(app, 'speed_up')
    press(app, 'lidar')
    (speed_id, lidar_id) = [index + 1 for index in range(len(app.app_link.sent))]
    app.app_link.pop_results = lambda: [
        {'id': speed_id, 'command': panel.CMD_SPEED_UP, 'ok': True, 'error': None},
        {'id': lidar_id, 'command': panel.CMD_TOGGLE_LIDAR, 'ok': False, 'error': 'RuntimeError: no lidar'}]
    app.handle_results()
    assert list(app.flash) == ['speed_up']  # only the button that succeeded
    assert app.popup is not None and 'Lidar failed' in app.popup[0] and app.popup[1] == ui.RED
    app.draw()
    buttons = {button.key: button for button in app.buttons}
    assert buttons['speed_up'].colour == ui.GREEN
    # the popup takes the tap over the buttons under it, never over STOP, and a tap closes it
    popup = buttons['popup']
    assert app.buttons[0] is popup and not popup.rect.colliderect(buttons['stop'].rect)
    press(app, 'popup')
    assert app.popup is None


@pytest.mark.parametrize('rotation', [0, 90])
def test_page_and_stop_use_the_whole_height(rotation):
    app = make_app(rotation)
    app.tab = panel_app.TAB_CONTROLS
    app.draw()
    areas = app.layout()
    width, height = app.logical
    margin = areas['top'].top if rotation == 0 else areas['nav'].top
    bottom = height - margin
    assert areas['stop'].bottom == bottom
    if rotation == 90:
        assert areas['content'].bottom == areas['nav'].bottom == bottom
        page = [button.rect for button in app.buttons if button.key != 'stop' and not button.key.startswith('tab_')]
        assert max(rect.bottom for rect in page) == areas['stop'].bottom


def test_landscape_link_alert_is_shown():
    app = make_app(90, connected=False)
    drawn = []
    original = panel_app.ui.draw_text

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    panel_app.ui.draw_text = spy
    try:
        app.draw()
    finally:
        panel_app.ui.draw_text = original
    assert 'RDK X3 unreachable' in drawn
