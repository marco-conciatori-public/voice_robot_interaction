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
PICKED = dict(READY, last_look={'mat_found': True, 'mat_whole': True, 'cards': ['Sol Ring', 'Brazen Borrower'],
                                'unreadable': 0, 'seconds': 4.2, 'pick': 'Brazen Borrower', 'pack_number': 3,
                                'pick_number': 14})
REFUSED = dict(READY, last_look={'mat_found': True, 'mat_whole': True, 'cards': ['Sol Ring'], 'unreadable': 2,
                                 'seconds': 4.2, 'pick': None})
# mtg_cube_draft PLAN 3.3: the players until the first look, then the draft state's doubts and a pick taken already
NOT_STARTED = dict(READY, last_look=None, players=8, started=False)
LONG_DOUBT = ('The card in red is already in my pool. The card in red was in another pack. '
              'I count 12 cards, I expected 14.')
DOUBTED = dict(READY, players=8, started=True, last_look={
    'mat_found': True, 'mat_whole': True, 'cards': ['Sol Ring', 'Black Lotus'], 'unreadable': 0, 'seconds': 4.2,
    'pick': None, 'taken': False, 'doubt': LONG_DOUBT, 'confirmed': False, 'pack_number': None, 'pick_number': None})
FIRST_DOUBTED = dict(NOT_STARTED, last_look=dict(DOUBTED['last_look'], cards=[f'Card {index}' for index in range(11)],
                                                 doubt='I count 11 cards, a new pack has 15.'))
FIFTEEN = ['Exhume', 'Tinker', 'Brainstorm', 'Pyrokinesis', 'Necromancy', 'Pentad Prism', 'Urborg, Tomb of Yawgmoth',
           'Aether Spellbomb', 'Squee, Goblin Nabob', 'Flash', 'Tropical Island', 'Firebolt', 'Demonic Tutor',
           'Sol Ring', 'Entomb']
TAKEN = dict(PICKED, players=8, started=True, last_look=dict(PICKED['last_look'], cards=FIFTEEN[:14], pick='Sol Ring',
                                                             taken=True))
CONFIRMED = dict(PICKED, players=8, started=True, last_look=dict(PICKED['last_look'], cards=FIFTEEN,
                                                                 doubt='I count 13 cards, I expected 14.',
                                                                 confirmed=True))
# mtg_cube_draft PLAN 3.4: the look the panel's UNDO took back
PICKED_STARTED = dict(PICKED, players=8, started=True)
SPOTS = [{'name': 'Sol Ring', 'kind': 'read', 'x': 0.2, 'y': 0.3, 'width': 0.15},
         {'name': 'Brazen Borrower', 'kind': 'pick', 'x': 0.5, 'y': 0.3, 'width': 0.15},
         {'name': None, 'kind': 'unread', 'x': 0.8, 'y': 0.3, 'width': 0.15}]
SPOTTED = dict(PICKED_STARTED, last_look=dict(PICKED['last_look'], unreadable=1, spots=SPOTS))
TAKEN_BACK = dict(READY, players=8, started=True, last_look=None, taken_back={'pack_number': 1, 'pick_number': 3})
RESUMED = dict(READY, players=8, started=True, last_look=None,
               resumed={'pack_number': 2, 'pick_number': 5, 'drafted': 19})


def mm(value):
    return round(value * 11.6)


def drafting_app(mode=EYES, draft=READY, robot=DRAFTING, rotation=90):
    app = make_app(rotation, mode=mode)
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


def test_the_last_look_in_one_line():
    assert draft_screen.summary(READY) == '2 cards · 1 unreadable · 4.2 s'
    one = {'last_look': {'mat_found': True, 'cards': ['Sol Ring'], 'unreadable': 0, 'seconds': 3.0}}
    assert draft_screen.summary(one) == '1 card · 3.0 s'
    lost = {'last_look': {'mat_found': False, 'cards': [], 'unreadable': 0, 'seconds': 0.6}}
    assert draft_screen.summary(lost) == 'mat not found · 0.6 s'
    assert draft_screen.summary({'last_look': None}) == ''
    assert draft_screen.summary(None) == ''


# ---------------------------------------------------------------------------------------------- the screen


