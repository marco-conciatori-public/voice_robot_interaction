"""
Tests of the touch panel's face and HUD (panel/eyes.py, mood.py, screen_modes.py, frames.py, hud.py and their
place in panel_app.py), headless like test_panel.py.

What matters most here is what does not show on a quick look: the screen must not stay awake for ever nor fall
asleep while the robot is used, a touch that wakes it must not tap a button, and the frames that do not change
must not be drawn again (the eyes run all day on the Jetson's CPU).
"""

import io
import os
import time
import socket
import threading
from dataclasses import replace

import pytest

os.environ.setdefault('SDL_VIDEODRIVER', 'dummy')
pygame = pytest.importorskip('pygame')

from robot_link import panel, protocol, endpoints  # noqa: E402
from panel import ui  # noqa: E402
from panel import panel_app  # noqa: E402
from panel import screen_modes  # noqa: E402
from panel.eyes import (EyesAnimator, EyeSprites, MOODS, draw_eyes, eyes_dirty,  # noqa: E402
                        _clip_convex, _clip_half_plane)
from panel.frames import FrameClient  # noqa: E402
from panel.hud import HudData  # noqa: E402
from panel.mood import Mood, MoodTracker, speech_level, voice_expression  # noqa: E402
from panel.screen_modes import ScreenModes, EYES, HUD, APP, SLEEP  # noqa: E402
from test_panel import make_app, FakeLink, ROBOT_STATUS, JETSON_STATUS, fake_subprocess  # noqa: E402,F401

pygame.display.init()
pygame.font.init()


# ---------------------------------------------------------------------- eyes

def settle(animator, mood, start=0.0, seconds=3.0, gaze=None, level=0.0):
    animator.next_blink = animator.next_glance = start + 1000  # no blink, no glance
    now = start
    while now < start + seconds:
        now += 0.05
        animator.update(now, mood, gaze, level)
    return now


def test_the_eyes_reach_the_mood_and_then_stop_changing():
    animator = EyesAnimator(seed=1)
    now = settle(animator, 'surprised')
    assert abs(animator.look.scale - MOODS['surprised'].scale) < 0.01
    first = animator.signature()
    animator.update(now + 0.05, 'surprised')
    assert animator.signature() == first  # nothing to draw again


def test_the_eyes_blink_and_open_again():
    animator = EyesAnimator(seed=1)
    settle(animator, 'idle')
    animator.blink_now(10.0)
    animator.update(10.0, 'idle')
    animator.update(10.0 + 0.08, 'idle')
    assert animator.squash < 0.2
    animator.update(10.0 + 0.2, 'idle')
    assert animator.squash == 1.0


def test_closed_eyes_do_not_blink():
    animator = EyesAnimator(seed=1)
    now = settle(animator, 'asleep', seconds=6)
    animator.blink_now(now)
    animator.update(now + 0.08, 'asleep')
    assert animator.squash == 1.0


def test_the_pupils_follow_the_gaze():
    animator = EyesAnimator(seed=1)
    settle(animator, 'tracking', gaze=(1.0, 0.0))
    assert animator.look.pupil_x > 0.2
    settle(animator, 'tracking', start=10, gaze=(-1.0, 0.0))
    assert animator.look.pupil_x < -0.2


def colour_pixels(surface, colour, rect=None):
    rect = pygame.Rect(rect or surface.get_rect())
    return sum(1 for x in range(rect.left, rect.right, 3) for y in range(rect.top, rect.bottom, 3)
               if tuple(surface.get_at((x, y)))[:3] == tuple(colour))


def test_eyes_are_drawn_inside_their_rectangle_only():
    surface = pygame.Surface((600, 300))
    surface.fill(ui.FACE_BACKGROUND)
    rect = pygame.Rect(100, 50, 400, 200)
    animator = EyesAnimator(seed=1)
    settle(animator, 'surprised')
    drawn = draw_eyes(surface, rect, animator.drawn_look(), 1.0, ui.ACCENT, ui.FACE_BACKGROUND, EyeSprites())
    assert all(rect.contains(eye.clip(rect)) for eye in drawn['eyes'])
    assert colour_pixels(surface, ui.ACCENT, rect) > 200
    outside = [(x, y) for x in range(0, 600, 5) for y in range(0, 300, 5) if not rect.collidepoint(x, y)]
    assert all(tuple(surface.get_at(point))[:3] == ui.FACE_BACKGROUND for point in outside)


def test_clipping_keeps_the_part_inside():
    square = [(0, 0), (10, 0), (10, 10), (0, 10)]
    half = _clip_half_plane(square, 0, 1, -5)  # y >= 5
    assert sorted(half) == sorted([(10, 5), (10, 10), (0, 10), (0, 5)])
    inside = _clip_convex([(5, 5), (15, 5), (15, 15), (5, 15)], list(reversed(square)))
    assert sorted(inside) == sorted([(5, 5), (10, 5), (10, 10), (5, 10)])
    assert _clip_convex([(20, 20), (30, 20), (30, 30)], square) == []


