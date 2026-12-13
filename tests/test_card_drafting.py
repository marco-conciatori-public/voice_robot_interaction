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

import types
from pathlib import Path

import numpy
import pytest

cv2 = pytest.importorskip('cv2')

from robot_link import panel  # noqa: E402
from card_drafting import draft_service  # noqa: E402
from card_drafting.draft_service import DraftService  # noqa: E402

WIDTH, HEIGHT = 2592, 1944


class FakeCamera:
    def __init__(self, fail_open=False):
        self.fail_open = fail_open
        self.opened = False
        self.closed = False
        self.focus = None
        self.captures = 0

    def open(self):
        if self.fail_open:
            raise RuntimeError('could not open the arm camera (/dev/video0)')
        self.opened = True

    def set_focus(self, value):
        self.focus = value

    def capture(self):
        self.captures += 1
        return numpy.full((HEIGHT, WIDTH, 3), 90, numpy.uint8)

    def fresh_capture(self):
        return self.capture()

    def close(self):
        self.closed = True


class FakeLocation:
    """The mat filling the frame, 4 px per mm, its corner at (100, 100)."""

    def __init__(self, found=True):
        self.found = found

    def mat_to_image(self, points):
        return numpy.asarray(points, dtype=numpy.float64) * 4.0 + 100.0


class FakeCard:
    def __init__(self, name, x_mm, y_mm=20.0):
        self.name = name
        self.x_mm = x_mm
        self.y_mm = y_mm

    def corners_mm(self):
        x, y = self.x_mm, self.y_mm
        return numpy.array([[x, y], [x + 63.0, y], [x + 63.0, y + 88.0], [x, y + 88.0]])


class FakeRecogniser:
    def __init__(self, found=True):
        """found: whether the mat is in sight, or a list of it, one per locate or recognise (the last one stays)."""
        self.found = list(found) if isinstance(found, (list, tuple)) else [found]
        self.located = 0
        self.recognised = 0

    def _found(self):
        return self.found.pop(0) if len(self.found) > 1 else self.found[0]

    def locate(self, image):
        self.located += 1
        return FakeLocation(self._found())

    def recognise(self, image):
        self.recognised += 1
        found = self._found()
        location = FakeLocation(found)
        cards = [FakeCard('Sol Ring', 10.0), FakeCard('Black Lotus', 90.0)] if found else []
        unread = [FakeCard(None, 170.0)] if found else []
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


class FakeUsbCamera:
    def __init__(self, lets_go=True):
        self.lets_go = lets_go
        self.calls = []

    def reserve(self, timeout):
        self.calls.append('reserve')
        return self.lets_go

    def release(self):
        self.calls.append('release')


def make_service(camera=None, recogniser=None, usb=None, load_error=None):
    camera = camera if camera is not None else FakeCamera()
    recogniser = recogniser if recogniser is not None else FakeRecogniser()
    sweep = FakeSweep()

    def loader():
        if load_error is not None:
            raise load_error
        return {'recogniser': recogniser, 'geometry': None, 'focus_sweep': sweep,
                'mat_region': lambda location, geometry, image_shape: (100, 100, 800, 600) if location.found else None,
                'centre_region': lambda shape: ('centre', shape[:2])}

    service = DraftService(usb_camera=usb if usb is not None else FakeUsbCamera(),
                           camera_factory=lambda parameters: camera, library_loader=loader, verbose=0)
    service.fakes = types.SimpleNamespace(camera=camera, recogniser=recogniser, sweep=sweep)
    return service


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
    assert draft == {'state': panel.DRAFT_READY, 'error': None, 'look_count': 0, 'last_look': None}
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


def test_the_look_frame_outlines_read_cards_in_green_and_unread_ones_in_red():
    service = make_service()
    service.set_draft_mode(active=True)
    run_queued(service)
    service.draft_look()
    run_queued(service)

    image = cv2.imdecode(numpy.frombuffer(service.frame()['image'], numpy.uint8), cv2.IMREAD_COLOR)
    assert image.shape[1] == service.frame_width
    scale = service.frame_width / WIDTH

    def pixel(x_mm, y_mm):
        x, y = (numpy.array([x_mm, y_mm]) * 4.0 + 100.0) * scale
        return image[round(y), round(x)].astype(int)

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
    assert service.snapshot() == {'state': panel.DRAFT_STARTING, 'error': None, 'look_count': 0, 'last_look': None}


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
    assert callable(focus_sweep.mat_region) and callable(CardRecogniser.locate)
