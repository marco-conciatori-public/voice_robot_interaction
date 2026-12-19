"""
The arm camera at full resolution, for the card drafting (card_drafting/draft_service.py).

The app's own camera (sensors/camera/usb_camera.py) runs at 640x480 for the voice and the HUD; recognition needs the
sensor's 2592x1944 (mtg_cube_draft, DESIGN.md section 4: 640x480 read the mat at 0.8 to 1.0 px/mm and lost markers,
the full size reads it at 4 to 5). So while drafting this class opens the device itself, the way the 0.7 capture
session did (scripts/capture_mat_photos.py), and the app's camera is kept closed meanwhile (UsbCamera.reserve).

It is the camera mtg_cube_draft's focus sweep drives: set_focus and capture.
"""

import time

import cv2


class DraftCamera:
    def __init__(self, video_id: int, width: int, height: int, fourcc: str, frame_rate: int, flush_frames: int,
                 settle_seconds: float, capture_backend: str = None, verbose: int = 0):
        self.video_id = video_id
        self.width = width
        self.height = height
        self.fourcc = fourcc
        self.frame_rate = frame_rate
        self.flush_frames = flush_frames
        self.settle_seconds = settle_seconds
        self.capture_backend = capture_backend
        self.verbose = verbose
        self.video = None
        self._manual_focus = False

    def open(self, focus: int = None) -> None:
        """Open and configure the camera. Raises RuntimeError when it cannot.

        focus: a manual focus to start at, the one last measured over the mat. None leaves the camera's own
        autofocus, which settles once at opening (and missed the mat in about half the opens), and the open reads
        for settle_seconds so that it has. Opened at a focus, the camera is ready at once: its first full size frame,
        measured on 2026-12-19, already had the exposure of five seconds later and the mat found, only a warm cast
        that fades over about three seconds, which the live view of the parking shows meanwhile."""
        if self.capture_backend:
            backend = getattr(cv2, self.capture_backend, None)
            if backend is None:
                raise RuntimeError(f'this OpenCV has no capture backend "{self.capture_backend}"')
            self.video = cv2.VideoCapture(self.video_id, backend)
        else:
            self.video = cv2.VideoCapture(self.video_id)
        if not self.video.isOpened():
            self.close()
            raise RuntimeError(f'could not open the arm camera (/dev/video{self.video_id})')
        # the codec first: most UVC cameras offer their full size only in MJPG
        if self.fourcc:
            self.video.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter.fourcc(*self.fourcc))
        self.video.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        self.video.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        self.video.set(cv2.CAP_PROP_FPS, self.frame_rate)
        # a shallow queue keeps a capture close to the present; not every backend honours it, so captures flush too
        self.video.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self._manual_focus = False
        frame = self.capture()
        height, width = frame.shape[:2]
        if (width, height) != (self.width, self.height):
            self.close()
            raise RuntimeError(f'the arm camera gave {width}x{height}, not {self.width}x{self.height}')
        if focus is not None:
            # once the stream runs, since a camera may reset its controls when it starts streaming
            self.set_focus(focus)
        else:
            deadline = time.monotonic() + self.settle_seconds
            while time.monotonic() < deadline:
                self.capture()
        if self.verbose >= 1:
            print(f'Drafting: arm camera open at {width}x{height}, '
                  f'{"its own focus" if focus is None else f"focus {focus}, the last one measured"}')

    def set_focus(self, value: int) -> None:
        """Manual focus (0 to 800 on this camera). The camera only moves the lens with its autofocus off."""
        if not self._manual_focus:
            self.video.set(cv2.CAP_PROP_AUTOFOCUS, 0)
            self._manual_focus = True
        self.video.set(cv2.CAP_PROP_FOCUS, float(value))

    def capture(self):
        """The next frame, BGR."""
        success, frame = self.video.read()
        if not success or frame is None:
            raise RuntimeError('the arm camera gave no frame')
        return frame

    def fresh_capture(self):
        """A frame taken after this call: the driver keeps a few queued, older than the moment asked about."""
        for _ in range(self.flush_frames):
            self.video.grab()
        return self.capture()

    def close(self) -> None:
        if self.video is not None:
            try:
                self.video.release()
            except Exception:
                pass
            self.video = None
