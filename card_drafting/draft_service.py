"""
The card drafting on the Jetson: mtg_cube_draft's recognition, driven by the RDK X3's drafting sub-mode.

The messages are in robot_link/drafting.py, the reasons in mtg_cube_draft's docs/DESIGN.md 10.3 and 10.4. The RDK X3
owns the sub-mode and says when it starts and ends (set_draft_mode, a state it also sends on every connection); the
touch panel's "look and choose" comes through it too (draft_look). Both arrive on the command channel's receiver
thread, so they only queue work: the start-up and a look take seconds, and run here on a thread of their own.

Entering: the app's camera gives the device up (UsbCamera.reserve), the hash database is loaded, and the camera
opens at full resolution. Then the parking (mtg_cube_draft PLAN 1.5): the panel shows the camera live with one
instruction at a time (mtg_cube_draft/runtime/parking.py) until the mat sits in the frame with room to spare, or
LOOK is tapped. Then the focus sweep finds the mat's focus and keeps it (mtg_cube_draft/runtime/focus_sweep.py). All
of it once, so a look costs only a capture and the recognition. Leaving: the camera closes and goes back to the app.

A look that cannot see the whole mat (not found, or its printed field running out of the frame) brings the parking
back, and the focus sweep after it, since the robot is about to move. That is how a LOOK tapped while the mat was
half in view, or a robot bumped between looks, gets its instructions again, with no button for it (Marco,
2026-12-19: a LOOK tapped while parking had ended the instructions for good, both looks after it finding no mat).

The focus is measured over the mat, never taken from a config (mtg_cube_draft DESIGN.md section 4). Without the mat
in view a sweep measures noise: on the robot, with nothing to see, it read the same sharpness from 0 to 800 and
settled on 475. The camera opens at the focus last measured over the mat, kept in a file (focus_memory), so its first
frame already sees the mat from wherever the robot is parked this time, which the parking needs, and only the sweep
over the mat runs: about 15 s, where the camera's own focus, missing the mat in half the opens, cost a second sweep
over the middle of the frame and 30 s. With no focus kept yet, the first frame is checked, and a mat not found gets
that sweep over the middle of the frame (it may only be too blurred for its markers) before the parking; if the mat
is still not found after it, the first look that finds it sweeps again over it before reading.

What happens shows on the touch panel, which runs on this machine: the 'draft' key of the app status (snapshot,
layout in robot_link/panel.py) and the frames of the panel's frame server (frame): the live view while parking, with
the mat's field outlined, then stills of the mat seen from above (mtg_cube_draft PLAN 1.6, DESIGN 7), warped with the
recogniser's own homography, with the cards it read outlined in green and the ones it could not in red. The strip
beside it (state, LOOK, the names) is the panel's own, drawn from the status.

A look that reads the whole mat also picks a card (mtg_cube_draft PLAN 2.5, DESIGN 7 and 8): the library's pick
engine chooses, the picture outlines the pick thick in its own colour (robot_link panel.PICK_COLOUR), and the
status names it for the strip. No pick while a card could not be read: it might be the one to take, and DESIGN 7
has the robot ask rather than pick blind; the red outline shows which, and the strip says so.

The draft itself is the library's draft state (mtg_cube_draft PLAN 3.1, runtime/draft_state.py): every look that sees
the whole mat is placed in the draft by its number of cards, read or not. The same number as the last pack is that
pack again, picked again; fewer is the next pick, and the last pack's pick joins the pool; more is a new pack. The
pick engine weighs the pack against that pool, and the panel shows the pack and pick numbers. A new draft starts
when the panel's NEW DRAFT is tapped twice (PLAN 3.2, robot_link drafting.CMD_DRAFT_NEW through the RDK X3).

Each draft is kept on disk (PLAN 3.5, the library's runtime/draft_log.py, in its data/drafts): the draft state after
every change, and each look with the photograph it read and every card's distance and margin, to go over on the PC.
Entering resumes the last draft if it still has picks left and its last change is recent (Marco, 2026-12-20), so a
crash, a power cut or leaving and coming back the same evening go on with it, and the panel says so; otherwise a
new draft starts. A disk that fails is said in the log and the drafting goes on, the draft whole in memory.

The draft state also checks each look by its cards (PLAN 3.3): the cube is singleton, so the cards say which pack it
is, and with the players at the table known (the panel's - and +, until the first look) which pack is due. What
does not add up is a doubt: no pick, the cards in question outlined in red, the reason on the panel and a notice said;
the same look again confirms it and the draft goes on. LOOK again after the pick was taken out of the pack is no
second pick: it says so instead. The number of players is kept for the drafts after, until the app restarts.

The pick is also said out loud (mtg_cube_draft PLAN 2.4, DESIGN 7), with the clip recorded ahead for its card on the
PC and copied to the submodule's data/voice/cards (docs/jetson_setup.md): queued for the speaker on the RDK X3 like
every other thing the robot says, after the picture is out. A pick with no clip yet is shown and not said, so the
voice comes in as the clips are recorded, a few dozen a day. A look that cannot pick because a card could not be
read says so too (PLAN 2.6), with the library's fixed notice CANNOT_READ, recorded the same way. After the last pick
of the draft comes a sound, the vision mode's "target reached" (Marco, 2026-12-21). Before a pick of high value (the
library's pick_engine.high_value_cards) comes a cash register's ka-chink (Marco, 2026-12-26).
"""

