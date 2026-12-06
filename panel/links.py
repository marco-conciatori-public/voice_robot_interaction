"""
Network links of the touch panel to the two servers on the RDK X3 (layout of every message: robot_link/panel.py):
  - the main app's panel endpoint: robot status, robot commands (STOP included);
  - the supervisor: system status, recovery actions.

A Link reconnects forever on its own thread. It keeps the latest status message and when it arrived, and queues
the command results; any other message goes to its on_message callback, if it has one (on the link thread).
main_thread.py uses a Link too, to hear the supervisor's MSG_POWER_OFF. The UI never reads a status without asking how fresh it is (state()): a link that is down or
silent shows "unknown", never stale values.
"""

import time
import queue
import socket
import threading

from robot_link import panel
from robot_link import protocol

STATE_OK = 'ok'        # connected, status arriving
STATE_STALE = 'stale'  # connected, but no status for longer than the heartbeat timeout (server hung)
STATE_DOWN = 'down'    # not connected

# dead-peer detection, as on the server side
_KEEPALIVE_OPTIONS = (('TCP_KEEPIDLE', 5), ('TCP_KEEPINTVL', 2), ('TCP_KEEPCNT', 3), ('TCP_USER_TIMEOUT', 10000))


def _configure_socket(connection) -> None:
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for option, value in _KEEPALIVE_OPTIONS:
        if hasattr(socket, option):
            try:
                connection.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
            except OSError:
                pass
    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class Link:
    def __init__(self, name: str, host: str, port: int, status_message: str, heartbeat_timeout: float,
                 retry_interval: float = 1.0, connect_timeout: float = 2.0, verbose: int = 0,
                 on_message: dict = None):
        self.name = name
        self.host = host
        self.port = port
        self.status_message = status_message
        self.heartbeat_timeout = heartbeat_timeout
        self.retry_interval = retry_interval
        self.connect_timeout = connect_timeout
        self.verbose = verbose
        self.on_message = dict(on_message or {})  # message name -> callable(args), run on the link thread

        self._socket = None
        self._send_lock = threading.Lock()
        self._status = None
        self._status_time = None  # time.monotonic() of the last status
        self._results = queue.Queue()
        self._next_id = 1
        self._thread = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f'panel_link_{self.name}', daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ reading (UI thread)

    def state(self) -> str:
        if self._socket is None:
            return STATE_DOWN
        if self._status_time is None or time.monotonic() - self._status_time > self.heartbeat_timeout:
            return STATE_STALE
        return STATE_OK

    def status(self):
        """The latest status, or None unless the link is ok (connected and fresh)."""
        return self._status if self.state() == STATE_OK else None

    def pop_results(self) -> list:
        results = []
        while True:
            try:
                results.append(self._results.get_nowait())
            except queue.Empty:
                return results

    def send(self, name: str, args: dict = None):
        """Send a command. Returns its id, or None if the link is down (nothing was sent)."""
        connection = self._socket
        if connection is None:
            return None
        with self._send_lock:
            command_id = self._next_id
            self._next_id += 1
            command_args = dict(args or {})
            command_args['id'] = command_id
            try:
                protocol.send_command(connection, name, command_args)
            except OSError as e:
                if self.verbose >= 1:
                    print(f'Panel link {self.name}: send failed ({e})')
                self._close(connection)
                return None
        return command_id

    # ------------------------------------------------------------------ connection thread

    def _close(self, connection) -> None:
        if self._socket is connection:
            self._socket = None
        try:
            connection.close()
        except OSError:
            pass

    def _run(self) -> None:
        while True:
            connection = None
            try:
                connection = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
                connection.settimeout(None)
                _configure_socket(connection)
                self._status_time = None
                self._socket = connection
                if self.verbose >= 1:
                    print(f'Panel link {self.name}: connected to {self.host}:{self.port}')
                while True:
                    message = protocol.recv_command(connection)
                    if message is None:
                        break
                    if message['name'] == self.status_message:
                        self._status = message['args']
                        self._status_time = time.monotonic()
                    elif message['name'] == panel.MSG_COMMAND_RESULT:
                        self._results.put(message['args'])
                    elif message['name'] in self.on_message:
                        self.on_message[message['name']](message['args'])
            except (OSError, ValueError) as e:
                # ValueError: a malformed JSON message; drop the connection and start clean
                if self.verbose >= 2:
                    print(f'Panel link {self.name}: {type(e).__name__}: {e}')
            if connection is not None:
                was_connected = self._socket is connection
                self._close(connection)
                if was_connected and self.verbose >= 1:
                    print(f'Panel link {self.name}: disconnected')
            time.sleep(self.retry_interval)