@pytest.mark.parametrize('mode', [EYES, HUD])
def test_drafting_replaces_the_eyes_and_the_hud(mode):
    app = drafting_app(mode=mode)
    app.update_screen()
    app.draw()
    assert app.drawn_key[0] == 'draft'
    assert set(buttons(app)) == {draft_screen.LOOK_KEY, draft_screen.NEW_DRAFT_KEY, draft_screen.CLOSE_KEY}
    assert app.draft_frames._wanted.is_set() and not app.frames._wanted.is_set()


def test_the_app_pages_stay_the_app_pages_while_drafting():
    app = drafting_app(mode=APP)
    app.update_screen()
    app.draw()
    assert 'stop' in buttons(app)
    assert not app.draft_frames._wanted.is_set()


@pytest.mark.parametrize('before', [ROBOT, dict(DRAFTING, sub_mode=panel.SUB_MODE_VISION)])
@pytest.mark.parametrize('idle', [EYES, HUD])
def test_entering_the_drafting_shows_it_at_once_over_the_app_s_pages(before, idle):
    """The mode is changed from the Controls page, which would otherwise stay for app_timeout seconds."""
    app = drafting_app(mode=idle, robot=before)
    app.screen.open_app(time.monotonic())
    app.update_screen()
    assert app.screen.mode == APP

    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=DRAFTING))
    app.update_screen()
    app.draw()

    assert app.screen.mode == idle and app.drawn_key[0] == 'draft'
    assert app.draft_frames._wanted.is_set()


def test_the_app_opened_while_drafting_stays_even_past_a_lost_link():
    """Only entering switches the screen: the X would be no use otherwise, nor would the app while a link drops."""
    app = drafting_app()
    app.update_screen()
    app.draw()
    tap(app, buttons(app)[draft_screen.CLOSE_KEY].rect.center)
    app.update_screen()
    assert app.screen.mode == APP

    link = app.app_link
    app.app_link = FakeLink('main_app', None)
    app.update_screen()
    app.app_link = link
    app.update_screen()
    assert app.screen.mode == APP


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


def test_look_is_off_until_the_drafting_is_ready_and_takes_no_tap():
    app = drafting_app(draft={'state': panel.DRAFT_STARTING, 'error': None, 'look_count': 0, 'last_look': None})
    app.draw()
    look = buttons(app)[draft_screen.LOOK_KEY]
    assert not look.enabled
    tap(app, look.rect.center)
    assert app.app_link.sent == [] and app.screen.mode == EYES


@pytest.mark.parametrize('rotation', [90, 0])
def test_a_tap_beside_a_button_does_nothing(rotation):
    """It opened the app, whose STOP lies where the strip is: tapping the players' + quickly, one tap beside it and the
    next one left the drafting (at the robot, 2026-12-21)."""
    app = drafting_app(draft=dict(NOT_STARTED, players=draft_screen.MAX_PLAYERS), rotation=rotation)
    app.draw()
    more = buttons(app)[draft_screen.MORE_PLAYERS_KEY].rect
    for point in ((more.centerx, more.top - 8), (more.left - 8, more.centery), (more.centerx, more.bottom + 8)):
        assert not any(button.hit(point) for button in app.buttons)
        for _ in range(2):
            tap(app, point)
            app.draw()
        assert app.app_link.sent == [] and app.screen.mode == EYES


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


def test_new_draft_asks_for_a_second_tap_then_asks_the_rdk_x3():
    """It empties the robot's pool (mtg_cube_draft PLAN 3.2): confirmed as the System page's buttons are."""
    app = drafting_app()
    app.draw()
    tap(app, buttons(app)[draft_screen.NEW_DRAFT_KEY].rect.center)
    assert app.app_link.sent == []
    app.draw()
    armed = buttons(app)[draft_screen.NEW_DRAFT_KEY]
    assert armed.label == 'Tap again' and armed.colour == ui.RED
    tap(app, armed.rect.center)
    assert app.app_link.sent == [(panel.CMD_DRAFT_NEW, None)]


def test_undo_asks_for_a_second_tap_then_asks_the_rdk_x3():
    """It takes back the last look (mtg_cube_draft PLAN 3.4): confirmed as NEW DRAFT is."""
    app = drafting_app(draft=TAKEN)
    app.draw()
    tap(app, buttons(app)[draft_screen.UNDO_KEY].rect.center)
    assert app.app_link.sent == []
    app.draw()
    armed = buttons(app)[draft_screen.UNDO_KEY]
    assert armed.label == 'Tap again' and armed.colour == ui.RED
    assert buttons(app)[draft_screen.NEW_DRAFT_KEY].label == draft_screen.NEW_DRAFT_LABEL
    tap(app, armed.rect.center)
    assert app.app_link.sent == [(panel.CMD_DRAFT_UNDO, None)]


