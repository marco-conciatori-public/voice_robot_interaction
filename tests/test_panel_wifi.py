"""
The touch panel's Wi-Fi page (panel/wifi_page.py, panel/keyboard.py, drawn by panel_app.py): Wi-Fi QR codes read
right, every character a password may hold typeable, both boards asked to join, each board's answer shown, and
the hotspot and a missing RDK X3 handled. Wrong, these leave the robot off the network with nobody able to log in.
"""

import os
import string
import time

import pytest

os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
pygame = pytest.importorskip('pygame')

from robot_link import panel, status_link  # noqa: E402
from panel import keyboard, panel_app, wifi_page  # noqa: E402
from panel.keyboard import Keyboard  # noqa: E402
from panel.screen_modes import APP  # noqa: E402
from panel.wifi_page import WifiFlow, RDK_X3, JETSON, parse_wifi_qr, merge_networks  # noqa: E402
from test_panel import FakeLink, ROBOT_STATUS, SYSTEM_STATUS, fake_subprocess, make_app  # noqa: E402,F401

HOME = {'ssid': 'Home', 'signal': 70, 'security': 'WPA2', 'in_use': True}
CAFE = {'ssid': 'Cafe', 'signal': 40, 'security': '', 'in_use': False}
CORP = {'ssid': 'Corp', 'signal': 55, 'security': 'WPA2 802.1X', 'in_use': False}
RDK_WIFI = {'interface': 'wlan0', 'state': 'connected', 'ssid': 'Home', 'mode': 'infrastructure', 'signal': 70,
            'ip': '192.168.1.10'}


# ---------------------------------------------------------------------- QR codes

@pytest.mark.parametrize('text, expected', [
    ('WIFI:T:WPA;S:Home;P:pass word;;', {'ssid': 'Home', 'password': 'pass word', 'security': 'WPA2', 'hidden': False}),
    # fields in any order, escapes, hidden
    ('WIFI:S:My\\;Net\\:5G;T:WPA;P:a\\\\b\\;c\\,d\\"e;H:true;;',
     {'ssid': 'My;Net:5G', 'password': 'a\\b;c,d"e', 'security': 'WPA2', 'hidden': True}),
    ('WIFI:T:nopass;S:Cafe;;', {'ssid': 'Cafe', 'password': '', 'security': '', 'hidden': False}),
    ('WIFI:T:SAE;S:New;P:12345678;;', {'ssid': 'New', 'password': '12345678', 'security': 'WPA3', 'hidden': False}),
    # quoted, as some generators write a value that could be read as hex
    ('WIFI:T:WPA;S:"ABCD";P:"0123456789";;',
     {'ssid': 'ABCD', 'password': '0123456789', 'security': 'WPA2', 'hidden': False}),
    ('wifi:S:Home;P:password;;', {'ssid': 'Home', 'password': 'password', 'security': 'WPA2', 'hidden': False}),
])
def test_parse_wifi_qr(text, expected):
    assert parse_wifi_qr(text) == expected


@pytest.mark.parametrize('text', ['https://example.com', 'WIFI:T:WPA;P:password;;', '', None])
def test_parse_wifi_qr_refuses_what_is_not_one(text):
    assert parse_wifi_qr(text) is None


def test_merge_networks():
    merged = merge_networks({RDK_X3: [HOME, CAFE],
                             JETSON: [dict(HOME, signal=80, in_use=False), dict(CAFE, in_use=True), CORP]})
    assert [network['ssid'] for network in merged] == ['Home', 'Cafe', 'Corp']
    assert merged[0] == {'ssid': 'Home', 'signal': 80, 'security': 'WPA2', 'on': [RDK_X3], 'saved': []}
    assert merged[1]['on'] == [JETSON]


def test_merge_networks_takes_who_is_on_what_from_the_live_status():
    scans = {RDK_X3: [HOME, CAFE], JETSON: [dict(HOME), CAFE]}
    # the Jetson has moved to Cafe since the scan, the RDK X3 is on none; a board left out keeps its scan's
    merged = merge_networks(scans, {JETSON: 'Cafe', RDK_X3: None})
    assert {network['ssid']: network['on'] for network in merged} == {'Cafe': [JETSON], 'Home': []}
    merged = merge_networks(scans, {JETSON: 'Home'})
    assert merged[0]['on'] == [RDK_X3, JETSON]  # in the boards' order, whichever told


def connected(ssid, mode='infrastructure'):
    return {'interface': 'wlan0', 'state': 'connected', 'ssid': ssid, 'mode': mode, 'signal': 60, 'ip': '10.0.0.2'}


