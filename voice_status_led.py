import threading


class VoiceStatusLed:
    """
    Shows the state of the voice interaction on the RGB LED of the arm expansion board:
        - green while the push-to-talk button is held (recording),
        - red while at least one accepted recording is queued or being handled by the reasoning service,
        - off otherwise.
    Recording wins over red, so pressing the button again while the robot is still thinking shows green.

    Two threads report to it (the microphone listener and the reasoning service), so the state lives here
    under a lock, and the colour is derived from the whole state instead of each thread setting it: otherwise
    the end of one request would switch off the green of a hold already started, or the red of a request
    still queued behind it. The LED is only written when the colour changes, since each write is an I2C
    transaction that can block when the board stops answering.
    """

    OFF = (0, 0, 0)

    def __init__(self, set_rgb, intensity: int):
        """
        :param set_rgb: callable(red, green, blue) writing the LED, e.g. HardwareInteraction.rgb_led.
        :param intensity: brightness of the colours, 0-255.
        """
        self._set_rgb = set_rgb
        self._green = (0, intensity, 0)
        self._red = (intensity, 0, 0)
        self._lock = threading.Lock()
        self._recording = False
        self._pending_requests = 0
        self._shown = None
        with self._lock:
            # start from a known state: the LED keeps whatever an earlier run left on it
            self._update()

    def recording_started(self) -> None:
        with self._lock:
            self._recording = True
            self._update()

    def recording_finished(self, accepted: bool) -> None:
        """
        :param accepted: True if the clip was queued for the reasoning service, which then must call
            request_done once it has handled it; False if it was dropped (accidental tap, empty hold).
        """
        with self._lock:
            self._recording = False
            if accepted:
                self._pending_requests += 1
            self._update()

    def request_done(self) -> None:
        """Called once per accepted recording, when the reasoning service is done with it, however it ended."""
        with self._lock:
            self._pending_requests = max(0, self._pending_requests - 1)
            self._update()

    def state(self) -> str:
        """'listening' while recording, 'thinking' while recordings wait for an answer, else 'idle' (what the LED
        shows as green, red and off; the touch panel's face shows it too, see voice_activity.py)."""
        with self._lock:
            if self._recording:
                return 'listening'
            return 'thinking' if self._pending_requests > 0 else 'idle'

    def _colour(self) -> tuple:
        if self._recording:
            return self._green
        if self._pending_requests > 0:
            return self._red
        return self.OFF

    def _update(self) -> None:
        colour = self._colour()
        if colour != self._shown:
            self._set_rgb(*colour)
            self._shown = colour