@pytest.mark.parametrize('draft', [NOT_STARTED, READY])
def test_there_is_no_undo_with_no_look_to_take_back(draft):
    """Before the first look, or from an older Jetson that does not say: NEW DRAFT across the foot, as before."""
    for rotation in (90, 0):
        app = drafting_app(draft=draft, rotation=rotation)
        app.draw()
        assert draft_screen.UNDO_KEY not in buttons(app)
        assert buttons(app)[draft_screen.NEW_DRAFT_KEY].rect.width == buttons(app)[draft_screen.LOOK_KEY].rect.width


def test_undo_is_off_while_a_look_is_under_way():
    app = drafting_app(draft=dict(TAKEN, state=panel.DRAFT_LOOKING))
    app.draw()
    assert not buttons(app)[draft_screen.UNDO_KEY].enabled


def test_the_foot_buttons_stack_in_the_landscape_strip_and_sit_side_by_side_in_the_portrait_one():
    """NEW DRAFT, the one that loses the most, the lower: the furthest from LOOK."""
    for rotation, stacked in ((90, True), (0, False)):
        app = drafting_app(draft=TAKEN, rotation=rotation)
        app.draw()
        undo, new = buttons(app)[draft_screen.UNDO_KEY].rect, buttons(app)[draft_screen.NEW_DRAFT_KEY].rect
        assert (undo.bottom < new.top) == stacked and (undo.right < new.left) == (not stacked)


def test_a_look_taken_back_says_which_and_what_to_do():
    assert draft_screen.position(TAKEN_BACK) == 'Pack 1 · pick 3'
    assert draft_screen.pick(TAKEN_BACK) == ('Taken back', ui.YELLOW, False)
    assert draft_screen.note(TAKEN_BACK) == 'Put the pack right, then LOOK.'
    assert draft_screen.summary(TAKEN_BACK) == ''
    assert draft_screen.pick(dict(TAKEN_BACK, state=panel.DRAFT_LOOKING)) is None
    assert draft_screen.pick(READY) != draft_screen.pick(TAKEN_BACK)


def test_a_draft_resumed_on_entering_says_where_it_stood():
    """mtg_cube_draft PLAN 3.5: the draft kept on disk, gone on with, until the next look."""
    assert draft_screen.position(RESUMED) == 'Pack 2 · pick 5'
    assert draft_screen.pick(RESUMED) == ('Resumed', ui.GREEN, False)
    assert draft_screen.note(RESUMED) == '19 cards drafted.'
    one = dict(RESUMED, resumed={'pack_number': 1, 'pick_number': 1, 'drafted': 1})
    assert draft_screen.note(one) == '1 card drafted.'
    assert draft_screen.pick(dict(RESUMED, state=panel.DRAFT_PARKING)) is None
    assert draft_screen.resumed(dict(RESUMED, resumed={'pack_number': 2})) is None
    assert draft_screen.pick(PICKED_STARTED) != draft_screen.pick(RESUMED)  # a look since: its own words
    assert draft_screen.undoable(RESUMED) and draft_screen.players(RESUMED) is None


def test_new_draft_is_off_while_a_look_is_under_way():
    app = drafting_app(draft=dict(READY, state=panel.DRAFT_LOOKING))
    app.draw()
    assert not buttons(app)[draft_screen.NEW_DRAFT_KEY].enabled


def test_a_new_draft_done_says_so_since_the_strip_only_empties():
    app = drafting_app()
    app.pending[('main_app', 1)] = (panel.CMD_DRAFT_NEW, draft_screen.NEW_DRAFT_KEY)
    app.app_link.pop_results = lambda: [{'id': 1, 'command': panel.CMD_DRAFT_NEW, 'ok': True}]
    app.handle_results()
    assert app.popup[0] == 'New draft: the next look is pack 1, pick 1'


def test_look_while_parking_asks_the_rdk_x3_too():
    """It takes the robot as parked where it stands: the Jetson goes on to the focus and the look."""
    app = drafting_app(draft=PARKING)
    app.draw()
    look = buttons(app)[draft_screen.LOOK_KEY]
    assert look.enabled
    tap(app, look.rect.center)
    assert app.app_link.sent == [(panel.CMD_DRAFT_LOOK, None)]