def test_current_network():
    assert wifi_page.current_network(connected('Home')) == 'Home'
    assert wifi_page.current_network(connected('Robot', mode='ap')) is None  # its own hotspot
    assert wifi_page.current_network(dict(connected('Home'), state='connecting')) is None
    assert wifi_page.current_network(None) is None


def test_the_list_shows_no_board_on_its_old_network_while_it_joins():
    flow = WifiFlow([RDK_X3, JETSON])
    flow.scans[RDK_X3]['networks'] = [HOME, CAFE]
    flow.scans[JETSON]['networks'] = [HOME, CAFE]
    statuses = {RDK_X3: connected('Home'), JETSON: connected('Home')}
    assert flow.networks(statuses)[0]['on'] == [RDK_X3, JETSON]
    flow.job_started('Cafe', {RDK_X3: (wifi_page.JOINING, 5), JETSON: (wifi_page.JOINING, None)}, now=0.0)
    # the boards' live status still says Home (read before the join): the join wins
    assert all(not network['on'] for network in flow.networks(statuses))
    flow.job_result(RDK_X3, False, 'wrong password', 5)
    flow.job_result(JETSON, False, 'wrong password')
    assert flow.networks(statuses)[0]['on'] == [RDK_X3, JETSON]  # back home
    # a board whose status is not known keeps what its scan saw
    assert flow.networks({RDK_X3: None, JETSON: connected('Cafe')})[0]['on'] == [RDK_X3]


# ---------------------------------------------------------------------- the keyboard

def type_on(board: Keyboard, text: str) -> None:
    """Type text with the keys only, as a finger would: shift for capitals, the other page for symbols."""
    for character in text:
        for _ in range(3):
            keys = {label: key for row in board.rows() for key, label, _ in row}
            wanted = character if character != ' ' else 'space'
            if wanted in keys:
                board.press(keys[wanted])
                break
            if character.isalpha() and character.isupper() and board.page == keyboard.LETTERS:
                board.press(keyboard.SHIFT)
            else:
                board.press(keyboard.PAGE)
        else:
            raise AssertionError(f'{character!r} cannot be typed')


def test_every_printable_character_can_be_typed():
    board = Keyboard(max_length=200)
    every = ''.join(chr(code) for code in range(32, 127))
    type_on(board, every)
    assert board.text == every


def test_shift_once_then_caps_lock_then_off():
    board = Keyboard()
    board.press(keyboard.SHIFT)
    board.press('a')
    board.press('b')
    assert board.text == 'Ab'
    board.press(keyboard.SHIFT)
    board.press(keyboard.SHIFT)  # caps lock
    board.press('c')
    board.press('1')
    board.press('d')
    assert board.text == 'AbC1D'
    board.press(keyboard.SHIFT)
    board.press('e')
    board.press(keyboard.DELETE)
    board.press(keyboard.DELETE)
    assert board.text == 'AbC1'


def test_typing_stops_at_the_longest():
    board = Keyboard(max_length=3)
    type_on(board, 'abcd')
    assert board.text == 'abc'


@pytest.mark.parametrize('page', [keyboard.LETTERS, keyboard.SYMBOLS])
def test_keys_fill_their_area_without_overlapping(page):
    board = Keyboard()
    board.page = page
    area = pygame.Rect(10, 20, 1000, 500)
    placed = keyboard.layout(board.rows(), area, 9)
    rects = [rect for _, _, rect in placed]
    for index, rect in enumerate(rects):
        assert area.contains(rect)
        assert rect.collidelist(rects[index + 1:]) == -1
    assert min(rect.left for rect in rects) <= area.left + 1 and max(rect.right for rect in rects) >= area.right - 1


# ---------------------------------------------------------------------- the page's state

def test_a_hidden_network_asks_its_name_then_its_password():
    flow = WifiFlow([RDK_X3, JETSON])
    flow.open_ssid()
    type_on(flow.input.keyboard, 'Secret')
    assert flow.submit() is None  # Next: the password
    assert flow.input.what == wifi_page.INPUT_PASSWORD and flow.input.ssid == 'Secret' and flow.input.hidden
    assert flow.input.problem() is None  # empty: an open hidden network
    type_on(flow.input.keyboard, 'short')
    assert flow.input.problem() is not None and flow.submit() is None
    type_on(flow.input.keyboard, ' enough')
    assert flow.submit() == ('Secret', 'short enough', None, True)
    assert flow.input is None


