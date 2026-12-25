"""
Which mood the touch panel's face shows, from what the two main programs report (robot_link/panel.py: the RDK X3
main app's MSG_STATUS 'robot', the Jetson main program's MSG_JETSON_APP_STATUS 'voice').

From the most to the least important:
  asleep     the robot is shutting down
  offline    the RDK X3 main app cannot be reached: nothing else is known
  listening  push-to-talk held (the microphone's level pulses the pupils and the bars)
  speaking   an answer is playing (its loudness, followed in step with the voice), with the eyes of the
             expression chosen for it, if any
  happy      the vision target was just reached
  surprised  the lidar is holding the robot back from an obstacle, or something just went wrong (a new alert:
             a program down, a thread in error), for surprised_time
  an expression the voice's model chose (robot_link.panel.VOICE_EXPRESSIONS), without speech or lasting longer
  thinking   a question is waiting for its answer
  tracking   the vision mode sees its target: the pupils follow it
  searching  the vision mode does not see it: the eyes look left and right
  sleepy     battery low, or nothing has happened for a while (the screen sleeps soon)
  idle       blinks and glances around
"""

import time
from dataclasses import dataclass

from robot_link import panel

TRACKING_MAX_AGE = 1.5  # seconds: an older detection no longer counts as seeing the target


@dataclass
class Mood:
    name: str              # the eyes' look (MOODS in eyes.py). While speaking it can be an expression: see bars
    caption: str = ''      # shown over the eyes; '' for none
    gaze: tuple = None     # (x, y) in -1..1, + = right / down on the screen: where the pupils look; None = the mood's
    level: float = 0.0     # 0-1 loudness of the voice
    bars: str = None       # voice bars to show: 'listening', 'speaking' or None


def speech_level(voice, wall_time: float, latency: float):
    """(playing, 0-1 loudness) of the answer being spoken at wall_time (the Jetson's clock: the panel runs there).
    latency: seconds between a clip being sent and its sound coming out of the RDK X3's speaker."""
    for clip in (voice or {}).get('speech') or []:
        try:
            index = int((wall_time - latency - clip['start']) / clip['interval'])
        except (KeyError, TypeError, ZeroDivisionError):
            continue
        levels = clip.get('levels') or []
        if 0 <= index < len(levels):
            return True, levels[index] / 100
    return False, 0.0


def voice_expression(voice, wall_time: float, latency: float):
    """The expression the eyes should show at wall_time (one of panel.VOICE_EXPRESSIONS), None for none: of those
    on now, the one that started last. latency: as in speech_level, for those that go with speech."""
    chosen, chosen_start = None, None
    for item in (voice or {}).get('expressions') or []:
        try:
            shift = latency if item.get('spoken') else 0.0
            start, end, name = item['start'] + shift, item['end'] + shift, item['name']
        except (AttributeError, KeyError, TypeError):
            continue
        if name in panel.VOICE_EXPRESSIONS and start <= wall_time < end \
                and (chosen is None or start >= chosen_start):
            chosen, chosen_start = name, start
    return chosen


