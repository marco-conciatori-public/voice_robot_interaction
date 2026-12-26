"""
The card drafting service on the Jetson (card_drafting/draft_service.py), which the RDK X3's drafting sub-mode
drives.

The camera and mtg_cube_draft's recognition are fakes here, at the level of the service's own pieces (DraftCamera,
the library objects), not OpenCV's: the recognition is that repository's to test (on photographs), and the camera is
the hardware. What is tested is the order of things around them, which is where a mistake leaves the arm camera
taken from the app, or a panel showing a look that never happened. The app camera's side of the reservation
(UsbCamera.reserve) and the frame server's switch to the drafting's frames are not here: they would need OpenCV and a
socket faked (CLAUDE.md, Tests).
"""

import os
import sys
import json
import types
from pathlib import Path

import cv2
import numpy
import pytest

cv2 = pytest.importorskip('cv2')

import utils  # noqa: E402
from robot_link import panel  # noqa: E402
from panel import draft_screen  # noqa: E402
from card_drafting import draft_service  # noqa: E402
from card_drafting.draft_service import DraftService  # noqa: E402

WIDTH, HEIGHT = 2592, 1944


class FakeCamera:
    def __init__(self, fail_open=False):
        self.fail_open = fail_open
        self.opened = False
        self.opened_at_focus = 'not opened'
        self.closed = False
        self.focus = None
        self.captures = 0

    def open(self, focus=None):
        if self.fail_open:
            raise RuntimeError('could not open the arm camera (/dev/video0)')
        self.opened = True
        self.opened_at_focus = self.focus = focus

    def set_focus(self, value):
        self.focus = value

    def capture(self):
        self.captures += 1
        return numpy.full((HEIGHT, WIDTH, 3), 90, numpy.uint8)

    def fresh_capture(self):
        return self.capture()

    def close(self):
        self.closed = True


SHEET = types.SimpleNamespace(width_mm=420.0, height_mm=297.0)  # the A3 mat, as MatGeometry gives it


class FakeLocation:
    """The mat filling the frame, 4 px per mm, its corner at (100, 100)."""

    def __init__(self, found=True):
        self.found = found
        # image pixels to mat millimetres, the inverse of mat_to_image
        self.homography = numpy.array([[0.25, 0.0, -25.0], [0.0, 0.25, -25.0], [0.0, 0.0, 1.0]]) if found else None

    def mat_to_image(self, points):
        return numpy.asarray(points, dtype=numpy.float64) * 4.0 + 100.0


class FakeCard:
    """mtg_cube_draft's CardMatch: a card read, or with no name the best guess at one it could not read."""

    def __init__(self, name, x_mm, y_mm=20.0):
        self.name = name
        self.oracle_id = f'oracle {name}' if name else None
        self.x_mm = x_mm
        self.y_mm = y_mm
        self.distance, self.runner_up_name, self.runner_up_distance = (60, 'Mox Jet', 95) if name else (130, '', 135)
        self.margin = self.runner_up_distance - self.distance
        self.centre_mm = (x_mm + 31.5, y_mm + 44.0)
        self.angle_degrees = 0.0

    def corners_mm(self):
        x, y = self.x_mm, self.y_mm
        return numpy.array([[x, y], [x + 63.0, y], [x + 63.0, y + 88.0], [x, y + 88.0]])


class FakeRecogniser:
    def __init__(self, found=True, cards=('Sol Ring', 'Black Lotus'), unread=1):
        """found: whether the mat is in sight, or a list of it, one per locate or recognise (the last one stays).
        cards: the names read, side by side; unread: how many cards it could not read, to their right."""
        self.found = list(found) if isinstance(found, (list, tuple)) else [found]
        self.card_names = list(cards)
        self.unread_count = unread
        self.located = 0
        self.recognised = 0
        self.candidates = []  # what each recognise was given

    def _found(self):
        return self.found.pop(0) if len(self.found) > 1 else self.found[0]

    def locate(self, image):
        self.located += 1
        return FakeLocation(self._found())

    def recognise(self, image, candidates=()):
        self.recognised += 1
        self.candidates.append(set(candidates))
        found = self._found()
        location = FakeLocation(found)
        cards = [FakeCard(name, 10.0 + 80.0 * index) for index, name in enumerate(self.card_names)] if found else []
        start = 10.0 + 80.0 * len(cards)
        unread = [FakeCard(None, start + 80.0 * index) for index in range(self.unread_count)] if found else []
        return types.SimpleNamespace(location=location, cards=cards, unread=unread,
                                     names=[card.name for card in cards])


class FakeSweep:
    def __init__(self):
        self.regions = []

    def run(self, camera, region):
        self.regions.append(region)
        for value in (200, 250, 300):
            camera.set_focus(value)
            camera.capture()
        camera.set_focus(250)
        return types.SimpleNamespace(focus=250, samples={200: 1.0, 250: 2.0, 300: 1.5}, seconds=12.0)


class FakeParking:
    """mtg_cube_draft's ParkingGuide: the advice for each live frame from a list (the last one stays), parked by
    default. on_check, if given, runs at every frame with its number, as something happening meanwhile. rooms: the
    smallest room advise() finds around a mat a look found, one per call (the last one stays): below 0 the mat's
    field runs out of the frame."""

    def __init__(self, moves=('parked',), on_check=None, rooms=(0.1,)):
        self.moves = list(moves)
        self.on_check = on_check
        self.rooms = list(rooms)
        self.checked = 0
        self.advised = 0

    def check(self, image):
        self.checked += 1
        if self.on_check is not None:
            self.on_check(self.checked)
        move = self.moves.pop(0) if len(self.moves) > 1 else self.moves[0]
        outline = numpy.array([[300.0, 200.0], [2300.0, 200.0], [2400.0, 1700.0], [200.0, 1700.0]])
        return types.SimpleNamespace(ok=move == 'parked', move=move, instruction=f'advice: {move}',
                                     outline=outline if move != 'find' else None)

    def target(self, image_shape):
        return 78, 58, 2436, 1828

    def advise(self, location, image_shape):
        self.advised += 1
        room = self.rooms.pop(0) if len(self.rooms) > 1 else self.rooms[0]
        return types.SimpleNamespace(smallest_room=room)


class FakePickEngine:
    """mtg_cube_draft's pick engine, here as its PickOrder: the best rated of the pack, by oracle id; unrated cards
    last."""

    def __init__(self, ratings=None):
        self.ratings = ratings if ratings is not None else {'oracle Black Lotus': 2400, 'oracle Sol Ring': 2200}
        self.calls = []

    def pick(self, pack, pool, pack_number, pick_number):
        self.calls.append({'pack': list(pack), 'pool': list(pool), 'pack_number': pack_number,
                           'pick_number': pick_number})
        return max(pack, key=lambda oracle_id: self.ratings.get(oracle_id, 0))


class FakeClips:
    """mtg_cube_draft's CardClips: the PCM recorded for each oracle id; a card without one has no clip yet."""

    CANNOT_READ = 'cannot_read'
    CHECK_PACK = 'check_pack'
    ALREADY_PICKED = 'already_picked'

    def __init__(self, clips=None, unusable=(), notices=None):
        self.clips = clips if clips is not None else {'oracle Black Lotus': b'I pick Black Lotus.'}
        self.unusable = set(unusable)
        self.notices = notices if notices is not None else {}

    def __len__(self):
        return len(self.clips)

    def pcm(self, oracle_id):
        if oracle_id in self.unusable:
            raise ValueError(f'{oracle_id}.wav is 1 channel(s), 16 bit, 16000 Hz')  # the library's ClipUnusable
        return self.clips.get(oracle_id)

    def notice_pcm(self, name):
        return self.notices.get(name)


class FakeUsbCamera:
    def __init__(self, lets_go=True):
        self.lets_go = lets_go
        self.calls = []

    def reserve(self, timeout):
        self.calls.append('reserve')
        return self.lets_go

    def release(self):
        self.calls.append('release')


# where the service keeps the last focus, a fresh file per test (the focus_memory fixture)
MEMORY = {}


@pytest.fixture(autouse=True)
def focus_memory(tmp_path):
    MEMORY['path'] = str(tmp_path / 'output' / 'drafting_focus.json')
    MEMORY['drafts'] = tmp_path / 'drafts'  # where the drafts are kept (mtg_cube_draft PLAN 3.5)
    return MEMORY['path']


