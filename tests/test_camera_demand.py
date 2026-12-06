"""
Tests for opening the arm camera only when its frames are wanted.

The decisions are pure (timestamps in the shared variables, no camera is opened here) and fail quietly:
wrong, the camera either never closes (the old power draw and heat come back, unnoticed) or closes while
needed, and the model or the VR app then gets no picture, or a frozen old one.
"""

import time

import pytest

from thread_shared_variables import SharedVariableManager
from sensors.camera import camera_demand
from ethernet_connection.frame_streamer import FrameStreamerClient


@pytest.fixture
def shared():
    return SharedVariableManager()


def store_frame(shared, age: float, image: bytes = b'jpeg', image_format: str = '.jpg') -> None:
    shared.set_variable(variable_name='latest_camera_image',
                        value={'image': image, 'timestamp': time.time() - age, 'format': image_format})


class TestCameraWanted:
    def test_not_wanted_before_any_request(self, shared):
        assert not camera_demand.camera_wanted(shared, idle_close_time=30)

    def test_wanted_right_after_a_request(self, shared):
        camera_demand.request_frames(shared)
        assert camera_demand.camera_wanted(shared, idle_close_time=30)

    def test_no_longer_wanted_after_the_idle_time(self, shared):
        shared.set_variable(variable_name='camera_demand_time', value=time.time() - 31)
        assert not camera_demand.camera_wanted(shared, idle_close_time=30)

    @pytest.mark.parametrize('idle_close_time', [0, None])
    def test_zero_keeps_the_camera_always_open(self, shared, idle_close_time):
        assert camera_demand.camera_wanted(shared, idle_close_time=idle_close_time)


class TestFreshFrames:
    def test_no_frame_yet(self, shared):
        assert camera_demand.get_fresh_frame(shared, max_age=5) is None

    def test_a_recent_frame_is_returned(self, shared):
        store_frame(shared, age=0.1)
        assert camera_demand.get_fresh_frame(shared, max_age=5)['image'] == b'jpeg'

    def test_a_left_over_frame_is_not(self, shared):
        # the camera was closed a while ago and its last frame is still stored
        store_frame(shared, age=40)
        assert camera_demand.get_fresh_frame(shared, max_age=5) is None

    def test_waiting_asks_for_frames_and_returns_at_once_when_running(self, shared):
        store_frame(shared, age=0.1)
        start = time.monotonic()
        frame = camera_demand.wait_for_fresh_frame(shared, max_age=5, timeout=2)
        assert frame is not None and time.monotonic() - start < 0.5
        assert camera_demand.last_request_age(shared) < 1, 'waiting must also open a closed camera'

    def test_waiting_gives_up_after_the_timeout(self, shared):
        store_frame(shared, age=40)
        start = time.monotonic()
        assert camera_demand.wait_for_fresh_frame(shared, max_age=5, timeout=0.3, poll_interval=0.02) is None
        assert 0.3 <= time.monotonic() - start < 1.0


class TestFrameStreamerFrames:
    @pytest.fixture
    def streamer(self, shared):
        return FrameStreamerClient(shared_variable_manager=shared, max_frame_age=1.0)

    def test_each_request_keeps_the_camera_open(self, shared, streamer):
        streamer._get_latest_jpeg()
        assert camera_demand.camera_wanted(shared, idle_close_time=30)

    def test_a_live_frame_is_sent(self, shared, streamer):
        store_frame(shared, age=0.1)
        assert streamer._get_latest_jpeg() == b'jpeg'

    def test_a_frozen_old_frame_is_not_sent(self, shared, streamer):
        store_frame(shared, age=10)
        assert streamer._get_latest_jpeg() == b''