class MoodTracker:
    """Chooses the mood, remembering the events that last longer than the status that reported them (a target
    reached is a moment; the face stays happy for happy_time)."""

    def __init__(self, happy_time: float = 3.0, surprised_time: float = 1.5, mirror_target: bool = False,
                 speech_latency: float = 0.25):
        self.happy_time = happy_time
        self.surprised_time = surprised_time
        self.mirror_target = mirror_target
        self.speech_latency = speech_latency
        self._reached_count = None
        self._happy_until = 0.0
        self._obstacle = False
        self._surprised_until = 0.0
        self._surprise_caption = ''
        self._alerts = None  # the keys of the last call's alerts; None before the first: what is wrong at start

    def choose(self, now: float, robot, voice, battery_percent=None, idle_for: float = 0.0,
               sleepy_after: float = None, shutting_down: bool = False, offline_text: str = 'MAIN APP DOWN',
               wall_time: float = None, alerts: dict = None) -> Mood:
        """
        :param now: time.monotonic().
        :param robot: the 'robot' dict of the RDK X3 status, None while the main app is unreachable.
        :param voice: the 'voice' dict of the Jetson main program's status, None while it is unreachable.
        :param battery_percent: 0-100, None if unknown.
        :param idle_for: seconds since anything happened (touch, command, movement, voice).
        :param sleepy_after: idle_for from which the eyes get heavy (before the screen sleeps); None = never.
        :param wall_time: time.time() (the speech clips are timed with it); default now.
        :param alerts: {key: caption} of what is wrong now (a program down, a thread in error): a key that was not
            there at the last call surprises the eyes, under its caption (not at the first call: what is wrong when
            the panel starts is no news). Followed while offline too, so a problem that lasts through it does not
            surprise them again.
        """
        wall_time = time.time() if wall_time is None else wall_time
        alerts = alerts or {}
        new = [key for key in alerts if self._alerts is not None and key not in self._alerts]
        self._alerts = set(alerts)
        if new:
            self._surprised_until = now + self.surprised_time
            self._surprise_caption = alerts[new[0]]
        if shutting_down:
            return Mood('asleep', 'SHUTTING DOWN')
        if robot is None:
            self._reached_count = None
            return Mood('offline', offline_text)

        # events: a new target reached, an obstacle that starts holding the robot back
        reached = robot.get('target_reached_count')
        if isinstance(reached, int):
            if self._reached_count is not None and reached > self._reached_count:
                self._happy_until = now + self.happy_time
            self._reached_count = reached
        obstacle = bool(robot.get('obstacle_stop'))
        if obstacle and not self._obstacle:
            self._surprised_until = now + self.surprised_time
            self._surprise_caption = 'OBSTACLE'
        self._obstacle = obstacle

        voice = voice if isinstance(voice, dict) and voice.get('enabled', True) else None
        voice_state = (voice or {}).get('state')
        if voice_state == 'listening':
            return Mood('listening', 'LISTENING', level=float(voice.get('mic_level') or 0.0), bars='listening')
        playing, level = speech_level(voice, wall_time, self.speech_latency)
        expression = voice_expression(voice, wall_time, self.speech_latency)
        if playing:
            return Mood(expression or 'speaking', '', level=level, bars='speaking')
        if now < self._happy_until:
            return Mood('happy', 'TARGET REACHED')
        if obstacle:
            return Mood('surprised', 'OBSTACLE')
        if now < self._surprised_until:
            return Mood('surprised', self._surprise_caption)
        if expression is not None:
            return Mood(expression)
        if voice_state == 'thinking':
            return Mood('thinking', 'THINKING')

        vision = robot.get('vision')
        target = robot.get('target') or 'target'
        if isinstance(vision, dict):
            age = vision.get('age')
            if vision.get('num_targets') and age is not None and age <= TRACKING_MAX_AGE \
                    and vision.get('target_x') is not None:
                # target_x > 0: the target is left in the robot's camera image (robot_link/panel.py). A screen
                # facing forward, like a face, has the robot's left on the viewer's right: the pupils look there.
                x = float(vision['target_x'])
                y = float(vision.get('target_y') or 0.0)
                gaze = (-x if self.mirror_target else x, y)
                confidence = vision.get('confidence')
                caption = f'TRACKING {target}' + (f' {confidence:.2f}' if confidence is not None else '')
                return Mood('tracking', caption, gaze=(max(-1.0, min(1.0, gaze[0])), max(-1.0, min(1.0, gaze[1]))))
            return Mood('searching', f'SEARCHING {target}')

        if battery_percent is not None and battery_percent < 20:
            return Mood('sleepy', 'BATTERY LOW')
        if sleepy_after is not None and idle_for >= sleepy_after:
            return Mood('sleepy')
        return Mood('idle')
