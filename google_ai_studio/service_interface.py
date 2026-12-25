import time
import warnings
import threading

from google import genai
from google.genai import types

import args
import utils
import global_constants as gc
from robot_link import endpoints
from robot_link import thread_health
from sensors.camera import camera_demand
from google_ai_studio import tts_service
from google_ai_studio import rate_limit_guard
from google_ai_studio import function_declarations
from google_ai_studio.expressions import split_expression
from google_ai_studio.rate_limit_guard import RateLimitGuard
from google_ai_studio.reasoning_service import ReasoningService


class GoogleAIStudioService:
    """
    This class serves as an interface to the Google AI Studio services, including reasoning and text-to-speech (TTS).
    It manages the communication with the Google AI Studio API and handles requests and responses.
    """

    def __init__(self, shared_variable_manager, status_led=None, activity=None, **kwargs):
        """
        :param status_led: optional VoiceStatusLed, told when each request is done (it is red until then).
        :param activity: optional voice_activity.VoiceActivity, told while a speech synthesis call runs (the
            touch panel's face still shows "thinking" then) and which expression its eyes should show.
        """
        parameters = args.import_args(yaml_path=gc.CONFIG_FOLDER_PATH + 'service_interface.yaml', **kwargs)
        self.shared_variable_manager = shared_variable_manager
        self.status_led = status_led
        self.activity = activity
        # HttpOptions.timeout is in milliseconds; None waits forever. A request that times out raises like
        # any other API error, so it takes the existing error paths of the reasoning and TTS loops.
        timeout_ms = int(parameters['request_timeout'] * 1000) if parameters['request_timeout'] else None
        self.client = genai.Client(api_key=utils.get_api_key(file_path=parameters['api_key_file_path']),
                                   http_options=types.HttpOptions(api_version=parameters['api_version'],
                                                                  timeout=timeout_ms))
        self.tools = types.Tool(function_declarations=function_declarations.function_list)
        self.reasoning_parameters = parameters['reasoning_parameters']
        self.use_tts_service = parameters['use_tts_service']
        self.tts_parameters = parameters['tts_parameters']
        self.image_spoilage_time = parameters['image_spoilage_time']
        # The arm camera is opened on demand (sensors/camera/camera_demand.py): how long get_camera_image waits
        # for a fresh frame, and whether a voice request opens the camera already while the model thinks.
        self.camera_wait_timeout = parameters['camera_wait_timeout']
        self.prewarm_camera = parameters['prewarm_camera']
        # Agentic loop bounds: how many observe-act steps one request may take, and how long to wait
        # after dispatching a motion before letting the model observe its result.
        self.max_reasoning_steps = parameters['max_reasoning_steps']
        self.action_settle_time = parameters['action_settle_time']
        self.verbose = parameters['verbose']

        # One guard per service, each with its own models: exhausting one quota says nothing about the
        # other, and the robot can perfectly well keep thinking while it cannot speak.
        # 'use_tts_service' stays the configured intent and is deliberately left out of this, so "TTS is
        # off because it was switched off" stays distinguishable from "TTS is quiet because the quota
        # ran out".
        rate_limit_parameters = parameters['rate_limit']
        self.reasoning_guard = RateLimitGuard(name='reasoning', model_names=parameters['reasoning_models'],
                                              **rate_limit_parameters)
        self.tts_guard = RateLimitGuard(name='tts', model_names=parameters['tts_models'], **rate_limit_parameters)
        self.notice_audio = self._load_notice_audio(file_names=parameters['audio_notices'])

        self.reasoning_service = ReasoningService(client=self.client, tools=self.tools, **self.reasoning_parameters)

    def _load_notice_audio(self, file_names: dict) -> dict:
        """
        Read the pre-recorded notice clips into memory once, as bare PCM frames keyed by situation.

        These are what the robot says when it cannot say anything for itself, so none of them can be
        produced on demand: the answer to "the TTS quota ran out" cannot be another TTS call. Loading
        them at startup rather than at playback time means a missing or wrongly encoded file is reported
        while someone is still watching the console, instead of at the one moment it was needed. It also
        keeps a synchronous SD-card read off the speech path, and they are a couple of MB in total.

        Only the frames are kept, never the file bytes: the RDK X3 writes whatever arrives straight to
        ALSA without parsing it (audio_bridge_server._serve_speaker_playback), so a WAV header would be
        played as a burst of noise and a clip in the wrong format would come out at the wrong pitch
        rather than raising. Anything unusable is reported and stored as None, which _play_notice then
        skips: a robot that cannot announce its rate limit is much better than one that will not start.
        """
        expected_format = (1, 2, endpoints.SPEAKER_SAMPLE_RATE)
        notice_audio = {}
        for notice_key, file_name in file_names.items():
            notice_audio[notice_key] = None
            if not file_name:
                continue
            file_path = gc.ASSETS_FOLDER_PATH + file_name
            try:
                pcm_bytes, channels, sample_width, frame_rate = utils.read_wave_file(file_path=file_path)
            except Exception as e:
                thread_health.report_exception(exception=e,
                                               message=f'Could not read the "{notice_key}" notice "{file_path}"')
                continue
            if (channels, sample_width, frame_rate) != expected_format:
                warnings.warn(f'"{file_path}" is {frame_rate} Hz, {channels} channel(s), {sample_width * 8} bit, '
                              f'but the speakers expect {endpoints.SPEAKER_SAMPLE_RATE} Hz mono 16 bit. '
                              f'The "{notice_key}" notice will not be played. Re-record it with '
                              f'scripts/create_message_audio.py.')
                continue
            notice_audio[notice_key] = pcm_bytes

        missing = [notice_key for notice_key in notice_audio if notice_audio[notice_key] is None]
        if missing:
            warnings.warn(f'No usable audio for these notices: {", ".join(missing)}. '
                          f'The robot will stay silent in those situations.')
        elif self.verbose >= 2:
            print(f'Loaded {len(notice_audio)} pre-recorded audio notices.')
        return notice_audio

    def _play_notice(self, notice_key: str) -> None:
        """
        Queue one pre-recorded clip for playback on the RDK X3 speakers.

        Accepts None so callers can hand over whatever a RateLimitGuard returned without checking it
        first: the guard answers None when this situation does not deserve a notice, which is most of
        the time, and that has to stay as cheap to handle as the cases that do.
        """
        if notice_key is None:
            return
        pcm_bytes = self.notice_audio.get(notice_key)
        if pcm_bytes is None:
            if self.verbose >= 1:
                print(f'No usable audio notice for "{notice_key}", staying silent.')
            return
        self.shared_variable_manager.add_to(queue_name='audio_to_play', value={'audio': pcm_bytes})

    def _express(self, expression: str) -> None:
        """Show the expression on the panel's eyes now, without speech; None (no tag in the reply) shows nothing."""
        if expression is not None and self.activity is not None:
            self.activity.express(expression)

    def _call_model(self, guard: RateLimitGuard, call_name: str, call):
        """
        The answer of the first of the service's models that gives one: call(model_name) on the guard's choice,
        and again on the next when a model's quota is used up or it is overloaded, too slow or retired.

        Raises the last error when no model is left, or at once for any other error, which the next model would
        only repeat. The guard's notices are played here: they come only when the whole service goes quiet or
        comes back.
        """
        tried = []
        while True:
            thread_health.beat()
            model_name = guard.next_model(tried)
            start = time.monotonic()
            try:
                answer = call(model_name)
            except Exception as e:
                self._log_call_duration(call_name=call_name, model_name=model_name, start=start, failed=True)
                tried.append(model_name)
                if rate_limit_guard.is_rate_limit(e):
                    self._play_notice(guard.register_failure(exception=e, model_name=model_name))
                    reason = 'its quota is used up'
                elif rate_limit_guard.is_model_unavailable(e):
                    guard.register_unavailable(model_name=model_name)
                    reason = f'{type(e).__name__} {getattr(e, "code", "")}'.strip()
                    if getattr(e, 'code', None) == 404:
                        # retired: it will not come back, so say it where it is seen (the panel's Threads page)
                        thread_health.report_exception(exception=e, message=f'{model_name} does not exist any more: '
                                                                            f'replace it in service_interface.yaml')
                else:
                    raise
                next_model = guard.next_model(tried)
                if next_model is None:
                    if not guard.available():
                        print(f'{call_name}: every model is over its rate limit (429). Requests will be refused for '
                              f'the next {guard.remaining_cooldown():.0f} s.')
                    raise
                print(f'{call_name}: {model_name} did not answer ({reason}), asking {next_model}.')
                continue
            self._log_call_duration(call_name=call_name, model_name=model_name, start=start)
            # The call went through, so a cooldown this service had been waiting out is over for good.
            self._play_notice(guard.register_success(model_name=model_name))
            return answer

    def run_reasoning_service(self) -> None:
        """
        Continuously processes reasoning requests from the shared variable manager.
        Each request (a captured audio prompt) is handled with a multi-step observe-act loop.

        One failed request must never take the service down with it. This loop is the whole body of the
        reasoning thread, so any exception escaping it ends that thread for the rest of the run: voice
        interaction would stop working with nothing logged, and main_thread would still list
        'reasoning_service' in running_components because nothing tells it otherwise. Any unexpected error
        is therefore logged and the loop moves on to the next request. The failed request has already been
        popped, so it is dropped rather than retried forever.
        Exception (not a bare except) so KeyboardInterrupt and SystemExit still propagate and can stop the
        process normally.
        """
        # beats between requests and at every step of one (thresholds in configs/thread_health.yaml)
        thread_health.register()
        while True:
            thread_health.beat()
            try:
                request = self.shared_variable_manager.pop_from(queue_name='reasoning_requests')
                if request is not None:
                    try:
                        self._handle_reasoning_request(request)
                    finally:
                        # every way out, errors included: the LED is red until the request is over
                        if self.status_led is not None:
                            self.status_led.request_done()
                else:
                    # Idle passes are what makes the recovery announcement possible: a cooldown running
                    # out is not an event anything else would notice, and waiting for the next request
                    # to discover it would mean the user has to guess when to try again.
                    self._play_notice(self.reasoning_guard.poll_recovery())
                    time.sleep(0.2)
            except Exception as e:
                thread_health.report_exception(exception=e, message='Error handling reasoning request. The request '
                                                                    'was dropped, the reasoning service is still running')
                self._play_notice('reasoning_error')
            time.sleep(0.02)

    def _handle_reasoning_request(self, request: dict) -> None:
        """
        Drive one user request to completion through the observe-act loop.

        The model can call functions (arm/wheel moves dispatched to the RDK X3, or get_camera_image
        served locally). After each call its result is fed back so the model can look again and act
        again, until it produces a plain-text answer or the step budget runs out. Only the final
        textual answer is spoken; intermediate narration is printed when verbose.

        A direct command ("raise the arm") is over in one step: the prompt asks for the closing sentence next to
        its function calls, so it is spoken while the robot moves and the model is not asked again, which would
        cost the wait for the move, one more answer and one more of the day's few requests. Once the robot has
        looked through the camera, a sentence next to a move is only narration: there the model has to see the
        effect of the move before it can say how it went.

        Any reply may start with an expression tag for the eyes ("[happy] Done.", expressions.py). It is not a
        function because every function call costs one more request (the model is asked again with its result),
        and the free tier has few. With a spoken answer the eyes change when its sound starts; next to function
        calls, or alone, right away.

        Every way this can end badly (rate limit, API error, step budget exhausted) has a pre-recorded
        clip, because the user is standing in front of the robot waiting for an answer and silence is
        the one response they cannot interpret.
        """
        if not self.reasoning_guard.available():
            # Nothing can be done with this request: the model would refuse the call. Holding it would
            # only mean answering a question minutes after it was asked, so it is dropped, but not in
            # silence, since the user has just spoken and deserves to know why nothing happens.
            self._play_notice(self.reasoning_guard.notice_while_blocked())
            return

        if self.prewarm_camera:
            # The model may well ask for an image; the closed camera needs ~2 s to its first frame, which then
            # overlaps the model's own answer time instead of being added to it.
            camera_demand.request_frames(self.shared_variable_manager)

        # When history is not persisted across requests, start each one from a clean transcript.
        if not self.reasoning_service.remember_history:
            self.reasoning_service.reset_history()

        try:
            next_contents = [self.reasoning_service.build_user_content(**request)]
        except Exception as e:
            thread_health.report_exception(exception=e, message='Invalid reasoning request')
            self._play_notice('reasoning_error')
            return

        # Where this request starts in the transcript: if it does not reach a final answer, everything it
        # added is dropped again (see ReasoningService.truncate_history).
        history_start = len(self.reasoning_service.contents)
        final_text = None
        reached_final_answer = False
        has_looked = False
        try:
            for step in range(self.max_reasoning_steps):
                try:
                    text, function_calls = self._call_model(
                        guard=self.reasoning_guard, call_name=f'Reasoning step {step}',
                        call=lambda model_name: self.reasoning_service.send(next_contents, model_name))
                except Exception as e:
                    self._handle_reasoning_failure(exception=e)
                    return
                if not function_calls:
                    # No further action requested: this is the model's final answer.
                    final_text = text
                    reached_final_answer = True
                    break
                expression, sentence = split_expression(text)
                has_looked = has_looked or any(call.name == 'get_camera_image' for call in function_calls)
                if sentence and not has_looked:
                    self._answer(text=sentence, expression=expression)
                    # the API wants the results of the calls in the transcript before the next request
                    self.reasoning_service.add_to_history(self._execute_function_calls(function_calls))
                    reached_final_answer = True
                    return
                self._express(expression)
                if self.verbose >= 1 and sentence:
                    print(f'(reasoning step {step}) {sentence}')
                next_contents = self._execute_function_calls(function_calls)
        finally:
            if not reached_final_answer:
                self.reasoning_service.truncate_history(history_start)

        if not reached_final_answer:
            if self.verbose >= 1:
                print(f'Reasoning stopped after reaching max_reasoning_steps ({self.max_reasoning_steps}).')
            # The robot has been moving for several steps and then stops with nothing to say, which
            # looks exactly like a crash from outside. Say that the attempt was given up on instead.
            self._play_notice('task_incomplete')

        expression, final_text = split_expression(final_text)
        if final_text is None:
            # the eyes are the whole answer (or there is none): no speech, no TTS request
            self._express(expression)
            if self.verbose >= 1 and reached_final_answer:
                print(f'Answered without speech, expression: {expression}')
        else:
            self._answer(text=final_text, expression=expression)

    def _answer(self, text: str, expression: str = None) -> None:
        """Have an answer spoken, with the expression the eyes show meanwhile. If it cannot be, it is printed and
        the eyes show the expression right away."""
        if self._tts_available():
            self.shared_variable_manager.add_to(queue_name='tts_requests',
                                                value={'text': text, 'expression': expression})
        else:
            self._express(expression)
            if self.verbose >= 1:
                print(text)
            if self.use_tts_service:
                # There is an answer and it cannot be spoken. Repeating why (subject to the guard's
                # own interval) is the only feedback the user gets, since with TTS in a cooldown
                # every question from here on is met with silence.
                self._play_notice(self.tts_guard.notice_while_blocked())

    def _log_call_duration(self, call_name: str, model_name: str, start: float, failed: bool = False) -> None:
        """
        Print how long one Gemini call took, with the wall-clock time so it lines up with the RDK X3's journal.
        The free tier's answer time varies from seconds to minutes, and without this line a slow answer
        looks the same as a robot that ignored the request.
        """
        if self.verbose >= 1:
            outcome = 'failed after' if failed else 'answered in'
            print(f'[{time.strftime("%H:%M:%S")}] {call_name}: {model_name} {outcome} '
                  f'{time.monotonic() - start:.1f} s')

    def _handle_reasoning_failure(self, exception) -> None:
        """
        Report a reasoning call that no model answered.

        A 429 is not a broken robot, it is a robot that has been asked too many questions too quickly,
        so the request is the only casualty: with every model over its limit the service pauses for a
        cooldown and comes back by itself (see RateLimitGuard), which _call_model has already announced.
        Any other error is a one-off, and pausing over it would take the robot out of service for a
        problem that may not happen again.
        """
        thread_health.report_exception(exception=exception,
                                       message='Error during reasoning. The request was dropped')
        if self.reasoning_guard.available():
            self._play_notice('reasoning_error')

    def _execute_function_calls(self, function_calls: list) -> list:
        """
        Execute the function calls of one model turn, in order, and build the Content(s) to feed back.

        The API wants exactly one function response per call of the turn, all in the user turn that
        follows it. Role 'user', not 'tool': the Gemini API rejects 'tool' with 400 INVALID_ARGUMENT
        ("Role 'tool' is not supported"), which made every request fail right after its first action.

        get_camera_image is served locally: the fresh arm-camera frame is returned to the model as an
        image, in a separate user Content after the function responses. Every other function is a robot
        actuator command dispatched to the RDK X3 over the command channel (fire-and-forget, no result
        comes back), so the model is simply told it was dispatched and is expected to observe the effect
        with a follow-up get_camera_image.
        """
        response_parts = []
        image_parts = []
        for function_call in function_calls:
            name = function_call.name
            args = dict(function_call.args) if function_call.args else {}

            if name == 'get_camera_image':
                image = self.get_camera_image()
                if image is not None:
                    response_parts.append(types.Part.from_function_response(name=name, response={'status': 'ok'}))
                    image_parts = [
                        types.Part.from_bytes(data=image, mime_type=self.reasoning_service.image_mime_type),
                        types.Part.from_text(text='This is the current view from the arm camera.'),
                    ]
                else:
                    response_parts.append(types.Part.from_function_response(
                        name=name,
                        response={'status': 'error', 'message': 'No fresh camera image available.'},
                    ))
                continue

            # Any other function is a robot actuator command handled on the RDK X3.
            self.shared_variable_manager.add_to(queue_name='functions_to_call', value=function_call)
            self._wait_for_action(args)
            response_parts.append(types.Part.from_function_response(name=name, response={'status': 'dispatched'}))

        contents = [types.Content(role='user', parts=response_parts)]
        if image_parts:
            contents.append(types.Content(role='user', parts=image_parts))
        return contents

    def _wait_for_action(self, args: dict) -> None:
        """Give a dispatched motion time to complete before the model observes its result."""
        settle = self.action_settle_time
        duration = args.get('duration')
        if isinstance(duration, (int, float)):
            settle += duration
        if settle > 0:
            time.sleep(settle)

    def _tts_available(self) -> bool:
        """
        Whether an answer should be sent to the TTS model right now.

        False either because TTS is switched off (in the config, or because its thread failed to start),
        or because the API returned 429 and the cooldown that followed is still running.
        """
        return self.use_tts_service and self.tts_guard.available()

    def run_tts_service(self) -> None:
        """
        Continuously processes TTS requests from the shared variable manager.
        It converts text prompts to audio using the Google AI Studio TTS service and handles the responses.

        A 429 does not disable TTS for the rest of the run: another speech model takes over, and with none left
        the service only goes quiet for a cooldown (see RateLimitGuard) and resumes afterwards. Requests popped
        while a cooldown is running are dropped rather than held: the reasoning loop has long moved on, and
        speaking an answer minutes after the question is worse than staying silent. Their text is still printed.
        """
        thread_health.register()
        while True:
            thread_health.beat()
            request = self.shared_variable_manager.pop_from(queue_name='tts_requests')
            if request is not None:
                if not self._tts_available():
                    # Enqueued before the cooldown started. The reasoning thread stops adding requests as
                    # soon as it sees the block (and is the one that announces it, since it knows a user
                    # is waiting), but whatever was already queued still arrives here.
                    self._express(request['expression'])
                    if self.verbose >= 1:
                        print(request['text'])
                    time.sleep(0.02)
                    continue
                if self.activity is not None:
                    self.activity.tts_started()
                try:
                    self._synthesize(**request)
                finally:
                    if self.activity is not None:
                        self.activity.tts_finished()
            else:
                # See run_reasoning_service: the idle pass is where a cooldown running out is noticed.
                self._play_notice(self.tts_guard.poll_recovery())
                time.sleep(0.2)
            time.sleep(0.02)

    def _synthesize(self, text: str, expression: str = None) -> None:
        """One speech synthesis request: the audio goes to audio_to_play with the expression the eyes show while
        it plays. A failure is reported, and the eyes show the expression all the same."""
        try:
            # Its "available again", if one is owed, is queued before the answer itself, so it is not heard
            # after the proof of it.
            audio_response = self._call_model(
                guard=self.tts_guard, call_name='TTS',
                call=lambda model_name: tts_service.text_to_speech(
                    text_input=text,
                    client=self.client,
                    model_name=model_name,
                    **self.tts_parameters,
                    verbose=self.verbose,
                ))
        except Exception as e:
            thread_health.report_exception(exception=e, message='Error in TTS service')
            audio_response = None
            self._express(expression)
            if self.verbose >= 1:
                print(text)
        if audio_response is not None:
            self.shared_variable_manager.add_to(queue_name='audio_to_play',
                                                value={'audio': audio_response, 'expression': expression})

    def start_services(self) -> None:
        """
        Starts the reasoning and TTS services in separate threads.
        """
        try:
            if self.verbose >= 2:
                print('Starting reasoning service thread...')
            # if there are no threads remaining with daemon=False, the main thread will exit
            reasoning_thread = threading.Thread(
                target=self.run_reasoning_service,
                name='reasoning_service',
                daemon=True,
            )
            reasoning_thread.start()
            self.shared_variable_manager.add_to(queue_name='running_components', value='reasoning_service')
            if self.verbose >= 1:
                print('Reasoning service thread started.')

        except Exception as e:
            utils.print_exception(exception=e, message='Error starting reasoning service thread')
            self.shared_variable_manager.remove_from(queue_name='running_components', value='reasoning_service')
            raise

        if self.use_tts_service:
            try:
                if self.verbose >= 2:
                    print('Starting TTS service thread...')
                # if there are no threads remaining with daemon=False, the main thread will exit
                tts_thread = threading.Thread(target=self.run_tts_service, name='tts_service', daemon=True)
                tts_thread.start()
                self.shared_variable_manager.add_to(queue_name='running_components', value='tts_service')
                if self.verbose >= 1:
                    print('TTS service thread started.')
            except Exception as e:
                utils.print_exception(exception=e, message='Error starting TTS service thread')
                # Unlike a 429 (which only pauses TTS), this one is permanent: there is no thread to
                # consume the queue, so nothing would ever be spoken. Clearing the configured intent is
                # the correct move here, and _tts_available() keeps returning False for the whole run.
                self.use_tts_service = False
                self.shared_variable_manager.remove_from(queue_name='running_components', value='tts_service')
                if self.verbose >= 1:
                    print('TTS service disabled due to an error. From now on, the responses will be printed.')

    def get_camera_image(self):
        """
        A fresh arm camera frame (younger than image_spoilage_time), or None if none arrived in time.

        The camera is opened on demand, so this asks for frames and waits up to camera_wait_timeout seconds
        for a fresh one (about 2 s when the camera was closed, nothing when it is already running).

        No frame returns None rather than raising, so _execute_function_calls can report it back to the model
        as a tool result and let it retry. That covers a camera that failed to open or stopped delivering, and
        an old frame left over from before the camera was closed: acting on it would mean acting on what the
        robot saw a while ago. (Raising here once killed the reasoning thread for the rest of the run: a
        TypeError on a None frame escaped the unguarded run_reasoning_service loop.)
        """
        frame = camera_demand.wait_for_fresh_frame(self.shared_variable_manager, max_age=self.image_spoilage_time,
                                                   timeout=self.camera_wait_timeout)
        if frame is None:
            warnings.warn(f'No fresh camera image within {self.camera_wait_timeout} s: the USB camera did not '
                          f'deliver a frame (it failed to open, or it is unplugged).')
            return None
        return frame['image']