@pytest.mark.parametrize('rotation', [90, 0])
@pytest.mark.parametrize('draft', [READY, PARKING, PICKED, REFUSED, NOT_STARTED, FIRST_DOUBTED, DOUBTED, TAKEN,
                                   CONFIRMED, TAKEN_BACK, PICKED_STARTED, SPOTTED, RESUMED])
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


@pytest.mark.parametrize('rotation', [90, 0])
@pytest.mark.parametrize('state', [panel.DRAFT_READY, panel.DRAFT_LOOKING])
def test_the_strip_does_not_list_the_cards_of_the_last_look(rotation, state):
    """It held a few of them at best, and while looking they were the pack before's: the picture has them all."""
    drawn = [text for text, _ in drawn_texts(drafting_app(draft=dict(READY, state=state), rotation=rotation))]
    assert 'Black Lotus' not in drawn and 'Sol Ring' not in drawn
    assert any(text.startswith('2 cards') for text in drawn)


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


@pytest.mark.parametrize('draft, jetson_up, link, expected', [
    ({'state': panel.DRAFT_STARTING}, True, True, True),
    ({'state': panel.DRAFT_LOOKING}, True, True, True),
    (READY, True, True, False),
    (PARKING, True, True, False),  # the table's turn: the camera is live, and LOOK can be tapped
    ({'state': panel.DRAFT_ERROR, 'error': 'no camera'}, True, True, False),
    (None, True, True, False),  # not started, maybe never
    ({'state': panel.DRAFT_LOOKING}, False, True, False),  # the last state heard from an app that is down
    ({'state': panel.DRAFT_LOOKING}, True, False, False),
])
def test_the_robot_is_at_work_while_starting_and_looking_only(draft, jetson_up, link, expected):
    assert draft_screen.working(draft, jetson_up=jetson_up, command_link=link) is expected


@pytest.mark.parametrize('rotation', [90, 0])
def test_a_bar_moves_on_the_grey_look_button_while_the_robot_works(monkeypatch, rotation):
    """The rest of the screen is not drawn again for it: the Jetson is busy reading the cards."""
    app = drafting_app(draft=dict(READY, state=panel.DRAFT_LOOKING), rotation=rotation)
    now = [1000.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    full, parts = [], []
    monkeypatch.setattr(app, 'present_full', lambda: full.append(1))
    monkeypatch.setattr(app, 'present_areas', lambda rects: parts.extend(rects))
    app.draw()
    bar = app.work_bar
    assert buttons(app)[draft_screen.LOOK_KEY].rect.contains(bar) and full == [1]

    def lit():
        return [x for x in range(bar.left, bar.right) if app.surface.get_at((x, bar.centery))[:3] == ui.YELLOW]

    places = [lit()]
    for _ in range(3):
        now[0] += 0.2
        app.draw()
        places.append(lit())
    assert full == [1] and parts == [bar] * 3
    assert all(places) and len({tuple(place) for place in places}) == 4
    for step in range(60):  # never out of the bar, nor gone from it, at any moment
        now[0] = 1000.0 + step * 0.07
        app.draw()
        assert len(lit()) >= bar.width // 4

    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, draft=READY))
    app.draw()
    assert app.work_bar is None and full == [1, 1]
    parts.clear()
    now[0] += 0.2
    app.draw()
    assert parts == [] and full == [1, 1]


def test_the_bar_does_not_draw_over_a_popup(monkeypatch):
    app = drafting_app(draft=dict(READY, state=panel.DRAFT_LOOKING))
    app.show_popup('UNDO failed: not connected', ui.RED)
    parts = []
    monkeypatch.setattr(app, 'present_areas', lambda rects: parts.extend(rects))
    app.draw()
    app.draw()
    assert parts == []