def two_frames(changes: dict, squash: float = 1.0):
    """draw_eyes of the idle eyes, then of the same with changes."""
    surface = pygame.Surface((800, 400))
    rect = surface.get_rect()
    sprites = EyeSprites()
    animator = EyesAnimator(seed=1)
    settle(animator, 'idle')
    first = draw_eyes(surface, rect, animator.drawn_look(), 1.0, ui.ACCENT, ui.FACE_BACKGROUND, sprites)
    second = draw_eyes(surface, rect, replace(animator.drawn_look(), **changes), squash, ui.ACCENT,
                       ui.FACE_BACKGROUND, sprites)
    return first, second, rect


def test_a_glance_presents_only_the_pupils():
    first, second, rect = two_frames({'pupil_x': 0.15})
    dirty = eyes_dirty(first, second, rect)
    assert len(dirty) == 2 and all(part.width * part.height < 0.05 * rect.width * rect.height for part in dirty)


def test_a_blink_presents_the_eyes_and_a_new_size_everything():
    first, second, rect = two_frames({}, squash=0.5)
    dirty = eyes_dirty(first, second, rect)
    assert len(dirty) == 2 and all(part.width * part.height < 0.4 * rect.width * rect.height for part in dirty)
    first, second, rect = two_frames({'scale': 1.1})
    assert eyes_dirty(first, second, rect) == [rect]
    assert eyes_dirty(None, second, rect) == [rect]


@pytest.mark.parametrize('mood', ['happy', 'pensive', 'angry', 'sleepy'])
def test_what_is_presented_piece_by_piece_is_the_whole_picture(mood):
    # from speaking, with the voice moving the pupils: the lids change while the eyes stay the same size
    surface, screen = pygame.Surface((500, 220)), pygame.Surface((500, 220))
    rect, sprites, animator = surface.get_rect(), EyeSprites(), EyesAnimator(seed=1)
    animator.next_blink = 1000  # a blink presents the whole eyes and would hide what was left out
    previous = None
    for frame in range(40):
        animator.update(frame * 0.05, 'speaking' if frame < 15 else mood, level=frame % 5 / 5)
        drawn = draw_eyes(surface, rect, animator.drawn_look(), 1.0, ui.ACCENT, ui.FACE_BACKGROUND, sprites)
        for part in eyes_dirty(previous, drawn, rect):
            screen.blit(surface, part, part)
        previous = drawn
        assert pygame.image.tobytes(screen, 'RGB') == pygame.image.tobytes(surface, 'RGB'), f'frame {frame}'


def test_closed_eyes_are_almost_dark():
    surface = pygame.Surface((600, 300))
    animator = EyesAnimator(seed=1)
    for mood in ('idle', 'asleep'):
        surface.fill(ui.FACE_BACKGROUND)
        settle(animator, mood, seconds=8)
        draw_eyes(surface, surface.get_rect(), animator.drawn_look(), 1.0, ui.ACCENT, ui.FACE_BACKGROUND,
                  EyeSprites())
        lit = colour_pixels(surface, ui.ACCENT)
        if mood == 'idle':
            open_eyes = lit
    assert lit < open_eyes * 0.1


# ---------------------------------------------------------------------- moods

