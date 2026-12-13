"""
The card drafting on the Jetson: mtg_cube_draft's recognition, driven by the RDK X3's drafting sub-mode.

The messages are in robot_link/drafting.py, the reasons in mtg_cube_draft's docs/DESIGN.md 10.3 and 10.4. The RDK X3
owns the sub-mode and says when it starts and ends (set_draft_mode, a state it also sends on every connection); the
touch panel's "look and choose" comes through it too (draft_look). Both arrive on the command channel's receiver
thread, so they only queue work: the start-up and a look take seconds, and run here on a thread of their own.

Entering: the app's camera gives the device up (UsbCamera.reserve), the camera opens at full resolution, the focus
sweep finds the mat's focus and keeps it (mtg_cube_draft/runtime/focus_sweep.py), and the hash database is loaded,
all of it once, so a look costs only a capture and the recognition. Leaving: the camera closes and goes back to the
app.

The focus is measured over the mat, never taken from a config (mtg_cube_draft DESIGN.md section 4). Without the mat
in view a sweep measures noise: on the robot, with nothing to see, it read the same sharpness from 0 to 800 and
settled on 475. So a mat not found on entering gets a sweep over the middle of the frame (it may only be too blurred
for its markers) and a second try; if it is still not found, the first look that finds it sweeps again over it
before reading.

What happens shows on the touch panel, which runs on this machine: the 'draft' key of the app status (snapshot,
layout in robot_link/panel.py) and the frames of the panel's frame server (frame), each capture with the cards it
read outlined in green and the ones it could not in red.
"""

import sys
import time
import queue
import threading

import cv2
import numpy

import args
import global_constants as gc
from robot_link import panel
from robot_link import thread_health
from card_drafting.draft_camera import DraftCamera

# the mtg_cube_draft submodule: its package is one folder down, so the folder goes on the path for the import
LIBRARY_FOLDER = gc.PROJECT_FOLDER_PATH + 'mtg_cube_draft'

_START = 'start'
_STOP = 'stop'
_LOOK = 'look'

_READ_COLOUR = (60, 200, 60)  # BGR
_UNREAD_COLOUR = (40, 40, 230)


def reading_order(recognition) -> list:
    """
    The cards read, as the panel's picture shows them: rows from the top, each from the left. A list in that order can
    be matched to the picture at a glance, which an alphabetical one could not (Marco, at the robot). Rows are told
    apart in the picture, cards less than half a card's height apart in it sharing one, so a mat seen a little askew
    still gives clean rows.
    """
    placed = []
    for card in recognition.cards:
        corners = numpy.asarray(recognition.location.mat_to_image(card.corners_mm()), dtype=numpy.float64)
        centre = corners.mean(axis=0)
        placed.append((float(centre[1]), float(centre[0]), float(numpy.ptp(corners[:, 1])), card))
    if not placed:
        return []
    tolerance = float(numpy.median([height for _, _, height, _ in placed])) / 2
    placed.sort(key=lambda item: item[0])
    rows = []
    for item in placed:
        if rows and item[0] - rows[-1][0][0] <= tolerance:
            rows[-1].append(item)
        else:
            rows.append([item])
    return [card for row in rows for _, _, _, card in sorted(row, key=lambda item: item[1])]


class BeatingCamera:
    """The camera, beating the thread health at every frame: the focus sweep takes tens of seconds."""

    def __init__(self, camera):
        self.camera = camera

    def set_focus(self, value: int) -> None:
        self.camera.set_focus(value)

    def capture(self):
        thread_health.beat()
        return self.camera.capture()