def make_service(camera=None, recogniser=None, usb=None, load_error=None, parking=None, hold=0.0, steady=0.0,
                 pick_engine=None, clips=None, speaker=True, pack_size=None, high_value=(), **settings):
    """speaker: whether the service has one to say its picks with; what it said is in service.fakes.said.
    settings: of configs/drafting.yaml, in place of the file's.
    high_value: the oracle ids of the cards whose pick comes with a sound.
    pack_size: of the draft state; by default the recogniser's first pack is a full one, so that it is no doubt."""
    camera = camera if camera is not None else FakeCamera()
    pick_engine = pick_engine if pick_engine is not None else FakePickEngine()
    recogniser = recogniser if recogniser is not None else FakeRecogniser()
    parking = parking if parking is not None else FakeParking()
    clips = clips if clips is not None else FakeClips()
    drafts = []  # the draft state of each entering, the real one: its rules are what the service's looks follow
    pack_size = pack_size or len(recogniser.card_names) + recogniser.unread_count or 15
    sweep = FakeSweep()
    said = []

    def loader():
        if load_error is not None:
            raise load_error
        return {'recogniser': recogniser, 'geometry': SHEET, 'focus_sweep': sweep,
                'mat_region': lambda location, geometry, image_shape: (100, 100, 800, 600) if location.found else None,
                'centre_region': lambda shape: ('centre', shape[:2]), 'parking': parking, 'pick_engine': pick_engine,
                'card_clips': clips, 'high_value': frozenset(high_value),
                'new_draft': lambda players=None: new_draft(drafts, pack_size=pack_size, players=players),
                'draft_archive': library().DraftArchive(folder=MEMORY['drafts']),
                'card_entry': library().card_entry}

    service = DraftService(usb_camera=usb if usb is not None else FakeUsbCamera(),
                           camera_factory=lambda parameters: camera, library_loader=loader,
                           play_audio=said.append if speaker else None, verbose=0,
                           focus_memory=MEMORY['path'], parking_hold_seconds=hold, parking_steady_seconds=steady,
                           **settings)
    service.fakes = types.SimpleNamespace(camera=camera, recogniser=recogniser, sweep=sweep, parking=parking,
                                          pick_engine=pick_engine, clips=clips, said=said, drafts=drafts)
    return service


def library():
    """mtg_cube_draft's draft_log, from the submodule: the drafts kept on disk, in each test's own folder."""
    if draft_service.LIBRARY_FOLDER not in sys.path:
        sys.path.insert(0, draft_service.LIBRARY_FOLDER)
    from mtg_cube_draft.runtime import draft_log
    return draft_log


def new_draft(drafts, pack_size, players):
    """mtg_cube_draft's DraftState, from the submodule, as the library's new_draft makes one when the last draft is
    not resumed and at every new draft asked for: at the players the table set, or the config's eight."""
    if draft_service.LIBRARY_FOLDER not in sys.path:
        sys.path.insert(0, draft_service.LIBRARY_FOLDER)
    from mtg_cube_draft.runtime.draft_state import DraftState
    drafts.append(DraftState(pack_size=pack_size, players=players or 8))
    return drafts[-1]


def run_queued(service):
    """What the service's thread would do with everything queued so far."""
    while not service._requests.empty():
        service.handle(service._requests.get_nowait())


@pytest.fixture(autouse=True)
def quiet_health(monkeypatch):
    """The failures tested here are not the test process's thread health."""
    reported = []
    monkeypatch.setattr(draft_service.thread_health, 'report_exception',
                        lambda exception, message=None, name=None: reported.append((message, exception)))
    monkeypatch.setattr(draft_service.thread_health, 'beat', lambda name=None: None)
    return reported


def test_outside_the_drafting_there_is_nothing_to_show():
    service = make_service()
    assert service.snapshot() is None
    assert service.frame() is None
    assert not service.active


def test_entering_takes_the_camera_sets_the_focus_over_the_mat_and_gets_ready():
    usb = FakeUsbCamera()
    service = make_service(usb=usb)
    service.set_draft_mode(active=True)
    assert service.snapshot()['state'] == panel.DRAFT_STARTING  # at once, before the work: the panel says so
    run_queued(service)

    draft = service.snapshot()
    assert draft == {'state': panel.DRAFT_READY, 'error': None, 'look_count': 0, 'last_look': None, 'parking': None,
                     'players': 8, 'started': False, 'taken_back': None, 'resumed': None}
    assert usb.calls == ['reserve']
    assert service.fakes.camera.opened and service.fakes.camera.focus == 250
    assert service.fakes.sweep.regions == [(100, 100, 800, 600)]
    assert service.frame()['format'] == '.jpg'  # the mat as the focus left it, before any look


def test_without_the_mat_the_focus_is_set_over_the_middle_of_the_frame():
    service = make_service(recogniser=FakeRecogniser(found=False))
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.fakes.sweep.regions == [('centre', (HEIGHT, WIDTH))]
    assert service.snapshot()['state'] == panel.DRAFT_READY
    assert not service.focus_over_mat


def test_a_mat_too_blurred_for_its_markers_is_found_after_focusing_on_the_middle_and_focused_on():
    service = make_service(recogniser=FakeRecogniser(found=[False, True]))
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.fakes.sweep.regions == [('centre', (HEIGHT, WIDTH)), (100, 100, 800, 600)]
    assert service.focus_over_mat


def test_the_first_look_that_finds_the_mat_focuses_on_it_and_reads_again():
    """The focus measured without the mat is noise: what was read at it is thrown away, not reported."""
    service = make_service(recogniser=FakeRecogniser(found=[False, False, True]))
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    run_queued(service)
    assert service.fakes.sweep.regions == [('centre', (HEIGHT, WIDTH)), (100, 100, 800, 600)]
    assert service.fakes.recogniser.recognised == 2
    assert service.snapshot()['look_count'] == 1 and service.snapshot()['last_look']['mat_found']
    service.draft_look()
    run_queued(service)
    assert len(service.fakes.sweep.regions) == 2  # once over the mat is enough


def test_a_look_reports_the_cards_read_and_those_that_were_not():
    service = make_service()
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    run_queued(service)

    draft = service.snapshot()
    assert draft['state'] == panel.DRAFT_READY
    assert draft['look_count'] == 1
    look = draft['last_look']
    assert look['mat_found'] and look['cards'] == ['Sol Ring', 'Black Lotus'] and look['unreadable'] == 1
    assert isinstance(look['seconds'], float)


def test_the_cards_are_listed_as_the_picture_shows_them_rows_from_the_top_each_from_the_left():
    # a mat a little askew: the second row starts lower on the right, by less than half a card
    cards = [FakeCard('row 2, right', 90.0, 140.0), FakeCard('row 1, right', 90.0, 30.0),
             FakeCard('row 2, left', 10.0, 120.0), FakeCard('row 1, left', 10.0, 10.0)]
    recognition = types.SimpleNamespace(location=FakeLocation(), cards=cards)
    assert [card.name for card in draft_service.reading_order(recognition)] == [
        'row 1, left', 'row 1, right', 'row 2, left', 'row 2, right']
    assert draft_service.reading_order(types.SimpleNamespace(location=FakeLocation(), cards=[])) == []


def decoded(frame):
    return cv2.imdecode(numpy.frombuffer(frame['image'], numpy.uint8), cv2.IMREAD_COLOR)


def test_the_look_frame_is_the_mat_from_above_with_read_cards_in_green_and_unread_ones_in_red():
    service = make_service()
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    run_queued(service)

    image = decoded(service.frame())
    px_per_mm = service.frame_width / SHEET.width_mm
    assert image.shape[:2] == (round(SHEET.height_mm * px_per_mm), service.frame_width)  # the sheet's proportions

    def pixel(x_mm, y_mm):
        return image[round(y_mm * px_per_mm), round(x_mm * px_per_mm)].astype(int)

    blue, green, red = pixel(10.0, 64.0)  # the left edge of Sol Ring
    assert green > red + 60 and green > blue + 60
    blue, green, red = pixel(170.0, 64.0)  # the unread card
    assert red > green + 60 and red > blue + 60
    assert abs(int(pixel(40.0, 64.0)[1]) - 90) < 20  # inside a card: the photo, untouched


