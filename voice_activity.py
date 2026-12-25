"""
What the voice interaction is doing, for the touch panel's face (robot_link.panel.MSG_JETSON_APP_STATUS, 'voice').

- state: 'listening' while the push-to-talk button is held, 'thinking' from the moment an accepted recording is
  queued until its answer starts playing (reasoning, then speech synthesis), 'idle' otherwise;
- mic_level: how loud the microphone is, while listening;
- speech: the clips being played or waiting to be, each with its start time and its loudness every
  LEVEL_INTERVAL seconds. The clips go to the RDK X3 one after the other and it plays them in that order, so
  each starts when the one before ends. The panel runs on this machine, on the same clock, so it follows the
  loudness by itself between two status messages: its eyes "talk" in step with the voice;
- expressions: what the model wants its eyes to show with an answer (google_ai_studio/expressions.py), each with
  its start and end. One that goes with speech lasts as long as its clip, any other expression_time seconds.

Several threads report here (the microphone listener, the reasoning and TTS services, the main loop that sends
the audio), so the state lives under a lock.
"""

import math
import time
import threading

import numpy as np

LEVEL_INTERVAL = 0.05  # seconds of audio per loudness value
# loudness scale: RMS of int16 samples, in dB, mapped linearly from QUIET_DB (0) to LOUD_DB (1)
QUIET_DB = 40.0
LOUD_DB = 80.0
MIC_LEVEL_DECAY = 0.5  # seconds for the microphone level to fall back to 0 without new audio
SPEECH_KEEP = 1.0  # seconds a clip or an expression stays in the list after it has ended


def loudness(samples) -> float:
    """0-1 loudness of int16 samples (numpy array): their RMS on a dB scale between QUIET_DB and LOUD_DB."""
    if len(samples) == 0:
        return 0.0
    rms = math.sqrt(float(np.mean(np.square(samples.astype(np.float64)))))
    decibels = 20 * math.log10(rms + 1.0)
    return min(1.0, max(0.0, (decibels - QUIET_DB) / (LOUD_DB - QUIET_DB)))


def speech_levels(pcm_bytes: bytes, sample_rate: int, interval: float = LEVEL_INTERVAL) -> list:
    """The loudness (0-100) of each interval of a mono int16 PCM clip."""
    samples = np.frombuffer(pcm_bytes[:len(pcm_bytes) // 2 * 2], dtype='<i2')
    step = max(1, int(sample_rate * interval))
    return [int(round(loudness(samples[start:start + step]) * 100)) for start in range(0, len(samples), step)]


class VoiceActivity:
    def __init__(self, enabled: bool, speaker_sample_rate: int, status_led=None, shared_variable_manager=None,
                 expression_time: float = 3.0):
        """
        :param enabled: whether the voice interaction runs at all (main_thread.yaml enable_voice_interaction).
        :param speaker_sample_rate: sample rate of the clips sent to the speakers (mono int16).
        :param status_led: the VoiceStatusLed, which already knows whether the button is held and whether
            recordings are waiting for an answer; None while voice is disabled.
        :param shared_variable_manager: to see the speech synthesis requests and the clips not sent yet.
        :param expression_time: seconds an expression stays on the eyes; with a longer clip, as long as the clip.
        """
        self.enabled = enabled
        self.speaker_sample_rate = speaker_sample_rate
        self.status_led = status_led
        self.shared_variable_manager = shared_variable_manager
        self.expression_time = expression_time
        self._lock = threading.Lock()
        self._tts_busy = 0
        self._mic_level = 0.0
        self._mic_level_time = 0.0
        self._speech = []  # dicts: start, interval, levels, end
        self._expressions = []  # dicts: name, start, end, spoken

    # ------------------------------------------------------------------ reports

    def tts_started(self) -> None:
        with self._lock:
            self._tts_busy += 1

    def tts_finished(self) -> None:
        with self._lock:
            self._tts_busy = max(0, self._tts_busy - 1)

    def mic_audio(self, pcm_bytes: bytes) -> None:
        """A chunk of microphone audio (mono int16) received while the button is held."""
        level = loudness(np.frombuffer(pcm_bytes[:len(pcm_bytes) // 2 * 2], dtype='<i2'))
        now = time.monotonic()
        with self._lock:
            # the loudest of the moment: a short peak should show, not be averaged away
            self._mic_level = max(level, self._current_mic_level(now))
            self._mic_level_time = now

    def express(self, expression: str) -> None:
        """Show an expression (robot_link.panel.VOICE_EXPRESSIONS) from now, without speech."""
        now = time.time()
        with self._lock:
            self._prune(now)
            self._expressions.append({'name': expression, 'start': now, 'end': now + self.expression_time,
                                      'spoken': False})

    def speech_sent(self, pcm_bytes: bytes, expression: str = None) -> None:
        """A clip was just sent to the speakers. It plays after the ones still playing, and the expression, if
        any, shows with it."""
        levels = speech_levels(pcm_bytes, self.speaker_sample_rate)
        duration = len(pcm_bytes) / 2 / self.speaker_sample_rate
        now = time.time()
        with self._lock:
            # also pruned here: snapshot() runs only while a panel is connected
            self._prune(now)
            start = max([now] + [clip['end'] for clip in self._speech])
            self._speech.append({'start': start, 'interval': LEVEL_INTERVAL, 'levels': levels,
                                 'end': start + duration})
            if expression is not None:
                self._expressions.append({'name': expression, 'start': start,
                                          'end': start + max(duration, self.expression_time), 'spoken': True})

    def _prune(self, now: float) -> None:
        """Drop what ended a while ago (the lock is held)."""
        self._speech = [clip for clip in self._speech if clip['end'] + SPEECH_KEEP > now]
        self._expressions = [item for item in self._expressions if item['end'] + SPEECH_KEEP > now]

    # ------------------------------------------------------------------ reading

    def _current_mic_level(self, now: float) -> float:
        fade = max(0.0, 1 - (now - self._mic_level_time) / MIC_LEVEL_DECAY)
        return self._mic_level * fade

    def _waiting_for_speech(self) -> bool:
        if self._tts_busy:
            return True
        manager = self.shared_variable_manager
        if manager is None:
            return False
        return manager.length(queue_name='tts_requests') > 0 or manager.length(queue_name='audio_to_play') > 0

    def state(self) -> str:
        led_state = self.status_led.state() if self.status_led is not None else 'idle'
        if led_state == 'listening':
            return 'listening'
        with self._lock:
            waiting = self._waiting_for_speech()
        return 'thinking' if led_state == 'thinking' or waiting else 'idle'

    def snapshot(self) -> dict:
        """The 'voice' dict of the panel status (layout in robot_link/panel.py)."""
        if not self.enabled:
            return {'enabled': False, 'state': 'idle', 'mic_level': 0.0, 'speech': [], 'expressions': []}
        state = self.state()
        now = time.time()
        with self._lock:
            self._prune(now)
            speech = [{'start': round(clip['start'], 3), 'interval': clip['interval'], 'levels': clip['levels']}
                      for clip in self._speech]
            expressions = [dict(item, start=round(item['start'], 3), end=round(item['end'], 3))
                           for item in self._expressions]
            mic_level = round(self._current_mic_level(time.monotonic()), 2) if state == 'listening' else 0.0
        return {'enabled': True, 'state': state, 'mic_level': mic_level, 'speech': speech,
                'expressions': expressions}