import os
import sys
import json
import time
import wave
import queue
import threading

import cv2
import numpy

import args
import utils
import global_constants as gc
from robot_link import panel
from robot_link import endpoints
from robot_link import thread_health
from card_drafting.draft_camera import DraftCamera

# the mtg_cube_draft submodule: its package is one folder down, so the folder goes on the path for the import
LIBRARY_FOLDER = gc.PROJECT_FOLDER_PATH + 'mtg_cube_draft'

_START = 'start'
_STOP = 'stop'
_LOOK = 'look'
_NEW = 'new draft'
_PLAYERS = 'players'
_UNDO = 'undo'

_READ_COLOUR = (60, 200, 60)  # BGR
_UNREAD_COLOUR = (40, 40, 230)
_PARKED_COLOUR = _READ_COLOUR
_PARKING_COLOUR = (0, 190, 255)  # amber: the mat, not yet where it has to be
_TARGET_COLOUR = (235, 235, 235)
_PICK_COLOUR = tuple(reversed(panel.PICK_COLOUR))  # BGR, from the RGB the panel's strip shares


def reading_order(recognition) -> list:
    """
    The cards read, as the panel's picture shows them: rows from the top, each from the left. A list in that order can
    be matched to the picture at a glance, which an alphabetical one could not (Marco, at the robot). The picture is
    the mat seen from above, so the rows are the mat's own, in millimetres; cards less than half a card's height apart
    share one, since cards laid by hand never sit on a perfect grid.
    """
    placed = []
    for card in recognition.cards:
        corners = numpy.asarray(card.corners_mm(), dtype=numpy.float64)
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


