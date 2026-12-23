"""
Reads Wi-Fi QR codes in the arm camera's frames, for the Wi-Fi page's QR code screen.

The frames come from a FrameClient that keeps each JPEG as it came (keep_jpeg): this thread decodes the newest one
with OpenCV and looks for a QR code, a few times a second at most, only while the screen is open (set_active).
A code whose text is a Wi-Fi network's (WIFI:...) is handed to the UI loop (found()); any other is left alone.
OpenCV is imported here, in the thread, so the panel runs without it: the screen then says it is missing.
"""

import time
import threading


class QrScanner:
    def __init__(self, frames, interval: float = 0.25, verbose: int = 0):
        """frames: the FrameClient (keep_jpeg) of the QR code screen. interval: seconds between two looks."""
        self.frames = frames
        self.interval = interval
        self.verbose = verbose
        self._active = threading.Event()
        self._lock = threading.Lock()
        self._found = None
        self.error = None  # why it cannot look, for the screen

    def start(self) -> None:
        threading.Thread(target=self._run, name='panel_qr_scanner', daemon=True).start()

    def set_active(self, active: bool) -> None:
        if active:
            self._active.set()
        else:
            self._active.clear()
            with self._lock:
                self._found = None

    def found(self):
        """The text of a Wi-Fi QR code read since the last call, or None."""
        with self._lock:
            text, self._found = self._found, None
        return text

    def _run(self) -> None:
        try:
            import cv2
            import numpy
        except ImportError as e:
            self.error = f'no OpenCV: {e}'
            return
        # the ArUco-based detector (OpenCV 4.8 and later) finds a code on a phone's screen more often
        detector = cv2.QRCodeDetectorAruco() if hasattr(cv2, 'QRCodeDetectorAruco') else cv2.QRCodeDetector()
        last = None
        while True:
            self._active.wait()
            latest = self.frames.latest_jpeg()
            if latest is None or latest[1] == last:
                time.sleep(self.interval)
                continue
            last = latest[1]
            try:
                image = cv2.imdecode(numpy.frombuffer(latest[0], dtype=numpy.uint8), cv2.IMREAD_GRAYSCALE)
                text = detector.detectAndDecode(image)[0] if image is not None else ''
            except cv2.error as e:
                if self.verbose >= 1:
                    print(f'QR scanner: {e}')
                text = ''
            if text and text[:5].upper() == 'WIFI:' and self._active.is_set():
                with self._lock:
                    self._found = text
            time.sleep(self.interval)
