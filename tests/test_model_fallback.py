"""
Tests of how the voice service goes from one Gemini model to the next (GoogleAIStudioService._call_model), and of the
two formats the speech models answer in (tts_service.bare_pcm). The choice itself is in test_rate_limit_guard.py.

What fails silently here: a request dropped, or announced as failed, with a model left that would have answered; and
a WAV header sent to the speakers, which play it as noise.
"""

import io
import wave

import pytest

from google_ai_studio import service_interface
from google_ai_studio.tts_service import bare_pcm
from test_rate_limit_guard import FakeApiError, day_limit_error
from test_voice_expressions import make_service, queued
from google_ai_studio.rate_limit_guard import RateLimitGuard

MODELS = ['best', 'second', 'third']
OVERLOADED = FakeApiError('503 UNAVAILABLE', code=503)


def service_with(answers: dict, monkeypatch):
    """A voice service whose models answer, or fail, as in answers: {model: reply or exception}. Returns it and the
    list the models asked are added to."""
    service = make_service([])
    service.notice_audio = {key: key.encode() for key in ('reasoning_error', 'reasoning_day_limit', 'tts_day_limit')}
    limits = {'default_cooldown': 60, 'max_cooldown': 900, 'backoff_factor': 2, 'min_notice_interval': 0,
              'unavailable_pause': 300}
    service.reasoning_guard = RateLimitGuard(name='reasoning', model_names=MODELS, **limits)
    service.tts_guard = RateLimitGuard(name='tts', model_names=MODELS, **limits)
    service.client = None
    asked = []

    def answer(model_name):
        asked.append(model_name)
        reply = answers[model_name]
        if isinstance(reply, Exception):
            raise reply
        return reply
    service.reasoning_service.send = lambda new_contents, model_name: answer(model_name)
    monkeypatch.setattr(service_interface.tts_service, 'text_to_speech', lambda model_name, **_: answer(model_name))
    return service, asked


def played(service) -> list:
    return [item['audio'] for item in queued(service, 'audio_to_play')]


@pytest.mark.parametrize('failure', [day_limit_error(), OVERLOADED])
def test_the_same_request_goes_to_the_next_model(monkeypatch, failure):
    service, asked = service_with({'best': failure, 'second': ('Hello.', [])}, monkeypatch)
    service._handle_reasoning_request({'audio_bytes': b''})
    assert asked == ['best', 'second']
    assert [request['text'] for request in queued(service, 'tts_requests')] == ['Hello.']
    assert played(service) == [], 'nothing to announce: the question was answered'
    service._handle_reasoning_request({'audio_bytes': b''})
    assert asked == ['best', 'second', 'second'], 'the first model was asked again at once'


def test_with_every_quota_used_up_the_robot_says_so_once(monkeypatch):
    service, asked = service_with({model: day_limit_error() for model in MODELS}, monkeypatch)
    service._handle_reasoning_request({'audio_bytes': b''})
    assert asked == MODELS and played(service) == [b'reasoning_day_limit']


def test_with_every_model_overloaded_the_request_is_an_error(monkeypatch):
    service, asked = service_with({'best': day_limit_error(), 'second': OVERLOADED, 'third': OVERLOADED}, monkeypatch)
    service._handle_reasoning_request({'audio_bytes': b''})
    assert asked == MODELS and played(service) == [b'reasoning_error']


def test_an_error_of_the_request_itself_is_not_repeated_on_every_model(monkeypatch):
    service, asked = service_with({'best': FakeApiError('400 INVALID_ARGUMENT', code=400)}, monkeypatch)
    service._handle_reasoning_request({'audio_bytes': b''})
    assert asked == ['best'] and played(service) == [b'reasoning_error']


def test_speech_goes_to_the_next_model_too(monkeypatch):
    service, asked = service_with({'best': day_limit_error(), 'second': b'pcm'}, monkeypatch)
    service._synthesize(text='Hello.', expression='happy')
    assert asked == ['best', 'second']
    assert queued(service, 'audio_to_play') == [{'audio': b'pcm', 'expression': 'happy'}]


def wav(rate: int, frames: bytes) -> bytes:
    file = io.BytesIO()
    with wave.open(file, mode='wb') as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(rate)
        recording.writeframes(frames)
    return file.getvalue()


def test_the_speakers_get_bare_frames_from_either_format():
    frames = b'\x01\x02' * 100
    assert bare_pcm(frames) == frames
    assert bare_pcm(wav(24000, frames)) == frames
    with pytest.raises(ValueError):
        bare_pcm(wav(16000, frames))  # it would play too fast