ROBOT = dict(ROBOT_STATUS['robot'], seconds_since_command=5.0, moving=False, obstacle_stop=False, vision=None,
             target_reached_count=0, attitude={'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0}, lidar=None)


def voice(state='idle', mic_level=0.0, speech=(), expressions=()):
    return {'enabled': True, 'state': state, 'mic_level': mic_level, 'speech': list(speech),
            'expressions': list(expressions)}


def expression(name, start, end, spoken=False):
    return {'name': name, 'start': start, 'end': end, 'spoken': spoken}


def test_moods_in_order_of_importance():
    tracker = MoodTracker()
    tracking = dict(ROBOT, mode='autonomous', sub_mode='vision',
                    vision={'state': 'tracking', 'num_targets': 1, 'confidence': 0.8, 'target_x': 0.5, 'target_y': 0.0,
                            'age': 0.2})
    clip = {'start': 1000.0, 'interval': 0.05, 'levels': [60] * 40}
    assert tracker.choose(0, tracking, voice('listening', 0.5), wall_time=1001.0).name == 'listening'
    assert tracker.choose(0, tracking, voice('thinking', speech=[clip]), wall_time=1001.0).name == 'speaking'
    assert tracker.choose(0, dict(tracking, obstacle_stop=True), voice('thinking')).name == 'surprised'
    # the surprise lasts a moment after the obstacle has gone
    assert tracker.choose(1, tracking, voice('thinking')).name == 'surprised'
    assert tracker.choose(10, tracking, voice('thinking')).name == 'thinking'
    assert tracker.choose(10, tracking, voice()).name == 'tracking'
    searching = dict(tracking, vision=dict(tracking['vision'], num_targets=0))
    assert tracker.choose(10, searching, voice()).name == 'searching'
    assert tracker.choose(10, ROBOT, voice(), battery_percent=10).name == 'sleepy'
    assert tracker.choose(10, ROBOT, voice(), idle_for=100, sleepy_after=90).name == 'sleepy'
    assert tracker.choose(10, ROBOT, voice(), idle_for=10, sleepy_after=90).name == 'idle'
    assert tracker.choose(10, None, voice()).name == 'offline'
    assert tracker.choose(10, ROBOT, voice('listening'), shutting_down=True).name == 'asleep'


def test_a_new_alert_surprises_the_eyes_for_a_moment():
    tracker = MoodTracker(surprised_time=1.5)
    jetson_down = {'jetson_app': 'JETSON MAIN PROGRAM DOWN'}
    # what is wrong when the panel starts is no news
    assert tracker.choose(0, ROBOT, voice(), alerts=jetson_down).name == 'idle'
    thread = {('RDK X3', 'lidar_listener'): 'LIDAR_LISTENER ERROR'}
    mood = tracker.choose(1, ROBOT, voice(), alerts={**jetson_down, 'x': 'X', **thread})
    assert mood.name == 'surprised' and mood.caption == 'X'
    assert tracker.choose(2.6, ROBOT, voice(), alerts={**jetson_down, 'x': 'X', **thread}).name == 'idle'
    # gone, then back: news again; a lasting alert is not
    tracker.choose(3, ROBOT, voice(), alerts={})
    assert tracker.choose(4, ROBOT, voice(), alerts=thread).caption == 'LIDAR_LISTENER ERROR'
    assert tracker.choose(6, ROBOT, voice(), alerts=thread).name == 'idle'
    # one that starts while the RDK X3 is unreachable does not surprise when it comes back with it
    assert tracker.choose(7, None, voice(), alerts=dict(thread, link='RDK X3 UNREACHABLE')).name == 'offline'
    assert tracker.choose(20, ROBOT, voice(), alerts=thread).name == 'idle'


def test_an_obstacle_still_says_obstacle_after_an_alert():
    tracker = MoodTracker()
    tracker.choose(0, ROBOT, voice(), alerts={})
    tracker.choose(1, ROBOT, voice(), alerts={'jetson_app': 'JETSON MAIN PROGRAM DOWN'})
    assert tracker.choose(1.2, dict(ROBOT, obstacle_stop=True), voice()).caption == 'OBSTACLE'
    assert tracker.choose(2.0, ROBOT, voice()).caption == 'OBSTACLE'  # its moment after it has gone


def test_a_reached_target_makes_the_eyes_happy_for_a_while():
    tracker = MoodTracker(happy_time=3.0)
    robot = dict(ROBOT, target_reached_count=4)
    assert tracker.choose(0, robot, voice()).name == 'idle'  # the count at start is not an event
    robot = dict(robot, target_reached_count=5)
    assert tracker.choose(10, robot, voice()).name == 'happy'
    assert tracker.choose(12, robot, voice()).name == 'happy'
    assert tracker.choose(13.5, robot, voice()).name == 'idle'


@pytest.mark.parametrize('mirror', [False, True])
def test_the_pupils_look_where_the_target_is_for_someone_in_front(mirror):
    # target_x > 0: left in the robot's camera image, so on the right of someone facing the robot (and its screen)
    tracker = MoodTracker(mirror_target=mirror)
    robot = dict(ROBOT, mode='autonomous', sub_mode='vision',
                 vision={'state': 'tracking', 'num_targets': 1, 'confidence': 0.9, 'target_x': 0.5, 'target_y': 0.25,
                         'age': 0.1})
    mood = tracker.choose(0, robot, voice())
    assert mood.gaze == ((-0.5, 0.25) if mirror else (0.5, 0.25))
    assert 'person' in mood.caption


def test_an_old_detection_is_not_tracking():
    tracker = MoodTracker()
    robot = dict(ROBOT, mode='autonomous', sub_mode='vision',
                 vision={'state': 'tracking', 'num_targets': 1, 'confidence': 0.9, 'target_x': 0.5, 'target_y': 0.0,
                         'age': 5.0})
    assert tracker.choose(0, robot, voice()).name == 'searching'


def test_speech_level_follows_the_clip_with_the_latency():
    clip = {'start': 100.0, 'interval': 0.05, 'levels': [10, 20, 30, 40]}
    assert speech_level({'speech': [clip]}, 100.06, latency=0.0) == (True, 0.2)
    assert speech_level({'speech': [clip]}, 100.06, latency=0.05) == (True, 0.1)
    assert speech_level({'speech': [clip]}, 100.3, latency=0.0) == (False, 0.0)
    assert speech_level(None, 100.0, latency=0.0) == (False, 0.0)


# ---------------------------------------------------------------------- expressions of the voice's model

def test_every_expression_has_eyes_of_its_own():
    looks = [MOODS[name] for name in panel.VOICE_EXPRESSIONS]  # one without a look would show as idle
    assert len(set(looks + [MOODS['idle'], MOODS['speaking'], MOODS['thinking']])) == len(looks) + 3


def test_an_expression_replaces_the_speaking_eyes_but_not_the_voice_bars():
    tracker = MoodTracker(speech_latency=0.25)
    clip = {'start': 1000.0, 'interval': 0.05, 'levels': [60] * 100}
    sad = expression('sad', 1000.0, 1005.0, spoken=True)
    mood = tracker.choose(0, ROBOT, voice(speech=[clip], expressions=[sad]), wall_time=1001.0)
    assert (mood.name, mood.bars, mood.level) == ('sad', 'speaking', 0.6)
    # no tag, or one this panel does not know: the speaking eyes
    assert tracker.choose(0, ROBOT, voice(speech=[clip]), wall_time=1001.0).name == 'speaking'
    unknown = expression('disgusted', 1000.0, 1005.0, spoken=True)
    assert tracker.choose(0, ROBOT, voice(speech=[clip], expressions=[unknown]), wall_time=1001.0).name == 'speaking'
    assert tracker.choose(0, ROBOT, voice('listening', expressions=[sad]), wall_time=1001.0).name == 'listening'


def test_an_expression_without_speech_in_order_of_importance():
    tracker = MoodTracker(surprised_time=1.5)
    happy = [expression('happy', 1000.0, 1003.0)]
    # while the robot still acts on the request, too
    mood = tracker.choose(0, ROBOT, voice('thinking', expressions=happy), wall_time=1001.0)
    assert (mood.name, mood.bars, mood.caption) == ('happy', None, '')
    assert tracker.choose(0, ROBOT, voice('thinking', expressions=happy), wall_time=1003.1).name == 'thinking'
    angry = [expression('angry', 1000.0, 1003.0)]
    assert tracker.choose(0, dict(ROBOT, obstacle_stop=True), voice(expressions=angry), wall_time=1001.0).name \
        == 'surprised'
    assert tracker.choose(5, None, voice(expressions=angry), wall_time=1001.0).name == 'offline'


def test_the_expression_that_started_last_wins():
    items = [expression('happy', 100.0, 110.0, spoken=True), expression('sad', 110.0, 115.0, spoken=True),
             expression('angry', 104.0, 107.0)]
    at = [voice_expression(voice(expressions=items), wall_time, latency=0.25)
          for wall_time in (100.1, 100.3, 105.0, 108.0, 110.1, 110.3, 116.0)]
    assert at == [None, 'happy', 'angry', 'happy', 'happy', 'sad', None]
    assert voice_expression(None, 100.0, latency=0.0) is None
    assert voice_expression({'state': 'idle'}, 100.0, latency=0.0) is None  # an older main program


def test_the_pupils_pulse_with_the_voice_in_any_expression():
    animator = EyesAnimator(seed=1)
    settle(animator, 'angry', level=1.0)
    assert abs(animator.look.pupil - (MOODS['angry'].pupil + 0.1)) < 0.01


def test_an_expression_reaches_the_eyes_of_the_panel():
    app = make_app(90, mode=EYES)
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=dict(ROBOT)))
    now = time.time()
    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, voice=voice(
        expressions=[expression('sad', now, now + 60)])))
    app.update_screen()
    assert app.mood.name == 'sad' and app.eyes.mood == 'sad'


