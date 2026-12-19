"""
The touch panel's drafting screen (panel/draft_screen.py, drawn by panel_app.py): what it says, where it puts the
mat and the Look button, and when it replaces the eyes and the HUD.
"""

import os
import time

import pytest

os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
pygame = pytest.importorskip('pygame')

from robot_link import panel  # noqa: E402
from panel import draft_screen, ui  # noqa: E402
from panel.frames import FrameClient  # noqa: E402
from panel.screen_modes import EYES, HUD, APP  # noqa: E402
from test_panel import FakeLink, ROBOT_STATUS, JETSON_STATUS, fake_subprocess, make_app  # noqa: E402,F401
from test_panel_face import ROBOT, tap  # noqa: E402

DRAFTING = dict(ROBOT, mode=panel.MODE_AUTONOMOUS, sub_mode=panel.SUB_MODE_DRAFTING)
READY = {'state': panel.DRAFT_READY, 'error': None, 'look_count': 2,
         'last_look': {'mat_found': True, 'cards': ['Black Lotus', 'Sol Ring'], 'unreadable': 1, 'seconds': 4.2}}
# the longest instruction mtg_cube_draft's parking gives
LONGEST_ADVICE = 'Move the robot back about 14 cm, or the mat away'
PARKING = {'state': panel.DRAFT_PARKING, 'error': None, 'look_count': 0, 'last_look': None,
           'parking': {'ok': False, 'move': 'back', 'instruction': LONGEST_ADVICE}}


def mm(value):
    return round(value * 11.6)


def drafting_app(mode=EYES, draft=READY, robot=DRAFTING):
    app = make_app(90, mode=mode)
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=robot))
    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, draft=draft))
    return app


def buttons(app):
    return {button.key: button for button in app.buttons}


# ---------------------------------------------------------------------------------------------- layout and words


def test_in_landscape_the_mat_takes_the_height_at_the_sheet_proportions_and_the_strip_the_rest():
    area = pygame.Rect(0, 0, 1280, 720)
    rects = draft_screen.layout(area, mm)
    assert rects['mat'].height == 720 and abs(rects['mat'].width / 720 - draft_screen.MAT_ASPECT) < 0.01
    assert rects['strip'].right == 1280 and rects['strip'].width >= mm(18)
    assert not rects['mat'].colliderect(rects['strip'])


def test_in_portrait_the_mat_is_on_top():
    area = pygame.Rect(0, 0, 720, 1280)
    rects = draft_screen.layout(area, mm)
    assert rects['mat'].width == 720 and rects['mat'].top == 0
    assert rects['strip'].top > rects['mat'].bottom and rects['strip'].bottom == 1280


@pytest.mark.parametrize('draft, jetson_up, link, expected', [
    (READY, True, True, ('ready', ui.GREEN, True)),
    (PARKING, True, True, (LONGEST_ADVICE, ui.YELLOW, True)),
    (dict(PARKING, parking={'ok': True, 'move': 'parked', 'instruction': 'Parked well'}), True, True,
     ('parked well', ui.GREEN, True)),
    ({'state': panel.DRAFT_PARKING, 'parking': None}, True, True, ('parking: looking for the mat', ui.YELLOW, True)),
    ({'state': panel.DRAFT_STARTING}, True, True, (None, ui.YELLOW, False)),
    ({'state': panel.DRAFT_LOOKING}, True, True, (None, ui.YELLOW, False)),
    ({'state': panel.DRAFT_ERROR, 'error': 'no hash database'}, True, True, (None, ui.RED, False)),
    (None, True, True, ('waiting for the Jetson', ui.YELLOW, False)),
    (READY, False, True, ('Jetson app down', ui.RED, False)),
    (READY, True, False, ('no link to the Jetson', ui.RED, False)),
])
def test_the_state_says_whether_a_look_can_be_asked_for(draft, jetson_up, link, expected):
    text, colour, can_look = draft_screen.describe(draft, jetson_up=jetson_up, command_link=link)
    assert (colour, can_look) == expected[1:]
    if expected[0] is not None:
        assert text == expected[0]
    if draft and draft.get('error'):
        assert draft['error'] in text


def test_the_last_look_in_one_line_and_its_names():
    assert draft_screen.summary(READY) == ('2 cards · 1 unreadable · 4.2 s', ['Black Lotus', 'Sol Ring'])
    one = {'last_look': {'mat_found': True, 'cards': ['Sol Ring'], 'unreadable': 0, 'seconds': 3.0}}
    assert draft_screen.summary(one) == ('1 card · 3.0 s', ['Sol Ring'])
    lost = {'last_look': {'mat_found': False, 'cards': [], 'unreadable': 0, 'seconds': 0.6}}
    assert draft_screen.summary(lost) == ('mat not found · 0.6 s', [])
    assert draft_screen.summary({'last_look': None}) == ('', [])
    assert draft_screen.summary(None) == ('', [])


# ---------------------------------------------------------------------------------------------- the screen


