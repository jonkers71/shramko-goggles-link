"""Offline. Hold cleanup after a failed reopen, before close can return to the session."""
import threading
from pathlib import Path

import pytest

from gui.recv import record, source
from gui.recv.screencast import ScreencastRefused
from test_recv_sourcefail import P1, make_adb, make_screencast, make_session, wait_entries, wait_for


class BrokenError(Exception):
    def __str__(self):
        raise ValueError('cannot describe')


@pytest.mark.parametrize('control', ['stop', 'off', 'none'])
@pytest.mark.parametrize('failure,reason', [
    (OSError('link failed'), 'link failed'),
    (ScreencastRefused('tg_ended', 'cast ended'), 'cast ended'),
    (RuntimeError('unexpected'), 'unexpected'),
    (BrokenError(), 'BrokenError'),
    ('adb', 'device offline'), ('cast', 'launch failed'), ('udp', 'connect failed'),
])
def test_reopen_failure_precedes_blocking_cleanup(tmp_path, monkeypatch, control, failure, reason):
    held, release = threading.Event(), threading.Event()
    finishes, waits = [], []
    wait = record.Recording.wait_stored

    def stored(rec, deadline):
        waits.append(deadline)
        return wait(rec, deadline)

    monkeypatch.setattr(record.Recording, 'wait_stored', stored)
    monkeypatch.setattr(record.Recording, 'finish', lambda rec, *args: finishes.append(args) or ('saved', str(rec.path), ''))

    def hold(*args):
        held.set()
        assert release.wait(6)

    def fail(*args):
        if failure == 'cast':
            raise ScreencastRefused('error', reason)
        if failure == 'udp':
            raise OSError(reason)
        raise failure

    if failure == 'adb':
        src, adb = make_adb(tmp_path)
        adb.push_error = RuntimeError(reason)
        adb.files[source.RELAY_REMOTE] = '0' * 64
        monkeypatch.setattr(source, '_remove_quietly', hold)
    elif failure == 'cast':
        src, pipe = make_screencast()
        monkeypatch.setattr(src, '_launch', fail)
        monkeypatch.setattr(pipe, 'close', hold)
    elif failure == 'udp':
        src = source.UdpLiveSource()
        src._usb_sock = type('Pending', (), dict(connect=fail, close=hold))()
        monkeypatch.setattr(source, 'link_address', lambda *args: None)
        monkeypatch.setattr(src, 'ready', lambda: True)
    else:
        src = type('Fake', (), dict(ready=lambda self: True, open=fail, close=hold))()
    reopen, cleanup = src.open, src.close
    opened = []

    def open_again():
        opened.append(True)
        if len(opened) > 1:
            reopen()

    def close():
        if len(opened) > 1:
            cleanup()
            raise RuntimeError('secondary close')

    ingress = getattr(src, 'ingress', None)

    def read():
        unit = next(units)
        if ingress is not None:
            position = ingress.step()
            ingress.give(position, position, size=len(unit))
        return unit

    def stream():
        yield P1
        raise OSError('reconnect')

    units = stream()
    monkeypatch.setattr(src, 'open', open_again)
    monkeypatch.setattr(src, 'read', read, raising=False)
    monkeypatch.setattr(src, 'close', close)
    if control == 'off':
        # The Mac helper forwards open through a Source wrapper.
        from types import SimpleNamespace
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'mac-app/backend'))
        from gl_receive import tee_source
        monkeypatch.setattr(src, 'name', 'fake', raising=False)
        monkeypatch.setattr(src, 'dropped', 0, raising=False)
        src = tee_source(src, SimpleNamespace(put=lambda unit: None))
    rx = make_session(src, tmp_path / 'rec')
    try:
        assert held.wait(4)
        job, = rx._jobs
        assert not rx.snapshot()['recording'] and job.deadline and job.at
        cut = job.at, job.deadline
        if control == 'stop':
            rx.stop()
        elif control == 'off':
            rx.set_record(False)
        rows = wait_entries(rx, 1)
        assert rows[0]['result'] == 'failed' and reason in rows[0]['detail']
        assert rx.running() and rx.snapshot()['phase'] == 'error'
        assert Path(rows[0]['file']).read_bytes() == P1
    finally:
        release.set()
        rx.stop(wait=8)
    assert not rx.running()
    assert (job.at, job.deadline) == cut
    assert not finishes and waits == [rx._jobs[0].deadline]
    assert rx.snapshot()['recordings'] == rows
    detail = rx.snapshot()['detail']
    assert detail.index(reason) < detail.index('secondary close')


def test_first_failure_names_empty_raw(tmp_path):
    class Empty:
        def ready(self):
            return True

        def open(self):
            raise OSError('initial refusal')

        def close(self):
            raise RuntimeError('cleanup broke')

    rx = make_session(Empty(), tmp_path)
    wait_for(lambda: not rx.running(), what='the open to fail')
    row, = rx.snapshot()['recordings']
    assert row['result'] == 'failed' and Path(row['file']).read_bytes() == b''
    assert 'no pictures' in row['detail']
    assert row['detail'].index('initial refusal') < row['detail'].index('cleanup broke')