# ---------------------------------------------------------------------- screen modes

def test_the_app_gives_way_to_the_idle_display_after_its_timeout():
    screen = ScreenModes(EYES, app_timeout=20, sleep_after=120, now=0)
    screen.touched(5)
    screen.open_app(5)
    screen.update(24)
    assert screen.mode == APP
    screen.touched(24)  # a touch in the app restarts the wait
    screen.update(40)
    assert screen.mode == APP
    screen.update(44)
    assert screen.mode == EYES


def test_the_chosen_idle_display_comes_back():
    screen = ScreenModes(EYES, app_timeout=20, sleep_after=120, now=0)
    screen.show(HUD, 1)
    screen.open_app(2)
    screen.update(23)
    assert screen.mode == HUD


def test_it_sleeps_without_activity_and_switches_the_display_off_after_the_animation():
    screen = ScreenModes(EYES, app_timeout=20, sleep_after=120, sleep_animation=3, now=0)
    assert screen.update(119) == [] and screen.mode == EYES
    assert screen.update(120) == [] and screen.mode == SLEEP and screen.falling_asleep()
    assert screen.update(122) == []
    assert screen.update(123) == [screen_modes.DISPLAY_OFF] and not screen.display_on
    assert screen.update(200) == []


def test_robot_activity_keeps_it_awake_and_wakes_it_up():
    screen = ScreenModes(EYES, app_timeout=20, sleep_after=120, sleep_animation=3, now=0)
    screen.note_activity(100)  # e.g. a joystick command 100 s after start
    assert screen.update(200) == [] and screen.mode == EYES
    screen.update(220)
    screen.update(224)
    assert screen.mode == SLEEP and not screen.display_on
    screen.note_activity(215)  # a command older than the sleep does not wake it
    assert screen.update(225) == []
    screen.note_activity(230)
    assert screen.update(230) == [screen_modes.DISPLAY_ON] and screen.mode == EYES and screen.display_on


