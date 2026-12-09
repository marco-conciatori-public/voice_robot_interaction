import io
import wave
import time
import threading

import args
import utils
import global_constants as gc
from robot_link import thread_health
from voice_status_led import VoiceStatusLed
from ethernet_connection.mic_stream_client import MicStreamClient


class MicrophoneListener:
    def __init__(self, shared_variable_manager, hardware_interaction, **kwargs):
        """
        Listens to the microphone, which now physically lives on the RDK X3 main board. Instead of opening a
        local audio device, it receives the already processed audio (AEC + beamforming + noise suppression)
        plus the hardware VAD flag from the RDK X3 over the wired link (see MicStreamClient and, on the RDK X3,
        audio_bridge_server.py). The recording state machine (start on voice, stop after a silence gap, discard
        too-short clips) is unchanged; only the audio source changed.

        :param shared_variable_manager: instance of SharedVariableManager to manage shared variables.
        :param hardware_interaction: used to drive the status RGB LED (see self.status_led).
        """
        self.shared_variable_manager = shared_variable_manager
        self.hardware_interaction = hardware_interaction
        parameters = args.import_args(yaml_path=gc.CONFIG_FOLDER_PATH + 'microphone_listener.yaml', **kwargs)
        self.verbose = parameters['verbose']

        # Audio source: the microphone stream served by the RDK X3 over the wired link.
        self.mic_client = MicStreamClient(verbose=self.verbose)

        self.current_recording = None
        self.recording = False
        self.start_recording_timestamp = None
        # push-to-talk: the recording window is the button hold, so there is no voice-activity detection.
        # Recordings shorter than this (seconds) are dropped as accidental taps.
        self.min_recording_duration = parameters['min_recording_duration']
        # Safety cap (seconds): a clip is force-finalized if a button release is ever missed (stuck button
        # or a dropped connection mid-hold), so recording cannot run forever.
        self.max_recording_duration = parameters['max_recording_duration']
        # set True after the safety cap fires, so we do not re-record until the button is actually released
        self._awaiting_release = False
        # describes the received PCM (must match the RDK X3 mic stream), used to package the in-memory WAV
        self.stream_params = parameters['stream_params']
        self.save_file = parameters['save_file']
        # green while recording, red until the reasoning service is done with the request, then off. Passed
        # on to GoogleAIStudioService by main_thread, which reports there when a request is finished.
        self.status_led = VoiceStatusLed(set_rgb=self.hardware_interaction.rgb_led,
                                         intensity=parameters['led_intensity'])
        # voice_activity.VoiceActivity, told how loud the microphone is (the touch panel's face); set by main_thread
        self.activity = None

    def listen(self):
        """
        Reads frames (audio chunk + push-to-talk 'held' flag) from the RDK X3 microphone stream. The
        recording window is defined entirely by the button, so there is no voice-activity detection:
            - while the button is held (flag set), accumulate the received audio;
            - when it is released (flag clears), finalize the whole clip and hand it to the reasoning service.
        A max-hold cap force-closes a clip if a release is ever missed, and clips shorter than
        min_recording_duration are dropped as accidental taps.
        """
        if self.verbose >= 2:
            print('Starting to listen to the microphone stream from the RDK X3...')

        # in the thread health with no silence thresholds: read_frame blocks while the RDK X3 is unreachable
        thread_health.register()
        while True:
            is_voice, pcm_bytes = self.mic_client.read_frame()
            thread_health.beat()
            if is_voice:  # button held
                if self._awaiting_release:
                    # the safety cap already finalized this hold; wait for the release before recording again
                    continue
                if not self.recording:
                    # turns the LED green once per hold. It used to be set again for every frame: many I2C
                    # writes per second, and when the LED board stops answering each write can block, so this
                    # loop fell behind the mic stream and handled the audio minutes late, in bursts.
                    self.start_recording()
                if pcm_bytes:
                    self.current_recording.append(pcm_bytes)
                    if self.activity is not None:
                        self.activity.mic_audio(pcm_bytes)
                if self._recorded_seconds() >= self.max_recording_duration:
                    if self.verbose >= 1:
                        print(f'Max recording duration ({self.max_recording_duration}s) reached, finalizing.')
                    self.stop_recording(save_file=self.save_file)
                    self._awaiting_release = True
            else:  # button released (or idle between sessions)
                self._awaiting_release = False
                if self.recording:
                    self.stop_recording(save_file=self.save_file)

    def _recorded_seconds(self) -> float:
        """
        Length of the audio recorded so far, computed from the received PCM, not from the clock: if this loop
        falls behind the stream, a burst of backlogged frames would otherwise make a long hold look like an
        accidental tap (and get it dropped).
        """
        if not self.current_recording:
            return 0.0
        bytes_per_second = (self.stream_params['sample_rate'] * self.stream_params['width']
                            * self.stream_params['channels'])
        return sum(len(chunk) for chunk in self.current_recording) / bytes_per_second

    def start_recording(self):
        """
        Starts a new recording.
        """
        self.status_led.recording_started()
        self.current_recording = []
        self.recording = True
        self.start_recording_timestamp = time.time()
        if self.verbose >= 3:
            print('Button held, starting recording...')

    def stop_recording(self, save_file: bool = False):
        """
        Finalizes the current recording (the button was released or the safety cap fired) and, if it holds
        enough audio, hands the whole clip to the reasoning service. Clips shorter than min_recording_duration
        or with no audio are dropped (accidental taps / empty holds).
        """
        self.recording = False
        recording_duration = self._recorded_seconds()
        if self.verbose >= 3:
            print('Button released, stop recording...')

        if self.current_recording and recording_duration >= self.min_recording_duration:
            if save_file:
                utils.save_wave_file(
                    file_path=f'{gc.OUTPUT_FOLDER_PATH}recording_{int(time.time())}.wav',
                    byte_data=b''.join(self.current_recording),
                    channels=self.stream_params['channels'],
                    rate=self.stream_params['sample_rate'],
                    sample_width=self.stream_params['width'],
                    verbose=self.verbose,
                )

            # format the audio data into a WAV file in memory
            output_buffer = io.BytesIO()
            with wave.open(f=output_buffer, mode='wb') as wf:
                wf.setnchannels(self.stream_params['channels'])
                wf.setsampwidth(self.stream_params['width'])  # 2 bytes for 16-bit audio
                wf.setframerate(self.stream_params['sample_rate'])
                wf.writeframes(b''.join(self.current_recording))
            # Get the bytes from the buffer
            wav_bytes_in_memory = output_buffer.getvalue()
            # before queueing it: a request refused straight away (rate-limit cooldown) could otherwise be done,
            # and switch the LED off, before it was counted, leaving the LED red for good.
            self.status_led.recording_finished(accepted=True)
            self.shared_variable_manager.add_to(
                queue_name='reasoning_requests',
                value={'audio_bytes': wav_bytes_in_memory},
            )
            if self.verbose >= 3:
                print('Recording accepted.')
        else:
            self.status_led.recording_finished(accepted=False)
            if self.verbose >= 3:
                print(f'Recording dropped ({recording_duration:.2f}s, '
                      f'{len(self.current_recording) if self.current_recording else 0} chunks).')

    # this method invokes the listen method in a separate thread
    def start_listening(self):
        """
        Starts the microphone listener in a separate thread.
        """
        try:
            listener_thread = threading.Thread(target=self.listen, name='microphone_listener')
            listener_thread.start()
            self.shared_variable_manager.add_to(queue_name='running_components', value='microphone_listener')
            if self.verbose >= 1:
                print('Microphone listener started.')
        except Exception as e:
            self.shared_variable_manager.remove_from(queue_name='running_components', value='microphone_listener')
            utils.print_exception(exception=e, message='Error starting microphone listener thread')
            raise

    def __del__(self):
        """
        Closes the microphone stream and releases resources.
        """
        self.shared_variable_manager.remove_from(queue_name='running_components', value='microphone_listener')
        if self.mic_client is not None:
            self.mic_client.close()
        if self.verbose >= 1:
            print('Microphone listener closed.')
