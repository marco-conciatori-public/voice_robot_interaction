"""
Tests for the voice status LED logic.

Worth testing because a mistake here does not fail loudly: the LED just stays on, or goes off while the
robot is still thinking, and two threads report to it in an order that is hard to reproduce by hand. The
LED write is replaced by a recorder, so no I2C is involved.
"""

from voice_status_led import VoiceStatusLed

GREEN = (0, 100, 0)
RED = (100, 0, 0)
OFF = (0, 0, 0)


class RecordingLed:
    def __init__(self):
        self.writes = []

    def __call__(self, red, green, blue):
        self.writes.append((red, green, blue))

    @property
    def colour(self):
        return self.writes[-1]


def make_led():
    hardware = RecordingLed()
    return VoiceStatusLed(set_rgb=hardware, intensity=100), hardware


def test_it_switches_off_at_start():
    _, hardware = make_led()
    assert hardware.writes == [OFF]


def test_an_accepted_request_goes_green_red_off():
    led, hardware = make_led()
    led.recording_started()
    assert hardware.colour == GREEN
    led.recording_finished(accepted=True)
    assert hardware.colour == RED
    led.request_done()
    assert hardware.writes == [OFF, GREEN, RED, OFF]


def test_a_dropped_tap_goes_straight_off():
    led, hardware = make_led()
    led.recording_started()
    led.recording_finished(accepted=False)
    assert hardware.writes == [OFF, GREEN, OFF]


def test_a_new_hold_while_thinking_stays_green_when_the_request_ends():
    led, hardware = make_led()
    led.recording_started()
    led.recording_finished(accepted=True)
    led.recording_started()
    led.request_done()
    assert hardware.colour == GREEN
    led.recording_finished(accepted=False)
    assert hardware.colour == OFF


def test_it_stays_red_until_every_queued_request_is_done():
    led, hardware = make_led()
    for _ in range(2):
        led.recording_started()
        led.recording_finished(accepted=True)
    led.request_done()
    assert hardware.colour == RED
    led.request_done()
    assert hardware.colour == OFF


def test_it_writes_only_on_a_change_and_never_counts_below_zero():
    led, hardware = make_led()
    led.request_done()
    led.recording_started()
    led.recording_finished(accepted=True)
    assert hardware.colour == RED
    assert hardware.writes == [OFF, GREEN, RED]
