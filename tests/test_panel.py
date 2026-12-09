"""
Tests of the touch panel (panel/) that run without the robot: the rotation maths, the link states against a fake
server on localhost, and a headless drawing pass over every page (SDL's dummy video driver, no window).
"""

import os
import json
import time
import socket
import threading

import pytest

os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
pygame = pytest.importorskip('pygame')

from robot_link import panel, protocol  # noqa: E402
from robot_link import status_link  # noqa: E402
from panel import ui  # noqa: E402
from panel import panel_app  # noqa: E402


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
              'battery_voltage': 7.5, 'connected_controllers': 1, 'ros2_vr': 'inactive',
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


def make_app(rotation, connected=True):
    parameters = panel_app.load_config(rotation=rotation, fullscreen=False, window_scale=1.0)
    app = panel_app.PanelApp.__new__(panel_app.PanelApp)
    # build it without starting the real network links
    original = status_link.Link.start
    status_link.Link.start = lambda self: None
    try:
        app.__init__(parameters)
    finally:
        status_link.Link.start = original
    app.app_link = FakeLink('main_app', ROBOT_STATUS if connected else None)
    app.sup_link = FakeLink('supervisor', SYSTEM_STATUS if connected else None)
    app.log_lines = ['Nov 28 23:50:11 ubuntu bash[1]: Panel server listening on 192.168.10.11:65436'] * 50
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


@pytest.mark.parametrize('shutdown_jetson_too', [True, False])
def test_shutdown_with_the_rdk_x3_unreachable_powers_off_the_jetson_alone(shutdown_jetson_too):
    app = make_app(90, connected=False)
    app.p['shutdown_jetson_too'] = shutdown_jetson_too
    app.tab = panel_app.TAB_SYSTEM
    app.draw()
    buttons = {button.key: button for button in app.buttons}
    if not shutdown_jetson_too:  # this panel may not power off its own machine: nothing to do without the RDK X3
        assert 'shutdown_jetson' not in buttons and not buttons['shutdown'].enabled
        return
    assert 'shutdown' not in buttons and not buttons['reboot'].enabled
    button = buttons['shutdown_jetson']
    assert button.enabled and button.sublabel == 'Jetson'
    button.action()  # first tap only arms it
    assert app.jetson_shutdown_at is None
    button.action()
    assert app.jetson_shutdown_at is not None and app.sup_link.sent == []
    assert 'jetson' in app.popup[0].lower()


def test_shutdown_armed_for_the_jetson_alone_does_not_confirm_the_robot_shutdown():
    # the link comes back between the two taps: the second tap only arms the shutdown of both boards
    app = make_app(90, connected=False)
    app.p['shutdown_jetson_too'] = True  # the robot's value (the config's windows: section turns it off)
    app.tab = panel_app.TAB_SYSTEM
    app.draw()
    {button.key: button for button in app.buttons}['shutdown_jetson'].action()
    app.sup_link = FakeLink('supervisor', SYSTEM_STATUS)
    app.draw()
    {button.key: button for button in app.buttons}['shutdown'].action()
    assert app.sup_link.sent == [] and app.jetson_shutdown_at is None


def test_status_is_json_shaped():
    # the fixtures above mirror the server messages; keep them serialisable like the real ones
    json.dumps(ROBOT_STATUS)
    json.dumps(SYSTEM_STATUS)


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
    for robot in (ROBOT_STATUS['robot'], dict(ROBOT_STATUS['robot'], mode='autonomous_vision', sub_mode='arm_ik')):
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
