"""
On-demand use of the arm camera, shared by the camera thread (UsbCamera) and the code that needs its frames.

The camera is only kept open while something has asked for frames recently: an open UVC camera streams all
the time, which costs power and keeps its board warm, while a released one is suspended by the kernel within
a few seconds (measured on the robot: USB runtime_status 'active' while open, 'suspended' 3 s after release).
Re-opening takes about 2 s to the first usable frame, so the consumers ask a little ahead when they can and
wait for a fresh frame when they need one now.

The request is just a timestamp in the shared variables ('camera_demand_time'), so the consumers never need
the UsbCamera object, and asking again simply keeps the camera open longer.
"""

import time

# a focus sweep stops this many seconds after the last request for it (the frame server asks every second)
FOCUS_SWEEP_TIMEOUT = 3.0


def request_frames(shared_variable_manager) -> None:
    """Ask for arm camera frames: opens the camera if it is closed, keeps it open if it is not."""
    shared_variable_manager.set_variable(variable_name='camera_demand_time', value=time.time())


def last_request_age(shared_variable_manager) -> float:
    """Seconds since frames were last requested."""
    return time.time() - shared_variable_manager.get_variable(variable_name='camera_demand_time')


def camera_wanted(shared_variable_manager, idle_close_time: float) -> bool:
    """
    Whether the camera should be open: frames were requested within the last idle_close_time seconds.
    An idle_close_time of 0 (or None) means always open, the behaviour from before on-demand use.
    """
    if not idle_close_time:
        return True
    return last_request_age(shared_variable_manager) < idle_close_time


def request_focus_sweep(shared_variable_manager) -> None:
    """Ask the camera thread to keep stepping its focus (sensors/camera/focus_sweep.py), for the panel's QR code
    screen. Asked again within FOCUS_SWEEP_TIMEOUT seconds for as long as it is wanted."""
    shared_variable_manager.set_variable(variable_name='focus_sweep_time', value=time.time())


def focus_sweep_wanted(shared_variable_manager, timeout: float = FOCUS_SWEEP_TIMEOUT) -> bool:
    """Whether a focus sweep was asked for within the last timeout seconds."""
    return time.time() - shared_variable_manager.get_variable(variable_name='focus_sweep_time') < timeout


def get_fresh_frame(shared_variable_manager, max_age: float):
    """
    The latest frame dict ('image', 'timestamp', 'format') if it is younger than max_age seconds, else None.
    A closed camera leaves its last frame in place, so the age is what tells a live frame from a left-over.
    """
    frame = shared_variable_manager.get_variable(variable_name='latest_camera_image')
    if frame is None or time.time() - frame['timestamp'] >= max_age:
        return None
    return frame


def wait_for_fresh_frame(shared_variable_manager, max_age: float, timeout: float, poll_interval: float = 0.05):
    """
    Request frames and wait up to timeout seconds for one younger than max_age; None if none arrived in time.
    Returns at once when the camera is already running.
    """
    request_frames(shared_variable_manager)
    deadline = time.monotonic() + timeout
    while True:
        frame = get_fresh_frame(shared_variable_manager, max_age=max_age)
        if frame is not None or time.monotonic() >= deadline:
            return frame
        time.sleep(poll_interval)