def test_a_touch_while_asleep_only_wakes_it_up():
    screen = ScreenModes(HUD, app_timeout=20, sleep_after=120, sleep_animation=3, now=0)
    screen.update(130)
    screen.update(140)
    assert screen.touched(141) is True  # the panel must not act on it
    assert screen.update(141) == [screen_modes.DISPLAY_ON] and screen.mode == HUD  # the start display
    assert screen.touched(142) is False


def test_a_touch_while_the_eyes_close_only_wakes_it_up():
    screen = ScreenModes(EYES, app_timeout=20, sleep_after=120, sleep_animation=3, now=0)
    screen.update(121)
    assert screen.falling_asleep()
    assert screen.touched(122) is True
    assert screen.update(122) == [] and screen.mode == EYES and screen.display_on


def test_falling_asleep_ends_the_hud():
    screen = ScreenModes(EYES, app_timeout=20, sleep_after=120, sleep_animation=3, now=0)
    screen.show(HUD, 1)
    screen.update(121)
    assert screen.mode == SLEEP
    screen.note_activity(130)
    screen.update(130)
    assert screen.mode == EYES and screen.idle_display == EYES
    screen.open_app(131)
    screen.update(152)
    assert screen.mode == EYES  # the app gives way to the eyes too


def test_a_panel_started_on_the_hud_wakes_on_the_hud():
    screen = ScreenModes(HUD, app_timeout=20, sleep_after=120, sleep_animation=3, now=0)
    screen.update(121)
    screen.touched(130)
    screen.update(130)
    assert screen.mode == HUD


def test_sleep_after_zero_never_sleeps():
    screen = ScreenModes(EYES, app_timeout=20, sleep_after=0, now=0)
    screen.update(10_000)
    assert screen.mode == EYES


# ---------------------------------------------------------------------- partial present

@pytest.mark.parametrize('rotation', ui.ROTATIONS)
def test_presenting_an_area_matches_the_full_present(rotation):
    logical = ui.logical_size((40, 64), rotation)
    surface = pygame.Surface(logical)
    for x in range(logical[0]):
        for y in range(logical[1]):
            surface.set_at((x, y), (x * 5 % 256, y * 3 % 256, (x + y) % 256))
    full = ui.present(surface, rotation)
    window = pygame.Surface(full.get_size())
    window.fill((0, 0, 0))
    rect = pygame.Rect(3, 7, 11, 17)
    target = ui.present_area(window, surface, rect, rotation)
    assert target == ui.native_rect(rect, logical, rotation)
    for x in range(target.left, target.right):
        for y in range(target.top, target.bottom):
            assert window.get_at((x, y)) == full.get_at((x, y))
    assert window.get_at((target.right % window.get_width(), target.bottom % window.get_height())) == (0, 0, 0, 255) \
        or not target.collidepoint(target.right, target.bottom)


# ---------------------------------------------------------------------- the panel

def press(app, logical_point, kind):
    """A touch at a point of the logical surface, as the display reports it (the window is smaller on the PC)."""
    native = ui.native_rect((logical_point[0], logical_point[1], 1, 1), app.logical, app.rotation).topleft
    native = (round(native[0] * app.window_scale), round(native[1] * app.window_scale))
    pygame.event.post(pygame.event.Event(kind, button=1, pos=native))


def tap(app, logical_point):
    pygame.event.clear()
    press(app, logical_point, pygame.MOUSEBUTTONDOWN)
    app.handle_events()
    app.draw()
    press(app, logical_point, pygame.MOUSEBUTTONUP)
    app.handle_events()


@pytest.fixture
def robot_status():
    return dict(ROBOT_STATUS, robot=ROBOT)


def test_it_starts_on_the_eyes():
    assert panel_app.load_config()['start_screen'] == EYES


def test_a_tap_on_the_face_opens_the_app_without_tapping_a_button_there(robot_status):
    app = make_app(90, mode=EYES)
    app.app_link = FakeLink('main_app', robot_status)
    app.draw()
    # where the app's Controls tab will be, under the finger
    app.screen.open_app(time.monotonic())
    app.draw()
    controls = {button.key: button for button in app.buttons}['tab_Controls'].rect.center
    app.screen.show(EYES, time.monotonic())
    app.draw()
    tap(app, controls)
    assert app.screen.mode == APP and app.tab == panel_app.TAB_STATUS
    assert app.app_link.sent == []


@pytest.mark.parametrize('mode', [EYES, HUD])
def test_the_face_and_the_hud_have_no_stop_and_a_tap_where_it_was_opens_the_app(robot_status, mode):
    app = make_app(90, mode=mode)
    app.app_link = FakeLink('main_app', robot_status)
    app.draw()
    assert app.face_area() == pygame.Rect((0, 0), app.logical) and app.buttons == []
    app.screen.open_app(time.monotonic())
    app.draw()
    stop = {button.key: button for button in app.buttons}['stop'].rect.center
    app.screen.show(mode, time.monotonic())
    app.draw()
    tap(app, stop)
    assert app.screen.mode == APP and app.app_link.sent == []


