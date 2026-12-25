"""
Tests of the expressions the model gives the panel's eyes (google_ai_studio/expressions.py) on their way through
the voice service, with canned model replies in place of Gemini.

What fails silently here: a tag read aloud, an answer whose eyes never change, or a request (the free tier has 20 a
day) spent on an answer that needed none.
"""

import pytest

from google_ai_studio import service_interface
from google_ai_studio.expressions import split_expression
from google_ai_studio.rate_limit_guard import RateLimitGuard
from google_ai_studio.service_interface import GoogleAIStudioService
from thread_shared_variables import SharedVariableManager


@pytest.mark.parametrize('text, expected', [
    ('[happy] Done, the arm is up.', ('happy', 'Done, the arm is up.')),
    ('Done, the arm is up.', (None, 'Done, the arm is up.')),
    ('[sad]', ('sad', None)),
    (' [ Angry ]\nHow dare you!', ('angry', 'How dare you!')),
    ('[happy][surprised] Oh, hello!', ('happy', 'Oh, hello!')),
    ('Good night. [sleepy]', ('sleepy', 'Good night.')),
    ('[excited] Hello!', (None, 'Hello!')),
    ('[excited] [happy] Hello!', ('happy', 'Hello!')),
    ('[wave]', (None, None)),
    ('I am happy to help.', (None, 'I am happy to help.')),
    ('', (None, None)),
    (None, (None, None)),
])
def test_the_tag_is_taken_out_of_the_text(text, expected):
    assert split_expression(text) == expected


class FakeReasoning:
    """The replies of a request, in order: (text, function calls) as ReasoningService.send returns them."""
    remember_history = True

    def __init__(self, replies):
        self.replies = list(replies)
        self.contents = []
        self.requests = 0

    def build_user_content(self, **request):
        return request

    def send(self, new_contents, model_name):
        self.requests += 1
        return self.replies.pop(0)

    def truncate_history(self, length):
        pass


class FakeActivity:
    def __init__(self):
        self.expressions = []

    def express(self, expression):
        self.expressions.append(expression)


def make_service(replies, use_tts=True):
    """The service without its constructor, which wants an API key."""
    service = object.__new__(GoogleAIStudioService)
    service.shared_variable_manager = SharedVariableManager()
    service.activity = FakeActivity()
    service.reasoning_service = FakeReasoning(replies)
    limits = {'default_cooldown': 60, 'max_cooldown': 900, 'backoff_factor': 2, 'min_notice_interval': 20,
              'unavailable_pause': 300}
    service.reasoning_guard = RateLimitGuard(name='reasoning', model_names=['a model'], **limits)
    service.tts_guard = RateLimitGuard(name='tts', model_names=['a speech model'], **limits)
    service.notice_audio = {}
    service.use_tts_service = use_tts
    service.tts_parameters = {}
    service.prewarm_camera = False
    service.max_reasoning_steps = 6
    service.verbose = 0
    # the state of the eyes when the robot starts to act
    service.expressions_at_action = None

    def execute(function_calls):
        service.expressions_at_action = list(service.activity.expressions)
        return []
    service._execute_function_calls = execute
    return service


def queued(service, queue_name):
    return service.shared_variable_manager.get_copy(queue_name=queue_name)


def test_a_spoken_answer_takes_its_expression_along_to_the_speaker(monkeypatch):
    service = make_service([('[happy] Hello Marco!', [])])
    service._handle_reasoning_request({'audio_bytes': b''})
    request = service.shared_variable_manager.pop_from(queue_name='tts_requests')
    assert request == {'text': 'Hello Marco!', 'expression': 'happy'}
    assert service.activity.expressions == []  # not before the sound
    assert service.reasoning_service.requests == 1

    said = []
    monkeypatch.setattr(service_interface.tts_service, 'text_to_speech',
                        lambda text_input, **_: said.append(text_input) or b'pcm')
    service.client = None
    service._synthesize(**request)
    assert said == ['Hello Marco!']
    assert queued(service, 'audio_to_play') == [{'audio': b'pcm', 'expression': 'happy'}]


def test_a_tag_alone_is_a_whole_answer_without_speech():
    service = make_service([('[sad]', [])])
    service._handle_reasoning_request({'audio_bytes': b''})
    assert service.activity.expressions == ['sad']
    assert queued(service, 'tts_requests') == [] and queued(service, 'audio_to_play') == []


def test_a_tag_next_to_function_calls_shows_before_the_robot_moves():
    service = make_service([('[pensive] Let me see.', ['a call']), ('Done.', [])])
    service._handle_reasoning_request({'audio_bytes': b''})
    assert service.expressions_at_action == ['pensive']
    assert queued(service, 'tts_requests') == [{'text': 'Done.', 'expression': None}]


def test_the_eyes_answer_when_the_voice_cannot(monkeypatch):
    service = make_service([('[happy] Hello!', [])], use_tts=False)
    service._handle_reasoning_request({'audio_bytes': b''})
    assert service.activity.expressions == ['happy'] and queued(service, 'tts_requests') == []

    def fail(**_):
        raise RuntimeError('no speech today')
    service = make_service([])
    service.client = None
    monkeypatch.setattr(service_interface.tts_service, 'text_to_speech', fail)
    service._synthesize(text='Hello!', expression='angry')
    assert service.activity.expressions == ['angry'] and queued(service, 'audio_to_play') == []
