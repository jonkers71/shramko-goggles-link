"""An earlier open is no proof of ownership at the point of reporting failure."""
import time

import pytest

import recv
from test_recv_ingress import IDR
from test_recv_lifecycle import live


def replace(path):
    path.rename(path.parent / 'ours')
    path.write_bytes(b'foreign')


@pytest.mark.parametrize('change', [False, True])
@pytest.mark.parametrize('fault', ['source', 'report', 'check'])
def test_failed_path(tmp_path, monkeypatch, change, fault):
    rx = live(tmp_path)
    try:
        assert rx.set_record(True)[0]
        path = rx._rec.path
        rx._on_unit(IDR, time.monotonic())
        if change:
            # Windows excludes renames while the raw handle is open. Replace it
            # after drain, before the session checks ownership for the failure.
            rx._rec.close()
            replace(path)

        def fail(*args, **kwargs):
            raise RuntimeError('fixture fault')

        if fault == 'source':
            with rx._lock:
                rx._seal(time.monotonic(), 'fixture fault')
        elif fault == 'report':
            monkeypatch.setattr(rx, '_report', fail)
            with rx._lock:
                rx._seal(time.monotonic(), 'source fault')
        else:
            monkeypatch.setattr(rx._rec, 'finish', fail)
    finally:
        rx._finish()
    snap = rx.snapshot()
    row, = snap['recordings']
    assert row['result'] == 'failed' and 'fixture fault' in row['detail']
    assert row['file'] == snap['record_file'] == ('' if change else str(path))
    assert ('unconfirmed' in row['detail']) == change
    if change:
        assert path.read_bytes() == b'foreign' and (tmp_path / 'ours').read_bytes() == IDR
        assert str(path) not in row['detail'] and str(path) not in snap['detail']
    else:
        assert path.read_bytes() == IDR


@pytest.mark.parametrize('change', [False, True])
def test_console_failed_path(tmp_path, change, capsys, monkeypatch):
    path = tmp_path / 'input.h264'
    rec = recv._Recorder(path)
    try:
        rec.write(IDR, time.monotonic())
        if change:
            # The console checks on another thread immediately after close.
            # Swap on that thread so the real check always sees the replacement.
            check = rec._writer.check_file

            def swap_then_check(file):
                replace(file)
                check(file)

            monkeypatch.setattr(rec._writer, 'check_file', swap_then_check)
        rec.failed = 'fixture fault'
        rec.check_store()
    finally:
        rec.close()
    text = capsys.readouterr().out
    assert text.count('fixture fault') == 1
    assert (str(path) in text) != change
    assert ('unconfirmed' in text) == change
    if change:
        assert path.read_bytes() == b'foreign' and (tmp_path / 'ours').read_bytes() == IDR