class DraftService:
    def __init__(self, usb_camera=None, camera_factory=None, library_loader=None, **kwargs):
        """
        :param usb_camera: the app's camera (UsbCamera), reserved while drafting; None when there is none.
        :param camera_factory: builds the full resolution camera from the config's camera block (tests).
        :param library_loader: returns the mtg_cube_draft objects a draft needs (tests); see _load_library.
        """
        parameters = args.import_args(yaml_path=gc.CONFIG_FOLDER_PATH + 'drafting.yaml', **kwargs)
        self.verbose = parameters['verbose']
        self.camera_parameters = parameters['camera']
        self.reserve_timeout = parameters['reserve_timeout']
        self.database = parameters['database']
        self.frame_width = parameters['frame_width']
        self.frame_quality = parameters['frame_quality']
        self.usb_camera = usb_camera
        self.camera_factory = camera_factory or (lambda camera: DraftCamera(verbose=self.verbose, **camera))
        self.library_loader = library_loader or self._load_library

        self._requests = queue.Queue()
        self._lock = threading.Lock()
        self._wanted = False  # the state the RDK X3 asked for last
        self._look_pending = False
        self._state = None  # None outside the drafting, else one of panel.DRAFT_*
        self._error = None
        self._look_count = 0
        self._last_look = None
        self._frame = None  # the panel's drafting frame: {'image': JPEG bytes, 'timestamp', 'format': '.jpg'}
        self._reserved = False
        self.camera = None
        self.library = None
        self.recogniser = None
        self.focus = None
        self.focus_over_mat = False

    def start(self) -> None:
        threading.Thread(target=self._run, name='draft_service', daemon=True).start()

    # ------------------------------------------------------------------ commands (command channel thread)

    def set_draft_mode(self, active: bool) -> None:
        """robot_link.drafting.CMD_SET_DRAFT_MODE. A state: the same one again changes nothing."""
        active = bool(active)
        with self._lock:
            if active == self._wanted:
                return
            self._wanted = active
            if active:
                # a new drafting: nothing from the last one is shown
                self._state, self._error, self._look_count, self._last_look = panel.DRAFT_STARTING, None, 0, None
        self._requests.put(_START if active else _STOP)

    def draft_look(self) -> None:
        """robot_link.drafting.CMD_DRAFT_LOOK. One asked for while another waits is the same look."""
        with self._lock:
            if not self._wanted or self._look_pending:
                return
            self._look_pending = True
        self._requests.put(_LOOK)

    # ------------------------------------------------------------------ what the panel reads

    @property
    def active(self) -> bool:
        with self._lock:
            return self._state is not None

    def snapshot(self):
        """The 'draft' key of the app status (robot_link/panel.py), None outside the drafting."""
        with self._lock:
            if self._state is None:
                return None
            return {'state': self._state, 'error': self._error, 'look_count': self._look_count,
                    'last_look': dict(self._last_look) if self._last_look is not None else None}

    def frame(self):
        """The drafting frame for the panel's frame server, None before the first or outside the drafting."""
        with self._lock:
            return self._frame if self._state is not None else None

    # ------------------------------------------------------------------ the work (this service's thread)

    def _run(self) -> None:
        thread_health.register()
        while True:
            thread_health.beat()
            try:
                request = self._requests.get(timeout=1.0)
            except queue.Empty:
                continue
            self.handle(request)

    def handle(self, request: str) -> None:
        """One queued request, on this service's thread (or a test's)."""
        try:
            if request == _START:
                self._start()
            elif request == _STOP:
                self._stop()
            elif request == _LOOK:
                self._look()
        except Exception as e:
            thread_health.report_exception(exception=e, message=f'Drafting: {request} failed')
            self._fail(f'{type(e).__name__}: {e}')

    def _start(self) -> None:
        if self.camera is not None:
            return  # still up: a stop and a start in a row while it was busy
        self._set_state(panel.DRAFT_STARTING)
        started = time.monotonic()
        if self.usb_camera is not None:
            self._reserved = True
            if not self.usb_camera.reserve(timeout=self.reserve_timeout):
                # the app's camera thread did not answer: try anyway, the open says whether the device is free
                print('Drafting: the app camera did not let the device go in time')
        self.library = self.library_loader()
        self.recogniser = self.library['recogniser']
        self.focus, self.focus_over_mat = None, False
        camera = self.camera_factory(self.camera_parameters)
        self.camera = camera
        camera.open()
        image = camera.capture()
        location = self.recogniser.locate(image)
        if not location.found:
            # too blurred for the markers, maybe: focus on the middle of the frame, where the mat is aimed, and retry
            self._sweep(region=self.library['centre_region'](image.shape), over_mat=False)
            image = camera.fresh_capture()
            location = self.recogniser.locate(image)
        if location.found:
            self._focus_on_mat(location, image_shape=image.shape)
        elif self.verbose >= 1:
            print('Drafting: mat not found; the first look that finds it sets the focus again')
        if self.verbose >= 1:
            print(f'Drafting: ready {time.monotonic() - started:.1f} s after entering')
        if not self.wanted():
            return  # left while starting: the stop queued behind this closes it
        self._publish_frame(camera.fresh_capture(), recognition=None)
        self._set_state(panel.DRAFT_READY)

    def _sweep(self, region, over_mat: bool) -> None:
        result = self.library['focus_sweep'].run(BeatingCamera(self.camera), region=region)
        self.focus, self.focus_over_mat = result.focus, over_mat
        if self.verbose >= 1:
            print(f'Drafting: focus {result.focus} after {len(result.samples)} values in {result.seconds:.1f} s, '
                  f'{"over the mat" if over_mat else "over the middle of the frame"}')

    def _focus_on_mat(self, location, image_shape) -> bool:
        """Sweep over the mat's field; False when the mat is too far out of the frame for a region."""
        region = self.library['mat_region'](location, geometry=self.library['geometry'], image_shape=image_shape)
        if region is None:
            return False
        self._sweep(region=region, over_mat=True)
        return True

    def _stop(self) -> None:
        if self.camera is not None:
            self.camera.close()
            self.camera = None
        if self._reserved and self.usb_camera is not None:
            self.usb_camera.release()
        self._reserved = False
        self.recogniser = self.library = None
        with self._lock:
            self._state, self._error, self._frame, self._look_pending = None, None, None, False
        if self.verbose >= 1:
            print('Drafting: the arm camera is back to the app')

    def _look(self) -> None:
        with self._lock:
            self._look_pending = False
            ready = self._state == panel.DRAFT_READY
        if not ready or self.camera is None:
            return  # not up (an error, or left meanwhile): the panel shows why
        self._set_state(panel.DRAFT_LOOKING)
        started = time.monotonic()
        image = self.camera.fresh_capture()
        recognition = self.recogniser.recognise(image)
        if recognition.location.found and not self.focus_over_mat:
            # the first sight of the mat since entering: what was read was at a focus measured without it
            if self._focus_on_mat(recognition.location, image_shape=image.shape):
                image = self.camera.fresh_capture()
                recognition = self.recogniser.recognise(image)
        look = {
            'mat_found': bool(recognition.location.found),
            'cards': [card.name for card in reading_order(recognition)],
            'unreadable': len(recognition.unread),
            'seconds': round(time.monotonic() - started, 1),
        }
        self._publish_frame(image, recognition=recognition)
        with self._lock:
            self._last_look = look
            self._look_count += 1
        if self.verbose >= 1:
            print(f'Drafting: look {self._look_count}: {len(look["cards"])} cards, {look["unreadable"]} unreadable, '
                  f'{look["seconds"]} s{"" if look["mat_found"] else ", mat not found"}')
        self._set_state(panel.DRAFT_READY)

    def _fail(self, error: str) -> None:
        with self._lock:
            if self._state is None:
                return
            self._state, self._error = panel.DRAFT_ERROR, error

    def _set_state(self, state: str) -> None:
        with self._lock:
            if self._wanted:
                self._state = state

    def wanted(self) -> bool:
        with self._lock:
            return self._wanted

    def _publish_frame(self, image, recognition) -> None:
        """The capture, shrunk for the panel, with the cards outlined: green those read, red those not."""
        height, width = image.shape[:2]
        scale = min(1.0, self.frame_width / width)
        small = cv2.resize(image, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
        if recognition is not None and recognition.location.found:
            thickness = max(2, round(small.shape[1] / 300))
            for cards, colour in ((recognition.cards, _READ_COLOUR), (recognition.unread, _UNREAD_COLOUR)):
                for card in cards:
                    corners = recognition.location.mat_to_image(card.corners_mm()) * scale
                    cv2.polylines(small, [corners.round().astype('int32')], isClosed=True, color=colour,
                                  thickness=thickness, lineType=cv2.LINE_AA)
        ok, encoded = cv2.imencode('.jpg', small, [cv2.IMWRITE_JPEG_QUALITY, int(self.frame_quality)])
        if not ok:
            return
        with self._lock:
            self._frame = {'image': encoded.tobytes(), 'timestamp': time.time(), 'format': '.jpg'}

    def _load_library(self) -> dict:
        """The mtg_cube_draft objects a draft needs, loaded again at every start so that a database copied in
        since (after a rebuild on the PC) is the one used."""
        if LIBRARY_FOLDER not in sys.path:
            sys.path.insert(0, LIBRARY_FOLDER)
        from mtg_cube_draft import paths
        from mtg_cube_draft.runtime import focus_sweep
        from mtg_cube_draft.runtime.card_recogniser import CardRecogniser
        from mtg_cube_draft.runtime.hash_database import HashDatabase
        from mtg_cube_draft.runtime.mat_geometry import MatGeometry

        database_path = paths.from_root(self.database)
        if not database_path.is_file():
            raise RuntimeError(f'no hash database at {database_path}: copy it from the PC (docs/jetson_setup.md)')
        geometry = MatGeometry.load()
        recogniser = CardRecogniser.from_config(geometry=geometry, database=HashDatabase.load(database_path))
        sweep = focus_sweep.FocusSweep.from_parameters(focus_sweep.load_parameters())
        return {'recogniser': recogniser, 'geometry': geometry, 'focus_sweep': sweep,
                'mat_region': focus_sweep.mat_region, 'centre_region': focus_sweep.centre_region}
