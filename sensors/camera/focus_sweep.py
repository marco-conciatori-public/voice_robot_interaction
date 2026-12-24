"""
Steps the arm camera's manual focus while a QR code is held up to it: the Wi-Fi page's QR code screen on the panel.

The camera (InnoMaker U20-16MP-AF) focuses once when it opens and then holds, and it starts every stream with its
autofocus off, so a phone held up after the screen has opened stays as blurred as it first was. While a sweep is
wanted (camera_demand.request_focus_sweep, which the panel frame server calls for a client that asked for one), the
camera thread calls update() between two frames: the focus goes through the values, one every step_seconds, then
round again. When it is no longer wanted, or the camera is about to close, the focus goes back to how it was.
"""


class FocusSweep:
    def __init__(self, values, step_seconds: float, verbose: int = 0):
        """values: the manual focus values (V4L2 focus_absolute) in the order they are set; none turns the sweep
        off. step_seconds: how long each one is held, for the lens to arrive and its frames to reach the panel."""
        self.values = [int(value) for value in values or []]
        self.step_seconds = float(step_seconds)
        self.verbose = verbose
        self._index = None  # of the value set last; None while not sweeping
        self._next_step = None  # time.monotonic() of the next step
        self._restore = None  # the camera's focus_state() before the sweep, None when it could not tell

    @property
    def active(self) -> bool:
        return self._index is not None

    def update(self, wanted: bool, now: float, camera) -> None:
        """camera: focus_state() (an opaque value, or None), set_focus(value) (manual), set_focus_state(state)."""
        if not wanted:
            self.stop(camera)
            return
        if not self.values:
            return
        if not self.active:
            self._restore = camera.focus_state()
            self._index = 0
            if self.verbose >= 1:
                print(f'Arm camera: focus sweep over {self.values}, {self.step_seconds} s a step')
        elif now >= self._next_step:
            self._index = (self._index + 1) % len(self.values)
        else:
            return
        camera.set_focus(self.values[self._index])
        self._next_step = now + self.step_seconds

    def stop(self, camera) -> None:
        """End the sweep, the focus back as it was. Nothing to do when not sweeping."""
        if not self.active:
            return
        last, restore = self.values[self._index], self._restore
        self._index = self._next_step = self._restore = None
        if restore is not None:
            camera.set_focus_state(restore)
        if self.verbose >= 1:
            # the value it was at when the QR code screen closed, usually just after it read the code
            print(f'Arm camera: focus sweep stopped at {last}')
