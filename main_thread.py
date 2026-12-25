import time
import threading
import subprocess

import args
import global_constants as gc
from robot_link import panel
from robot_link import drafting
from robot_link import endpoints
from robot_link import thread_health
from robot_link.status_link import Link, StatusServer
from voice_activity import VoiceActivity
from sensors.camera.usb_camera import UsbCamera
from hardware_interaction import HardwareInteraction
from thread_shared_variables import SharedVariableManager
from card_drafting.draft_service import DraftService
from ethernet_connection.speaker_client import SpeakerClient
from ethernet_connection.ethernet_client import EthernetClient
from ethernet_connection.frame_streamer import FrameStreamerClient
from ethernet_connection.panel_frame_server import PanelFrameServer
# The Google voice interaction components (service_interface, MicrophoneListener) are imported lazily inside
# main_thread(), only when enable_voice_interaction is True, so their dependencies (google genai, pyaudio,
# sounddevice) are not required when the feature is disabled.


def main_thread(**kwargs):
    """
    Main thread function that initializes the Google AI Studio service interface and the microphone listener.
    It continuously checks for function calls and audio responses, processing them as they come in.
    """
    parameters = args.import_args(yaml_path=gc.CONFIG_FOLDER_PATH + 'main_thread.yaml', **kwargs)
    verbose = parameters['verbose']
    enable_voice_interaction = parameters['enable_voice_interaction']

    # Every long-lived thread reports to the thread health registry (robot_link.thread_health); the touch panel's
    # Threads page shows it, read from the status server below. This thread is one of them, under its own name.
    threading.current_thread().name = 'main_loop'
    thread_health.configure(yaml_path=gc.CONFIG_FOLDER_PATH + 'thread_health.yaml')
    thread_health.register()
    thread_health.start_monitor()

    # Initialize the shared variable manager
    shared_variable_manager = SharedVariableManager(verbose=verbose)

    # The touch panel runs on this machine too. Its status (thread health, and the voice state for its face:
    # listening, thinking, speaking, see voice_activity.py) starts first, so the panel shows the threads even if
    # what follows fails; the arm camera frames are for its HUD.
    voice_activity = VoiceActivity(enabled=enable_voice_interaction, speaker_sample_rate=endpoints.SPEAKER_SAMPLE_RATE,
                                   shared_variable_manager=shared_variable_manager,
                                   expression_time=parameters['expression_time'])
    # The arm camera, built here because the card drafting reserves it (its thread starts further down). The
    # drafting runs in the RDK X3's drafting sub-mode, told over the command channel; the panel shows it through
    # the status and the frames below.
    usb_camera = UsbCamera(shared_variable_manager=shared_variable_manager, verbose=verbose)
    # It says its picks the way the voice says its answers, through the audio_to_play queue that the loop at the end
    # sends to the RDK X3's speaker, so the two never talk over each other on the one connection.
    draft_service = DraftService(
        usb_camera=usb_camera,
        play_audio=lambda pcm: shared_variable_manager.add_to(queue_name='audio_to_play', value={'audio': pcm}),
    )
    draft_service.start()
    start_panel_status_server(voice_activity=voice_activity, draft_service=draft_service, verbose=verbose)
    PanelFrameServer(shared_variable_manager=shared_variable_manager, host=endpoints.JETSON_FRAME_HOST,
                     port=endpoints.JETSON_FRAME_PORT, draft_frames=draft_service, verbose=min(verbose, 1)).start()

    # Initialize the hardware interaction interface
    hardware_interaction = HardwareInteraction(shared_variable_manager=shared_variable_manager, verbose=verbose)

    # Handlers for commands the RDK X3 can invoke on the Jetson over the bidirectional channel
    # (name -> callable, robot_link/drafting.py). They run on the channel's receiver thread, so they only queue.
    command_handlers = {
        drafting.CMD_SET_DRAFT_MODE: draft_service.set_draft_mode,
        drafting.CMD_DRAFT_LOOK: draft_service.draft_look,
        drafting.CMD_DRAFT_NEW: draft_service.new_draft,
        drafting.CMD_DRAFT_UNDO: draft_service.undo,
        drafting.CMD_DRAFT_PLAYERS: draft_service.change_players,
    }

    # The Google voice interaction (microphone -> Google AI reasoning -> TTS -> speaker playback) is gated behind
    # a single switch. The microphone and speakers now live on the RDK X3 main board, reached over the wired
    # link (mic stream in, TTS playback out). The Google API this feature uses has changed and needs reworking,
    # so it is disabled for now (see main_thread.yaml). The speaker is used either way: the card drafting says its
    # picks with it.
    speaker_client = SpeakerClient(verbose=verbose)
    if enable_voice_interaction:
        from google_ai_studio import service_interface
        from sensors.microphone.microphone_listener import MicrophoneListener

        # Initialize the microphone listener (receives the RDK X3 microphone stream over the wired link). Built
        # before the service, which needs its status LED to report when each request is done.
        microphone_listener = MicrophoneListener(
            shared_variable_manager=shared_variable_manager,
            hardware_interaction=hardware_interaction,
            verbose=verbose,
        )

        # the LED's state is the voice state the panel's face shows; the microphone level goes there too
        voice_activity.status_led = microphone_listener.status_led
        microphone_listener.activity = voice_activity

        # Initialize the Google AI Studio service interface
        google_ai_studio_service = service_interface.GoogleAIStudioService(
            shared_variable_manager=shared_variable_manager,
            status_led=microphone_listener.status_led,
            activity=voice_activity,
            verbose=verbose,
        )
        google_ai_studio_service.start_services()

        microphone_listener.start_listening()
    elif verbose >= 1:
        print('Google voice interaction disabled (enable_voice_interaction=False).')

    if parameters['power_off_with_rdk_x3']:
        start_power_off_listener(command=parameters['power_off_command'], verbose=verbose)

    ethernet_client_kwargs = {
        'shared_variable_manager': shared_variable_manager,
        'command_handlers': command_handlers,
        'verbose': verbose,
    }
    # Initialize and start Ethernet client
    ethernet_client_thread = threading.Thread(
        target=keep_restarting_ethernet_client,
        name='ethernet_client',
        kwargs=ethernet_client_kwargs,
    )
    ethernet_client_thread.start()

    usb_camera_thread = threading.Thread(
        target=usb_camera.ready_latest_image,
        name='usb_camera',
        daemon=True,
    )
    usb_camera_thread.start()

    # Streams the arm camera frames to the RDK X3 on demand, so they can be shown in the VR/mobile apps.
    # It reuses the frames already captured above (latest_camera_image), it does not open the camera again.
    frame_streamer = FrameStreamerClient(shared_variable_manager=shared_variable_manager, verbose=verbose)
    frame_streamer_thread = threading.Thread(
        target=frame_streamer.run_forever,
        name='frame_streamer',
        daemon=True,
    )
    frame_streamer_thread.start()

    counter = 0
    setup_complete = False
    while counter < 5:
        if (shared_variable_manager.length(queue_name='running_components') ==
                shared_variable_manager.get_variable(variable_name='expected_component_number')):
            setup_complete = True
            break
        time.sleep(2)
        counter += 1

    if setup_complete:
        print('System ready, all components running.')
        # beep to indicate the system is ready
        hardware_interaction.set_beep(duration=0.2)
    else:
        print('System setup failed.')
        hardware_interaction.set_beep(duration=0.2)
        time.sleep(0.05)
        hardware_interaction.set_beep(duration=0.2)
        time.sleep(0.05)
        hardware_interaction.set_beep(duration=0.2)
        print(f'Expected {shared_variable_manager.get_variable(variable_name="expected_component_number")} components,'
              f' but only found {shared_variable_manager.length(queue_name="running_components")}.')
        temp_running_components = shared_variable_manager.get_copy(queue_name='running_components')
        temp_already_counted_components = shared_variable_manager.get_copy(queue_name='already_counted_components')
        for component in temp_already_counted_components:
            if component not in temp_running_components:
                print(f'\tComponent {component} missing from running_components.')
        # exit()

    while True:
        thread_health.beat()
        # the voice's answers and the drafting's picks: the PCM in 'audio' and, for an answer, the 'expression' the
        # eyes show while it plays
        audio_to_play = shared_variable_manager.pop_from(queue_name='audio_to_play')
        if audio_to_play is not None:
            if verbose >= 2:
                print(f'Audio response received.')
            # The speakers are on the RDK X3 (via the ReSpeaker); send the PCM there to be played.
            speaker_client.send_audio(audio_to_play['audio'])
            voice_activity.speech_sent(audio_to_play['audio'], expression=audio_to_play.get('expression'))
        else:
            time.sleep(0.2)
        time.sleep(0.05)