def test_a_join_ends_when_every_board_answered_and_old_answers_are_ignored():
    flow = WifiFlow([RDK_X3, JETSON], join_timeout=100)
    flow.job_started('Home', {RDK_X3: (wifi_page.JOINING, 5), JETSON: (wifi_page.JOINING, None)}, now=0.0)
    assert flow.joining()
    assert not flow.job_result(RDK_X3, True, RDK_WIFI, command_id=4)  # an earlier join's answer
    assert not flow.job_result(RDK_X3, True, RDK_WIFI, command_id=5)
    assert flow.job_result(JETSON, False, 'wrong password')
    assert not flow.joining()
    text, joined = flow.job_summary()
    assert not joined and text == 'Home: RDK X3 joined, Jetson wrong password'


def test_a_join_without_an_answer_fails_after_the_timeout():
    flow = WifiFlow([RDK_X3], join_timeout=100)
    flow.job_started('Home', {RDK_X3: (wifi_page.JOINING, 1)}, now=0.0)
    assert not flow.job_expired(99.0)
    assert flow.job_expired(100.0)
    assert flow.job['boards'][RDK_X3] == {'state': wifi_page.FAILED, 'id': 1, 'text': 'no answer'}


def test_a_qr_code_fills_in_the_keyboard_with_the_scans_security():
    flow = WifiFlow([RDK_X3])
    flow.scan_done(RDK_X3, [dict(HOME, security='WPA3')])
    flow.open_qr()
    assert flow.qr_read('not a wifi code') is None and flow.qr_open
    found = flow.qr_read('WIFI:T:WPA;S:Home;P:password;;')
    assert found['ssid'] == 'Home' and not flow.qr_open
    assert flow.input.keyboard.text == 'password' and flow.input.security == 'WPA3'


# ---------------------------------------------------------------------- the panel

class FakeJetsonWifi:
    def __init__(self):
        self.status = None
        self.scans = 0
        self.joins = []
        self.answers = []

    def want_status(self, now):
        pass

    def scan(self):
        self.scans += 1

    def connect(self, ssid, password, security, hidden, saved=False):
        self.joins.append((ssid, password, security, hidden) + ((True,) if saved else ()))

    def results(self):
        answers, self.answers = self.answers, []
        return answers


class DownLink(FakeLink):
    """A link that is down, as the real one: nothing sent."""

    def send(self, name, args=None):
        return None


def wifi_app(rotation=90, robot=None, system=None):
    app = make_app(rotation)
    app.p['jetson_actions'] = True
    app.wifi = WifiFlow([RDK_X3, JETSON], join_timeout=app.p['wifi_join_timeout'])
    app.jetson_wifi = FakeJetsonWifi()
    if robot is not None:
        app.app_link = FakeLink('main_app', robot)
    app.sup_link = FakeLink('supervisor', dict(SYSTEM_STATUS, wifi=RDK_WIFI) if system is None else system)
    return app


def page(app) -> dict:
    app.tab = panel_app.TAB_WIFI
    app.draw()
    return {button.key: button for button in app.buttons}


def press(app, key: str) -> None:
    app.action_key = key
    try:
        page(app)[key].action()
    finally:
        app.action_key = None


def type_on_screen(app, text: str) -> None:
    """Type with the keyboard's buttons, as on the screen."""
    for character in text:
        for _ in range(3):
            labels = {button.label: button for button in page(app).values() if button.key.startswith('key_')}
            wanted = 'space' if character == ' ' else character
            if wanted in labels:
                labels[wanted].action()
                break
            special = labels['Shift' if character.isupper() and 'Shift' in labels else
                             '#+=' if '#+=' in labels else 'abc']
            special.action()
        else:
            raise AssertionError(f'{character!r} not on the screen')


def test_opening_the_page_scans_on_both_boards():
    app = wifi_app()
    app.select_tab(panel_app.TAB_WIFI)
    assert [name for name, _ in app.sup_link.sent] == [panel.SUP_CMD_WIFI_SCAN]
    assert app.jetson_wifi.scans == 1 and app.wifi.scanning()
    assert not page(app)['wifi_scan'].enabled
    app.select_tab(panel_app.TAB_WIFI)  # again, right after: no second scan
    assert len(app.sup_link.sent) == 1