def test_looks_asked_for_while_one_waits_are_the_same_look():
    service = make_service()
    service.set_draft_mode(active=True)
    run_queued(service)
    for _ in range(3):
        service.draft_look()
    run_queued(service)
    assert service.fakes.recogniser.recognised == 1
    service.draft_look()
    run_queued(service)
    assert service.fakes.recogniser.recognised == 2


def test_a_look_outside_the_drafting_does_nothing():
    service = make_service()
    service.draft_look()
    run_queued(service)
    assert service.fakes.recogniser.recognised == 0
    assert service.snapshot() is None


def test_leaving_gives_the_camera_back_and_clears_the_screen():
    usb = FakeUsbCamera()
    service = make_service(usb=usb)
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    service.set_draft_mode(active=False)
    run_queued(service)

    assert service.fakes.camera.closed
    assert usb.calls == ['reserve', 'release']
    assert service.snapshot() is None and service.frame() is None


def test_the_same_state_again_changes_nothing():
    """The RDK X3 sends the sub-mode again on every connection: a reconnection must not restart the drafting."""
    service = make_service()
    service.set_draft_mode(active=True)
    run_queued(service)
    service.set_draft_mode(active=True)
    assert service._requests.empty()
    service.set_draft_mode(active=False)
    service.set_draft_mode(active=False)
    assert service._requests.qsize() == 1


def test_leaving_while_starting_never_shows_ready(monkeypatch):
    service = make_service()
    service.set_draft_mode(active=True)
    # the stop arrives on the command thread while the start is still sweeping the focus
    original_run = service.fakes.sweep.run

    def sweep_then_leave(camera, region):
        result = original_run(camera, region)
        service.set_draft_mode(active=False)
        return result

    service.fakes.sweep.run = sweep_then_leave
    run_queued(service)
    assert service.snapshot() is None
    assert service.fakes.camera.closed


def test_a_failure_shows_on_the_panel_and_leaving_still_gives_the_camera_back(quiet_health):
    usb = FakeUsbCamera()
    service = make_service(camera=FakeCamera(fail_open=True), usb=usb)
    service.set_draft_mode(active=True)
    run_queued(service)

    draft = service.snapshot()
    assert draft['state'] == panel.DRAFT_ERROR
    assert 'could not open the arm camera' in draft['error']
    assert len(quiet_health) == 1
    service.draft_look()
    run_queued(service)
    assert service.snapshot()['state'] == panel.DRAFT_ERROR  # no look while broken

    service.set_draft_mode(active=False)
    run_queued(service)
    assert usb.calls == ['reserve', 'release']
    assert service.snapshot() is None


def test_entering_again_after_a_failure_starts_afresh():
    service = make_service(load_error=RuntimeError('no hash database at /somewhere'))
    service.set_draft_mode(active=True)
    run_queued(service)
    assert 'no hash database' in service.snapshot()['error']
    service.set_draft_mode(active=False)
    run_queued(service)
    service.set_draft_mode(active=True)
    assert service.snapshot() == {'state': panel.DRAFT_STARTING, 'error': None, 'look_count': 0, 'last_look': None,
                                  'parking': None, 'players': None, 'started': False, 'taken_back': None,
                                  'resumed': None}


def test_the_library_loads_from_the_submodule_and_a_missing_database_says_where(monkeypatch):
    """The real imports, from the mtg_cube_draft submodule: a renamed module there shows up here, not on the
    robot. The database is gitignored, so on a fresh checkout it is missing, and the error must say where it
    goes."""
    if not (Path(draft_service.LIBRARY_FOLDER) / 'mtg_cube_draft' / 'runtime').is_dir():
        pytest.skip('the mtg_cube_draft submodule is not checked out')
    service = DraftService(verbose=0, database='data/cube/not_there.npz')
    with pytest.raises(RuntimeError, match='not_there.npz'):
        service._load_library()
    from mtg_cube_draft.runtime import focus_sweep
    from mtg_cube_draft.runtime.card_recogniser import CardRecogniser
    from mtg_cube_draft.runtime.parking import ParkingGuide
    from mtg_cube_draft.runtime import pick_engine
    from mtg_cube_draft.runtime.pick_engine import PickOrder
    from mtg_cube_draft.runtime.card_clips import CardClips
    from mtg_cube_draft.runtime.draft_state import MAX_PLAYERS
    assert callable(focus_sweep.mat_region) and callable(CardRecogniser.locate)
    assert callable(ParkingGuide.check) and callable(ParkingGuide.target)
    # the draft model is gitignored like the database, so only the call is checked; the pick order it falls back
    # on for a card it does not know is committed in the submodule
    assert callable(pick_engine.from_config)
    assert PickOrder.from_config().cards
    assert pick_engine.high_value_cards()
    # the clips are gitignored too, but a missing folder is only no clips yet: every pick shown and not said
    assert CardClips.from_config(sample_rate=24000).pcm('no such card') is None
    assert draft_screen.MAX_PLAYERS == MAX_PLAYERS  # where the panel greys its '+'


# ---------------------------------------------------------------------------------------------- parking and focus


def test_the_camera_opens_at_the_last_focus_measured_and_only_the_mat_is_swept():
    """The camera's own focus missed the mat in half the opens, costing a sweep over the middle of the frame."""
    service = make_service()
    service.remember_focus(255)
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.fakes.camera.opened_at_focus == 255
    assert service.fakes.recogniser.located == 1  # after the parking only: the first frame needs no check
    assert service.fakes.sweep.regions == [(100, 100, 800, 600)]
    assert service.remembered_focus() == 250  # what the sweep measured now, for the next time


def test_with_no_focus_kept_the_camera_keeps_its_own_and_the_sweep_is_kept_for_next_time():
    service = make_service()
    assert service.remembered_focus() is None
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.fakes.camera.opened_at_focus is None
    assert service.remembered_focus() == 250


def test_a_focus_measured_without_the_mat_is_not_kept():
    service = make_service(recogniser=FakeRecogniser(found=False))
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.remembered_focus() is None


def test_an_unreadable_focus_file_is_no_focus(focus_memory):
    os.makedirs(os.path.dirname(focus_memory), exist_ok=True)
    with open(focus_memory, 'w', encoding='utf-8') as file:
        file.write('{"focus": ')
    service = make_service()
    assert service.remembered_focus() is None
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.snapshot()['state'] == panel.DRAFT_READY and service.remembered_focus() == 250


def test_the_parking_shows_its_advice_and_the_live_view_until_the_robot_is_parked():
    seen = []
    parking = FakeParking(moves=['left', 'closer', 'parked'], on_check=lambda number: seen.append(service.snapshot()))
    service = make_service(parking=parking)
    service.set_draft_mode(active=True)
    run_queued(service)
    assert parking.checked == 3
    assert [draft['state'] for draft in seen] == [panel.DRAFT_PARKING] * 3
    # each frame's snapshot shows the advice of the frame before it
    assert seen[1]['parking'] == {'ok': False, 'move': 'left', 'instruction': 'advice: left'}
    assert seen[2]['parking']['move'] == 'closer'
    assert service.snapshot()['state'] == panel.DRAFT_READY and service.snapshot()['parking'] is None
    assert service.fakes.sweep.regions == [(100, 100, 800, 600)]  # the focus once parked, not before


def test_the_parking_waits_for_the_robot_to_stay_parked(monkeypatch):
    now = [100.0]

    def tick(number):
        now[0] += 0.4

    monkeypatch.setattr(draft_service.time, 'monotonic', lambda: now[0])
    parking = FakeParking(moves=['parked', 'left', 'parked'], on_check=tick)
    service = make_service(parking=parking, hold=1.0)
    service.set_draft_mode(active=True)
    run_queued(service)
    # parked, pushed off again, then parked at the third frame and seen so at 0.4 s steps until 1.0 s had passed
    assert parking.checked == 6
    assert service.snapshot()['state'] == panel.DRAFT_READY


def test_a_look_while_parking_parks_the_robot_where_it_stands_and_looks():
    parking = FakeParking(moves=['left'], on_check=lambda number: number == 2 and service.draft_look())
    service = make_service(parking=parking)
    service.set_draft_mode(active=True)
    run_queued(service)
    assert parking.checked == 2
    assert service.fakes.sweep.regions == [(100, 100, 800, 600)]
    assert service.fakes.recogniser.recognised == 1 and service.snapshot()['look_count'] == 1
    assert service.snapshot()['state'] == panel.DRAFT_READY