def start_power_off_listener(command: list, verbose: int = 0) -> Link:
    """
    Powers the Jetson off when the RDK X3 shuts the robot down (Shut down on the touch panel, or the two buttons on
    the robot's body held together): the RDK X3 supervisor announces it (robot_link.panel.MSG_POWER_OFF) to every
    client right before powering itself off. The supervisor is a separate service on the RDK X3, so this works
    with the RDK X3 main app down as well. The link reconnects on its own; its status messages are not used.
    """
    def power_off(message_args: dict) -> None:
        print(f'The RDK X3 is shutting the robot down (asked by: {message_args.get("reason")}): '
              f'powering the Jetson off')
        try:
            subprocess.Popen(command)
        except Exception as e:
            thread_health.report_exception(exception=e, message='Jetson power off failed')

    link = Link('power_off', endpoints.ROBOT_HOST, endpoints.SUPERVISOR_PORT, panel.MSG_SYSTEM_STATUS,
                panel.SUPERVISOR_HEARTBEAT_TIMEOUT, retry_interval=5.0,
                # its connection errors every retry while the RDK X3 is down are not worth printing
                verbose=min(verbose, 1), on_message={panel.MSG_POWER_OFF: power_off})
    link.start()
    return link


def start_panel_status_server(voice_activity: VoiceActivity, draft_service: DraftService = None,
                              verbose: int = 0) -> StatusServer:
    """
    The thread health of this program, for the touch panel's Threads page (robot_link.panel.MSG_JETSON_APP_STATUS),
    the voice state, for its face, and the card drafting, for its drafting screen, on the Jetson itself: the panel
    runs here too. Its heartbeat also tells the panel that this program is running.
    """
    start_time = time.time()

    def build_status(seq: int) -> dict:
        threads = thread_health.snapshot()
        summary = {}
        for row in threads:
            summary[row['state']] = summary.get(row['state'], 0) + 1
        return {'seq': seq, 'time': time.time(), 'uptime': round(time.time() - start_time, 1),
                'threads': threads, 'threads_summary': summary, 'voice': voice_activity.snapshot(),
                'draft': draft_service.snapshot() if draft_service is not None else None}

    server = StatusServer('panel_status_server', endpoints.JETSON_APP_HOST, endpoints.JETSON_APP_PORT,
                          panel.MSG_JETSON_APP_STATUS, build_status, panel.JETSON_APP_STATUS_INTERVAL,
                          verbose=min(verbose, 1))
    server.start()
    return server


def keep_restarting_ethernet_client(shared_variable_manager: SharedVariableManager,
                                    command_handlers: dict = None,
                                    verbose: int = 0):
    """
    Keeps the Ethernet client connected forever. EthernetClient.start() blocks for the whole connection and
    returns when the link drops (e.g. the RDK X3 main app restarts), so this simply starts a new one each time.
    It used to stop retrying after the first normal disconnection, leaving the command channel down (voice
    function calls failed) until the Jetson app was restarted.
    """
    thread_health.register()
    while True:
        thread_health.beat()
        try:
            ethernet_client = EthernetClient(
                shared_variable_manager=shared_variable_manager,
                command_handlers=command_handlers,
                verbose=verbose,
            )
            ethernet_client.start()
        except Exception as e:
            thread_health.report_exception(exception=e, message='Ethernet client failed')
        if verbose >= 1:
            print('Ethernet client disconnected. Reconnecting in 5 seconds...')
        time.sleep(5)


if __name__ == '__main__':
    main_thread()