@pytest.mark.parametrize('display_on', [False, True])  # dark, or the eyes still closing
def test_a_touch_that_wakes_the_screen_does_nothing_else(robot_status, fake_subprocess, display_on):
    app = make_app(90, mode=EYES)
    app.app_link = FakeLink('main_app', robot_status)
    now = time.monotonic()
    app.screen.mode, app.screen.asleep_since, app.screen.display_on = SLEEP, now, display_on
    app.screen.last_activity = now - 200
    app.draw()
    assert app.buttons == []
    tap(app, (10, 10))
    assert app.app_link.sent == [] and app.screen.mode == SLEEP
    app.update_screen()
    assert app.screen.mode == EYES
    assert fake_subprocess.ran == ([] if display_on else app.p['display_on_commands'])


def test_the_autonomous_mode_keeps_the_screen_awake(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(panel_app.time, 'monotonic', lambda: now[0])
    app = make_app(90, mode=EYES)
    app.screen.last_activity = app.screen.last_touch = now[0]
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=dict(ROBOT, mode='autonomous', sub_mode='vision',
                                                                       seconds_since_command=None)))
    for _ in range(10):
        now[0] += app.p['sleep_after']
        app.update_screen()
        assert app.screen.mode == EYES and app.mood.name != 'sleepy'
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=dict(ROBOT, seconds_since_command=None)))
    now[0] += app.p['sleep_after']
    app.update_screen()
    assert app.screen.mode == SLEEP


def test_a_thread_error_surprises_the_eyes(robot_status):
    app = make_app(90, mode=EYES)
    app.app_link = FakeLink('main_app', robot_status)
    app.update_screen()
    assert app.mood.name != 'surprised'  # the serial error of ROBOT_STATUS was there from the start
    bad = {'name': 'lidar_listener', 'state': 'error', 'reason': 'thread died', 'seconds_since_beat': 3.0,
           'last_error': 'boom'}
    app.app_link = FakeLink('main_app', dict(robot_status, threads=robot_status['threads'] + [bad]))
    app.update_screen()
    assert app.mood.name == 'surprised' and app.mood.caption == 'LIDAR_LISTENER ERROR'


def test_falling_asleep_switches_the_display_off(monkeypatch, fake_subprocess):
    now = [1000.0]
    monkeypatch.setattr(panel_app.time, 'monotonic', lambda: now[0])
    app = make_app(90, mode=EYES)
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=dict(ROBOT, seconds_since_command=None)))
    app.screen.last_activity = app.screen.last_touch = now[0]
    now[0] += app.p['sleep_after']
    app.update_screen()
    assert app.screen.mode == SLEEP and app.mood.name == 'asleep' and fake_subprocess.ran == []
    now[0] += app.p['sleep_animation']
    app.update_screen()
    assert fake_subprocess.ran == app.p['display_off_commands']


def test_a_recent_command_keeps_the_screen_awake(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(panel_app.time, 'monotonic', lambda: now[0])
    app = make_app(90, mode=EYES)
    app.screen.last_activity = app.screen.last_touch = now[0]
    now[0] += app.p['sleep_after'] + 10
    # the robot reports a joystick command 5 s ago
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=dict(ROBOT, seconds_since_command=5.0)))
    app.update_screen()
    assert app.screen.mode == EYES


def test_a_face_that_did_not_change_is_not_drawn_again(monkeypatch, robot_status):
    app = make_app(90, mode=EYES)
    app.app_link = FakeLink('main_app', robot_status)
    presented = []
    monkeypatch.setattr(app, 'present_full', lambda: presented.append('full'))
    monkeypatch.setattr(app, 'present_areas', lambda rects: presented.append('areas'))
    settle(app.eyes, 'idle', start=time.monotonic())
    app.mood = app.moods.choose(time.monotonic(), ROBOT, None)
    app.draw()
    app.draw()
    assert presented == ['full']
    now = time.monotonic()
    app.eyes.blink_now(now)
    app.eyes.update(now + 0.01, 'idle')
    app.eyes.update(now + 0.08, 'idle')  # half way through the blink
    app.draw()
    assert presented == ['full', 'areas']  # only the eyes changed


@pytest.mark.parametrize('rotation', [0, 90])
@pytest.mark.parametrize('connected', [True, False])
@pytest.mark.parametrize('mode', [EYES, HUD, SLEEP])
def test_the_face_and_the_hud_draw(rotation, connected, mode, robot_status):
    app = make_app(rotation, connected=connected, mode=mode)
    if connected:
        app.app_link = FakeLink('main_app', robot_status)
    app.update_screen()
    app.draw()
    assert app.buttons == []