def top_down(image, homography, width_mm: float, height_mm: float, width: int):
    """
    The mat seen from above (mtg_cube_draft DESIGN 7): image warped by homography, image pixels to mat millimetres, onto
    width pixels across the whole sheet, at its proportions. Returns (the picture, its pixels per millimetre), the
    scale that puts the mat's millimetres on it.

    Warped at twice the size, then shrunk by averaging: a warp only samples, and the capture's near edge has about
    twice the pixels per millimetre the panel shows, so warped straight to size the cards' fine print would alias.
    """
    px_per_mm = width / width_mm
    height = round(height_mm * px_per_mm)
    big = 2.0 * px_per_mm
    to_picture = numpy.diag([big, big, 1.0]) @ numpy.asarray(homography, dtype=numpy.float64)
    warped = cv2.warpPerspective(image, to_picture, (2 * width, 2 * height), flags=cv2.INTER_LINEAR,
                                 borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))
    return cv2.resize(warped, (width, height), interpolation=cv2.INTER_AREA), px_per_mm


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
    def __init__(self, usb_camera=None, camera_factory=None, library_loader=None, play_audio=None, **kwargs):
        """
        :param usb_camera: the app's camera (UsbCamera), reserved while drafting; None when there is none.
        :param camera_factory: builds the full resolution camera from the config's camera block (tests).
        :param library_loader: returns the mtg_cube_draft objects a draft needs (tests); see _load_library.
        :param play_audio: queues PCM for the robot's speaker (24 kHz mono int16), to say the picks with; None says
            nothing.
        """
        parameters = args.import_args(yaml_path=gc.CONFIG_FOLDER_PATH + 'drafting.yaml', **kwargs)
        self.verbose = parameters['verbose']
        self.camera_parameters = parameters['camera']
        self.reserve_timeout = parameters['reserve_timeout']
        self.database = parameters['database']
        self.frame_width = parameters['frame_width']
        self.frame_quality = parameters['frame_quality']
        self.parking_hold_seconds = parameters['parking_hold_seconds']
        self.parking_steady_seconds = parameters['parking_steady_seconds']
        self.focus_memory = os.path.join(gc.PROJECT_FOLDER_PATH, parameters['focus_memory'])
        self.end_sound = parameters['end_sound']
        self.end_sound_volume = parameters['end_sound_volume']
        self.high_value_sound = parameters['high_value_sound']
        self.high_value_sound_volume = parameters['high_value_sound_volume']
        self.usb_camera = usb_camera
        self.camera_factory = camera_factory or (lambda camera: DraftCamera(verbose=self.verbose, **camera))
        self.library_loader = library_loader or self._load_library
        self.play_audio = play_audio

        self._requests = queue.Queue()
        self._lock = threading.Lock()
        self._wanted = False  # the state the RDK X3 asked for last
        self._look_pending = False
        self._state = None  # None outside the drafting, else one of panel.DRAFT_*
        self._error = None
        self._look_count = 0
        self._last_look = None
        self._taken_back = None  # where the look the last undo took back fell, until the next look
        self._refused = False  # the last look could not pick for a card it could not read: the next may, without it
        self._parking = None  # the last live frame's parking advice, for the panel, while parking
        self._frame = None  # the panel's drafting frame: {'image': JPEG bytes, 'timestamp', 'format': '.jpg'}
        self._reserved = False
        self.camera = None
        self.library = None
        self.recogniser = None
        self.draft = None  # the library's DraftState: resumed or new at every entering, new at every NEW DRAFT
        self.archive = None  # the library's DraftArchive: the drafts kept on disk
        self.log = None  # the library's DraftLog of the draft, from its first look on; None before
        self._resumed = None  # where the draft resumed on entering stood, for the panel until the next look
        self.players = None  # the players the table set on the panel, for the drafts after too; None: the config's
        self._players_change = 0  # taps not handled yet
        self._draft_shown = {'players': None, 'started': False}  # the draft state's, for the panel
        self._names = {}  # card names by oracle id, for a pick named after its card has left the mat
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
                self._taken_back, self._refused, self._resumed = None, False, None
                self._parking = None
        self._requests.put(_START if active else _STOP)

    def draft_look(self) -> None:
        """robot_link.drafting.CMD_DRAFT_LOOK. One asked for while another waits is the same look. Asked while
        parking, it also ends the parking where the robot stands: the look follows the focus sweep."""
        with self._lock:
            if not self._wanted or self._look_pending:
                return
            self._look_pending = True
        self._requests.put(_LOOK)

    def new_draft(self) -> None:
        """robot_link.drafting.CMD_DRAFT_NEW: an empty draft from the next look on (mtg_cube_draft PLAN 3.2). Queued
        like a look, so it never falls between a look's counting of the pack and its pick."""
        with self._lock:
            if not self._wanted:
                return
        self._requests.put(_NEW)

    def undo(self) -> None:
        """robot_link.drafting.CMD_DRAFT_UNDO: the last look the draft went on with taken back (mtg_cube_draft PLAN
        3.4). Queued like a look, so it takes back the look before it, never half of one."""
        with self._lock:
            if not self._wanted:
                return
        self._requests.put(_UNDO)

    def change_players(self, change) -> None:
        """robot_link.drafting.CMD_DRAFT_PLAYERS: one player more or fewer at the table (mtg_cube_draft PLAN 3.3).
        Queued like a look, so that only this service's thread touches the draft; taps quicker than that add up."""
        with self._lock:
            if not self._wanted:
                return
            self._players_change += int(change)
        self._requests.put(_PLAYERS)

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
                    'players': self._draft_shown['players'], 'started': self._draft_shown['started'],
                    'taken_back': dict(self._taken_back) if self._taken_back is not None else None,
                    'resumed': dict(self._resumed) if self._resumed is not None else None,
                    'last_look': dict(self._last_look) if self._last_look is not None else None,
                    'parking': dict(self._parking) if self._parking is not None else None}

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
            elif request == _NEW:
                self._new_draft()
            elif request == _PLAYERS:
                self._change_players()
            elif request == _UNDO:
                self._undo()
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
        self._open_draft()
        self._show_draft()
        clips = self.library.get('card_clips')
        if clips is not None and self.verbose >= 1:
            print(f'Drafting: {len(clips)} card clips to say the picks with')
        remembered = self.remembered_focus()
        self.focus, self.focus_over_mat = remembered, False
        camera = self.camera_factory(self.camera_parameters)
        self.camera = camera
        camera.open(focus=remembered)
        if remembered is None:
            # no focus measured here yet: the camera's own may have missed the mat, and the parking needs to see it
            image = camera.capture()
            if not self.recogniser.locate(image).found:
                # too blurred for the markers, maybe: focus on the middle of the frame, where the mat is aimed
                self._sweep(region=self.library['centre_region'](image.shape), over_mat=False)
        self._park_and_focus(started, since='entering')

    def _park_and_focus(self, started: float, since: str) -> None:
        """The parking, then the focus measured over the mat where the robot ended up, then ready. since: what
        started is the time of, for the log."""
        if not self._park(started, since=since):
            return  # left while parking: the stop queued behind this closes it
        image = self.camera.fresh_capture()
        location = self.recogniser.locate(image)
        if location.found:
            self._focus_on_mat(location, image_shape=image.shape)
        elif self.verbose >= 1:
            print('Drafting: mat not found; the first look that finds it sets the focus again')
        if self.verbose >= 1:
            print(f'Drafting: ready {time.monotonic() - started:.1f} s after {since}')
        if not self.wanted():
            return  # left while starting: the stop queued behind this closes it
        # the location from before the sweep: the robot has not moved, and the focus barely changes the picture's scale
        self._publish_frame(self.camera.fresh_capture(), location=location)
        self._set_state(panel.DRAFT_READY)

    def _park(self, started: float, since: str) -> bool:
        """The live view and the parking advice, frame after frame, until the mat has sat in the frame with room to
        spare for parking_hold_seconds, or a look is asked for (go on from where the robot stands). False when the
        drafting was left meanwhile.

        The instruction shown changes only once a new one has held for parking_steady_seconds: with the mat at the
        edge of the view a marker is read in one frame and missed in the next, and the text flipped between "no mat
        in sight" and a move faster than it could be read. The outline drawn is each frame's own."""
        guide = self.library['parking']
        self._set_state(panel.DRAFT_PARKING)
        parked_since = None
        shown = None  # the advice on the panel
        candidate, candidate_since = None, None  # a different move, and since when every frame has said it
        logged_move = None
        frames = 0
        while True:
            thread_health.beat()
            with self._lock:
                if not self._wanted:
                    self._parking = None
                    return False
                look_asked = self._look_pending
            if look_asked:
                if self.verbose >= 1:
                    print(f'Drafting: parking ended by a look ({shown.move if shown is not None else None})')
                break
            # the panel offers the players while parking, and this loop holds the queue: taps waited behind it
            self._change_players()
            image = self.camera.capture()
            advice = guide.check(image)
            now = time.monotonic()
            if shown is None or advice.move == shown.move:
                shown, candidate = advice, None  # the same move: its distance follows at once
            else:
                if advice.move != candidate:
                    candidate, candidate_since = advice.move, now
                if now - candidate_since >= self.parking_steady_seconds:
                    shown, candidate = advice, None
            self._publish_parking_frame(image, advice=advice, parked=shown.ok, guide=guide)
            with self._lock:
                self._parking = {'ok': bool(shown.ok), 'move': shown.move, 'instruction': shown.instruction}
            frames += 1
            if frames == 1 and self.verbose >= 1:
                print(f'Drafting: live view {now - started:.1f} s after {since}')
            if shown.move != logged_move:
                if self.verbose >= 1:
                    print(f'Drafting: parking: {shown.instruction}')
                logged_move = shown.move
            if not advice.ok:
                parked_since = None
            elif parked_since is None:
                parked_since = now
            if parked_since is not None and now - parked_since >= self.parking_hold_seconds:
                if self.verbose >= 1:
                    print(f'Drafting: parked, {frames} live frames, {time.monotonic() - started:.1f} s after {since}')
                break
        with self._lock:
            self._parking = None
        self._set_state(panel.DRAFT_STARTING)
        return True

    def _sweep(self, region, over_mat: bool) -> None:
        result = self.library['focus_sweep'].run(BeatingCamera(self.camera), region=region)
        self.focus, self.focus_over_mat = result.focus, over_mat
        if self.verbose >= 1:
            print(f'Drafting: focus {result.focus} after {len(result.samples)} values in {result.seconds:.1f} s, '
                  f'{"over the mat" if over_mat else "over the middle of the frame"}')

    def _focus_on_mat(self, location, image_shape) -> bool:
        """Sweep over the mat's field, and keep the focus for the next opening; False when the mat is too far out
        of the frame for a region."""
        region = self.library['mat_region'](location, geometry=self.library['geometry'], image_shape=image_shape)
        if region is None:
            return False
        self._sweep(region=region, over_mat=True)
        self.remember_focus(self.focus)
        return True

    def remembered_focus(self):
        """The focus last measured over the mat (focus_memory), None when there is none or it cannot be read."""
        try:
            with open(self.focus_memory, encoding='utf-8') as file:
                return int(json.load(file)['focus'])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f'Drafting: the last focus could not be read from {self.focus_memory} ({type(e).__name__}: {e})')
            return None

    def remember_focus(self, focus: int) -> None:
        """Keep a focus measured over the mat for the next opening. Written whole or not at all: a half file would
        only be read as none."""
        record = {'focus': int(focus), 'measured': time.strftime('%Y-%m-%d %H:%M:%S')}
        temporary = self.focus_memory + '.tmp'
        try:
            os.makedirs(os.path.dirname(self.focus_memory) or '.', exist_ok=True)
            with open(temporary, 'w', encoding='utf-8') as file:
                json.dump(record, file)
            os.replace(temporary, self.focus_memory)
        except OSError as e:
            print(f'Drafting: the focus could not be kept in {self.focus_memory} ({type(e).__name__}: {e})')

    def _stop(self) -> None:
        if self.camera is not None:
            self.camera.close()
            self.camera = None
        if self._reserved and self.usb_camera is not None:
            self.usb_camera.release()
        self._reserved = False
        if self.log is not None:
            # a line, not a save: the draft's last change, which a resume goes by, is its last look's
            self._on_disk(lambda: self.log.record('left'))
        self.recogniser = self.library = self.draft = self.archive = self.log = None
        self._show_draft()
        with self._lock:
            self._state, self._error, self._frame, self._look_pending = None, None, None, False
            self._parking = None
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
        self._start_log()
        image = self.camera.fresh_capture()
        # the cards the draft expects, if the pack is one seen before: a second chance for a card not read
        expected = self.draft.expected_cards() if self.draft is not None else frozenset()
        recognition = self.recogniser.recognise(image, candidates=expected)
        if recognition.location.found and not self.focus_over_mat:
            # the first sight of the mat since entering: what was read was at a focus measured without it
            if self._focus_on_mat(recognition.location, image_shape=image.shape):
                image = self.camera.fresh_capture()
                recognition = self.recogniser.recognise(image, candidates=expected)
        seconds = round(time.monotonic() - started, 1)
        whole = self._mat_whole(recognition.location, image_shape=image.shape)
        self._names.update((card.oracle_id, card.name) for card in recognition.cards)
        was_over = self._draft_over()
        position = self._place(recognition) if whole else None
        # in doubt, nothing is placed and nothing picked until the same look again; taken, the pick stands
        doubt = position.doubt if position is not None and not position.placed else None
        taken = position.taken if position is not None and position.placed else None
        # the same pack looked at again right after a look that could not pick for a card it could not read: the table
        # was asked, and looking again is its answer, so the pick is made from the cards read (Marco, 2026-12-20)
        without_unread = bool(self._refused and position is not None and position.again and position.to_pick
                              and recognition.unread)
        pick = (self._pick(recognition, position, without_unread=without_unread)
                if whole and (position is None or position.to_pick) else None)
        if position is not None and position.to_pick:
            self.draft.choose(pick.oracle_id if pick is not None else None)
        if position is not None:
            self._keep()  # before anything is said: a crash from here on resumes with this look placed
        placed = position is not None and position.placed
        look = {
            'mat_found': bool(recognition.location.found),
            'mat_whole': whole,
            'cards': [card.name for card in reading_order(recognition)],
            'unreadable': len(recognition.unread),
            'seconds': seconds,
            'pick': pick.name if pick is not None else self._names.get(taken),
            'taken': taken is not None,
            'doubt': position.doubt.text if position is not None and position.doubt is not None else None,
            'confirmed': bool(position is not None and position.confirmed),
            'pack_number': position.pack_number if placed else None,
            'pick_number': position.pick_number if placed else None,
            'spots': self._spots(recognition, pick=pick, doubt=doubt) if recognition.location.found else [],
        }
        doubted = [card for card in recognition.cards if doubt is not None and card.oracle_id in doubt.suspects]
        self._publish_frame(image, location=recognition.location, cards=recognition.cards, unread=recognition.unread,
                            pick=pick, doubted=doubted)
        self._show_draft()
        refused = pick is None and whole and bool(recognition.unread)
        high_value = pick is not None and pick.oracle_id in self.library['high_value']
        if high_value:
            # with every saying of the pick, the same pack looked at again included: the two are one line
            self._play_sound(self.high_value_sound, volume=self.high_value_sound_volume, what='for a high-value pick')
        if pick is not None:
            said = self._say(pick.name, clip=lambda clips: clips.pcm(pick.oracle_id))
        elif doubt is not None:
            said = self._say('that the pack is in doubt', clip=lambda clips: clips.notice_pcm(clips.CHECK_PACK))
        elif taken is not None:
            said = self._say('that the pick was taken out already',
                             clip=lambda clips: clips.notice_pcm(clips.ALREADY_PICKED))
        elif refused:
            said = self._say('that a card cannot be read', clip=lambda clips: clips.notice_pcm(clips.CANNOT_READ))
        else:
            said = False
        ended = self._draft_over() and not was_over  # not at the last card looked at again
        if ended:
            self._play_sound(self.end_sound, volume=self.end_sound_volume, what='at the end of the draft')
        self._refused = refused and doubt is None and taken is None
        with self._lock:
            self._last_look = look
            self._taken_back = self._resumed = None
            self._look_count += 1
        if self.verbose >= 1:
            lost = '' if look['mat_found'] else ', mat not found'
            where = '' if not placed else (
                f', pack {position.pack_number} pick {position.pick_number}{" again" if position.again else ""}, '
                f'{len(position.pool)} drafted')
            spoken = 'said' if said else 'not said'
            chosen = f', pick: {pick.name} ({spoken})' if pick is not None else ''
            chosen = f', pick without the unreadable: {pick.name} ({spoken})' if without_unread else chosen
            chosen = f'{chosen}, high-value' if high_value else chosen
            chosen = f', no pick ({spoken})' if refused and doubt is None else chosen
            chosen = f', in doubt ({spoken}): {doubt.text}' if doubt is not None else chosen
            chosen = f', pick already taken out: {look["pick"]} ({spoken})' if taken is not None else chosen
            checked = f', confirmed at the table: {position.doubt.text}' if placed and position.confirmed else ''
            # where the photograph goes: to find the look on the PC
            kept = f' [{self.log.name}/look_{self.log.looks + 1:04d}]' if self.log is not None else ''
            print(f'Drafting: look {self._look_count}: {len(look["cards"])} cards, {look["unreadable"]} unreadable, '
                  f'{look["seconds"]} s{lost}{where}{chosen}{checked}{kept}')
            if ended:
                print(f'Drafting: the draft is over, {len(self.draft.drafted)} cards drafted')
        details = {**look, 'cards': [self.library['card_entry'](card) for card in recognition.cards],
                   'unread': [self.library['card_entry'](card) for card in recognition.unread],
                   'pick_oracle_id': pick.oracle_id if pick is not None else None, 'without_unread': without_unread,
                   'said': said, 'expected': len(expected), 'focus': self.focus,
                   'drafted': len(self.draft.drafted) if self.draft is not None else None}
        del details['spots']  # the panel's, in fractions of its picture: the cards' own millimetres are in cards
        if whole:
            self._set_state(panel.DRAFT_READY)
            self._record_look(image, details)  # after the panel has it all: the photograph takes a moment
            return
        self._record_look(image, details)
        if self.verbose >= 1:
            print('Drafting: the mat is not whole in the frame: back to the parking')
        # the robot is about to move, and the focus with it: measured again over the mat once it is parked
        self.focus_over_mat = False
        self._park_and_focus(time.monotonic(), since='the look')

    def _place(self, recognition):
        """Where the look's pack falls in the draft (the library's draft_state.Position), None when there is nothing to
        place: no card on the mat, or no draft state. Counted read or not: an unreadable card is still in the pack."""
        count = len(recognition.cards) + len(recognition.unread)
        if self.draft is None or count == 0:
            return None
        return self.draft.see(cards=[card.oracle_id for card in recognition.cards], unread=len(recognition.unread))

    def _pick(self, recognition, position, without_unread: bool = False):
        """The card of the look to take, or None: none read, or one it could not read, which might be the best of them
        (DESIGN 7: ask rather than pick blind), unless without_unread: the table answered by looking again. Weighed
        against the cards drafted before this pack, at its pack and pick number (position); with no position, as the
        first pick of a draft."""
        if not recognition.cards or (recognition.unread and not without_unread):
            return None
        pool, pack_number, pick_number = [], 1, 1
        if position is not None:
            pool, pack_number, pick_number = list(position.pool), position.pack_number, position.pick_number
        chosen = self.library['pick_engine'].pick(pack=[card.oracle_id for card in recognition.cards], pool=pool,
                                                  pack_number=pack_number, pick_number=pick_number)
        return next(card for card in recognition.cards if card.oracle_id == chosen)

    def _spots(self, recognition, pick, doubt) -> list:
        """Where each card of the look lies on the panel's picture, for the names it can write on them: the centre and
        width across, as fractions of the picture (the whole sheet seen from above), and what it is, as outlined."""
        geometry = self.library['geometry']
        spots = []
        for card, name in [(card, card.name) for card in recognition.cards] + [(card, None) for card in
                                                                             recognition.unread]:
            corners = numpy.asarray(card.corners_mm(), dtype=numpy.float64)
            centre = corners.mean(axis=0)
            if name is None:
                kind = 'unread'
            elif card is pick:
                kind = 'pick'
            elif doubt is not None and card.oracle_id in doubt.suspects:
                kind = 'doubted'
            else:
                kind = 'read'
            spots.append({'name': name, 'kind': kind, 'x': round(float(centre[0]) / geometry.width_mm, 4),
                          'y': round(float(centre[1]) / geometry.height_mm, 4),
                          'width': round(float(numpy.ptp(corners[:, 0])) / geometry.width_mm, 4)})
        return spots

    def _say(self, what: str, clip) -> bool:
        """Says something out loud with a clip recorded on the PC: the pick with its card's clip, or a notice. Queued
        for the speaker, so the drafting goes on at once. False when there is nothing to say it with: no clip for it
        yet (the panel shows it all the same), no speaker, or a clip that would not play right, which the log names.
        clip takes the library's CardClips and gives the PCM, or None."""
        clips = self.library.get('card_clips') if self.library is not None else None
        if clips is None or self.play_audio is None:
            return False
        try:
            pcm = clip(clips)
        except ValueError as error:  # the library's ClipUnusable
            print(f'Drafting: cannot say {what}: {error}')
            return False
        if pcm is None:
            return False
        self.play_audio(pcm)
        return True

    def _draft_over(self) -> bool:
        """The robot has its last pick: the last round's pack is down to one card, and that card was read."""
        return self.draft is not None and self.draft.finished and self.draft.pick is not None

    def _play_sound(self, file_name, volume: float, what: str) -> None:
        """A sound of assets/ at a volume, on the voice's queue, so it comes in turn with what is said before and after
        it; None for no sound. Only an ornament: whatever is wrong with its file is said in the log, with what it was
        for, and the look goes on."""
        if not file_name or self.play_audio is None:
            return
        expected = (1, 2, endpoints.SPEAKER_SAMPLE_RATE)
        try:
            pcm, *found = utils.read_wave_file(os.path.join(gc.ASSETS_FOLDER_PATH, file_name))
        except (OSError, EOFError, wave.Error) as error:
            print(f'Drafting: no sound {what} ({type(error).__name__}: {error})')
            return
        if tuple(found) != expected:
            # the RDK X3 plays the frames as they come: another format would be noise, or at the wrong pitch
            print(f'Drafting: no sound {what}: {file_name} is {tuple(found)}, not {expected}')
            return
        samples = numpy.frombuffer(pcm, dtype=numpy.int16) * float(volume)
        self.play_audio(samples.clip(-32768, 32767).astype(numpy.int16).tobytes())

    def _new_draft(self) -> None:
        """A new, empty draft (mtg_cube_draft PLAN 3.2): the next look is the first pick of pack 1. The last look goes
        from the panel, and its pick with it, and the picture becomes the mat as it lies now, with nothing outlined."""
        if self.draft is None:
            return  # not up: entering starts a new draft anyway
        drafted = len(self.draft.drafted)
        if self.log is not None:
            # kept as it was, never to be resumed: the next look starts the new draft's folder
            self._on_disk(lambda: self.log.end(self.draft, names=self._names))
            self.log = None
        self.draft = self.library['new_draft'](players=self.players)
        self._show_draft()
        self._refused = False
        with self._lock:
            self._last_look, self._taken_back, self._resumed = None, None, None
        self._show_mat()
        if self.verbose >= 1:
            print(f'Drafting: a new draft, asked from the panel ({drafted} cards drafted in the last one)')

    def _undo(self) -> None:
        """The last look the draft went on with taken back (mtg_cube_draft PLAN 3.4): the draft as it was before it,
        for one placed wrongly, a doubt confirmed by mistake say, while its pack is still on the mat. The strip says
        which pack and pick went, and the picture becomes the mat as it lies now, as for a new draft."""
        if self.draft is None:
            return  # not up
        position = self.draft.undo()
        if position is None:
            if self.verbose >= 1:
                print('Drafting: nothing to take back')
            return
        self._keep(event='undo', pack_number=position.pack_number, pick_number=position.pick_number)
        self._show_draft()
        self._refused = False
        with self._lock:
            self._last_look, self._resumed = None, None
            self._taken_back = {'pack_number': position.pack_number, 'pick_number': position.pick_number}
        self._show_mat()
        if self.verbose >= 1:
            print(f'Drafting: pack {position.pack_number} pick {position.pick_number} taken back, asked from the '
                  f'panel ({len(self.draft.pool)} drafted)')

    def _open_draft(self) -> None:
        """The draft to go on with (mtg_cube_draft PLAN 3.5): the last one kept on disk if it still has picks left and
        its last change is recent (Marco, 2026-12-20), else a new one. Drafts kept that cannot be read: a new one."""
        self.archive, self.draft, self.log = self.library.get('draft_archive'), None, None
        if self.archive is not None:
            try:
                resumed, reason = self.archive.resume()
            except OSError as error:
                resumed, reason = None, f'the drafts kept could not be read ({type(error).__name__}: {error})'
            if resumed is not None:
                self.draft, self.log = resumed.draft, resumed.log
                self._names.update(resumed.names)
                if self.draft.players is not None:
                    self.players = self.draft.players  # for a NEW DRAFT after it, as if set on the panel
                with self._lock:
                    self._resumed = {'pack_number': self.draft.pack_number, 'pick_number': self.draft.pick_number,
                                     'drafted': len(self.draft.drafted)}
                self._on_disk(lambda: self.log.record('resumed', drafted=len(self.draft.drafted)))
            if self.verbose >= 1:
                print(f'Drafting: {reason}')
        if self.draft is None:
            self.draft = self.library['new_draft'](players=self.players)

    def _start_log(self) -> None:
        """The draft's folder on disk, from its first look on: a drafting entered and left without one leaves none."""
        if self.log is None and self.archive is not None:
            self.log = self._on_disk(self.archive.start)

    def _keep(self, event: str | None = None, **details) -> None:
        """The draft on disk as it is now (mtg_cube_draft PLAN 3.5), with a line in its log for what changed it."""
        if self.log is None or self.draft is None:
            return
        self._on_disk(lambda: self.log.save(self.draft, names=self._names))
        if event is not None:
            self._on_disk(lambda: self.log.record(event, **details))

    def _record_look(self, image, details: dict) -> None:
        """The look in the draft's log: its photograph and what it read (mtg_cube_draft PLAN 3.5)."""
        if self.log is not None:
            self._on_disk(lambda: self.log.record_look(image, **details))

    def _on_disk(self, write):
        """write(), on the disk: what it returns, or None when the disk failed. A failure is said in the log and the
        drafting goes on, since the draft is still whole in memory."""
        try:
            return write()
        except OSError as error:
            print(f'Drafting: the draft could not be kept on disk ({type(error).__name__}: {error})')
            return None

    def _show_mat(self) -> None:
        """The picture as the mat lies now, nothing outlined, once its last look is gone from the strip."""
        with self._lock:
            ready = self._state == panel.DRAFT_READY
        if ready and self.camera is not None:
            image = self.camera.fresh_capture()
            self._publish_frame(image, location=self.recogniser.locate(image))

    def _change_players(self) -> None:
        """The players asked for (mtg_cube_draft PLAN 3.3), kept for the drafts after too."""
        with self._lock:
            change, self._players_change = self._players_change, 0
        if self.draft is None or change == 0:
            return  # not up, or added to a change already made
        self.players = self.draft.change_players(change)
        self._keep(event='players', players=self.players)
        self._show_draft()
        if self.verbose >= 1:
            print(f'Drafting: {self.players} player{"" if self.players == 1 else "s"} at the table')

    def _show_draft(self) -> None:
        """The draft state's players and whether it has started, for the panel, which reads them on its own thread."""
        shown = {'players': None, 'started': False}
        if self.draft is not None:
            shown = {'players': self.draft.players, 'started': self.draft.started}
        with self._lock:
            self._draft_shown = shown

    def _mat_whole(self, location, image_shape) -> bool:
        """Whether the mat's printed field, where the cards go, lies whole in the frame. Not the parking's own test,
        which wants room to spare around it: a look whose mat is merely near the edge still read every card, and
        sending the robot back to the parking for it would only cost a sweep."""
        if not location.found:
            return False
        smallest = self.library['parking'].advise(location, image_shape).smallest_room
        return smallest is not None and smallest >= 0.0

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

    def _publish_frame(self, image, location, cards=(), unread=(), pick=None, doubted=()) -> None:
        """A still for the panel: the mat seen from above, frame_width across the sheet, with the cards outlined,
        green those read, red those not and those in doubt (of cards, thicker), and the pick (one of cards) thick
        in its own colour. The capture as it is,
        shrunk, when the mat was not found: what the camera sees is what is worth seeing then."""
        if location is not None and location.found:
            geometry = self.library['geometry']
            small, px_per_mm = top_down(image, location.homography, width_mm=geometry.width_mm,
                                        height_mm=geometry.height_mm, width=self.frame_width)
            thin = max(2, round(small.shape[1] / 400))
            # the pick's outline is found at a glance across the table, the others are only checked from close by
            outlines = [(card, _READ_COLOUR, thin) for card in cards if card is not pick and card not in doubted]
            outlines += [(card, _UNREAD_COLOUR, 2 * thin) for card in doubted]
            outlines += [(card, _UNREAD_COLOUR, thin) for card in unread]
            if pick is not None:
                outlines.append((pick, _PICK_COLOUR, 3 * thin))
            for card, colour, thickness in outlines:
                corners = numpy.asarray(card.corners_mm(), dtype=numpy.float64) * px_per_mm
                cv2.polylines(small, [corners.round().astype('int32')], isClosed=True, color=colour,
                              thickness=thickness, lineType=cv2.LINE_AA)
        else:
            height, width = image.shape[:2]
            scale = min(1.0, self.frame_width / width)
            small = cv2.resize(image, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode('.jpg', small, [cv2.IMWRITE_JPEG_QUALITY, int(self.frame_quality)])
        if not ok:
            return
        with self._lock:
            self._frame = {'image': encoded.tobytes(), 'timestamp': time.time(), 'format': '.jpg'}

    def _publish_parking_frame(self, image, advice, parked: bool, guide) -> None:
        """A live frame, shrunk for the panel: the frame less the room the mat needs in white, and the mat's field
        where this frame found it, in green while the panel says parked, amber until then."""
        height, width = image.shape[:2]
        scale = min(1.0, self.frame_width / width)
        small = cv2.resize(image, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
        thickness = max(2, round(small.shape[1] / 300))
        x, y, target_width, target_height = (round(value * scale) for value in guide.target(image.shape))
        cv2.rectangle(small, (x, y), (x + target_width, y + target_height), _TARGET_COLOUR, max(1, thickness // 2),
                      cv2.LINE_AA)
        if advice.outline is not None:
            outline = (numpy.asarray(advice.outline, dtype=numpy.float64) * scale).round().astype('int32')
            colour = _PARKED_COLOUR if parked else _PARKING_COLOUR
            cv2.polylines(small, [outline], isClosed=True, color=colour, thickness=thickness, lineType=cv2.LINE_AA)
        ok, encoded = cv2.imencode('.jpg', small, [cv2.IMWRITE_JPEG_QUALITY, int(self.frame_quality)])
        if not ok:
            return
        with self._lock:
            self._frame = {'image': encoded.tobytes(), 'timestamp': time.time(), 'format': '.jpg'}

    def _load_library(self) -> dict:
        """The mtg_cube_draft objects a draft needs, loaded again at every start so that a database copied in
        since (after a rebuild on the PC) is the one used, and so that each entering starts an empty draft."""
        if LIBRARY_FOLDER not in sys.path:
            sys.path.insert(0, LIBRARY_FOLDER)
        from mtg_cube_draft import paths
        from mtg_cube_draft.runtime import focus_sweep
        from mtg_cube_draft.runtime.card_clips import CardClips
        from mtg_cube_draft.runtime.draft_log import DraftArchive, card_entry
        from mtg_cube_draft.runtime.draft_state import DraftState
        from mtg_cube_draft.runtime.card_recogniser import CardRecogniser
        from mtg_cube_draft.runtime.hash_database import HashDatabase
        from mtg_cube_draft.runtime.mat_geometry import MatGeometry
        from mtg_cube_draft.runtime.parking import ParkingGuide
        from mtg_cube_draft.runtime import pick_engine

        database_path = paths.from_root(self.database)
        if not database_path.is_file():
            raise RuntimeError(f'no hash database at {database_path}: copy it from the PC (docs/jetson_setup.md)')
        geometry = MatGeometry.load()
        recogniser = CardRecogniser.from_config(geometry=geometry, database=HashDatabase.load(database_path))
        sweep = focus_sweep.FocusSweep.from_parameters(focus_sweep.load_parameters())
        return {'recogniser': recogniser, 'geometry': geometry, 'focus_sweep': sweep,
                'mat_region': focus_sweep.mat_region, 'centre_region': focus_sweep.centre_region,
                # the engine mtg_cube_draft's configs/pick_engine.toml names (its PLAN 4.3): CubeCobra's draftbot,
                # whose gitignored file is copied from the PC like the database (docs/jetson_setup.md)
                'parking': ParkingGuide.from_config(geometry), 'pick_engine': pick_engine.from_config(),
                # the cards whose pick comes with a sound, by the rating in the same file
                'high_value': pick_engine.high_value_cards(),
                'card_clips': CardClips.from_config(sample_rate=endpoints.SPEAKER_SAMPLE_RATE),
                # an empty draft when the last one is not resumed, and at every new draft asked for
                'new_draft': DraftState.from_config,
                # each draft kept on disk, the last one resumed on entering if it is recent (PLAN 3.5)
                'draft_archive': DraftArchive.from_config(), 'card_entry': card_entry}
