"""
Tests of what the touch panel's face learns about the voice interaction (voice_activity.py), and of the arm
camera frames its HUD gets (ethernet_connection/panel_frame_server.py, over a real localhost socket).

A wrong state here does not fail loudly: the eyes would just keep "thinking" for ever, or talk out of step with
the voice.
"""

import time
import socket

import numpy as np

import voice_activity
from voice_activity import VoiceActivity, speech_levels, loudness
from voice_status_led import VoiceStatusLed
from thread_shared_variables import SharedVariableManager
from robot_link import protocol
from ethernet_connection.panel_frame_server import PanelFrameServer

RATE = 24000


def tone(seconds: float, amplitude: int) -> bytes:
    samples = np.arange(int(RATE * seconds))
    return (np.sin(samples / 10) * amplitude).astype('<i2').tobytes()


def make_activity():
    manager = SharedVariableManager()
    led = VoiceStatusLed(set_rgb=lambda red, green, blue: None, intensity=100)
    return VoiceActivity(enabled=True, speaker_sample_rate=RATE, status_led=led,
                         shared_variable_manager=manager), led, manager


def test_loudness_scale():
    assert loudness(np.zeros(100, dtype='<i2')) == 0.0
    assert loudness(np.full(100, 30000, dtype='<i2')) == 1.0
    quiet, loud = loudness(np.full(100, 300, dtype='<i2')), loudness(np.full(100, 3000, dtype='<i2'))
    assert 0 < quiet < loud < 1


def test_speech_levels_one_value_per_interval():
    pcm = tone(1.0, 5000) + tone(0.5, 0)
    levels = speech_levels(pcm, RATE)
    assert len(levels) == 30  # 1.5 s / 0.05 s
    assert min(levels[:20]) > 50 and max(levels[20:]) == 0


def test_states_follow_the_voice_led():
    activity, led, _ = make_activity()
    assert activity.state() == 'idle'
    led.recording_started()
    assert activity.state() == 'listening'
    led.recording_finished(accepted=True)
    assert activity.state() == 'thinking'
    led.request_done()
    assert activity.state() == 'idle'


def test_still_thinking_until_the_answer_is_sent():
    activity, led, manager = make_activity()
    led.recording_started()
    led.recording_finished(accepted=True)
    # the reasoning is done and its text queued for speech synthesis: the LED is off, the face still thinks
    manager.add_to(queue_name='tts_requests', value='hello')
    led.request_done()
    assert activity.state() == 'thinking'
    manager.pop_from(queue_name='tts_requests')
    activity.tts_started()
    assert activity.state() == 'thinking'
    manager.add_to(queue_name='audio_to_play', value=b'pcm')
    activity.tts_finished()
    assert activity.state() == 'thinking'
    manager.pop_from(queue_name='audio_to_play')
    activity.speech_sent(tone(0.2, 5000))
    snapshot = activity.snapshot()
    assert snapshot['state'] == 'idle' and len(snapshot['speech']) == 1


def test_clips_play_one_after_the_other():
    activity, _, _ = make_activity()
    activity.speech_sent(tone(1.0, 5000))
    activity.speech_sent(tone(0.5, 5000))
    first, second = activity.snapshot()['speech']
    assert abs(second['start'] - (first['start'] + 1.0)) < 0.01
    assert first['interval'] == voice_activity.LEVEL_INTERVAL and len(first['levels']) == 20


def test_ended_clips_are_dropped(monkeypatch):
    activity, _, _ = make_activity()
    activity.speech_sent(tone(0.1, 5000))
    now = time.time()
    monkeypatch.setattr(voice_activity.time, 'time', lambda: now + 0.1 + voice_activity.SPEECH_KEEP + 0.1)
    assert activity.snapshot()['speech'] == []


def test_ended_clips_are_dropped_without_a_panel_too(monkeypatch):
    activity, _, _ = make_activity()
    now = [time.time()]
    monkeypatch.setattr(voice_activity.time, 'time', lambda: now[0])
    for _ in range(50):  # nobody calls snapshot(): no panel connected
        activity.speech_sent(tone(0.1, 5000))
        now[0] += 0.1 + voice_activity.SPEECH_KEEP + 0.1
    assert len(activity._speech) == 1


def test_mic_level_only_while_listening():
    activity, led, _ = make_activity()
    led.recording_started()
    activity.mic_audio(tone(0.05, 8000)[:1600])
    assert activity.snapshot()['mic_level'] > 0.3
    led.recording_finished(accepted=False)
    assert activity.snapshot()['mic_level'] == 0.0


def test_disabled_voice_is_always_idle():
    activity = VoiceActivity(enabled=False, speaker_sample_rate=RATE)
    assert activity.snapshot() == {'enabled': False, 'state': 'idle', 'mic_level': 0.0, 'speech': [],
                                   'expressions': []}


def test_an_expression_lasts_as_long_as_its_speech():
    activity, _, _ = make_activity()
    activity.speech_sent(tone(1.0, 5000))
    activity.speech_sent(tone(5.0, 5000), expression='sad')  # waits for the first clip, which has none
    activity.speech_sent(tone(0.5, 5000), expression='happy')  # shorter than expression_time
    speech, expressions = activity.snapshot()['speech'], activity.snapshot()['expressions']
    assert [(item['name'], item['spoken']) for item in expressions] == [('sad', True), ('happy', True)]
    assert [item['start'] for item in expressions] == [clip['start'] for clip in speech[1:]]
    assert [round(item['end'] - item['start'], 2) for item in expressions] == [5.0, activity.expression_time]


def test_an_expression_without_speech_starts_now_and_goes(monkeypatch):
    activity, _, _ = make_activity()
    now = [time.time()]
    monkeypatch.setattr(voice_activity.time, 'time', lambda: now[0])
    activity.express('surprised')
    snapshot = activity.snapshot()
    assert snapshot['speech'] == [] and snapshot['expressions'] == [
        {'name': 'surprised', 'start': round(now[0], 3), 'end': round(now[0] + activity.expression_time, 3),
         'spoken': False}]
    now[0] += activity.expression_time + voice_activity.SPEECH_KEEP + 0.1
    assert activity.snapshot()['expressions'] == []


def test_frame_server_streams_new_frames_and_keeps_the_camera_wanted():
    manager = SharedVariableManager()
    server = PanelFrameServer(shared_variable_manager=manager, host='127.0.0.1', port=0)
    server.start()
    deadline = time.monotonic() + 5
    while server.bound_port() is None:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    manager.set_variable(variable_name='camera_demand_time', value=0.0)
    with socket.create_connection(('127.0.0.1', server.bound_port()), timeout=5) as connection:
        deadline = time.monotonic() + 5
        while manager.get_variable(variable_name='camera_demand_time') == 0.0:
            assert time.monotonic() < deadline, 'the camera was never asked for'
            time.sleep(0.01)
        for image in (b'jpeg one', b'jpeg two'):
            manager.set_variable(variable_name='latest_camera_image',
                                 value={'image': image, 'timestamp': time.time(), 'format': '.jpg'})
            assert protocol.recv_message(connection) == image
