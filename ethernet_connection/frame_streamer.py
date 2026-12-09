import time
import socket

import args
import utils
import global_constants as gc
from robot_link import protocol
from robot_link import thread_health
from sensors.camera import camera_demand


# Formats (as stored in 'latest_camera_image'["format"]) that we can forward to the RDK X3 as-is.
_JPEG_FORMATS = ('.jpg', '.jpeg', 'jpg', 'jpeg')


class FrameStreamerClient:
    """
    Streams the arm camera (the USB camera attached to the Jetson, mounted at the end of the robot arm) to
    the RDK X3 over the wired link, so the RDK X3 can republish it as a ROS2 topic for the VR/mobile apps
    (Option B).

    It does NOT open the camera itself: it reuses the JPEG frames captured by UsbCamera and stored in the
    shared variable manager ('latest_camera_image'), so the single /dev/video device is never opened twice.
    The camera is only open while frames are wanted, so every request from the RDK X3 also asks for frames
    (camera_demand.request_frames): an app watching the stream keeps the camera open, and it closes again
    idle_close_time seconds after the app stops.

    Protocol (pull): the RDK X3 is the TCP server. It sends a 1-byte request for each frame it wants, but
    only while an app is subscribed to the topic. This client replies with a 4-byte big-endian length prefix
    followed by the JPEG bytes (a length of 0 means "no frame available yet", which is also the answer while
    the camera is starting, ~2 s, and for a left-over frame older than max_frame_age). So nothing is sent
    unless the RDK X3 asks, and when no app is watching this thread simply blocks idle on recv().

    This is a separate socket/port from the JSON command channel (EthernetClient), so the two never mix.
    """

    def __init__(self, shared_variable_manager, **kwargs):
        parameters = args.import_args(yaml_path=gc.CONFIG_FOLDER_PATH + 'frame_streamer.yaml', **kwargs)
        self.shared_variable_manager = shared_variable_manager
        self.host = parameters['host']
        self.port = parameters['port']
        self.retry_interval = parameters['retry_interval']
        self.max_frame_age = parameters['max_frame_age']
        self.verbose = parameters['verbose']
        self.socket = None

    def connect(self) -> None:
        connection_established = False
        refusal_reported = False
        if self.verbose >= 2:
            print('Starting frame streamer client...')
        while not connection_established:
            thread_health.beat()
            try:
                self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.socket.connect((self.host, self.port))
                if self.verbose >= 1:
                    print(f'\tFrame streamer connected to {self.host}:{self.port}')
                connection_established = True
            except socket.error as e:
                self.socket.close()
                self.socket = None
                refusal_reported = self._report_connect_failure(exception=e, refusal_reported=refusal_reported)
                time.sleep(self.retry_interval)

    def _report_connect_failure(self, exception: Exception, refusal_reported: bool) -> bool:
        """
        Report a failed connection attempt and return whether a refusal has now been reported.

        A refused connection is the normal state, not an error: the RDK X3 only listens on this port while
        its ROS2/VR connection is switched on (the relay node is part of that launch), which is off at every
        start. Printing a traceback for it every retry_interval buried the rest of the log, so a refusal is
        reported once, in one line, and then retried quietly. Anything else (no route, timeout, ...) still
        gets the full report every time, since that points at the link itself.
        """
        if isinstance(exception, ConnectionRefusedError):
            if not refusal_reported and self.verbose >= 1:
                print(f'\tFrame streamer: {self.host}:{self.port} not listening (ROS2/VR connection off on the '
                      f'RDK X3?). Retrying every {self.retry_interval} s without further messages.')
            return True
        utils.print_exception(exception=exception, message='Error connecting frame streamer')
        if self.verbose >= 1:
            print(f'\tConnection failed. Retrying in {self.retry_interval} seconds...')
        return refusal_reported

    def _get_latest_jpeg(self) -> bytes:
        """
        Ask for camera frames (each request from the RDK X3 keeps the camera open) and return the latest JPEG,
        or b'' ("no frame yet") while the camera is starting or only an old left-over frame exists.
        """
        camera_demand.request_frames(self.shared_variable_manager)
        frame_dict = camera_demand.get_fresh_frame(self.shared_variable_manager, max_age=self.max_frame_age)
        if frame_dict is None:
            return b''
        image_format = frame_dict.get('format')
        if image_format not in _JPEG_FORMATS:
            if self.verbose >= 1:
                print(f'Frame streamer: camera format "{image_format}" is not JPEG, skipping frame. '
                      f'Set image_format to ".jpg" in usb_camera.yaml.')
            return b''
        return frame_dict.get('image', b'')

    def _serve(self) -> None:
        """Respond to frame requests until the connection drops."""
        while self.socket:
            thread_health.beat()
            try:
                request = self.socket.recv(1)
                if not request:
                    # the RDK X3 closed the connection
                    self.close()
                    return
                jpeg_bytes = self._get_latest_jpeg()
                protocol.send_message(self.socket, jpeg_bytes)
                if self.verbose >= 3:
                    print(f'Frame streamer sent {len(jpeg_bytes)} bytes')
            except Exception as e:
                utils.print_exception(exception=e, message='Error in frame streamer "_serve"')
                self.close()
                return

    def close(self) -> None:
        if self.socket:
            try:
                self.socket.close()
            except Exception:
                pass
            if self.verbose >= 1:
                print(f'Frame streamer connection to {self.host}:{self.port} closed.')
            self.socket = None

    def run_forever(self) -> None:
        """Connect, serve frames until the link drops, then reconnect. Self-healing."""
        # in the thread health with no silence thresholds: it blocks waiting for the RDK X3 to listen (only while
        # ROS2/VR is on) and, connected, for its requests (only while an app watches the camera)
        thread_health.register()
        while True:
            self.connect()
            self.shared_variable_manager.add_to(queue_name='running_components', value='frame_streamer')
            try:
                self._serve()
            finally:
                self.shared_variable_manager.remove_from(queue_name='running_components', value='frame_streamer')
                self.close()
            time.sleep(self.retry_interval)
