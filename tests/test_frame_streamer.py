"""
Tests for how the arm camera frame streamer reports failed connections.

The RDK X3 only listens on the frame port while its ROS2/VR connection is on, which is off at every start,
so a refused connection is the normal state and used to print a full traceback every retry. The reporting
decision is pure (no socket is opened here), and getting it wrong either floods the log again or hides a
real link fault.
"""

import pytest

from ethernet_connection.frame_streamer import FrameStreamerClient


@pytest.fixture
def streamer():
    return FrameStreamerClient(shared_variable_manager=None, verbose=1)


def test_a_refusal_is_reported_once_in_one_line(streamer, capsys):
    reported = streamer._report_connect_failure(exception=ConnectionRefusedError(111, 'refused'),
                                                refusal_reported=False)
    output = capsys.readouterr().out
    assert reported
    assert 'not listening' in output
    assert 'Traceback' not in output
    assert len(output.strip().splitlines()) == 1


def test_later_refusals_stay_quiet(streamer, capsys):
    reported = streamer._report_connect_failure(exception=ConnectionRefusedError(111, 'refused'),
                                                refusal_reported=True)
    assert reported
    assert capsys.readouterr().out == ''


def test_other_link_errors_are_always_reported_in_full(streamer, capsys):
    # e.g. the cable is out: not the normal "VR off" state, so it must stay visible on every retry,
    # even after a refusal was already reported
    reported = streamer._report_connect_failure(exception=OSError(113, 'No route to host'),
                                                refusal_reported=True)
    output = capsys.readouterr().out
    assert reported, 'an earlier refusal stays reported, so it is not announced again'
    assert 'No route to host' in output
    assert 'Retrying' in output


def test_nothing_is_printed_when_quiet(capsys):
    quiet_streamer = FrameStreamerClient(shared_variable_manager=None, verbose=0)
    quiet_streamer._report_connect_failure(exception=ConnectionRefusedError(111, 'refused'), refusal_reported=False)
    assert capsys.readouterr().out == ''