def test_the_hud_draws_every_widget(robot_status):
    app = make_app(90, mode=HUD)
    robot = dict(ROBOT, mode='autonomous', sub_mode='vision',
                 vision={'state': 'tracking', 'num_targets': 1, 'confidence': 0.8, 'target_x': 0.2, 'target_y': 0.1,
                         'age': 0.1},
                 lidar={'sector_angle': 20, 'range': 2.0, 'distances': [None, 0.4] + [None] * 16})
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=robot))
    app.jetson_link = FakeLink('jetson_app', dict(JETSON_STATUS, voice=voice('listening', 0.5)))
    frame = pygame.Surface(app.face_area().size)
    frame.fill((90, 60, 30))
    app.frames.latest = lambda: (frame, 1.0)
    app.frames.frame_rate = lambda: 6.0
    drawn = []
    original = app.hud.text.draw

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    app.hud.text.draw = spy
    app.update_screen()
    app.draw()
    assert 'MANTIS' in drawn and 'ARM CAMERA · 6 FPS' in drawn
    assert 'LIDAR · nearest 0.40 m' in drawn and 'person 0.80' in drawn and 'LISTENING' in drawn
    assert 'BATTERY' in drawn and 'JETSON CPU' in drawn
    assert any(text.startswith('ROLL') for text in drawn)


def test_a_small_negative_tilt_reads_zero_not_minus_zero():
    app = make_app(90, mode=HUD)
    drawn = []
    original = app.hud.text.draw

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    app.hud.text.draw = spy
    app.hud.draw_horizon(pygame.Surface(app.logical), pygame.Rect(0, 0, 600, 400),
                         {'roll': -0.4, 'pitch': 1.6, 'yaw': 10.0})
    assert 'ROLL +0° · PITCH +2°' in drawn


def test_the_hud_presents_only_what_changed(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(panel_app.time, 'monotonic', lambda: now[0])
    app = make_app(90, mode=HUD)
    robot = dict(ROBOT, lidar={'sector_angle': 20, 'range': 2.0, 'distances': [None, 0.4] + [None] * 16})
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=robot))
    camera = [None]
    app.frames.latest = lambda: camera[0]
    presented = []
    monkeypatch.setattr(app, 'present_full', lambda: presented.append('full'))
    monkeypatch.setattr(app, 'present_areas', lambda rects: presented.append(list(rects)))
    area = app.face_area()
    parts = app.hud.part_rects(app.hud.layout(area))
    assert all(area.contains(rect) for rect in parts.values())

    app.draw()
    app.draw()
    assert presented == ['full'] and not app.face_moving  # nothing changed: nothing presented, a slower loop
    now[0] += 0.1  # the radar's sweep turned
    app.draw()
    assert presented[-1] == [parts['radar']] and app.face_moving
    frame = pygame.Surface(area.size)
    camera[0] = (frame, 1.0)  # a camera frame: the whole HUD
    app.draw()
    assert presented[-1] == [area]
    app.app_link = FakeLink('main_app', dict(ROBOT_STATUS, robot=dict(robot, battery_voltage=7.0, battery_percent=5)))
    app.draw()
    assert presented[-1] == [parts['gauges']]


def test_no_hud_part_is_cut_by_its_rect(monkeypatch):
    """Each part is clipped to its rect, so that only the changed ones need presenting: with realistic data,
    the clipping must cut nothing (a text wider than its part, a line out of its box)."""
    app = make_app(90, mode=HUD)
    robot = dict(ROBOT, mode='autonomous', sub_mode='vision', target='a rather long target name',
                 vision={'state': 'tracking', 'num_targets': 1, 'confidence': 0.8, 'target_x': -0.9,
                         'target_y': 0.9, 'age': 0.1},
                 lidar={'sector_angle': 20, 'range': 2.0, 'distances': [0.25] * 18},
                 attitude={'roll': 25.0, 'pitch': 12.0, 'yaw': 359.0})
    mood = Mood('listening', 'LISTENING', bars='listening', level=1.0)
    data = HudData(robot=robot, system={'cpu_percent': 100.0, 'temperature_c': 88.8}, jetson={'cpu_percent': 100.0},
                   voice=voice('listening', 1.0), mood=mood, look=MOODS['surprised'], battery=(12.6, 100),
                   frame_note='connection refused by the frame server', alert=('RDK X3 unreachable', ui.RED))
    off = replace(data, robot=dict(robot, lidar=None, lidar_listener='inactive'))
    for rotation, data in ((90, data), (0, data), (90, off)):
        app = make_app(rotation, mode=HUD)
        area = app.face_area()
        clipped, whole = pygame.Surface(app.logical), pygame.Surface(app.logical)
        app.hud.draw(clipped, area, data, 0.0)
        # the horizon stays in its box on purpose: tilted, its line would run over the gauges below
        horizon = app.hud.part_rects(app.hud.layout(area))['horizon']
        monkeypatch.setattr(app.hud, 'part_rects', lambda rects: dict(
            {name: rects['area'] for name in ('title', 'eyes', 'gauges', 'vision', 'radar', 'voice', 'alert')},
            horizon=horizon))
        app.hud.draw(whole, area, data, 0.0)
        assert pygame.image.tobytes(clipped, 'RGB') == pygame.image.tobytes(whole, 'RGB'), rotation