def test_the_autonomous_mode_keeps_the_screen_awake_while_drafting(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    app = drafting_app(robot=dict(DRAFTING, seconds_since_command=None))
    app.screen.last_activity = app.screen.last_touch = now[0]
    for _ in range(5):
        now[0] += app.p['sleep_after']
        app.update_screen()
        assert app.screen.display_on


# ---------------------------------------------------------------------------------------------- the pick


def test_the_pick_is_named_large_in_its_colour():
    assert draft_screen.pick(PICKED) == ('Brazen Borrower', panel.PICK_COLOUR, True)


def test_a_look_that_could_not_read_a_card_says_why_there_is_no_pick():
    assert draft_screen.pick(REFUSED) == ('No pick: cannot read the 2 cards in red', ui.RED, False)
    one = dict(REFUSED, last_look=dict(REFUSED['last_look'], unreadable=1))
    assert draft_screen.pick(one)[0] == 'No pick: cannot read the card in red'


@pytest.mark.parametrize('draft', [
    dict(PICKED, state=panel.DRAFT_LOOKING),  # the next look under way: the last pick is out of date
    dict(PICKED, state=panel.DRAFT_PARKING),
    dict(REFUSED, last_look=dict(REFUSED['last_look'], mat_whole=False)),  # parked again since: its red is gone
    dict(READY, last_look={'mat_found': True, 'mat_whole': True, 'cards': [], 'unreadable': 0, 'pick': None}),
    dict(READY, last_look=None),
    None,
])
def test_nothing_is_said_about_a_pick_when_there_is_none_to_tell(draft):
    assert draft_screen.pick(draft) is None


def test_the_pack_and_pick_numbers_are_told_while_ready():
    assert draft_screen.position(PICKED) == 'Pack 3 · pick 14'
    assert draft_screen.position(dict(PICKED, state=panel.DRAFT_LOOKING)) is None  # the next pack, maybe
    assert draft_screen.position(dict(PICKED, last_look=dict(PICKED['last_look'], pack_number=None))) is None
    assert draft_screen.position(READY) is None  # a look from before the draft state
    assert draft_screen.position(None) is None


def test_a_name_goes_as_large_as_the_strip_holds_it_whole():
    pygame.font.init()
    big, normal = pygame.font.Font(None, mm(6.0)), pygame.font.Font(None, mm(3.2))
    choices = [(big, 3), (normal, 4)]
    width = mm(18)
    assert draft_screen.wrap_in_largest(choices, 'Black Lotus', width) == (big, ['Black', 'Lotus'])
    longest = 'Fable of the Mirror-Breaker // Reflection of Kiki-Jiki'
    font, lines = draft_screen.wrap_in_largest(choices, longest, width)
    assert font is normal and ' '.join(lines) == longest
    font, lines = draft_screen.wrap_in_largest(choices, longest * 2, width)
    assert font is normal and len(lines) == 4 and lines[-1].endswith('...')


def drawn_texts(app):
    drawn = []
    original = ui.draw_text

    def spy(surface, font, text, colour, *args, **kwargs):
        drawn.append((text, tuple(colour)))
        return original(surface, font, text, colour, *args, **kwargs)

    ui.draw_text = spy
    try:
        app.draw()
    finally:
        ui.draw_text = original
    return drawn


@pytest.mark.parametrize('rotation', [90, 0])
def test_the_strip_shows_the_pick_and_its_pack(rotation):
    drawn = drawn_texts(drafting_app(draft=PICKED, rotation=rotation))
    picked = [text for text, text_colour in drawn if text_colour == tuple(panel.PICK_COLOUR)]
    assert ' '.join(picked) == 'Brazen Borrower'
    assert ('Pack 3 · pick 14', tuple(ui.FACE_TEXT)) in drawn


def test_the_screen_is_drawn_again_when_the_pick_changes():
    app = drafting_app(draft=PICKED)
    app.draw()
    presented = []
    app.present_full = lambda: presented.append(1)
    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, draft=dict(
        PICKED, last_look=dict(PICKED['last_look'], pick='Sol Ring'))))
    app.draw()
    assert presented == [1]


# ---------------------------------------------------------------------------------------------- the checks (PLAN 3.3)


def test_until_the_first_look_the_strip_offers_the_players():
    app = drafting_app(draft=NOT_STARTED)
    drawn = drawn_texts(app)
    assert ('Players at the table', tuple(ui.FACE_DIM)) in drawn and ('8', tuple(ui.FACE_TEXT)) in drawn
    tap(app, buttons(app)[draft_screen.MORE_PLAYERS_KEY].rect.center)
    app.draw()
    tap(app, buttons(app)[draft_screen.FEWER_PLAYERS_KEY].rect.center)
    assert app.app_link.sent == [(panel.CMD_DRAFT_MORE_PLAYERS, None), (panel.CMD_DRAFT_FEWER_PLAYERS, None)]


