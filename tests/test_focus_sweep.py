"""
Tests for the arm camera's focus sweep, for the panel's QR code screen (sensors/camera/focus_sweep.py), the request
behind it (camera_demand), the frame server that asks for it and the panel's frame client that asks the server.

Wrong, it fails without a sound: the lens never moves and the QR code stays blurred (what this replaced), or it
never stops, or the focus is left wherever the sweep happened to be and the HUD and the voice look through it.
"""

import time
import socket
import threading

from robot_link import panel
from robot_link import protocol
from thread_shared_variables import SharedVariableManager
from sensors.camera import camera_demand
from sensors.camera.focus_sweep import FocusSweep
from ethernet_connection.panel_frame_server import PanelFrameServer


class FakeCamera:
    def __init__(self, state=(False, 245)):
        self.state = state
        self.focus_set = []
        self.restored = []

    def focus_state(self):
        return self.state

    def set_focus(self, value):
        self.focus_set.append(value)

    def set_focus_state(self, state):
        self.restored.append(state)


def test_steps_through_the_values_and_round_again():
    camera, sweep = FakeCamera(), FocusSweep([100, 400, 700], step_seconds=1.0)
    sweep.update(True, 0.0, camera)
    assert sweep.active and camera.focus_set == [100]
    sweep.update(True, 0.5, camera)  # held for its step
    assert camera.focus_set == [100]
    for now in (1.0, 2.0, 3.0, 4.0):
        sweep.update(True, now, camera)
    assert camera.focus_set == [100, 400, 700, 100, 400]


def test_stops_when_no_longer_wanted_and_puts_the_focus_back():
    camera, sweep = FakeCamera(state=(True, 240)), FocusSweep([100, 400], step_seconds=1.0)
    sweep.update(True, 0.0, camera)
    sweep.update(True, 1.0, camera)
    sweep.update(False, 1.5, camera)
    assert not sweep.active and camera.restored == [(True, 240)]
    sweep.update(False, 2.0, camera)  # once
    assert camera.restored == [(True, 240)]
    # wanted again: it starts over, from the focus it finds then
    camera.state = (False, 300)
    sweep.update(True, 3.0, camera)
    assert camera.focus_set == [100, 400, 100]
    sweep.stop(camera)
    assert camera.restored == [(True, 240), (False, 300)]


def test_a_focus_the_camera_cannot_tell_is_not_put_back():
    camera, sweep = FakeCamera(state=None), FocusSweep([100], step_seconds=1.0)
    sweep.update(True, 0.0, camera)
    sweep.stop(camera)
    assert camera.focus_set == [100] and camera.restored == []


def test_no_values_no_sweep():
    camera, sweep = FakeCamera(), FocusSweep([], step_seconds=1.0)
    sweep.update(True, 0.0, camera)
    assert not sweep.active and camera.focus_set == []


def test_wanted_only_while_asked_for():
    shared = SharedVariableManager()
    assert not camera_demand.focus_sweep_wanted(shared)
    camera_demand.request_focus_sweep(shared)
    assert camera_demand.focus_sweep_wanted(shared)
    shared.set_variable(variable_name='focus_sweep_time', value=time.time() - camera_demand.FOCUS_SWEEP_TIMEOUT - 1)
    assert not camera_demand.focus_sweep_wanted(shared)


def start_frame_server(manager):
    server = PanelFrameServer(shared_variable_manager=manager, host='127.0.0.1', port=0)
    server.start()
    deadline = time.monotonic() + 5
    while server.bound_port() is None:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return server


def test_frame_server_asks_for_the_sweep_only_for_a_client_that_wants_it():
    manager = SharedVariableManager()
    server = start_frame_server(manager)
    with socket.create_connection(('127.0.0.1', server.bound_port()), timeout=5):
        time.sleep(0.3)
        assert manager.get_variable(variable_name='focus_sweep_time') == 0.0  # the HUD's kind: no sweep
    with socket.create_connection(('127.0.0.1', server.bound_port()), timeout=5) as connection:
        protocol.send_command(connection, panel.FRAME_CMD_FOCUS_SWEEP)
        deadline = time.monotonic() + 5
        while not camera_demand.focus_sweep_wanted(manager):
            assert time.monotonic() < deadline, 'the sweep was never asked for'
            time.sleep(0.01)
        # asked again while the client stays
        manager.set_variable(variable_name='focus_sweep_time', value=0.0)
        deadline = time.monotonic() + 5
        while not camera_demand.focus_sweep_wanted(manager):
            assert time.monotonic() < deadline, 'the sweep was not asked for again'
            time.sleep(0.01)
    # gone: no longer asked
    time.sleep(0.2)
    manager.set_variable(variable_name='focus_sweep_time', value=0.0)
    time.sleep(1.3)
    assert manager.get_variable(variable_name='focus_sweep_time') == 0.0


def test_the_qr_screens_frame_client_asks_for_the_sweep():
    from panel.frames import FrameClient

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    received = []

    def serve():
        connection, _ = listener.accept()
        connection.settimeout(5)
        received.append(protocol.recv_command(connection))
        connection.close()

    port = listener.getsockname()[1]
    threading.Thread(target=serve, daemon=True).start()
    client = FrameClient('127.0.0.1', port, retry_interval=0.1, keep_jpeg=True, focus_sweep=True)
    client.start()
    client.set_wanted(True)
    deadline = time.monotonic() + 5
    while not received:
        assert time.monotonic() < deadline, client.error
        time.sleep(0.02)
    client.set_wanted(False)
    assert received[0] == {'name': panel.FRAME_CMD_FOCUS_SWEEP, 'args': {}}
    listener.close()
