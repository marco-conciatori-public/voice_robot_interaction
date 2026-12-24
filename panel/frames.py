"""
Arm camera frames for the touch panel's HUD, from the Jetson main program's frame server
(ethernet_connection/panel_frame_server.py, robot_link.panel.JETSON_FRAME_PORT).

Connected only while the HUD is shown (set_wanted): the server keeps the camera open for as long as a client is
connected, and the camera is better closed when nobody looks. The Wi-Fi page's QR code screen has one too, which
also keeps each JPEG as it came (keep_jpeg) for its QR code reader (qr_scanner.py), and asks for a focus sweep
(focus_sweep: the camera focuses only once, when it opens). Each JPEG is decoded, darkened and scaled to the
HUD's size in this thread, so the UI loop only blits it. In that order, at 32 bits a pixel and darkened by a blit
of translucent black: ~20 ms a frame on the Jetson, against ~48 ms darkening the scaled 24-bit image.
"""

import io
import time
import select
import socket
import threading

import pygame

from robot_link import panel
from robot_link import protocol


class FrameClient:
    def __init__(self, host: str, port: int, retry_interval: float = 2.0, connect_timeout: float = 2.0,
                 darken: float = 0.6, fit: str = 'cover', keep_jpeg: bool = False, focus_sweep: bool = False,
                 verbose: int = 0):
        """darken: the frames are multiplied by it, so the HUD drawn over them stays readable. fit: 'cover' crops
        a frame to fill the size (the HUD), 'contain' shrinks it whole into it (the drafting screen's mat).
        keep_jpeg: keep each frame's JPEG too (latest_jpeg). focus_sweep: ask the server to step the camera's focus
        while connected (robot_link.panel.FRAME_CMD_FOCUS_SWEEP)."""
        if fit not in ('cover', 'contain'):
            raise ValueError(f'fit must be cover or contain, got {fit!r}')
        self.fit = fit
        self.host = host
        self.port = port
        self.retry_interval = retry_interval
        self.connect_timeout = connect_timeout
        self.darken = darken
        self.keep_jpeg = keep_jpeg
        self.focus_sweep = focus_sweep
        self.verbose = verbose
        self._lock = threading.Lock()
        self._wanted = threading.Event()
        self._size = None
        self._frame = None  # (surface, monotonic time received)
        self._jpeg = None  # (JPEG bytes, monotonic time received), with keep_jpeg
        self._count = 0  # frames received since connecting, for the frame rate
        self._connected_at = None
        self.error = None  # why there are no frames, for the HUD
        self._thread = None
        self._format = None  # a 32-bit surface, the pixel format the frames are converted to
        self._shade = None  # translucent black, as large as a frame: darkens it

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name='panel_frames', daemon=True)
        self._thread.start()

    def set_wanted(self, wanted: bool, size=None) -> None:
        """Connect (and keep the camera open) while wanted. size: (width, height) the frames are scaled to (fit)."""
        if size is not None:
            with self._lock:
                self._size = tuple(size)
        if wanted:
            self._wanted.set()
        else:
            self._wanted.clear()

    def latest(self):
        """(surface, monotonic time it arrived), or None."""
        with self._lock:
            return self._frame

    def latest_jpeg(self):
        """(JPEG bytes, monotonic time it arrived) of the last frame, or None. Only with keep_jpeg."""
        with self._lock:
            return self._jpeg

    def frame_rate(self):
        with self._lock:
            if self._connected_at is None or self._count < 2:
                return None
            return self._count / max(0.001, time.monotonic() - self._connected_at)

    # ------------------------------------------------------------------ thread

    def _run(self) -> None:
        while True:
            self._wanted.wait()
            connection = None
            try:
                connection = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
                # a frame that has started arriving comes whole within this; longer means the server hangs (a
                # timeout in the middle of a frame would leave the stream out of step, so it drops the connection)
                connection.settimeout(5.0)
                if self.focus_sweep:
                    protocol.send_command(connection, panel.FRAME_CMD_FOCUS_SWEEP)
                with self._lock:
                    self._connected_at, self._count = time.monotonic(), 0
                self.error = 'waiting for the camera'
                self._receive(connection)
            except OSError as e:
                self.error = 'no frame server' if isinstance(e, ConnectionRefusedError) else f'{type(e).__name__}'
                if self.verbose >= 2:
                    print(f'Panel frames: {e}')
                time.sleep(self.retry_interval)
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass
                with self._lock:
                    self._frame, self._jpeg, self._connected_at = None, None, None

    def _receive(self, connection) -> None:
        while self._wanted.is_set():
            # wait for the next frame a second at a time, to notice when frames are no longer wanted (the camera
            # takes a couple of seconds to open)
            readable, _, _ = select.select([connection], [], [], 1.0)
            if not readable:
                continue
            data = protocol.recv_message(connection)
            if data is None:
                raise ConnectionResetError('frame server closed the connection')
            if self.keep_jpeg:
                with self._lock:
                    self._jpeg = (data, time.monotonic())
            try:
                image = pygame.image.load(io.BytesIO(data), 'frame.jpg')
            except pygame.error as e:
                self.error = f'bad frame: {e}'
                continue
            image = self._darkened(image)
            with self._lock:
                size = self._size
            if size:
                image = self._cover(image, size) if self.fit == 'cover' else self._contain(image, size)
            with self._lock:
                self._frame = (image, time.monotonic())
                self._count += 1
            self.error = None

    def _darkened(self, image):
        """image at 32 bits a pixel, multiplied by darken."""
        if self._format is None:
            self._format = pygame.Surface((1, 1), 0, 32)
        image = image.convert(self._format)
        if self.darken < 1:
            if self._shade is None or self._shade.get_size() != image.get_size():
                self._shade = pygame.Surface(image.get_size(), 0, 32)
                self._shade.fill((0, 0, 0))
            self._shade.set_alpha(round(255 * (1 - self.darken)))
            image.blit(self._shade, (0, 0))
        return image

    @staticmethod
    def _contain(image, size):
        """image scaled to fit inside size whole (not stretched): what is outside it would be cards."""
        width, height = image.get_size()
        scale = min(size[0] / width, size[1] / height)
        return pygame.transform.smoothscale(image, (max(1, round(width * scale)), max(1, round(height * scale))))

    @staticmethod
    def _cover(image, size):
        """image scaled to cover size (cropped, not stretched)."""
        width, height = image.get_size()
        scale = max(size[0] / width, size[1] / height)
        scaled = pygame.transform.smoothscale(image, (max(1, round(width * scale)), max(1, round(height * scale))))
        crop = pygame.Rect(0, 0, *size)
        crop.center = scaled.get_rect().center
        return scaled.subsurface(crop.clip(scaled.get_rect())).copy()