@pytest.mark.parametrize('mode', [EYES, HUD])
def test_drafting_replaces_the_eyes_and_the_hud(mode):
    app = drafting_app(mode=mode)
    app.update_screen()
    app.draw()
    assert app.drawn_key[0] == 'draft'
    assert set(buttons(app)) == {draft_screen.LOOK_KEY}
    assert app.draft_frames._wanted.is_set() and not app.frames._wanted.is_set()


def test_the_app_pages_stay_the_app_pages_while_drafting():
    app = drafting_app(mode=APP)
    app.update_screen()
    app.draw()
    assert 'stop' in buttons(app)
    assert not app.draft_frames._wanted.is_set()


def test_in_the_vision_sub_mode_the_eyes_are_back():
    app = drafting_app(robot=dict(DRAFTING, sub_mode=panel.SUB_MODE_VISION))
    app.update_screen()
    app.draw()
    assert isinstance(app.drawn_key, dict) and app.buttons == []  # the eyes' parts
    assert not app.draft_frames._wanted.is_set()


def test_look_asks_the_rdk_x3_and_stays_on_the_drafting_screen():
    app = drafting_app()
    app.draw()
    tap(app, buttons(app)[draft_screen.LOOK_KEY].rect.center)
    assert app.app_link.sent == [(panel.CMD_DRAFT_LOOK, None)]
    assert app.screen.mode == EYES


def test_look_is_off_until_the_drafting_is_ready_and_a_tap_there_opens_the_app():
    app = drafting_app(draft={'state': panel.DRAFT_STARTING, 'error': None, 'look_count': 0, 'last_look': None})
    app.draw()
    look = buttons(app)[draft_screen.LOOK_KEY]
    assert not look.enabled
    tap(app, look.rect.center)
    assert app.app_link.sent == [] and app.screen.mode == APP


def test_the_drafting_frame_is_shown_whole_in_the_mat_area():
    app = drafting_app()
    mat = draft_screen.layout(app.face_area(), app.geometry.mm)['mat']
    capture = pygame.Surface((2592, 1944))  # the camera's 4:3, narrower than the A3 area
    capture.fill((200, 30, 30))
    frame = FrameClient._contain(capture, mat.size)
    assert frame.get_height() == mat.height and frame.get_width() == round(mat.height * 4 / 3)
    app.draft_frames.latest = lambda: (frame, 1.0)
    app.draw()
    assert max(abs(a - b) for a, b in zip(app.surface.get_at(mat.center)[:3], (200, 30, 30))) < 5  # smoothscaled
    assert app.surface.get_at((mat.left + 2, mat.centery))[:3] == ui.FACE_BACKGROUND  # whole, not cropped


def test_look_while_parking_asks_the_rdk_x3_too():
    """It takes the robot as parked where it stands: the Jetson goes on to the focus and the look."""
    app = drafting_app(draft=PARKING)
    app.draw()
    look = buttons(app)[draft_screen.LOOK_KEY]
    assert look.enabled
    tap(app, look.rect.center)
    assert app.app_link.sent == [(panel.CMD_DRAFT_LOOK, None)]


@pytest.mark.parametrize('rotation', [90, 0])
@pytest.mark.parametrize('draft', [READY, PARKING])
def test_no_text_on_the_drafting_screen_is_cut(monkeypatch, rotation, draft):
    """Seen on the robot: the title in the big font did not fit the landscape strip and was cut to "DRAFT...". The
    names of real cards can be long; those are allowed to be cut, nothing else, the parking's longest instruction
    included."""
    app = make_app(rotation, mode=EYES)
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=DRAFTING))
    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, draft=draft))
    cut = []
    original = ui.fit_text

    def spy(font, text, max_width):
        result = original(font, text, max_width)
        if result != text:
            cut.append(text)
        return result

    monkeypatch.setattr(ui, 'fit_text', spy)
    app.draw()
    assert app.drawn_key[0] == 'draft'
    assert not cut, cut


def test_a_long_look_ends_in_a_count_of_what_did_not_fit():
    names = [f'Card number {index}' for index in range(40)]
    app = drafting_app(draft=dict(READY, last_look=dict(READY['last_look'], cards=names)))
    drawn = []
    original = ui.draw_text

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(text)
        return original(surface, font, text, *args, **kwargs)

    ui.draw_text = spy
    try:
        app.draw()
    finally:
        ui.draw_text = original
    assert 'Card number 0' in drawn and 'Card number 39' not in drawn
    more = [text for text in drawn if text.startswith('+ ')]
    shown = [text for text in drawn if text.startswith('Card number')]
    assert more == [f'+ {40 - len(shown)} more']


def test_the_screen_is_drawn_again_only_when_something_in_it_changed():
    app = drafting_app()
    app.draw()
    presented = []
    app.present_full = lambda: presented.append(1)
    app.draw()
    assert presented == []
    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, draft=dict(READY, state=panel.DRAFT_LOOKING)))
    app.draw()
    assert presented == [1]


def test_the_autonomous_mode_keeps_the_screen_awake_while_drafting(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    app = drafting_app(robot=dict(DRAFTING, seconds_since_command=None))
    app.screen.last_activity = app.screen.last_touch = now[0]
    for _ in range(5):
        now[0] += app.p['sleep_after']
        app.update_screen()
        assert app.screen.display_on
