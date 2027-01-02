"""A fatal read error is latched BEFORE the pump's teardown: no false Saved while close() blocks.

The defect pinned here (the second correction of the source-failure work): a non-OSError raised by the
source's read (a RuntimeError, say) reached ReceiveSession._fail only after the pump's
`finally: self.source.close()` returned. While that close() blocked, a Stop or a Record off sealed the
still-open Record interval with no problem and it was later reported Saved; the session error that landed
after the teardown left that Saved in place. That is FAT-FA-07's "a later success hiding an earlier
failure" and FAT-R-20's "a death reported as a clean stop".

Required and pinned: the fatal read error is latched, and the open interval thereby marked, before the
teardown runs, so a Stop and a Record off that land while close() still blocks each seal the interval
failed with that first cause; and a close() that raises after a non-OSError read keeps the read error as
the first cause. What must not change (the healthy controls, green on the base as well): a keyed OSError
-- the class gui/recv/screencast.py raises -- keeps latching before its close exactly as it did, a keyless
OSError (link loss, cable out) stays reconnectable with the Record interval left open, and an ordinary
Stop stays Saved on the one store deadline.

Everything is SIMULATED, no hardware, no network, no FFmpeg binary: the source is an in-memory fake at the
documented Source seam (gui/recv/source.py), the stream is the hand-built Annex-B of
tests/test_recv_sourcefail.py, whose helpers this file reuses (the import pattern of
tests/test_recv_adb_relay.py in that file).
"""
import threading
import time

import pytest

from gui.recv import rawwriter
from gui.recv.screencast import ScreencastRefused
from test_recv_sourcefail import (P1, P2, entries, make_session, read_raw, wait_accepted, wait_entries,
                                  wait_for, writers_quiet)

READ_CAUSE = 'the relay reader met an impossible state'
CLOSE_CAUSE = 'the USB video interface would not close'
DONE_REASON = 'liveview: stopped by the goggles'


class BlockingCloseSource:
    """The source the test drives by hand (the Source seam, gui/recv/source.py): units come from a list and
    read() answers None between them; fail_read(error) makes the NEXT read() raise `error`; close() enters
    in_close and then blocks until release_close() (the teardown a boundary races), raising close_error
    afterwards if the test set one. `link` is ready(): the reconnect control walks the session through
    waiting_link with it."""

    name = 'fake'
    dropped = 0

    def __init__(self):
        self._units = []
        self._read_error = None
        self.close_error = None
        self.link = True
        self.opens = 0
        self.closes = 0
        self.in_close = threading.Event()
        self._gate = threading.Event()
        self._gate.set()                      # close() does not block until hold_close()

    def feed(self, *units):
        self._units.extend(units)

    def fail_read(self, error):
        self._read_error = error

    def hold_close(self):
        self._gate.clear()

    def release_close(self):
        self._gate.set()

    # -- Source ---------------------------------------------------------------------------------------
    def ready(self):
        return self.link

    def open(self):
        self.opens += 1

    def read(self):
        error, self._read_error = self._read_error, None
        if error is not None:
            raise error
        if self._units:
            return self._units.pop(0)
        time.sleep(0.01)
        return None

    def restart(self):
        pass

    def close(self):
        self.closes += 1
        self.in_close.set()
        if not self._gate.wait(15):
            raise AssertionError('the close gate was never released')
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture(autouse=True)
def _writers_end_in_their_test():
    """The pattern of tests/test_recv_sourcefail.py: every writer of an ended recording drains and closes
    its file inside the test that started it."""
    yield
    end = time.monotonic() + 10
    while rawwriter.ended_writers() and time.monotonic() < end:
        time.sleep(0.02)
    assert rawwriter.ended_writers() == 0, 'a writer of this test is still writing out'


# ----------------------------------------------------------------------------------------------------------------------
# the defect: a Stop or a Record off racing a close() that blocks after a non-OSError read must meet the
# fatal read already latched, and seal the open interval failed with that first cause -- never Saved
# ----------------------------------------------------------------------------------------------------------------------
def test_stop_racing_a_blocked_close_after_a_fatal_read_seals_the_interval_failed(tmp_path):
    """read() raises a non-OSError and close() then blocks; Stop lands while the teardown is still blocked.
    On the unchanged base the error reached _fail only after close() returned, so this Stop sealed the open
    interval with no problem and it was reported Saved."""
    folder = tmp_path / 'rec'
    src = BlockingCloseSource()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        src.feed(P1)
        wait_accepted(rx, len(P1), 'P1 accepted')
        src.hold_close()
        src.fail_read(RuntimeError(READ_CAUSE))                 # the fatal read, then a blocked teardown
        wait_for(lambda: src.in_close.is_set(), what='the pump to reach the blocked close()')
        assert rx.running(), 'the session thread left the blocked teardown'
        snap = rx.snapshot()
        assert snap['phase'] == 'error' and READ_CAUSE in snap['detail'], (
            'the fatal read was not latched while close() blocked: %r' % (snap,))
        rx.stop()                                               # Stop lands while close() still blocks
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs              # never Saved beside the blocked teardown
        assert recs[0]['detail'].startswith('RuntimeError: ' + READ_CAUSE), recs
        assert 'limit' not in recs[0]['detail'], recs           # stored inside the ONE store deadline
        src.release_close()
        rx._thread.join(10)
        assert not rx.running()
        writers_quiet()
        snap = rx.snapshot()
        assert snap['phase'] == 'error' and snap['message'] == 'shell.rx_msg_error', snap
        assert snap['detail'] == 'RuntimeError: ' + READ_CAUSE, snap    # latched once, never doubled
        assert wait_entries(rx, 1) == recs                      # the session end added no second entry
        assert read_raw(recs[0]) == P1                          # the raw is kept, the exact accepted prefix
        assert list(folder.glob('*.mp4')) == []
    finally:
        src.release_close()
        rx.stop(wait=10)