@pytest.mark.parametrize('limit, before, grey, other', [
    (1, 2, draft_screen.FEWER_PLAYERS_KEY, draft_screen.MORE_PLAYERS_KEY),
    (draft_screen.MAX_PLAYERS, draft_screen.MAX_PLAYERS - 1, draft_screen.MORE_PLAYERS_KEY,
     draft_screen.FEWER_PLAYERS_KEY),
])
def test_at_the_fewest_and_the_most_players_the_button_is_grey_and_takes_no_tap(limit, before, grey, other):
    app = drafting_app(draft=dict(NOT_STARTED, players=limit))
    app.draw()
    assert not buttons(app)[grey].enabled and buttons(app)[other].enabled
    tap(app, buttons(app)[grey].rect.center)
    assert app.app_link.sent == [] and app.screen.mode == EYES
    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, draft=dict(NOT_STARTED, players=before)))
    app.draw()
    assert buttons(app)[grey].enabled and buttons(app)[other].enabled


@pytest.mark.parametrize('draft', [
    dict(NOT_STARTED, started=True),  # after the first look a pack back at another count puts it right
    READY,  # a Jetson that does not say whether the draft has started
    dict(NOT_STARTED, state=panel.DRAFT_LOOKING),
])
def test_no_players_once_the_draft_has_started_or_when_it_cannot_take_them(draft):
    app = drafting_app(draft=draft)
    app.draw()
    assert draft_screen.MORE_PLAYERS_KEY not in buttons(app) and draft_screen.FEWER_PLAYERS_KEY not in buttons(app)


def test_players_not_known_show_as_a_question_mark():
    assert draft_screen.players(dict(NOT_STARTED, players=None)) == '?'
    assert draft_screen.players(dict(NOT_STARTED, state=panel.DRAFT_PARKING)) == '8'


def test_a_look_in_doubt_says_why_in_red_and_what_to_do():
    assert draft_screen.pick(DOUBTED) == (LONG_DOUBT, ui.RED, False)
    assert draft_screen.note(DOUBTED) == 'Check, then LOOK.'
    assert draft_screen.summary(DOUBTED) == '2 cards · 4.2 s · 8 players'


def test_a_pick_taken_out_already_or_a_doubt_checked_says_so_under_the_pick():
    assert draft_screen.pick(TAKEN) == ('Sol Ring', draft_screen.PICK_COLOUR, True)
    assert draft_screen.note(TAKEN) == 'Already taken out of this pack: pass it on.'
    assert draft_screen.pick(CONFIRMED) == ('Brazen Borrower', draft_screen.PICK_COLOUR, True)
    assert draft_screen.note(CONFIRMED) == 'Checked at the table: going on.'
    assert draft_screen.note(PICKED) is None


def test_the_players_join_the_summary_once_the_draft_has_started():
    look = dict(PICKED, started=True)
    assert draft_screen.summary(dict(look, players=8)) == '2 cards · 4.2 s · 8 players'
    assert draft_screen.summary(dict(look, players=1)) == '2 cards · 4.2 s · 1 player'
    assert draft_screen.summary(dict(look, players=None)) == '2 cards · 4.2 s · players not known'
    assert draft_screen.summary(dict(look, players=8, started=False)) == '2 cards · 4.2 s'


def test_the_summary_breaks_only_between_its_parts():
    font = make_app(90).small_font
    width = font.size('15 cards · 4.9 s')[0] + 2
    assert draft_screen.wrap_parts(font, ['15 cards', '4.9 s', '8 players'], width) == ['15 cards · 4.9 s',
                                                                                       '8 players']


@pytest.mark.parametrize('rotation', [90, 0])
@pytest.mark.parametrize('draft', [PICKED, NOT_STARTED, FIRST_DOUBTED, DOUBTED, TAKEN, CONFIRMED, TAKEN_BACK,
                                   PICKED_STARTED, SPOTTED, RESUMED])