def test_leaving_while_parking_never_shows_ready():
    parking = FakeParking(moves=['left'], on_check=lambda number: number == 3 and service.set_draft_mode(active=False))
    service = make_service(parking=parking)
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.snapshot() is None and service.frame() is None
    assert service.fakes.camera.closed and service.fakes.sweep.regions == []


def test_the_live_frame_outlines_the_mat_amber_until_parked_then_green():
    frames = []
    parking = FakeParking(moves=['left', 'parked'], on_check=lambda number: frames.append(service.frame()))
    service = make_service(parking=parking)
    service.set_draft_mode(active=True)
    run_queued(service)
    scale = service.frame_width / WIDTH

    def colour_on_the_outline(frame):
        image = cv2.imdecode(numpy.frombuffer(frame['image'], numpy.uint8), cv2.IMREAD_COLOR)
        assert image.shape[1] == service.frame_width
        return image[round(200 * scale), round(1300 * scale)].astype(int)  # the far edge's middle

    blue, green, red = colour_on_the_outline(frames[1])  # drawn at the first frame, seen at the second
    assert red > blue + 80 and green > blue + 60  # amber
    # the parked frame is replaced by the still at once, so it is drawn here directly
    parked = parking.check(None)
    service._publish_parking_frame(numpy.full((HEIGHT, WIDTH, 3), 90, numpy.uint8), advice=parked, parked=True,
                                   guide=parking)
    blue, green, red = colour_on_the_outline(service.frame())
    assert green > red + 60 and green > blue + 60


def test_a_new_instruction_shows_only_once_it_has_held(monkeypatch):
    """The mat at the edge of the view: a marker read in one frame and missed in the next flipped the text faster
    than it could be read (Marco, 2026-12-19)."""
    now = [100.0]
    seen = []

    def tick(number):
        seen.append(service.snapshot()['parking'])
        now[0] += 0.2

    monkeypatch.setattr(draft_service.time, 'monotonic', lambda: now[0])
    flicker = ['left', 'find', 'left', 'find', 'left']
    parking = FakeParking(moves=flicker + ['turn_left'] * 4 + ['parked'], on_check=tick)
    service = make_service(parking=parking, steady=0.5)
    service.set_draft_mode(active=True)
    run_queued(service)
    shown = [advice['move'] for advice in seen[1:]]  # each snapshot shows the frame before it
    assert shown[:5] == ['left'] * 5  # 'find' never held for 0.5 s
    # turn_left from the sixth frame: held for 0.4 s at the eighth, 0.6 s at the ninth
    assert shown[5:9] == ['left', 'left', 'left', 'turn_left']


def test_the_outline_is_green_only_while_the_panel_says_parked(monkeypatch):
    now = [100.0]
    frames = []

    def tick(number):
        frames.append(service.frame())
        now[0] += 0.2

    monkeypatch.setattr(draft_service.time, 'monotonic', lambda: now[0])
    # one parked frame among the moves: not held, so the panel still says left, and the outline stays amber
    parking = FakeParking(moves=['left', 'parked', 'left', 'left'] + ['parked'] * 9, on_check=tick)
    service = make_service(parking=parking, steady=0.5, hold=1.0)
    service.set_draft_mode(active=True)
    run_queued(service)
    image = cv2.imdecode(numpy.frombuffer(frames[2]['image'], numpy.uint8), cv2.IMREAD_COLOR)
    scale = service.frame_width / WIDTH
    blue, green, red = image[round(200 * scale), round(1300 * scale)].astype(int)
    assert red > blue + 80 and green > blue + 60  # amber, the frame that was parked on its own


# ---------------------------------------------------------------------------------------------- back to the parking


def test_a_look_that_finds_no_mat_brings_the_parking_back_then_the_focus():
    """Marco, 2026-12-19: a LOOK tapped while only half the mat was in view ended the instructions, and every look
    after it found no mat."""
    states = []
    parking = FakeParking(on_check=lambda number: states.append(service.snapshot()['state']))
    # entering finds the mat; the look does not; after the parking it is found again
    service = make_service(parking=parking, recogniser=FakeRecogniser(found=[True, False, True]))
    service.remember_focus(270)  # as on the robot: no check of the first frame, so one sight of the mat per step
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.focus_over_mat and parking.checked == 1
    service.draft_look()
    run_queued(service)
    assert parking.checked == 2 and states[-1] == panel.DRAFT_PARKING  # the live view and the advice again
    assert service.fakes.sweep.regions == [(100, 100, 800, 600)] * 2  # the robot moved: the focus measured again
    draft = service.snapshot()
    assert draft['state'] == panel.DRAFT_READY and draft['parking'] is None
    assert draft['look_count'] == 1 and not draft['last_look']['mat_found']  # what the look found stays shown


def test_a_look_while_parking_with_no_mat_in_view_comes_back_to_the_parking():
    """The case at the robot: the parking ended by the look, the mat nowhere, and the instructions are back."""
    parking = FakeParking(moves=['find', 'find', 'parked'],
                          on_check=lambda number: number == 1 and service.draft_look())
    service = make_service(parking=parking, recogniser=FakeRecogniser(found=[False, False, True]))
    service.remember_focus(270)
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.snapshot()['last_look']['mat_found'] is False
    assert parking.checked == 3  # one frame before the look, then the parking again until parked
    assert service.fakes.sweep.regions == [(100, 100, 800, 600)]  # over the mat once it was found
    assert service.snapshot()['state'] == panel.DRAFT_READY


def test_a_look_whose_mat_runs_out_of_the_frame_brings_the_parking_back():
    parking = FakeParking(rooms=[-0.02])
    service = make_service(parking=parking)
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    run_queued(service)
    assert parking.checked == 2 and len(service.fakes.sweep.regions) == 2
    assert service.snapshot()['last_look']['cards'] == ['Sol Ring', 'Black Lotus']  # what it could read, shown


def test_a_look_whose_mat_is_only_near_the_edge_stays_ready():
    """Below the parking's room to spare, but whole: every card was read, and a parking would only cost a sweep."""
    parking = FakeParking(rooms=[0.01])
    service = make_service(parking=parking)
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    run_queued(service)
    assert parking.advised == 1 and parking.checked == 1 and len(service.fakes.sweep.regions) == 1
    assert service.snapshot()['state'] == panel.DRAFT_READY


def test_leaving_during_the_parking_after_a_look_never_shows_ready():
    parking = FakeParking(moves=['left'], on_check=lambda number: number == 3 and service.set_draft_mode(active=False))
    service = make_service(parking=parking, recogniser=FakeRecogniser(found=[True, False]))
    service.set_draft_mode(active=True)
    parking.moves = ['parked', 'left']  # parked on entering, then pushed off before the look
    run_queued(service)
    service.draft_look()
    run_queued(service)
    assert service.snapshot() is None and service.fakes.camera.closed


# ---------------------------------------------------------------------------------------------- the mat from above


def test_the_ready_still_is_the_mat_from_above():
    service = make_service()
    service.set_draft_mode(active=True)
    run_queued(service)
    image = decoded(service.frame())
    assert image.shape[:2] == (724, 1024)  # 1024 across the A3 sheet


def test_a_look_without_the_mat_shows_the_capture_as_it_is():
    """No homography to warp with, and what the camera sees is what is worth seeing then."""
    service = make_service(recogniser=FakeRecogniser(found=[True, False]))
    service.remember_focus(270)
    service.set_draft_mode(active=True)
    run_queued(service)
    frames = []
    service.fakes.parking.on_check = lambda number: frames.append(service.frame())
    service.draft_look()
    run_queued(service)
    image = decoded(frames[0])  # the look's, before the parking it brought back replaced it
    assert image.shape[:2] == (round(HEIGHT * 1024 / WIDTH), 1024)  # 4:3, the capture


