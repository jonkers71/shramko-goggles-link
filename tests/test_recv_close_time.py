"""The stop limit counts when the file was closed, not when somebody looked (gui/recv/rawwriter.py). Offline."""
import threading

import pytest

from gui.recv.rawwriter import RawWriter


class SlowFile:
    def __init__(self, clock, closes_at, error=None):
        self.clock, self.closes_at, self.error, self.closed = clock, closes_at, error, threading.Event()

    def write(self, data):
        return len(data)

    def close(self):
        self.clock[0] = self.closes_at
        self.closed.set()
        if self.error:
            raise self.error


@pytest.mark.parametrize('closes_at, looked_at, expected', [
    (14.0, 14.0, (True, '')),
    (14.0, 99.0, (True, '')),           # in time, looked at late: stored
    (15.0, 15.0, (True, '')),           # exactly at the limit
    (16.0, 16.0, (None, '')),           # late, and the first look comes after it: still late
])
def test_a_close_counts_at_the_time_it_happened(closes_at, looked_at, expected):
    now = [10.0]
    writer = RawWriter(SlowFile(now, closes_at), backlog_s=5.0, clock=lambda: now[0])
    writer.offer(b'video', 10.0)
    writer.end()
    assert writer.wait_done(None) == (True, '')         # the writer has finished before anybody asks with a limit
    now[0] = looked_at
    assert writer.wait_done(15.0) == expected


def test_a_late_close_that_also_failed_reports_its_error():
    now = [10.0]
    writer = RawWriter(SlowFile(now, 16.0, OSError('disk gone')), backlog_s=5.0, clock=lambda: now[0])
    writer.end()
    writer.wait_done(None)
    ok, cause = writer.wait_done(15.0)
    assert ok is False and 'disk gone' in cause
