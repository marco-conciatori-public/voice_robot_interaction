"""
Arm camera frames for the touch panel's HUD, on the Jetson itself (robot_link.panel.JETSON_FRAME_PORT on
JETSON_FRAME_HOST; the panel runs on this machine too).

The panel cannot open the camera itself: this program owns it (UsbCamera). So a client that connects here gets
every new frame as a JPEG (robot_link.protocol.send_message framing, no JSON), for as long as it stays connected,
and the camera is kept open meanwhile (camera_demand.request_frames). After the client leaves, the camera closes
again after its idle time (usb_camera.yaml), as for the other users of the camera.

While the robot is drafting cards the camera is the drafting's, and the frames are its instead
(card_drafting/draft_service.py): the camera live while it guides the parking, a few frames a second, then a
still of the mat seen from above after the focus is set and after every look.

A client may ask for a focus sweep (robot_link.panel.FRAME_CMD_FOCUS_SWEEP, the Wi-Fi page's QR code screen): the
camera then steps its focus for as long as that client stays connected (sensors/camera/focus_sweep.py).
"""

import time
import select
import socket
import threading

from robot_link import panel
from robot_link import protocol
from robot_link import thread_health
from robot_link.common import print_exception
from sensors.camera import camera_demand

POLL_INTERVAL = 0.03  # seconds between two looks for a new frame
MAX_FRAME_AGE = 1.0  # seconds: an older frame is a left-over from before the camera was closed, not sent
# the camera opens in ~2 s; frames are asked for again well within its idle time
REQUEST_INTERVAL = 1.0


class PanelFrameServer:
    def __init__(self, shared_variable_manager, host: str, port: int, retry_interval: float = 5.0,
                 draft_frames=None, verbose: int = 0):
        """draft_frames: the card drafting (DraftService: active, frame()), whose frames replace the camera's."""
        self.shared_variable_manager = shared_variable_manager
        self.draft_frames = draft_frames
        self.host = host
        self.port = port
        self.retry_interval = retry_interval
        self.verbose = verbose
        self._socket = None

    def start(self) -> None:
        threading.Thread(target=self._accept_loop, name='panel_frame_server', daemon=True).start()

    def bound_port(self):
        server_socket = self._socket
        return server_socket.getsockname()[1] if server_socket is not None else None

    def _listen(self) -> None:
        while True:
            server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                server_socket.bind((self.host, self.port))
                server_socket.listen()
                self._socket = server_socket
                if self.verbose >= 1:
                    print(f'Panel frame server listening on {self.host}:{self.port}')
                return
            except OSError as e:
                server_socket.close()
                thread_health.record_exception(exception=e, message=f'Could not bind {self.host}:{self.port}')
                time.sleep(self.retry_interval)

    def _accept_loop(self) -> None:
        thread_health.register()
        try:
            self._listen()
            while True:
                connection, address = self._socket.accept()
                thread_health.beat()
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if self.verbose >= 1:
                    print(f'Panel frame server: client connected from {address}')
                threading.Thread(target=self._send_loop, args=(connection,), name='panel_frame_sender',
                                 daemon=True).start()
        except Exception as e:
            thread_health.report_exception(exception=e, message='Panel frame server error')

    def _read_commands(self, connection) -> bool:
        """What the client sent since the last look: True once it asked for a focus sweep. Raises ConnectionError
        when it closed the connection."""
        sweep = False
        while select.select([connection], [], [], 0)[0]:
            try:
                command = protocol.recv_command(connection)
            except ValueError:  # not JSON: left alone
                continue
            if command is None:
                raise ConnectionResetError('the client closed the connection')
            if command['name'] == panel.FRAME_CMD_FOCUS_SWEEP:
                sweep = True
            elif self.verbose >= 1:
                print(f'Panel frame server: unknown command "{command["name"]}"')
        return sweep

    def _send_loop(self, connection) -> None:
        last_sent = None
        last_request = 0.0
        format_reported = False
        sweep, last_sweep_request = False, 0.0
        try:
            while True:
                now = time.monotonic()
                if self._read_commands(connection):
                    sweep, last_sweep_request = True, 0.0
                if sweep and now - last_sweep_request >= REQUEST_INTERVAL:
                    camera_demand.request_focus_sweep(self.shared_variable_manager)
                    last_sweep_request = now
                if self.draft_frames is not None and self.draft_frames.active:
                    # stills, however old: no camera to ask for
                    frame = self.draft_frames.frame()
                else:
                    if now - last_request >= REQUEST_INTERVAL:
                        camera_demand.request_frames(self.shared_variable_manager)
                        last_request = now
                    frame = camera_demand.get_fresh_frame(self.shared_variable_manager, max_age=MAX_FRAME_AGE)
                if frame is not None and frame['timestamp'] != last_sent:
                    if frame.get('format') == '.jpg':
                        protocol.send_message(connection, frame['image'])
                        last_sent = frame['timestamp']
                    elif not format_reported:
                        # usb_camera.yaml image_format must stay .jpg: the panel only decodes JPEG
                        print(f'Panel frame server: frames are "{frame.get("format")}", not .jpg: none sent')
                        format_reported = True
                time.sleep(POLL_INTERVAL)
        except OSError as e:
            if self.verbose >= 2:
                print(f'Panel frame server: client gone ({type(e).__name__}: {e})')
        except Exception as e:
            print_exception(exception=e, message='Panel frame server: sending failed')
        finally:
            try:
                connection.close()
            except OSError:
                pass
