"""Acceptance tests for failure to start a raw writer and for exceptions while it runs.

A non-OSError (e.g. ValueError from a closed file, MemoryError from join)
must not leave the writer thread with _done unset and a stale _ENDED entry.
"""
import threading
import time

import pytest

from gui.recv import rawwriter, record
from gui.recv.session import ReceiveSession
from test_recv_ingress import IDR


@pytest.mark.parametrize('initial', [False, True])
@pytest.mark.parametrize('fault', ['construct', 'start', 'started'])
def test_writer_start_failure_releases_record_for_a_real_retry(tmp_path, monkeypatch, initial, fault):
    previous = tmp_path / 'previous.h264'
    previous.write_bytes(b'previous')
    session = ReceiveSession(None, folder=tmp_path, record=initial)
    session.phase = 'live'
    slots = rawwriter.ended_writers()
    writers = []
    thread = threading.Thread
    start = thread.start

    def construct(*args, **kwargs):
        if kwargs.get('name') == 'recv-rawwrite':
            raise RuntimeError('writer unavailable')
        return thread(*args, **kwargs)

    def fail(worker):
        if worker.name != 'recv-rawwrite':
            return start(worker)
        if fault == 'started':
            start(worker)
            writers.append(worker)
        raise RuntimeError('writer unavailable')

    with monkeypatch.context() as patch:
        if fault == 'construct':
            patch.setattr(threading, 'Thread', construct)
        else:
            patch.setattr(thread, 'start', fail)
        if initial:
            session._prepare()
        else:
            ok, key, detail = session.set_record(True)
            assert not ok and key == 'shell.rx_msg_record_failed' and 'writer unavailable' in detail

    state = session.snapshot()
    assert state['message'] == 'shell.rx_msg_record_failed' and 'writer unavailable' in state['detail']
    assert not state['recording'] and not state['record_file'] and not state['recordings']
    assert session._current is None and not session._initial
    assert not any(w.is_alive() for w in writers)
    assert rawwriter.ended_writers() == slots and list(tmp_path.iterdir()) == [previous]

    assert session.set_record(True)[0]
    assert session.snapshot()['recording']
    unit = IDR
    session._on_unit(unit, time.monotonic())
    session.stop()
    session._finish()
    final = session.snapshot()
    assert final['message'] == 'shell.rx_msg_record_failed' and not final['recording']
    row, = final['recordings']
    assert row['result'] == 'saved'
    assert session.record_file == row['file']
    assert previous.read_bytes() == b'previous'
    assert [p.read_bytes() for p in tmp_path.iterdir() if p != previous] == [unit]
    assert rawwriter.ended_writers() == slots


def test_failed_exclusive_open_releases_the_idle_writer(tmp_path, monkeypatch):
    target = tmp_path / 'taken.h264'
    target.write_bytes(b'other recording')
    monkeypatch.setattr(record, 'new_path', lambda *args: target)
    slots = rawwriter.ended_writers()
    before = set(threading.enumerate())
    with pytest.raises(FileExistsError):
        record.Recording(tmp_path)
    assert target.read_bytes() == b'other recording'
    assert not any(t.name == 'recv-rawwrite' for t in set(threading.enumerate()) - before)
    assert rawwriter.ended_writers() == slots


class FakeFile:
    """A file stand-in that raises ValueError on write or close (a non-OSError)."""

    def __init__(self, error_on='write', after=1):
        self.error_on = error_on
        self.after = after
        self.writes = []
        self.closed = False
        self._calls = 0

    def write(self, data):
        self._calls += 1
        if self.error_on == 'write' and self._calls >= self.after:
            raise ValueError('I/O operation on closed file (simulated)')
        self.writes.append(data)
        return len(data)

    def close(self):
        self.closed = True
        if self.error_on == 'close':
            raise ValueError('close on a closed file (simulated)')


def test_write_valueerror_sets_done_and_clears_ended():
    """A non-OSError on write must report the failure, set _done, and clear _ENDED."""
    assert rawwriter.ended_writers() == 0
    f = FakeFile(error_on='write', after=1)
    w = rawwriter.RawWriter(f, backlog_s=30)
    w.offer(b'chunk', 0.0)
    w.end()
    ok, cause = w.wait_done(time.monotonic() + 5)

    assert ok is False, f'expected failure, got ok={ok}, cause={cause!r}'
    assert 'writing the file failed' in cause, f'cause={cause!r}'
    assert w._done.is_set(), '_done was never set'
    assert rawwriter.ended_writers() == 0, f'stale _ENDED: {rawwriter.ended_writers()}'
    assert f.closed
    assert f.writes == [], f'wrote after the error: {f.writes}'


def test_close_valueerror_sets_done_and_clears_ended():
    """A non-OSError on close must report the failure, set _done, and clear _ENDED."""
    assert rawwriter.ended_writers() == 0
    f = FakeFile(error_on='close')
    w = rawwriter.RawWriter(f, backlog_s=30)
    w.offer(b'data', 0.0)
    w.end()
    ok, cause = w.wait_done(time.monotonic() + 5)

    assert ok is False, f'expected failure, got ok={ok}, cause={cause!r}'
    assert 'closing the file failed' in cause, f'cause={cause!r}'
    assert w._done.is_set(), '_done was never set'
    assert rawwriter.ended_writers() == 0, f'stale _ENDED: {rawwriter.ended_writers()}'
    assert f.writes == [b'data'], f'unexpected writes: {f.writes}'


def test_guard_oserror_still_works():
    """GUARD: OSError on write still behaves as before — the existing path is preserved."""
    assert rawwriter.ended_writers() == 0

    class OSErrFile:
        def __init__(self):
            self.writes = []
            self.closed = False
            self._calls = 0
        def write(self, data):
            self._calls += 1
            if self._calls >= 1:
                raise OSError(28, 'No space left on device')
            self.writes.append(data)
        def close(self):
            self.closed = True

    f = OSErrFile()
    w = rawwriter.RawWriter(f, backlog_s=30)
    w.offer(b'good', 0.0)
    w.end()
    ok, cause = w.wait_done(time.monotonic() + 5)

    assert ok is False and 'No space' in cause, f'{ok=} {cause=}'
    assert w._done.is_set()
    assert rawwriter.ended_writers() == 0
    assert f.writes == []
