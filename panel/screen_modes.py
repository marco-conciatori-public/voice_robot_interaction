"""
What the touch panel shows, and when (panel_app.py draws it):

  eyes   the mantis face, the default
  hud    the arm camera with the robot's data over it
  app    the pages (Status, Controls, Threads, System)
  sleep  the eyes close, then the display goes off

Eyes and HUD are the "idle displays": the Eyes and HUD buttons choose which one, and it shows whenever the app is
left alone. A touch on the idle display opens the app (the drafting screen, which takes its place while the robot
drafts, has a button for it: panel_app.py); app_timeout seconds without a touch bring the idle display
back. With no touch and no robot activity (a command from any controller, the wheels turning, the voice, a
target in view, the autonomous mode) for sleep_after seconds the screen falls asleep: the eyes close for
sleep_animation seconds, then the display is switched off. Falling asleep ends the HUD, which costs the most to
show: the idle display goes back to the one the panel started on (the eyes). A touch or new robot activity wakes
the screen up, on that display (a touch while it sleeps does nothing else).

Times are time.monotonic() values passed in, so the rules are tested without waiting.
"""

EYES = 'eyes'
HUD = 'hud'
APP = 'app'
SLEEP = 'sleep'
IDLE_DISPLAYS = (EYES, HUD)

DISPLAY_OFF = 'off'
DISPLAY_ON = 'on'


class ScreenModes:
    def __init__(self, idle_display: str = EYES, app_timeout: float = 20.0, sleep_after: float = 120.0,
                 sleep_animation: float = 3.0, now: float = 0.0):
        """sleep_after 0 (or None): never sleep. app_timeout 0 (or None): the app stays until a button leaves it."""
        if idle_display not in IDLE_DISPLAYS:
            raise ValueError(f'the idle display must be one of {IDLE_DISPLAYS}, got {idle_display!r}')
        self.start_display = idle_display  # the idle display again after a sleep
        self.idle_display = idle_display
        self.mode = idle_display
        self.app_timeout = app_timeout
        self.sleep_after = sleep_after
        self.sleep_animation = sleep_animation
        self.last_touch = now
        self.last_activity = now
        self.asleep_since = None
        self.display_on = True
        self.woke_at = None  # when it last woke up: the eyes open from closed

    # ------------------------------------------------------------------ input

    def note_activity(self, when: float) -> None:
        """The robot was in use at when (now, or a command some seconds ago)."""
        if when > self.last_activity:
            self.last_activity = when

    def touched(self, now: float) -> bool:
        """A touch anywhere: it wakes the screen up, at the next update, if it was falling asleep. True if it must
        not act on anything: asleep, the eyes closing or the display dark, it only wakes the screen up."""
        self.last_touch = now
        self.note_activity(now)
        return self.mode == SLEEP

    def open_app(self, now: float) -> None:
        self.mode = APP
        self.last_touch = now

    def show(self, idle_display: str, now: float) -> None:
        """The Eyes or HUD button: that display becomes the idle one, and shows at once."""
        if idle_display not in IDLE_DISPLAYS:
            raise ValueError(f'the idle display must be one of {IDLE_DISPLAYS}, got {idle_display!r}')
        self.idle_display = idle_display
        self.mode = idle_display

    # ------------------------------------------------------------------ time

    def update(self, now: float, app_timeout: float = None) -> list:
        """Apply the timers. Returns the display power changes to make: DISPLAY_OFF / DISPLAY_ON, in order.
        app_timeout: in place of the usual one, for this update (the Wi-Fi page's keyboard keeps the app longer)."""
        changes = []
        app_timeout = self.app_timeout if app_timeout is None else app_timeout
        if self.mode == SLEEP:
            if self.last_activity >= self.asleep_since:  # it fell asleep with last_activity older than this
                changes += self._wake(now)
            elif self.display_on and now - self.asleep_since >= self.sleep_animation:
                self.display_on = False
                changes.append(DISPLAY_OFF)
            return changes
        if self.mode == APP and app_timeout and now - self.last_touch >= app_timeout:
            self.mode = self.idle_display
        if self.mode in IDLE_DISPLAYS and self.sleep_after and now - self.last_activity >= self.sleep_after:
            self.mode = SLEEP
            self.asleep_since = now
            self.idle_display = self.start_display
        return changes

    def _wake(self, now: float) -> list:
        self.mode = self.idle_display
        self.asleep_since = None
        self.woke_at = now
        if not self.display_on:
            self.display_on = True
            return [DISPLAY_ON]
        return []

    def falling_asleep(self) -> bool:
        """Asleep with the display still on: the eyes are closing."""
        return self.mode == SLEEP and self.display_on

    def idle_for(self, now: float) -> float:
        return now - self.last_activity