@pytest.mark.parametrize('rotation', [0, 90])
def test_join_a_network_on_both_boards(rotation):
    app = wifi_app(rotation)
    app.select_tab(panel_app.TAB_WIFI)
    scan_id = len(app.sup_link.sent)
    app.wifi_result(RDK_X3, 'scan', True, [HOME, CAFE], scan_id)
    app.jetson_wifi.answers = [('scan', True, [dict(HOME, in_use=False), CORP])]
    app.handle_wifi()
    buttons = page(app)
    assert {'wifi_net_Home', 'wifi_net_Cafe', 'wifi_net_Corp'} <= set(buttons)

    press(app, 'wifi_net_Home')
    assert app.wifi.input is not None and app.wifi.input.ssid == 'Home'
    assert not page(app)['wifi_submit'].enabled  # nothing typed yet
    type_on_screen(app, 'Pa$$ w0rd')
    press(app, 'wifi_submit')
    assert app.wifi.input is None
    name, arguments = app.sup_link.sent[-1]
    assert name == panel.SUP_CMD_WIFI_CONNECT
    assert arguments == {'ssid': 'Home', 'password': 'Pa$$ w0rd', 'security': 'WPA2', 'hidden': False,
                         'saved': False}
    assert app.jetson_wifi.joins == [('Home', 'Pa$$ w0rd', 'WPA2', False)]
    assert app.wifi.joining() and not page(app)['wifi_net_Home'].enabled

    # the RDK X3 answers through the supervisor's command result, the Jetson through its worker
    app.sup_link.pop_results = lambda: [{'id': len(app.sup_link.sent), 'command': panel.SUP_CMD_WIFI_CONNECT,
                                         'ok': True, 'error': None, 'data': {'status': RDK_WIFI}}]
    app.handle_results()
    app.sup_link.pop_results = lambda: []
    assert app.wifi.joining() and app.popup is None
    app.jetson_wifi.answers = [('connect', False, 'wrong password')]
    app.handle_wifi()
    assert not app.wifi.joining()
    assert app.popup[0] == 'Home: RDK X3 joined, Jetson wrong password' and app.popup[1] == panel_app.ui.RED
    assert app.wifi_board_line(JETSON)[0].startswith('Home: wrong password')
    assert app.wifi_board_line(RDK_X3) == ('Home · 70% · 192.168.1.10', panel_app.ui.GREEN)


def test_an_open_network_joins_on_the_second_tap():
    app = wifi_app()
    app.wifi.scan_done(RDK_X3, [CAFE])
    press(app, 'wifi_net_Cafe')
    assert app.sup_link.sent == [] and app.wifi.input is None
    press(app, 'wifi_net_Cafe')
    assert app.sup_link.sent[-1] == (panel.SUP_CMD_WIFI_CONNECT,
                                     {'ssid': 'Cafe', 'password': '', 'security': '', 'hidden': False,
                                      'saved': False})


def test_a_network_saved_on_both_boards_joins_on_the_second_tap_with_no_password():
    app = wifi_app()
    app.wifi.scan_done(RDK_X3, [dict(HOME, saved=True), dict(CAFE, security='WPA2', saved=True)])
    app.wifi.scan_done(JETSON, [dict(HOME, saved=True), dict(CAFE, security='WPA2')])
    press(app, 'wifi_net_Home')
    assert app.wifi.input is None and app.sup_link.sent == []
    press(app, 'wifi_net_Home')
    assert app.sup_link.sent[-1] == (panel.SUP_CMD_WIFI_CONNECT,
                                     {'ssid': 'Home', 'password': '', 'security': 'WPA2', 'hidden': False,
                                      'saved': True})
    assert app.jetson_wifi.joins == [('Home', '', 'WPA2', False, True)]
    # a saved password refused: the next tap asks for it
    app.wifi.job_result(RDK_X3, False, 'wrong password', len(app.sup_link.sent))
    app.wifi.job_result(JETSON, True, RDK_WIFI)
    press(app, 'wifi_net_Home')
    assert app.wifi.input is not None and app.wifi.input.ssid == 'Home'
    app.wifi.close_input()
    # saved on one board only: the keyboard, the password for both
    press(app, 'wifi_net_Cafe')
    assert app.wifi.input is not None and app.wifi.input.ssid == 'Cafe'


def test_a_new_password_that_works_lifts_the_refusal():
    flow = WifiFlow([RDK_X3])
    flow.job_started('Home', {RDK_X3: (wifi_page.JOINING, 1)}, now=0.0, saved=True)
    flow.job_result(RDK_X3, False, 'wrong password', 1)
    network = {'ssid': 'Home', 'security': 'WPA2', 'saved': [RDK_X3]}
    assert not flow.use_saved(network)
    flow.job_started('Home', {RDK_X3: (wifi_page.JOINING, 2)}, now=0.0)
    flow.job_result(RDK_X3, True, None, 2)
    assert flow.use_saved(network)
    assert not flow.use_saved(dict(network, security=''))  # an open network has no password to keep