def test_record_off_racing_a_blocked_close_after_a_fatal_read_seals_the_interval_failed(tmp_path):
    """The same race at the other boundary: Record off lands while close() blocks after the fatal
    non-OSError read; it must seal the open interval failed with the first cause and say so at once."""
    folder = tmp_path / 'rec'
    src = BlockingCloseSource()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        src.feed(P1)
        wait_accepted(rx, len(P1), 'P1 accepted')
        src.hold_close()
        src.fail_read(RuntimeError(READ_CAUSE))
        wait_for(lambda: src.in_close.is_set(), what='the pump to reach the blocked close()')
        assert rx.running(), 'the session thread left the blocked teardown'
        ok, message, _ = rx.set_record(False)               # Record off while close() still blocks
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs              # never Saved beside the blocked teardown
        assert recs[0]['detail'].startswith('RuntimeError: ' + READ_CAUSE), recs
        assert ok and message == 'shell.rx_msg_error', (ok, message)
        snap = rx.snapshot()
        assert snap['phase'] == 'error' and READ_CAUSE in snap['detail'], snap
        src.release_close()
        rx._thread.join(10)
        assert not rx.running()
        writers_quiet()
        assert wait_entries(rx, 1) == recs                      # the session end added no second entry
        assert rx.snapshot()['phase'] == 'error'
        assert read_raw(recs[0]) == P1
    finally:
        src.release_close()
        rx.stop(wait=10)


# ----------------------------------------------------------------------------------------------------------------------
# the healthy controls (green on the base as well): the keyed OSError latches before its close as it did,
# a keyless OSError stays reconnectable, an ordinary Stop stays Saved
# ----------------------------------------------------------------------------------------------------------------------
def test_a_keyed_oserror_read_still_latches_before_its_close(tmp_path):
    """Control: the keyed OSError -- the class gui/recv/screencast.py raises for the Screen Cast DONE that
    ends the stream -- latched before the pump's close() already on the base; a Stop racing a blocked close
    there seals the interval failed with the DONE's reason, and the session message keeps the DONE's class.
    The correction must not change any of it."""
    folder = tmp_path / 'rec'
    src = BlockingCloseSource()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        src.feed(P1)
        wait_accepted(rx, len(P1), 'P1 accepted')
        src.hold_close()
        src.fail_read(ScreencastRefused('tg_ended', DONE_REASON))
        wait_for(lambda: src.in_close.is_set(), what='the pump to reach the blocked close()')
        rx.stop()                                               # Stop lands while close() still blocks
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs
        assert DONE_REASON in recs[0]['detail'], recs
        src.release_close()
        rx._thread.join(10)
        assert not rx.running()
        writers_quiet()
        snap = rx.snapshot()
        assert snap['message'] == 'shell.rx_msg_tg_ended' and snap['detail'] == DONE_REASON, snap
        assert read_raw(recs[0]) == P1
    finally:
        src.release_close()
        rx.stop(wait=10)


def test_a_keyless_oserror_stays_reconnectable_and_keeps_the_interval_open(tmp_path):
    """Control: link loss -- a keyless OSError, the cable out -- is not fatal: the source is closed, the
    session waits for the link again and reopens it, and the Record interval stays open across it, one
    Saved recording at an ordinary Stop afterwards."""
    folder = tmp_path / 'rec'
    src = BlockingCloseSource()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        src.feed(P1)
        wait_accepted(rx, len(P1), 'P1 accepted')
        src.link = False
        src.fail_read(OSError('the link ended (cable out)'))    # keyless: reconnectable, as today
        wait_for(lambda: rx.snapshot()['phase'] == 'waiting_link' and src.closes == 1,
                 what='the session to close the source and wait for the link again')
        assert entries(rx) == [] and rx.snapshot()['recording'], 'the interval was sealed by a link loss'
        src.link = True
        src.feed(P2)
        wait_accepted(rx, len(P1) + len(P2), 'P2 accepted after the reopen')
        wait_for(lambda: rx.snapshot()['phase'] == 'live', what='the picture to come back')
        assert src.opens == 2, src.opens
        rx.stop(wait=10)                                        # an ordinary Stop after the reconnect
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'saved', recs
        assert read_raw(recs[0]) == P1 + P2
        assert rx.snapshot()['phase'] == 'idle'
    finally:
        src.release_close()
        rx.stop(wait=10)


