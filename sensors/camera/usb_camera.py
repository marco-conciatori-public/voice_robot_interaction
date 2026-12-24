import cv2
import time
import threading

import args
import utils
from robot_link import thread_health
from sensors.camera import camera_demand
from sensors.camera.focus_sweep import FocusSweep


class UsbCamera:
    # How often a closed camera checks whether frames were requested. Re-opening takes ~2 s anyway.
    DEMAND_POLL_INTERVAL = 0.1  # seconds
    # Wait before trying again after the camera failed to open or kept failing to read (e.g. unplugged).
    REOPEN_RETRY_INTERVAL = 5  # seconds

    def __init__(self, shared_variable_manager=None, **kwargs):
        parameters = args.import_args(
            # yaml_path=gc.CONFIG_FOLDER_PATH + 'usb_camera.yaml',
            caller_name=__file__,
            **kwargs,
        )
        self.video = None
        self.video_id = parameters['video_id']
        self.width = parameters['width']
        self.height = parameters['height']
        self.frame_rate = parameters['frame_rate']
        self.verbose = parameters['verbose']
        self.max_reading_errors = parameters['max_reading_errors']
        self.image_format = parameters['image_format']
        self.idle_close_time = parameters['idle_close_time']
        # the panel's QR code screen: this camera focuses only once, when it opens (focus_sweep.py)
        self.focus_sweep = FocusSweep(parameters['focus_sweep_values'], parameters['focus_sweep_step_seconds'],
                                      verbose=self.verbose)
        self.shared_variable_manager = shared_variable_manager
        # The drafting (card_drafting/draft_service.py) takes the device for itself at full resolution. While it is
        # reserved, this thread keeps the camera closed and opens it for nobody; _released says it has let go.
        self._reserved = threading.Event()
        self._released = threading.Event()

        # this should be "1 / self.frame_rate", but it is better if the sampling frequency is higher than the signal
        self.sleep_time = 0.5 / self.frame_rate

    def open_camera(self) -> None:
        self.video = cv2.VideoCapture(self.video_id)
        self.video.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter.fourcc('M', 'J', 'P', 'G'))
        self.video.set(cv2.CAP_PROP_BRIGHTNESS, 30)
        self.video.set(cv2.CAP_PROP_CONTRAST, 50)
        self.video.set(cv2.CAP_PROP_EXPOSURE, 156)
        self.video.set(3, self.width)
        self.video.set(4, self.height)
        self.video.set(5, self.frame_rate)
        if self.verbose >= 1:
            if self.video.isOpened():
                print('Opened camera successfully')
            else:
                print('Error: could not open camera')

    def focus_state(self):
        """(autofocus on, focus) as the camera reports them; None when it cannot tell."""
        autofocus, focus = self.video.get(cv2.CAP_PROP_AUTOFOCUS), self.video.get(cv2.CAP_PROP_FOCUS)
        if autofocus < 0 or focus < 0:
            return None
        return bool(autofocus), int(focus)

    def set_focus(self, value: int) -> None:
        """Manual focus (0 to 800 on this camera): the lens only moves with the autofocus off."""
        self.video.set(cv2.CAP_PROP_AUTOFOCUS, 0)
        self.video.set(cv2.CAP_PROP_FOCUS, float(value))

    def set_focus_state(self, state) -> None:
        """Back to a focus_state(): the focus, then the autofocus if it was on."""
        autofocus, focus = state
        self.set_focus(focus)
        if autofocus:
            self.video.set(cv2.CAP_PROP_AUTOFOCUS, 1)

    def _update_focus_sweep(self) -> None:
        try:
            self.focus_sweep.update(camera_demand.focus_sweep_wanted(self.shared_variable_manager),
                                    time.monotonic(), self)
        except Exception as e:
            thread_health.record_exception(exception=e, message='Arm camera focus sweep')

    def close_camera(self) -> None:
        if self.video is not None:
            try:
                # the focus back as it was before a sweep, while the camera can still be told
                self.focus_sweep.stop(self)
            except Exception:
                pass
            try:
                self.video.release()
            except Exception:
                pass
            self.video = None

    def __del__(self):
        self.close_camera()
        if self.shared_variable_manager is not None:
            self.shared_variable_manager.remove_from(queue_name='running_components', value='usb_camera')

    def get_raw_frame(self) -> bytes:
        success, image = self.video.read()
        if not success:
            if self.verbose >= 2:
                print('Camera "get_raw_frame" error!')
            return bytes({1})

        return image

    def get_jpeg_frame(self) -> bytes:
        success, image = self.video.read()
        if not success:
            if self.verbose >= 2:
                print('Camera "get_jpeg_frame" error!')
            return bytes({1})

        ret, jpeg = cv2.imencode('.jpg', image)
        return jpeg.tobytes()

    def _mark_running(self, running: bool) -> None:
        if running:
            # add_to appends every time, so only add when missing: the camera is opened again and again
            if not self.shared_variable_manager.has_value(queue_name='running_components', value='usb_camera'):
                self.shared_variable_manager.add_to(queue_name='running_components', value='usb_camera')
        else:
            self.shared_variable_manager.remove_from(queue_name='running_components', value='usb_camera')

    def _open_on_demand(self) -> bool:
        """Open the camera; on failure report it, release it and return False."""
        self.open_camera()
        if self.video.isOpened():
            self._mark_running(True)
            return True
        self.close_camera()
        self._mark_running(False)
        return False

    def reserve(self, timeout: float) -> bool:
        """
        Close the camera and keep it closed for someone who opens the device itself (the drafting), until
        release(). Waits for this thread to let go: False if it did not within timeout seconds (the thread is not
        running, or stuck in a read).
        """
        self._released.clear()
        self._reserved.set()
        return self._released.wait(timeout)

    def release(self) -> None:
        """The device is free again: frames are opened on demand as before."""
        self._reserved.clear()
        self._released.clear()

    def _store_frame(self, image) -> None:
        if self.image_format is not None:
            ret, image = cv2.imencode(self.image_format, image)
        # The .tobytes() method converts the numpy array to a bytes object
        image_dict = {
            'image': image.tobytes(),
            'timestamp': time.time(),
            'format': self.image_format,
        }
        self.shared_variable_manager.set_variable(variable_name='latest_camera_image', value=image_dict)

    def ready_latest_image(self) -> None:
        """
        Keep 'latest_camera_image' fresh while frames are wanted, and the camera closed otherwise.

        The camera is open only while frames were requested within the last idle_close_time seconds
        (camera_demand.request_frames, called by the reasoning service and the frame streamer); a released
        camera is suspended by the kernel and stops drawing power and heating up. idle_close_time 0 keeps it
        open for the whole run, as before. The camera is opened once at start anyway, so a missing or broken
        camera is reported while someone is still watching the console, then closes after the idle time.

        A camera that fails to open or keeps failing to read is closed and tried again on a later request,
        instead of ending this thread for the rest of the run (unplugged and plugged back in, it recovers).
        """
        assert self.shared_variable_manager is not None, ('shared_variable_manager must be provided to use '
                                                          '"ready_latest_image".')
        thread_health.register()
        camera_demand.request_frames(self.shared_variable_manager)
        streak_error_count = 0
        while True:
            thread_health.beat()
            if self._reserved.is_set():
                if self.video is not None:
                    self.close_camera()
                    if self.verbose >= 1:
                        print('Arm camera closed: reserved for the drafting.')
                self._released.set()
                time.sleep(self.DEMAND_POLL_INTERVAL)
                continue
            try:
                if self.video is None:
                    if not camera_demand.camera_wanted(self.shared_variable_manager, self.idle_close_time):
                        time.sleep(self.DEMAND_POLL_INTERVAL)
                        continue
                    if not self._open_on_demand():
                        thread_health.record_exception(
                            exception=RuntimeError(f'could not open camera {self.video_id}'),
                            message='USB camera')
                        time.sleep(self.REOPEN_RETRY_INTERVAL)
                        continue
                    streak_error_count = 0

                success, image = self.video.read()
                if success:
                    streak_error_count = 0
                    self._store_frame(image)
                    self._update_focus_sweep()
                else:
                    streak_error_count += 1
                    if self.verbose >= 2:
                        print('Error: could not read current frame.')
            except Exception as e:
                streak_error_count += 1
                thread_health.record_exception(exception=e, message='Error in USB camera')
                if self.verbose >= 2:
                    utils.print_exception(exception=e, message='Error in USB camera')

            if streak_error_count >= self.max_reading_errors:
                thread_health.record_exception(
                    exception=RuntimeError(f'{streak_error_count} frame reads failed in a row'),
                    message='USB camera closed')
                print(f'Too many errors in reading usb camera frames, closing camera. Retrying on the next '
                      f'request, at most every {self.REOPEN_RETRY_INTERVAL} s.')
                self.close_camera()
                self._mark_running(False)
                streak_error_count = 0
                time.sleep(self.REOPEN_RETRY_INTERVAL)
                continue

            if not camera_demand.camera_wanted(self.shared_variable_manager, self.idle_close_time):
                self.close_camera()
                if self.verbose >= 2:
                    print(f'Arm camera closed: no frames requested for {self.idle_close_time} s.')
                continue
            time.sleep(self.sleep_time)