def test_an_enterprise_network_is_refused_at_once():
    app = wifi_app()
    app.wifi.scan_done(RDK_X3, [CORP])
    press(app, 'wifi_net_Corp')
    assert app.wifi.input is None and '802.1X' in app.popup[0]


def test_no_join_with_the_hotspot_on():
    robot = dict(ROBOT_STATUS, robot=dict(ROBOT_STATUS['robot'], hotspot='active'))
    app = wifi_app(robot=robot)
    app.wifi_connect('Home', 'password', 'WPA2', False)
    assert app.sup_link.sent == [] and app.jetson_wifi.joins == [] and app.wifi.job is None
    assert 'hotspot' in app.popup[0]


def test_with_the_rdk_x3_unreachable_the_jetson_joins_alone():
    app = wifi_app()
    app.sup_link = DownLink('supervisor', None)
    app.wifi_connect('Home', 'password', 'WPA2', False)
    assert app.jetson_wifi.joins and app.wifi.job['boards'][RDK_X3]['state'] == wifi_page.SKIPPED
    app.jetson_wifi.answers = [('connect', True, dict(RDK_WIFI, ip='192.168.1.6'))]
    app.handle_wifi()
    assert app.popup[0] == 'Home: RDK X3 not reachable, not changed, Jetson joined'


def test_a_qr_code_read_opens_the_keyboard_filled_in():
    app = wifi_app()
    press(app, 'wifi_qr')
    assert app.wifi.qr_open

    class Scanner:
        def __init__(self, texts):
            self.texts = list(texts)

        def found(self):
            return self.texts.pop(0) if self.texts else None

        def set_active(self, active):
            pass

    app.qr = Scanner(['WIFI:T:WPA;S:Home;P:from the phone;;'])
    app.handle_wifi()
    assert not app.wifi.qr_open and app.wifi.input.keyboard.text == 'from the phone'
    assert 'Home' in app.popup[0]
    press(app, 'wifi_submit')
    assert app.sup_link.sent[-1][1]['password'] == 'from the phone'


@pytest.mark.parametrize('rotation', [0, 90])
@pytest.mark.parametrize('screen', ['keyboard', 'symbols', 'qr', 'list'])
def test_the_wifi_screens_draw_inside_the_screen(rotation, screen):
    app = wifi_app(rotation)
    app.wifi.scan_done(RDK_X3, [dict(HOME, ssid=f'Network {index}', signal=index) for index in range(30)])
    if screen in ('keyboard', 'symbols'):
        app.wifi.open_password('A network with a long name', 'WPA2')
        app.wifi.input.keyboard.page = keyboard.SYMBOLS if screen == 'symbols' else keyboard.LETTERS
    elif screen == 'qr':
        app.wifi.open_qr()
    buttons = page(app)
    assert 'stop' in buttons
    width, height = app.logical
    rects = []
    for key, button in buttons.items():
        assert button.rect.left >= 0 and button.rect.top >= 0, key
        assert button.rect.right <= width and button.rect.bottom <= height, key
        if key != 'popup':
            rects.append(button.rect)
    for index, rect in enumerate(rects):
        assert rect.collidelist(rects[index + 1:]) == -1
    if screen == 'list':
        assert buttons['wifi_down'].enabled and not buttons['wifi_up'].enabled
        buttons['wifi_down'].action()
        assert page(app)['wifi_up'].enabled


def test_the_keyboard_keeps_the_app_longer_and_is_dropped_after_that():
    app = wifi_app()
    app.wifi.open_password('Home', 'WPA2')
    now = time.monotonic()
    app.screen.last_touch = now - app.p['app_timeout'] - 1
    app.update_screen()
    assert app.screen.mode == APP and app.wifi.input is not None
    app.screen.last_touch = now - app.p['wifi_app_timeout'] - 1
    app.update_screen()
    assert app.screen.mode != APP and app.wifi.input is None


def test_the_board_lines():
    app = wifi_app()
    assert app.wifi_board_line(RDK_X3) == ('Home · 70% · 192.168.1.10', panel_app.ui.TEXT)
    assert app.wifi_board_line(JETSON) == ('--', panel_app.ui.TEXT_DIM)  # not read yet
    app.sup_link = FakeLink('supervisor', dict(SYSTEM_STATUS, wifi=dict(RDK_WIFI, mode='ap', ssid='RDK-X3-Robot')))
    assert app.wifi_board_line(RDK_X3) == ('hotspot RDK-X3-Robot', panel_app.ui.YELLOW)
    app.sup_link = DownLink('supervisor', None)
    assert app.wifi_board_line(RDK_X3)[0] == 'unreachable'
    assert app.sup_link.state() == status_link.STATE_DOWN