def test_the_top_down_view_puts_the_mat_millimetres_where_its_scale_says():
    image = numpy.zeros((HEIGHT, WIDTH, 3), numpy.uint8)
    location = FakeLocation()
    # a white square on the mat from (200, 100) to (220, 120) mm, drawn where the camera sees it
    (x0, y0), (x1, y1) = location.mat_to_image([[200.0, 100.0], [220.0, 120.0]]).round().astype(int)
    image[y0:y1, x0:x1] = 255
    picture, px_per_mm = draft_service.top_down(image, location.homography, width_mm=420.0, height_mm=297.0,
                                                width=840)
    assert px_per_mm == 2.0 and picture.shape[:2] == (594, 840)
    assert picture[220, 420].min() > 240  # the square's middle, (210, 110) mm
    assert picture[190, 420].max() < 15 and picture[220, 380].max() < 15  # 15 and 20 mm off it: the dark mat


# ---------------------------------------------------------------------------------------------- the pick


def look_once(service):
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    run_queued(service)
    return service.snapshot()['last_look']


def test_a_look_that_reads_every_card_picks_one():
    service = make_service(recogniser=FakeRecogniser(unread=0))
    look = look_once(service)
    assert look['pick'] == 'Black Lotus' and look['mat_whole']
    assert service.snapshot()['state'] == panel.DRAFT_READY
    # a full pack, at the test's two cards: the first pick, with nothing drafted yet
    assert (look['pack_number'], look['pick_number']) == (1, 1)
    assert not look['taken'] and look['doubt'] is None and not look['confirmed']
    assert service.fakes.pick_engine.calls == [
        {'pack': ['oracle Sol Ring', 'oracle Black Lotus'], 'pool': [], 'pack_number': 1, 'pick_number': 1}]


def test_no_pick_while_a_card_could_not_be_read():
    """The card it could not read might be the one to take: it asks rather than pick blind (DESIGN 7)."""
    service = make_service()
    look = look_once(service)
    assert look['pick'] is None and look['unreadable'] == 1 and look['mat_whole']
    assert service.fakes.pick_engine.calls == []


def test_no_pick_when_the_mat_is_not_whole_in_the_frame():
    """Cards past the frame's edge are not read at all, not even as unreadable: the parking comes back instead."""
    service = make_service(recogniser=FakeRecogniser(unread=0), parking=FakeParking(rooms=[-0.02]))
    look = look_once(service)
    assert look['pick'] is None and not look['mat_whole']
    assert service.fakes.pick_engine.calls == []


def test_the_pick_is_said_with_the_clip_recorded_for_its_card(capsys):
    service = make_service(recogniser=FakeRecogniser(unread=0), clips=FakeClips({'oracle Black Lotus': b'lotus'}))
    service.verbose = 1
    look_once(service)
    assert service.fakes.said == [b'lotus']
    assert 'pick: Black Lotus (said)' in capsys.readouterr().out


def test_a_pick_with_no_clip_yet_is_shown_and_not_said(capsys):
    """The clips come a few dozen a day (mtg_cube_draft PLAN 2.4): the voice comes in bit by bit."""
    service = make_service(recogniser=FakeRecogniser(unread=0), clips=FakeClips({'oracle Sol Ring': b'sol'}))
    service.verbose = 1
    look = look_once(service)
    assert look['pick'] == 'Black Lotus' and service.fakes.said == []
    assert 'pick: Black Lotus (not said)' in capsys.readouterr().out


@pytest.fixture
def end_sound(tmp_path):
    """(the settings for a sound at the end of the draft, the PCM it is at their volume)"""
    path = tmp_path / 'end.wav'
    utils.save_wave_file(str(path), numpy.array([1000, -2000, 30000], dtype=numpy.int16).tobytes(), rate=24000)
    pcm = numpy.array([500, -1000, 15000], dtype=numpy.int16).tobytes()
    return {'end_sound': str(path), 'end_sound_volume': 0.5}, pcm


def last_cards(service, names):
    """A look at each of these cards alone on the mat: with a pack of one card, a round of the draft each."""
    for name in names:
        service.fakes.recogniser.card_names = [name]
        service.draft_look()
        run_queued(service)


def one_card_packs(settings, **kwargs):
    clips = FakeClips({f'oracle {name}': name.encode() for name in ('Opt', 'Ponder', 'Shock')},
                      notices={'cannot_read': b'cannot'})
    service = make_service(recogniser=FakeRecogniser(cards=('Opt',), unread=0), clips=clips, **settings, **kwargs)
    service.set_draft_mode(active=True)
    run_queued(service)
    return service


def test_the_end_of_the_draft_sounds_after_its_last_pick_and_once(end_sound, capsys):
    settings, pcm = end_sound
    service = one_card_packs(settings)
    service.verbose = 1
    last_cards(service, ['Opt', 'Ponder'])
    assert service.fakes.said == [b'Opt', b'Ponder']  # the last card of a round is not the end
    last_cards(service, ['Shock'])
    assert service.fakes.said == [b'Opt', b'Ponder', b'Shock', pcm]
    assert 'the draft is over, 3 cards drafted' in capsys.readouterr().out

    last_cards(service, ['Shock'])  # the same card looked at again
    assert service.fakes.said[4:] == [b'Shock']
    service.undo()
    service.undo()
    run_queued(service)
    last_cards(service, ['Shock'])  # taken back, it ends again
    assert service.fakes.said[5:] == [b'Shock', pcm]


def test_a_last_card_it_cannot_read_is_not_the_end_until_it_is_picked(end_sound):
    settings, pcm = end_sound
    service = one_card_packs(settings)
    last_cards(service, ['Opt', 'Ponder'])
    service.fakes.recogniser.card_names, service.fakes.recogniser.unread_count = [], 1
    service.draft_look()
    run_queued(service)
    assert service.fakes.said[2:] == [b'cannot']
    service.fakes.recogniser.unread_count = 0
    last_cards(service, ['Shock'])
    assert service.fakes.said[3:] == [b'Shock', pcm]


@pytest.mark.parametrize('settings, speaker', [
    ({'end_sound': None}, True), ({'end_sound': 'not_there.wav'}, True), ({}, False)])
def test_with_no_sound_or_no_speaker_the_draft_ends_all_the_same(settings, speaker, quiet_health):
    service = one_card_packs(settings, speaker=speaker)
    last_cards(service, ['Opt', 'Ponder', 'Shock'])
    assert service.fakes.said == ([b'Opt', b'Ponder', b'Shock'] if speaker else [])
    assert service.snapshot()['state'] == panel.DRAFT_READY and quiet_health == []


@pytest.fixture
def high_value_sound(tmp_path):
    """(the settings for a sound before a pick of high value, the PCM it is at their volume)"""
    path = tmp_path / 'high_value.wav'
    utils.save_wave_file(str(path), numpy.array([400, -800], dtype=numpy.int16).tobytes(), rate=24000)
    return ({'high_value_sound': str(path), 'high_value_sound_volume': 0.25},
            numpy.array([100, -200], dtype=numpy.int16).tobytes())


def test_a_pick_of_high_value_sounds_right_before_it_is_said_every_time(high_value_sound, capsys):
    settings, pcm = high_value_sound
    service = make_service(recogniser=FakeRecogniser(unread=0), clips=FakeClips({'oracle Black Lotus': b'lotus'}),
                           high_value=['oracle Black Lotus'], **settings)
    service.verbose = 1
    assert look_once(service)['pick'] == 'Black Lotus'
    assert service.fakes.said == [pcm, b'lotus']
    assert 'pick: Black Lotus (said), high-value' in capsys.readouterr().out
    service.draft_look()  # the same pack looked at again: the pick is said again, and so is its sound
    run_queued(service)
    assert service.fakes.said == [pcm, b'lotus'] * 2


def test_a_card_of_high_value_left_in_the_pack_makes_no_sound(high_value_sound, capsys):
    """Only the pick's own (Marco, 2026-12-26): the sound would tell the table what is being passed on."""
    settings, _ = high_value_sound
    service = make_service(recogniser=FakeRecogniser(unread=0), clips=FakeClips({'oracle Black Lotus': b'lotus'}),
                           high_value=['oracle Sol Ring'], **settings)
    service.verbose = 1
    look = look_once(service)
    assert look['pick'] == 'Black Lotus' and 'Sol Ring' in look['cards']
    assert service.fakes.said == [b'lotus'] and 'high-value' not in capsys.readouterr().out


