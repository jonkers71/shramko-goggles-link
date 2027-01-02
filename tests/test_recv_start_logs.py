"""Per-Start receive logs. Exercise the entry points with a fake run, no devices or external report."""
import io
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import feedback
import recv
import shramko_goggles_link as sl
from gui.recv import runlog
from gui.report import ReportApi


@pytest.fixture
def starts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'private-home'))
    monkeypatch.setattr(sl, 'LOG', {'fh': None, 'path': None, 'console': None})
    monkeypatch.setattr(runlog, '_CUR', {'path': None})
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'mac-app' / 'backend'))
    import gl_receive as mac

    monkeypatch.setattr(mac.gl_backend, 'add_pydeps_to_path', lambda: None)
    monkeypatch.setattr(mac.gl_backend, 'prime_libusb', lambda _: None)
    monkeypatch.setattr(mac, 'signal', Mock())
    monkeypatch.setattr(mac, 'choose_source', lambda *_: Mock())
    monkeypatch.setattr(mac, 'run', lambda *_a, **_k: 0)
    monkeypatch.setattr(recv, 'record_live', lambda *_: 0)
    monkeypatch.setattr(recv, 'StreamSink', Mock())

    def start(route, fail=False):
        if route == 'Mac':
            monkeypatch.setattr(mac, 'take_guard', lambda *_: None if fail else SimpleNamespace(release=lambda: None))
            stream = io.StringIO()
            code = mac.main([mac.CONSENT_FLAG, '--folder', str(tmp_path / 'private-flight')],
                            events=mac.gl_events.Emitter(stream=stream))
            output = stream.getvalue()
            assert code == (mac.EXIT_BUSY if fail else 0)
            assert 'private-home' not in output
        else:
            url = 'udp://192.168.60.2:9003' if fail else 'udp://127.0.0.1:5000'
            code = recv.main(['--stream', url + '?secret-token', '--no-record'])
            output = capsys.readouterr().out
            assert code == int(fail)
        return code, output
    return start


@pytest.mark.parametrize('route', ['console', 'Mac'])
def test_failed_and_healthy_starts_have_distinct_optional_attachments(starts, route, monkeypatch):
    previous = {}
    for fail in (True, True, False, False):
        code, output = starts(route, fail)
        path = sl.LOG['path']
        assert path and path == runlog.current() and path.parent == sl.logs_folder()
        assert path.name in output and path not in previous
        log = path.read_text(encoding='utf-8')
        assert route in log and f'exit {code}' in log
        assert 'secret-token' not in log and 'private-flight' not in log
        assert all(old.read_text(encoding='utf-8') == was for old, was in previous.items())
        previous[path] = log
        # Exercise the existing report's sanitised group 1. Nothing sent.
        ctx = feedback.make_ctx(env={}, full_name='', hostname='')
        builder = Mock(side_effect=lambda trigger, p, *_a, **_kw: feedback.collect(p, trigger, release='test', ctx=ctx))
        monkeypatch.setattr(sl, 'report_build', builder)
        report = ReportApi(None, None, launcher=sl)._build_with('user')
        assert builder.call_args.args[1] == path
        assert any(f'exit {code}' in s for s in report.groups[1]['runLog'])


@pytest.mark.parametrize('route', ['console', 'Mac'])
def test_a_delayed_line_stays_with_the_original_start(starts, route):
    starts(route)
    first = runlog.current()
    assert first
    unblock = threading.Event()
    entered = threading.Event()

    def delayed(text):
        entered.set()
        unblock.wait(5)
        runlog.line(text)

    runlog.post(delayed, 'original line')
    try:
        assert entered.wait(2)
        starts(route, fail=True)
        second = runlog.current()
        assert second and second != first
    finally:
        unblock.set()
    runlog.post(runlog.line, 'new line', wait=2)
    a, b = (p.read_text(encoding='utf-8') for p in (first, second))
    assert 'original line' in a and 'new line' not in a
    assert 'new line' in b and 'original line' not in b


@pytest.mark.parametrize('route', ['console', 'Mac'])
def test_an_unwritable_log_never_claims_a_previous_attachment(starts, route, monkeypatch):
    starts(route)
    old = runlog.current()
    assert old
    snapshot = old.read_bytes()
    monkeypatch.setattr(sl, 'logs_folder', lambda: old / 'invalid')
    starts(route)
    assert sl.LOG['path'] is None and runlog.current() is None
    assert old.read_bytes() == snapshot


def test_a_log_created_by_another_process_is_never_truncated(starts, monkeypatch):
    occupied = []

    def raced(path, mode, **kwargs):
        if not occupied and mode in ('w', 'x'):
            path.write_bytes(b'other Start')
            occupied.append(path)
        return open(path, mode, **kwargs)

    monkeypatch.setattr(runlog, 'open', raced, raising=False)
    runlog.begin('simultaneous Start')
    assert occupied[0].read_bytes() == b'other Start'
    assert sl.LOG['path'] and sl.LOG['path'] != occupied[0]


def test_a_stalled_append_cannot_hold_another_start(starts, monkeypatch):
    starts('console')
    first = runlog.current()
    assert first
    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    def paused(path, mode, **kwargs):
        if path == first and mode == 'a':
            entered.set()
            release.wait(6)
        return open(path, mode, **kwargs)

    monkeypatch.setattr(runlog, 'open', paused, raising=False)
    runlog.post(runlog.line, 'delayed append')
    assert entered.wait(2)
    next_start = threading.Thread(target=lambda: (runlog.begin('next'), done.set()))
    next_start.start()
    try:
        assert done.wait(2)
    finally:
        release.set()
        next_start.join(3)
        runlog.post(runlog.line, 'flush', wait=2)
    assert 'delayed append' in first.read_text(encoding='utf-8')
    assert 'delayed append' not in runlog.current().read_text(encoding='utf-8')


def test_delayed_append_cannot_recreate_a_rotated_log(starts, monkeypatch):
    starts('console')
    first = runlog.current()
    assert first

    def rotated(path, mode, **kwargs):
        if path == first and mode == 'a':
            path.unlink()
        return open(path, mode, **kwargs)

    monkeypatch.setattr(runlog, 'open', rotated, raising=False)
    runlog.post(runlog.line, 'arrived too late', wait=2)
    assert not first.exists()