@pytest.mark.parametrize('state, word', [('inactive', 'INACTIVE'), ('processing', 'STARTING'), (None, 'UNKNOWN')])
def test_the_hud_shows_no_radar_with_the_lidar_off(state, word):
    app = make_app(90, mode=HUD)
    drawn, circles = [], []
    original = app.hud.text.draw

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    app.hud.text.draw = spy
    robot = None if state is None else dict(ROBOT, lidar=None, lidar_listener=state)
    original_circle = pygame.draw.circle
    pygame.draw.circle = lambda *args, **kwargs: circles.append(args) or original_circle(*args, **kwargs)
    try:
        rect = app.hud.layout(app.face_area())['radar']
        assert app.hud.draw_radar(pygame.Surface(app.logical), rect, robot, 0.0) == word
    finally:
        pygame.draw.circle = original_circle
    assert drawn == ['LIDAR', word] and circles == []


def test_the_hud_radar_waits_for_the_first_scan():
    app = make_app(90, mode=HUD)
    rect = app.hud.layout(app.face_area())['radar']
    robot = dict(ROBOT, lidar=None, lidar_listener='active')
    assert app.hud.draw_radar(pygame.Surface(app.logical), rect, robot, 0.0) == 'LIDAR no data'


def test_the_eyes_and_hud_buttons_choose_the_idle_display():
    app = make_app(90)
    app.draw()
    buttons = {button.key: button for button in app.buttons}
    assert 'show_eyes' in buttons and 'show_hud' in buttons
    # plain buttons: back in the app after the eyes, nothing looks still selected
    assert buttons['show_eyes'].colour == buttons['show_hud'].colour == ui.PANEL
    buttons['show_hud'].action()
    assert app.screen.mode == HUD and app.screen.idle_display == HUD
    app.screen.open_app(time.monotonic())
    app.draw()
    {button.key: button for button in app.buttons}['show_eyes'].action()
    assert app.screen.mode == EYES and app.screen.idle_display == EYES


def test_the_battery_is_on_the_landscape_status_page(monkeypatch):
    app = make_app(90)
    drawn = []
    original = ui.draw_text

    def spy(surface, font, text, *args, **kwargs):
        drawn.append(str(text))
        return original(surface, font, text, *args, **kwargs)

    monkeypatch.setattr(ui, 'draw_text', spy)
    app.tab = panel_app.TAB_STATUS
    app.draw()
    assert 'Battery' in drawn and '7.5 V  25%' in drawn


def test_the_camera_is_wanted_only_while_the_hud_shows():
    app = make_app(90, mode=HUD)
    app.update_screen()
    assert app.frames._wanted.is_set()
    app.screen.open_app(time.monotonic())
    app.update_screen()
    assert not app.frames._wanted.is_set()


def test_the_panel_config_matches_the_robot_link_ports():
    parameters = panel_app.load_config()
    assert parameters['panel_port'] == endpoints.PANEL_PORT
    assert parameters['supervisor_port'] == endpoints.SUPERVISOR_PORT
    assert (parameters['jetson_app_host'], parameters['jetson_app_port']) == (endpoints.JETSON_APP_HOST,
                                                                              endpoints.JETSON_APP_PORT)
    assert (parameters['jetson_frame_host'], parameters['jetson_frame_port']) == (endpoints.JETSON_FRAME_HOST,
                                                                                  endpoints.JETSON_FRAME_PORT)


# ---------------------------------------------------------------------- frames

def jpeg(colour, size=(64, 48)) -> bytes:
    image = pygame.Surface(size)
    image.fill(colour)
    buffer = io.BytesIO()
    pygame.image.save(image, buffer, 'frame.jpg')
    return buffer.getvalue()


def test_the_frame_client_decodes_and_scales_frames_only_while_wanted():
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    connections = []

    def serve():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            connections.append(connection)
            try:
                while True:
                    protocol.send_message(connection, jpeg((200, 100, 50)))
                    time.sleep(0.05)
            except OSError:
                pass

    threading.Thread(target=serve, daemon=True).start()
    client = FrameClient('127.0.0.1', listener.getsockname()[1], retry_interval=0.1, darken=0.5)
    client.start()
    time.sleep(0.3)
    assert connections == [] and client.latest() is None  # not wanted yet: no connection
    client.set_wanted(True, size=(100, 50))
    deadline = time.monotonic() + 5
    while client.latest() is None:
        assert time.monotonic() < deadline, client.error
        time.sleep(0.02)
    frame, _ = client.latest()
    assert frame.get_size() == (100, 50)  # covers the size, cropped
    red = frame.get_at((50, 25))[0]
    assert 80 < red < 120  # darkened by half
    client.set_wanted(False)
    deadline = time.monotonic() + 5
    while client.latest() is not None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    listener.close()