def test_a_pack_with_no_pick_makes_no_high_value_sound(high_value_sound):
    settings, _ = high_value_sound
    service = make_service(clips=FakeClips(notices={'cannot_read': b'cannot'}),  # one card it could not read
                           high_value=['oracle Black Lotus', 'oracle Sol Ring'], **settings)
    look_once(service)
    assert service.fakes.said == [b'cannot']


@pytest.mark.parametrize('file_name', [None, 'not_there.wav'])
def test_with_no_high_value_sound_the_pick_is_said_all_the_same(file_name, quiet_health):
    service = make_service(recogniser=FakeRecogniser(unread=0), clips=FakeClips({'oracle Black Lotus': b'lotus'}),
                           high_value=['oracle Black Lotus'], high_value_sound=file_name)
    look_once(service)
    assert service.fakes.said == [b'lotus'] and quiet_health == []


def test_nothing_is_said_from_an_empty_mat():
    service = make_service(recogniser=FakeRecogniser(cards=(), unread=0),
                           clips=FakeClips(notices={'cannot_read': b'cannot'}))
    look_once(service)
    assert service.fakes.said == []


def test_a_look_that_cannot_read_a_card_says_so_instead_of_a_pick(capsys):
    """mtg_cube_draft PLAN 2.6: the robot asks rather than pick blind, out loud too, as the panel outlines the card
    in red."""
    service = make_service(clips=FakeClips(notices={'cannot_read': b'cannot'}))  # one card it could not read
    service.verbose = 1
    look = look_once(service)
    assert look['pick'] is None and service.fakes.said == [b'cannot']
    assert ', no pick (said)' in capsys.readouterr().out


def test_the_cannot_read_notice_not_recorded_yet_is_not_said(capsys):
    service = make_service()
    service.verbose = 1
    look_once(service)
    assert service.fakes.said == [] and ', no pick (not said)' in capsys.readouterr().out


def test_a_mat_not_whole_says_nothing_since_the_parking_comes_back():
    """Cards past the frame's edge are not read at all, so it is not a card it cannot read: the panel's
    instructions are the answer."""
    service = make_service(parking=FakeParking(rooms=[-0.02]), clips=FakeClips(notices={'cannot_read': b'cannot'}))
    look_once(service)
    assert service.fakes.said == []


def test_a_clip_that_would_not_play_right_is_not_said_and_the_log_says_why(capsys):
    """The speaker plays whatever it is sent: a clip at the wrong rate would be noise, and nothing would say so."""
    service = make_service(recogniser=FakeRecogniser(unread=0), clips=FakeClips(unusable=['oracle Black Lotus']))
    look = look_once(service)
    assert look['pick'] == 'Black Lotus' and service.fakes.said == []
    assert 'cannot say Black Lotus: oracle Black Lotus.wav is 1 channel(s), 16 bit, 16000 Hz' in capsys.readouterr().out


def test_without_a_speaker_the_pick_is_only_shown():
    service = make_service(recogniser=FakeRecogniser(unread=0), speaker=False)
    assert look_once(service)['pick'] == 'Black Lotus'


def test_no_pick_from_an_empty_mat():
    service = make_service(recogniser=FakeRecogniser(cards=(), unread=0))
    look = look_once(service)
    assert look['pick'] is None and look['cards'] == []
    assert service.fakes.pick_engine.calls == []


def test_the_pick_is_outlined_thick_in_its_own_colour():
    service = make_service(recogniser=FakeRecogniser(unread=0))
    look_once(service)
    image = decoded(service.frame())
    px_per_mm = service.frame_width / SHEET.width_mm
    thin = max(2, round(service.frame_width / 400))

    def pixel(x_px, y_mm=64.0):
        return image[round(y_mm * px_per_mm), round(x_px)].astype(int)

    pick_blue, pick_green, pick_red = (int(value) for value in reversed(panel.PICK_COLOUR))
    edge = 90.0 * px_per_mm  # Black Lotus, the pick
    blue, green, red = pixel(edge)
    assert abs(blue - pick_blue) < 40 and abs(green - pick_green) < 40 and abs(red - pick_red) < 40
    blue, green, red = pixel(edge + thin)  # past where a thin line ends, still on the thick one
    assert blue > red + 100
    blue, green, red = pixel(10.0 * px_per_mm)  # Sol Ring, read and not picked: thin and green
    assert green > red + 60 and green > blue + 60
    assert abs(int(pixel(10.0 * px_per_mm + 2 * thin)[1]) - 90) < 25  # past its thin line: the photo


# ---------------------------------------------------------------------------------------------- the draft


def look_again(service, cards=None, unread=None):
    """Another look, at the cards now on the mat (the recogniser's names), from READY."""
    if cards is not None:
        service.fakes.recogniser.card_names = list(cards)
    if unread is not None:
        service.fakes.recogniser.unread_count = unread
    service.draft_look()
    run_queued(service)
    return service.snapshot()['last_look']


def test_the_pick_joins_the_pool_when_the_next_pack_is_looked_at():
    """mtg_cube_draft PLAN 3.1: the pick engine weighs each pack against what the robot has drafted."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus', 'Mox Jet'), unread=0))
    look_once(service)
    look = look_again(service, cards=('Time Walk', 'Ancestral Recall'))
    assert (look['pack_number'], look['pick_number']) == (1, 2)
    assert service.fakes.pick_engine.calls[-1]['pool'] == ['oracle Black Lotus']
    assert service.fakes.drafts[-1].drafted == ['oracle Black Lotus', 'oracle Time Walk']


def test_the_same_pack_looked_at_again_is_not_picked_twice():
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    first = look_once(service)
    again = look_again(service)
    assert (first['pick_number'], again['pick_number']) == (1, 1)
    assert [call['pool'] for call in service.fakes.pick_engine.calls] == [[], []]
    assert service.fakes.drafts[-1].drafted == ['oracle Black Lotus']


def test_an_unreadable_card_counts_in_the_pack_and_the_pick_comes_once_it_is_read():
    """Fixed and looked at again, it is the same pack: the pick it then makes is the pack's only one."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring',), unread=1))
    refused = look_once(service)
    assert refused['pick'] is None and refused['pick_number'] == 1
    fixed = look_again(service, cards=('Sol Ring', 'Black Lotus'), unread=0)
    assert fixed['pick'] == 'Black Lotus' and fixed['pick_number'] == 1
    assert service.fakes.drafts[-1].drafted == ['oracle Black Lotus']


def test_a_look_that_cannot_see_the_whole_mat_is_not_placed_in_the_draft():
    """Cards past the frame's edge are not counted at all: placed, they would read as the next pick."""
    service = make_service(recogniser=FakeRecogniser(unread=0), parking=FakeParking(rooms=[-0.02]))
    look = look_once(service)
    assert look['pack_number'] is None and look['pick_number'] is None
    assert service.fakes.drafts[-1].count is None


# ---------------------------------------------------------------------------------------------- kept on disk


def leave(service):
    service.set_draft_mode(active=False)
    run_queued(service)


def enter(service):
    service.set_draft_mode(active=True)
    run_queued(service)


def kept_log(service=None):
    """The lines of the last draft's log, as dicts."""
    folder = sorted(MEMORY['drafts'].iterdir())[-1]
    return [json.loads(line) for line in (folder / 'log.jsonl').read_text(encoding='utf-8').splitlines()]


