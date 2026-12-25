"""
Tests of the expressions the model gives the panel's eyes (google_ai_studio/expressions.py) on their way through
the voice service, with canned model replies in place of Gemini.

What fails silently here: a tag read aloud, an answer whose eyes never change, or a request (the free tier has 20 a
day) spent on an answer that needed none.
"""

import pytest
from google.genai import types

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

    def add_to_history(self, contents):
        self.contents.extend(contents)

    def truncate_history(self, length):
        del self.contents[length:]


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
        service.queued_at_action = queued(service, 'tts_requests')
        return [f'result of {call.name}' for call in function_calls]
    service._execute_function_calls = execute
    return service


LOOK = types.FunctionCall(name='get_camera_image')
MOVE = types.FunctionCall(name='move_arm', args={'z_axis': 0.3})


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
    service = make_service([('[pensive]', [MOVE]), ('Done.', [])])
    service._handle_reasoning_request({'audio_bytes': b''})
    assert service.expressions_at_action == ['pensive']
    assert queued(service, 'tts_requests') == [{'text': 'Done.', 'expression': None}]


def test_a_direct_command_is_answered_while_the_robot_moves():
    service = make_service([('[happy] Raising the arm.', [MOVE, MOVE])])
    service._handle_reasoning_request({'audio_bytes': b''})
    answer = [{'text': 'Raising the arm.', 'expression': 'happy'}]
    assert service.queued_at_action == answer, 'the sentence waited for the move'
    assert queued(service, 'tts_requests') == answer
    assert service.reasoning_service.requests == 1, 'a request spent on an answer already given'
    # without the results the API would refuse the next request
    assert service.reasoning_service.contents == ['result of move_arm'] * 2


def test_a_sentence_does_not_end_a_task_that_needs_the_camera():
    # "go to the door": the comments between the steps are not the answer, or the robot would stop after the first
    service = make_service([('Let me look.', [LOOK]), ('I see it, going there.', [MOVE]), ('', [LOOK]),
                            ('I am at the door.', [])])
    service._handle_reasoning_request({'audio_bytes': b''})
    assert service.reasoning_service.requests == 4
    assert queued(service, 'tts_requests') == [{'text': 'I am at the door.', 'expression': None}]


def test_a_command_that_breaks_half_way_leaves_nothing_in_the_transcript():
    # a function call without its result would make the API refuse every later request
    service = make_service([('Raising the arm.', [MOVE])])

    def fail(function_calls):
        raise RuntimeError('no link')
    service._execute_function_calls = fail
    service.reasoning_service.contents = ['before']
    send = service.reasoning_service.send

    def send_and_remember(new_contents, model_name):
        service.reasoning_service.contents += ['question', 'call']
        return send(new_contents, model_name)
    service.reasoning_service.send = send_and_remember
    with pytest.raises(RuntimeError):
        service._handle_reasoning_request({'audio_bytes': b''})
    assert service.reasoning_service.contents == ['before']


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