def test_nothing_in_the_strip_runs_into_the_buttons_at_its_foot(rotation, draft):
    """Seen in a rendering: with the players in the summary, the last line was drawn over NEW DRAFT's top."""
    app = drafting_app(draft=draft, rotation=rotation)
    placed = []
    original = ui.draw_text

    def spy(surface, font, text, colour, position, *args, **kwargs):
        placed.append((text, position, font.get_linesize()))
        return original(surface, font, text, colour, position, *args, **kwargs)

    ui.draw_text = spy
    try:
        app.draw()
    finally:
        ui.draw_text = original
    foot = [buttons(app)[key].rect for key in (draft_screen.UNDO_KEY, draft_screen.NEW_DRAFT_KEY) if key in buttons(app)]
    top, left = min(rect.top for rect in foot), min(rect.left for rect in foot)
    labels = {button.label for button in app.buttons}
    for text, (x, y), line_height in placed:
        if text in labels or x < left:
            continue  # a button's own label, or the picture's
        assert y + line_height / 2 <= top + 1, text


# ---------------------------------------------------------------------------------------------- the names on the cards


def with_picture(app):
    """The drafting frame the Jetson sent, filling the mat's area as FrameClient fits it."""
    mat = draft_screen.layout(app.face_area(), app.geometry.mm)['mat']
    frame = pygame.Surface(mat.size)
    app.draft_frames.latest = lambda: (frame, 1.0)
    return app


def test_the_spots_are_the_last_look_s_cards_where_the_picture_shows_them():
    assert draft_screen.spots(SPOTTED) == [('Sol Ring', ui.FACE_TEXT, 0.2, 0.3, 0.15),
                                           ('Brazen Borrower', draft_screen.PICK_COLOUR, 0.5, 0.3, 0.15),
                                           ('?', ui.RED, 0.8, 0.3, 0.15)]
    assert draft_screen.spots(dict(SPOTTED, state=panel.DRAFT_LOOKING)) == []  # the picture is about to change
    assert draft_screen.spots(dict(SPOTTED, last_look=dict(SPOTTED['last_look'], mat_whole=False))) == []
    assert draft_screen.spots(PICKED) == []  # an older Jetson
    broken = dict(SPOTTED, last_look=dict(SPOTTED['last_look'], spots=[{'name': 'Sol Ring'}, SPOTS[0]]))
    assert len(draft_screen.spots(broken)) == 1


@pytest.mark.parametrize('rotation', [90, 0])
def test_a_tap_on_the_picture_writes_the_names_on_the_cards_and_another_takes_them_off(rotation):
    app = with_picture(drafting_app(draft=SPOTTED, rotation=rotation))
    drawn = [text for text, _ in drawn_texts(app)]
    assert draft_screen.NAMES_HINT in drawn and '?' not in drawn

    tap(app, buttons(app)[draft_screen.NAMES_KEY].rect.center)

    drawn = drawn_texts(app)
    assert ('?', tuple(ui.RED)) in drawn and draft_screen.NAMES_HINT not in [text for text, _ in drawn]
    assert ('Sol Ring', tuple(ui.FACE_TEXT)) in drawn
    assert app.screen.mode == EYES  # the drafting stays
    tap(app, buttons(app)[draft_screen.NAMES_KEY].rect.center)
    assert '?' not in [text for text, _ in drawn_texts(app)]


def test_with_no_names_to_show_a_tap_on_the_picture_does_nothing():
    app = with_picture(drafting_app(draft=PARKING))
    app.draw()
    assert draft_screen.NAMES_KEY not in buttons(app)
    mat = draft_screen.layout(app.face_area(), app.geometry.mm)['mat']
    tap(app, mat.center)
    assert app.app_link.sent == [] and app.screen.mode == EYES


@pytest.mark.parametrize('draft', [SPOTTED, PARKING, None, {'state': panel.DRAFT_ERROR, 'error': 'no hash database'}])
def test_the_x_opens_the_app_whatever_the_drafting_does(draft):
    """The only way to the app from the drafting screen, so it has to be there always."""
    app = with_picture(drafting_app(draft=draft))
    app.draw()
    close = buttons(app)[draft_screen.CLOSE_KEY]
    tap(app, close.rect.center)
    assert app.screen.mode == APP and not app.draft_names


def test_a_card_it_cannot_read_says_how_to_go_on_and_a_pick_without_it_says_so():
    assert draft_screen.note(REFUSED) == 'Fix them, or LOOK again to skip them.'
    one = dict(REFUSED, last_look=dict(REFUSED['last_look'], unreadable=1))
    assert draft_screen.note(one) == 'Fix it, or LOOK again to skip it.'
    assert draft_screen.note(SPOTTED) == 'Picked without the card in red.'
    assert draft_screen.note(PICKED) is None