def test_entering_again_goes_on_with_the_draft(capsys):
    """mtg_cube_draft PLAN 3.5, Marco 2026-12-20: the last draft, recent and with picks left, is resumed, and the
    panel says where it stood until the next look."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    service.verbose = 1
    look_once(service)
    leave(service)
    enter(service)

    assert service.snapshot()['resumed'] == {'pack_number': 1, 'pick_number': 1, 'drafted': 1}
    assert service.snapshot()['started'] and len(service.fakes.drafts) == 1
    assert ' resumed, last changed 0 minutes ago' in capsys.readouterr().out
    look = look_again(service, cards=('Sol Ring',))  # the pick taken out
    assert look['taken'] and look['pick'] == 'Black Lotus'
    assert service.snapshot()['resumed'] is None
    assert [line['event'] for line in kept_log()] == ['look', 'left', 'resumed', 'look']


def test_after_a_crash_the_app_goes_on_with_the_draft_as_kept():
    """A new service, as the app restarted, with the draft kept by the one before."""
    first = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    look_once(first)
    look_again(first, cards=('Time Walk',))  # the next pack, with Black Lotus in the pool

    service = make_service(recogniser=FakeRecogniser(cards=('Time Walk',), unread=0))
    enter(service)

    assert service.fakes.drafts == []  # none new
    assert service.snapshot()['resumed'] == {'pack_number': 1, 'pick_number': 2, 'drafted': 2}
    service.undo()
    run_queued(service)  # the looks UNDO can take back are kept too
    assert service.snapshot()['taken_back'] == {'pack_number': 1, 'pick_number': 2}
    assert service.draft.drafted == ['oracle Black Lotus']


def test_entering_again_after_a_new_draft_starts_an_empty_one():
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    look_once(service)
    service.new_draft()
    run_queued(service)
    assert kept_log()[-1]['event'] == 'ended'
    leave(service)
    look = look_once(service)
    assert (look['pack_number'], look['pick_number']) == (1, 1) and not look['taken']  # a pack new to this draft
    assert service.snapshot()['resumed'] is None and len(service.fakes.drafts) == 3
    assert len(list(MEMORY['drafts'].iterdir())) == 2


def test_a_drafting_entered_and_left_without_a_look_keeps_nothing():
    service = make_service()
    enter(service)
    leave(service)
    enter(service)
    assert not MEMORY['drafts'].exists() and len(service.fakes.drafts) == 2


def test_each_look_is_kept_with_its_photograph_and_every_card_s_distance_and_margin(capsys):
    """For going over a look on the PC: the panel shows neither (mtg_cube_draft PLAN 1.6)."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=1))
    service.verbose = 1
    look_once(service)

    folder = sorted(MEMORY['drafts'].iterdir())[-1]
    line = kept_log()[0]
    assert line['look'] == 1 and line['capture'] == 'look_0001.jpg'
    assert cv2.imread(str(folder / 'look_0001.jpg')).shape == (HEIGHT, WIDTH, 3)
    assert [(card['name'], card['distance'], card['margin']) for card in line['cards']] == [
        ('Sol Ring', 60, 35), ('Black Lotus', 60, 35)]
    assert [(card['name'], card['distance']) for card in line['unread']] == [(None, 130)]
    assert (line['pick'], line['pack_number'], line['pick_number'], line['drafted']) == (None, 1, 1, 0)
    assert line['focus'] == 250 and line['said'] is False and 'spots' not in line
    assert f'[{folder.name}/look_0001]' in capsys.readouterr().out


def test_undo_new_draft_and_the_players_are_in_the_log():
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    look_once(service)
    service.undo()
    run_queued(service)
    service.new_draft()
    run_queued(service)
    lines = kept_log()
    assert [line['event'] for line in lines] == ['look', 'undo', 'ended']
    assert (lines[1]['pack_number'], lines[1]['pick_number']) == (1, 1)


def test_a_disk_that_fails_is_said_and_the_drafting_goes_on(capsys, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, 'No space left on device')

    monkeypatch.setattr(library().DraftArchive, 'start', full)
    service = make_service(recogniser=FakeRecogniser(unread=0))
    service.verbose = 1
    assert look_once(service)['pick'] == 'Black Lotus'
    assert 'the draft could not be kept on disk (OSError: [Errno 28] No space left on device)' in \
        capsys.readouterr().out


def test_a_resumed_draft_sets_the_players_for_a_new_draft_after_it():
    first = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    enter(first)
    first.change_players(-5)
    run_queued(first)
    first.draft_look()
    run_queued(first)

    service = make_service()
    enter(service)
    assert service.players == 3 and service.snapshot()['players'] == 3


def test_the_log_says_where_the_look_falls_in_the_draft(capsys):
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    service.verbose = 1
    look_once(service)
    look_again(service)
    look_again(service, cards=('Mox Jet',))
    out = capsys.readouterr().out
    assert 'pack 1 pick 1, 0 drafted, pick: Black Lotus' in out
    assert 'pack 1 pick 1 again, 0 drafted' in out
    assert 'pack 1 pick 2, 1 drafted, pick: Mox Jet' in out


def test_a_new_draft_empties_the_pool_and_the_next_look_is_pack_1(capsys):
    """mtg_cube_draft PLAN 3.2: the panel's NEW DRAFT, through the RDK X3."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus', 'Mox Jet'), unread=0))
    service.verbose = 1
    look_once(service)
    look_again(service, cards=('Time Walk', 'Ancestral Recall'))
    before = service.frame()

    service.new_draft()
    run_queued(service)

    snapshot = service.snapshot()
    assert snapshot['state'] == panel.DRAFT_READY and snapshot['last_look'] is None  # its pick gone from the panel
    assert service.frame() is not before  # the mat as it lies now, nothing outlined
    assert 'a new draft, asked from the panel (2 cards drafted in the last one)' in capsys.readouterr().out
    look = look_again(service, cards=('Sol Ring', 'Black Lotus', 'Mox Jet'))
    assert (look['pack_number'], look['pick_number'], look['doubt']) == (1, 1, None)  # cards it saw: a new draft
    assert service.fakes.pick_engine.calls[-1]['pool'] == []


def test_a_new_draft_asked_after_a_look_comes_after_it():
    """Queued like a look: it never falls between a look's counting of the pack and its pick."""
    service = make_service(recogniser=FakeRecogniser(unread=0))
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    service.new_draft()
    run_queued(service)
    assert service.fakes.drafts[0].drafted == ['oracle Black Lotus']
    assert service.fakes.drafts[1].count is None


def test_a_new_draft_outside_the_drafting_does_nothing():
    service = make_service()
    service.new_draft()
    assert service._requests.empty()


# ---------------------------------------------------------------------------------------------- the checks


def test_a_look_in_doubt_picks_nothing_says_why_and_outlines_the_card_in_question(capsys):
    """mtg_cube_draft PLAN 3.3: the card the robot took from the last pack is in this one, so one read is wrong."""
    first_pack = ('Sol Ring', 'Black Lotus', 'Mox Jet', 'Mox Pearl')
    service = make_service(recogniser=FakeRecogniser(cards=first_pack, unread=0),
                           clips=FakeClips(notices={'check_pack': b'check'}))
    service.verbose = 1
    look_once(service)

    look = look_again(service, cards=('Time Walk', 'Ancestral Recall', 'Black Lotus'))

    assert look['pick'] is None and look['doubt'] == 'The card in red is already in my pool.'
    assert (look['pack_number'], look['pick_number'], look['confirmed']) == (None, None, False)
    assert service.fakes.said[-1] == b'check'
    assert len(service.fakes.pick_engine.calls) == 1  # the first look's only
    assert 'in doubt (said): The card in red is already in my pool.' in capsys.readouterr().out
    image = decoded(service.frame())
    px_per_mm = service.frame_width / SHEET.width_mm

    def colour(x_mm):
        return image[round(64.0 * px_per_mm), round(x_mm * px_per_mm)].astype(int)

    blue, green, red = colour(170.0)  # Black Lotus, third from the left: in question, red
    assert red > green + 60 and red > blue + 60
    blue, green, red = colour(10.0)  # Time Walk: read, green
    assert green > red + 60 and green > blue + 60


def test_the_same_doubt_again_is_confirmed_and_the_draft_goes_on(capsys):
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus', 'Mox Jet'), unread=0))
    service.verbose = 1
    look_once(service)
    doubted = look_again(service, cards=('Time Walk',))
    assert doubted['doubt'] == 'I count 1 card, I expected 2.' and doubted['pick'] is None

    look = look_again(service)

    assert look['pick'] == 'Time Walk' and look['confirmed'] and look['doubt'] == doubted['doubt']
    assert (look['pack_number'], look['pick_number']) == (1, 3)
    assert service.fakes.pick_engine.calls[-1]['pool'] == ['oracle Black Lotus']
    assert 'confirmed at the table: I count 1 card, I expected 2.' in capsys.readouterr().out


def test_looking_again_after_the_pick_was_taken_out_says_so_and_picks_nothing_more(capsys):
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus', 'Mox Jet'), unread=0),
                           clips=FakeClips(notices={'already_picked': b'already'}))
    service.verbose = 1
    look_once(service)

    look = look_again(service, cards=('Sol Ring', 'Mox Jet'))

    assert look['pick'] == 'Black Lotus' and look['taken'] and look['doubt'] is None
    assert (look['pack_number'], look['pick_number']) == (1, 1)
    assert service.fakes.said[-1] == b'already' and len(service.fakes.pick_engine.calls) == 1
    assert 'pick already taken out: Black Lotus (said)' in capsys.readouterr().out
    assert service.fakes.drafts[-1].drafted == ['oracle Black Lotus']