def test_an_ordinary_stop_with_a_sound_source_stays_saved(tmp_path):
    """Control: no failure anywhere -- Stop seals Saved and the session ends idle, the teardown's close()
    running exactly once."""
    folder = tmp_path / 'rec'
    src = BlockingCloseSource()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        src.feed(P1, P2)
        wait_accepted(rx, len(P1) + len(P2), 'P1+P2 accepted')
        rx.stop(wait=10)
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'saved', recs
        assert read_raw(recs[0]) == P1 + P2
        assert rx.snapshot()['phase'] == 'idle'
        assert src.opens == 1 and src.closes == 1, (src.opens, src.closes)
    finally:
        src.release_close()
        rx.stop(wait=10)


# ----------------------------------------------------------------------------------------------------------------------
# the way out faults too: a non-OSError read followed by a throwing close keeps the read error as the
# first cause (FAT-FA-07: terminal outcomes with their causes)
# ----------------------------------------------------------------------------------------------------------------------
def test_a_throwing_close_after_a_fatal_read_keeps_the_read_error_first(tmp_path):
    """read() raises a non-OSError and the teardown's close() then raises an error of its own. The read
    error must stay the FIRST cause on every surface (the session message and the failed entry), with the
    close error kept beside it as a secondary cause -- on the unchanged base the close error replaced the
    read error entirely: it was the only one _fail ever saw."""
    folder = tmp_path / 'rec'
    src = BlockingCloseSource()
    src.close_error = RuntimeError(CLOSE_CAUSE)
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        src.feed(P1)
        wait_accepted(rx, len(P1), 'P1 accepted')
        src.fail_read(RuntimeError(READ_CAUSE))                 # the fatal read; close() then raises
        wait_for(lambda: not rx.running(), what='the session to end by itself')
        assert src.closes == 1, src.closes                      # the teardown ran, once
        writers_quiet()
        snap = rx.snapshot()
        assert snap['phase'] == 'error' and snap['message'] == 'shell.rx_msg_error', snap
        assert READ_CAUSE in snap['detail'], 'the close error replaced the first cause: %r' % snap['detail']
        assert CLOSE_CAUSE in snap['detail'], 'the close error was dropped: %r' % snap['detail']
        assert snap['detail'].index(READ_CAUSE) < snap['detail'].index(CLOSE_CAUSE), snap['detail']
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs
        assert READ_CAUSE in recs[0]['detail'], recs            # the interval's cause is still the first one
        assert CLOSE_CAUSE in recs[0]['detail'], recs           # the secondary cause is not lost either
        assert recs[0]['detail'].index(READ_CAUSE) < recs[0]['detail'].index(CLOSE_CAUSE), recs
        assert read_raw(recs[0]) == P1
        assert list(folder.glob('*.mp4')) == []
    finally:
        src.release_close()
        rx.stop(wait=10)


@pytest.mark.parametrize('keyed', [False, True])
def test_fatal_read_ends_recording_before_close_without_any_control(tmp_path, monkeypatch, keyed):
    src = BlockingCloseSource()
    src.close_error = RuntimeError(CLOSE_CAUSE)
    rx = make_session(src, tmp_path / 'rec', ffmpeg=None, record=True)
    conversions = []
    try:
        src.feed(P1)
        wait_accepted(rx, len(P1), 'P1 accepted')
        job, = rx._jobs
        monkeypatch.setattr(job.value, 'finish', lambda *args: conversions.append(args))
        src.hold_close()
        before = rx._clock()
        src.fail_read(ScreencastRefused('tg_ended', READ_CAUSE) if keyed else RuntimeError(READ_CAUSE))
        assert src.in_close.wait(4)
        after = rx._clock()
        assert not rx.snapshot()['recording'] and job.at
        assert before <= job.deadline - rx._store_s <= after
        cut = job.at, job.deadline
        row, = wait_entries(rx, 1)
        assert rx.running() and row['result'] == 'failed'
        assert READ_CAUSE in row['detail'] and job.at.strftime('%Y-%m-%d %H:%M:%S') in row['detail']
        assert read_raw(row) == P1
    finally:
        src.release_close()
        rx._thread.join(10)
    assert not rx.running() and not conversions
    assert (job.at, job.deadline) == cut and entries(rx) == [row]
    detail = rx.snapshot()['detail']
    assert detail.index(READ_CAUSE) < detail.index(CLOSE_CAUSE)
