"""Report a backlog failure immediately. Preserve the ongoing drain at session teardown."""
import threading
import time
from pathlib import Path

import pytest

from gui.recv import rawwriter
from test_recv_ingress import IDR, P
from test_recv_lifecycle import live, eventually


@pytest.mark.parametrize('hold', ['write', 'close'])
@pytest.mark.parametrize('timeout', [False, True])
def test_failed_writer_is_still_owned_at_stop(tmp_path, monkeypatch, hold, timeout):
    gate, entered = threading.Event(), threading.Event()
    original = Path.open

    def opened(path, mode='r', *args, **kwargs):
        file = original(path, mode, *args, **kwargs)
        if mode == 'xb':
            operation = getattr(file, hold)

            def blocked(*args):
                entered.set()
                assert gate.wait(5)
                return operation(*args)

            setattr(file, hold, blocked)
        return file

    monkeypatch.setattr(Path, 'open', opened)
    monkeypatch.setattr(rawwriter, 'QUEUE_BYTES_MAX', len(IDR) + len(P))
    rx = live(tmp_path)
    rx._store_s = .6 if timeout else 3
    assert rx.set_record(True)[0]
    job = rx._current
    writer = job.value._writer
    try:
        # Full before dequeue on every head. Counting an in-flight write
        # against the byte limit is separate coverage supplied by #509.
        with writer._cond:
            rx._on_unit(IDR, time.monotonic())
            rx._on_unit(P, time.monotonic())
        assert entered.wait(2)
        eventually(lambda: bool(rx.snapshot()['recordings']))
        row, = rx.snapshot()['recordings']
        assert row['result'] == 'failed' and 'fell behind' in row['detail']
        assert not writer._done.is_set()
        rx._on_unit(P, time.monotonic())
        assert rx.units == 3
        rx.stop()
        end = threading.Thread(target=rx._finish)
        end.start()
        end.join(.1)
        print('stop', hold, timeout, 'accepted', writer.accepted, 'written', writer.written,
              'worker done', job.done.is_set(), 'session ended', not end.is_alive())
        assert end.is_alive() and not job.done.is_set()
        if timeout:
            end.join(1)
            assert not end.is_alive() and time.monotonic() >= job.deadline
        gate.set()
        end.join(2)
        assert not end.is_alive()
    finally:
        gate.set()
        assert writer.wait_done(time.monotonic() + 3)[0]
    assert job.done.wait(2)
    assert Path(row['file']).read_bytes() == IDR + P
    assert len(rx.snapshot()['recordings']) == 1


@pytest.mark.parametrize('complete, expected', [(True, (True, '')), (False, (None, ''))])
def test_early_wake_keeps_the_original_deadline(monkeypatch, complete, expected):
    now = [10.0]
    writer = rawwriter.RawWriter(None, clock=lambda: now[0])
    wait = writer._done.wait
    waits = []

    def early_wake(timeout):
        waits.append(timeout)
        if len(waits) == 1:
            now[0] = 10.995
            return False
        assert len(waits) == 2
        if complete:
            now[0] = 10.998
            writer.end()
            assert wait(2)
            return True
        now[0] = 11.0
        return False

    try:
        monkeypatch.setattr(writer._done, 'wait', early_wake)
        assert writer.wait_done(11.0) == expected
        assert waits == pytest.approx([1.0, .005])
    finally:
        writer.end()
        assert wait(2)