def test_the_players_change_by_one_and_are_kept_for_the_drafts_after(capsys):
    service = make_service(recogniser=FakeRecogniser(unread=0))
    service.verbose = 1
    service.set_draft_mode(active=True)
    run_queued(service)
    service.change_players(change=-1)
    service.change_players(change=-1)  # a quick second tap: added to the first
    run_queued(service)
    assert service.snapshot()['players'] == 6 and 'Drafting: 6 players at the table' in capsys.readouterr().out
    service.new_draft()
    run_queued(service)
    assert service.snapshot()['players'] == 6
    service.set_draft_mode(active=False)
    run_queued(service)
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.snapshot()['players'] == 6 and service.fakes.drafts[-1].players == 6


def test_the_players_outside_the_drafting_change_nothing():
    service = make_service()
    service.change_players(change=1)
    assert service._requests.empty()


def test_the_panel_knows_once_the_draft_has_started():
    """It offers the players until the first look is placed."""
    service = make_service(recogniser=FakeRecogniser(unread=0))
    service.set_draft_mode(active=True)
    run_queued(service)
    assert service.snapshot()['started'] is False
    look_again(service)
    assert service.snapshot()['started'] is True


def test_each_look_gives_the_recogniser_the_cards_the_draft_expects():
    """A second chance at a card it could not read (mtg_cube_draft PLAN 3.3): the pack on the mat again, at least."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=0))
    look_once(service)
    look_again(service)
    assert service.fakes.recogniser.candidates[0] == set()  # nothing seen yet
    assert service.fakes.recogniser.candidates[-1] == {'oracle Sol Ring', 'oracle Black Lotus'}


def test_the_players_tapped_while_parking_show_at_once(capsys):
    """Marco at the robot: the - tapped while parking kept showing 8, the taps waiting until the parking ended."""
    shown = []

    def meanwhile(number):
        if number == 2:
            for _ in range(8):
                service.change_players(change=-1)
        elif number == 3:
            shown.append(service.snapshot()['players'])
            service.draft_look()

    service = make_service(parking=FakeParking(moves=['left'], on_check=meanwhile), recogniser=FakeRecogniser(unread=0))
    service.verbose = 1
    service.set_draft_mode(active=True)
    run_queued(service)
    assert shown == [1]
    assert service.fakes.drafts[-1].players == 1
    assert capsys.readouterr().out.count('Drafting: 1 player at the table') == 1



# ---------------------------------------------------------------------------------------------- taken back


def test_a_look_taken_back_goes_from_the_panel_and_the_next_look_redoes_it(capsys):
    """mtg_cube_draft PLAN 3.4: the panel's UNDO, through the RDK X3."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus', 'Mox Jet'), unread=0))
    service.verbose = 1
    look_once(service)
    look_again(service, cards=('Time Walk', 'Ancestral Recall'))
    before = service.frame()

    service.undo()
    run_queued(service)

    snapshot = service.snapshot()
    assert snapshot['last_look'] is None and snapshot['taken_back'] == {'pack_number': 1, 'pick_number': 2}
    assert snapshot['started'] is True and service.frame() is not before
    assert 'Drafting: pack 1 pick 2 taken back, asked from the panel (0 drafted)' in capsys.readouterr().out
    look = look_again(service)
    assert (look['pack_number'], look['pick_number'], look['doubt']) == (1, 2, None)
    assert service.snapshot()['taken_back'] is None
    assert service.fakes.pick_engine.calls[-1]['pool'] == ['oracle Black Lotus']


def test_a_doubt_confirmed_by_mistake_taken_back_is_a_doubt_again():
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus', 'Mox Jet', 'Time Walk'),
                                                     unread=0))
    look_once(service)
    look_again(service, cards=('Ancestral Recall', 'Mox Pearl'))  # one card short of the three due
    assert look_again(service)['confirmed']

    service.undo()
    run_queued(service)

    look = look_again(service)
    assert look['doubt'] and not look['confirmed'] and look['pick'] is None


def test_taken_back_to_the_start_the_draft_has_not_started_and_there_is_nothing_more_to_take_back(capsys):
    service = make_service(recogniser=FakeRecogniser(unread=0))
    service.verbose = 1
    look_once(service)
    service.undo()
    service.undo()
    run_queued(service)
    assert service.snapshot()['started'] is False
    assert service.snapshot()['taken_back'] == {'pack_number': 1, 'pick_number': 1}
    assert 'Drafting: nothing to take back' in capsys.readouterr().out


def test_an_undo_asked_after_a_look_takes_that_look_back():
    """Queued like a look: it takes back the look before it, never half of one."""
    service = make_service(recogniser=FakeRecogniser(unread=0))
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    service.undo()
    run_queued(service)
    assert service.fakes.drafts[0].count is None


def test_an_undo_outside_the_drafting_does_nothing():
    service = make_service()
    service.undo()
    assert service._requests.empty()


def test_a_new_draft_forgets_a_look_taken_back():
    service = make_service(recogniser=FakeRecogniser(unread=0))
    look_once(service)
    service.undo()
    service.new_draft()
    run_queued(service)
    assert service.snapshot()['taken_back'] is None


# ---------------------------------------------------------------------------------------------- a card it cannot read, again


def test_looking_again_at_a_card_it_still_cannot_read_picks_from_the_cards_read(capsys):
    """Marco at the robot, 2026-12-20: LOOK again was the table's answer, and the robot kept refusing. The first look
    asks; the second, of the same pack still with a card it cannot read, picks without it."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Mox Jet'), unread=1))
    service.verbose = 1
    assert look_once(service)['pick'] is None

    look = look_again(service)

    assert look['pick'] == 'Sol Ring' and look['unreadable'] == 1
    assert service.fakes.pick_engine.calls[-1]['pack'] == ['oracle Sol Ring', 'oracle Mox Jet']
    assert ', pick without the unreadable: Sol Ring' in capsys.readouterr().out
    look_again(service, cards=('Time Walk', 'Ancestral Recall'), unread=0)
    assert service.fakes.drafts[-1].drafted[0] == 'oracle Sol Ring'


def test_a_card_fixed_after_the_refusal_is_weighed_with_the_rest():
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Mox Jet'), unread=1))
    look_once(service)
    look = look_again(service, cards=('Sol Ring', 'Mox Jet', 'Black Lotus'), unread=0)
    assert look['pick'] == 'Black Lotus'


def test_only_the_look_right_after_a_refusal_goes_on_without_the_card():
    """A look taken back, or a new draft, between the two: the next one asks again."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Mox Jet'), unread=1))
    look_once(service)
    service.undo()
    run_queued(service)
    assert look_again(service)['pick'] is None
    service.new_draft()
    run_queued(service)
    assert look_again(service)['pick'] is None
    assert look_again(service)['pick'] == 'Sol Ring'


def test_a_look_says_where_each_card_lies_on_the_picture_for_the_names():
    """The panel writes the names on the cards: fractions of the picture, the whole A3 sheet seen from above."""
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus'), unread=1))
    look_once(service)
    look = look_again(service)  # picks without the card it cannot read: Black Lotus
    spots = look['spots']
    assert [(spot['name'], spot['kind']) for spot in spots] == [('Sol Ring', 'read'), ('Black Lotus', 'pick'),
                                                               (None, 'unread')]
    assert spots[0] == {'name': 'Sol Ring', 'kind': 'read', 'x': round(41.5 / 420, 4), 'y': round(64 / 297, 4),
                        'width': 0.15}


def test_the_cards_in_doubt_are_marked_so_in_the_spots():
    service = make_service(recogniser=FakeRecogniser(cards=('Sol Ring', 'Black Lotus', 'Mox Jet', 'Time Walk'),
                                                     unread=0))
    look_once(service)
    look = look_again(service, cards=('Ancestral Recall', 'Mox Pearl', 'Sol Ring'))  # Sol Ring was in the pack before
    assert look['doubt'] and [spot['kind'] for spot in look['spots']] == ['read', 'read', 'doubted']
