"""Recording boundaries with simulated launch and I/O failures. No device discovery."""
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import recv
from gui.recv import api, rawwriter, record, session, source
from test_recv_ingress import IDR as VIDEO


def live(folder, automatic=False):
    rx = session.ReceiveSession(None, folder=folder, record=automatic)
    rx.phase = 'preparing' if automatic else 'live'
    return rx


def eventually(check):
    until = time.monotonic() + 4
    while not check():
        assert time.monotonic() < until
        time.sleep(.01)


def deny(patch, name, point='start'):
    original = threading.Thread
    start = original.start

    def make(*args, **kwargs):
        if kwargs.get('name') == name:
            raise MemoryError('construct ' + name)
        return original(*args, **kwargs)

    def launch(thread):
        if thread.name == name:
            if point == 'started':
                start(thread)
            raise RuntimeError('launch ' + name)
        start(thread)
    if point == 'construct':
        patch.setattr(threading, 'Thread', make)
    else:
        patch.setattr(original, 'start', launch)


@pytest.mark.parametrize('point', ['construct', 'start', 'started'])
def test_completion_launch_precedes_file_and_retry_works(tmp_path, monkeypatch, point):
    rx = live(tmp_path)
    with monkeypatch.context() as fault:
        deny(fault, 'recv-finish', point)
        answer = rx.set_record(True)
    assert not answer[0] and 'recv-finish' in answer[2]
    assert not list(tmp_path.iterdir())
    assert not rawwriter.ended_writers()
    assert rx.set_record(True)[0]
    rx._on_unit(VIDEO, time.monotonic())
    rx.stop()
    rx._finish()
    assert [r['result'] for r in rx.snapshot()['recordings']] == ['saved']
    assert 'recv-finish' in rx.snapshot()['detail']


@pytest.mark.parametrize('boundary', ['off', 'stop', 'finish'])
def test_end_needs_no_thread_and_releases_claim(tmp_path, monkeypatch, boundary):
    rx = live(tmp_path)
    rx.claim()
    assert rx.set_record(True)[0]
    rx._on_unit(VIDEO, time.monotonic())
    try:
        with monkeypatch.context() as fault:
            deny(fault, 'recv-finish')
            if boundary == 'off':
                rx.set_record(False)
            if boundary == 'stop':
                rx.stop()
            rx._finish()
        row, = rx.snapshot()['recordings']
        assert row['result'] == 'saved' and Path(row['file']).read_bytes() == VIDEO
        assert rx.hub.closed and not session.receiving()
    finally:
        rx.release()


@pytest.mark.parametrize('action', ['cancel', 'prepare', 'retry', 'stop', 'duplicate'])
def test_open_has_one_owner(tmp_path, monkeypatch, action):
    automatic = action in ('cancel', 'stop')
    rx = live(tmp_path, automatic)
    entered, go = threading.Event(), threading.Event()
    created, answers = [], []
    init = record.Recording.__init__

    def hold(rec, *a, **k):
        init(rec, *a, **k)
        created.append(rec)
        if len(created) == 1:
            entered.set()
            assert go.wait(5)
    monkeypatch.setattr(record.Recording, '__init__', hold)
    first = threading.Thread(target=rx._prepare if automatic else lambda: answers.append(rx.set_record(True)[0]))
    first.start()
    try:
        assert entered.wait(3)
        if action == 'prepare':
            rx._prepare()
        elif action == 'stop':
            rx.stop()
        elif action == 'duplicate':
            assert not rx.set_record(True)[0]
        else:
            assert rx.set_record(False)[0]
            if action == 'retry':
                assert rx.set_record(True)[0]
                assert rx.snapshot()['recording']
    finally:
        go.set()
        first.join(4)
        attached = rx._rec
        if attached is not None:
            rx._on_unit(VIDEO, time.monotonic())
        rx.stop()
        rx._finish()
        for rec in created:
            rec.close()
    assert not first.is_alive()
    assert len(created) == (2 if action == 'retry' else 1)
    if action in ('cancel', 'stop'):
        assert attached is None and not rx.snapshot()['recordings']
    else:
        assert attached is created[-1]
        assert answers == [action != 'retry']
        assert Path(rx.snapshot()['recordings'][0]['file']).read_bytes() == VIDEO
    assert not rawwriter.ended_writers()


def test_open_exception_playback_and_retry(tmp_path, monkeypatch):
    rx = live(tmp_path)
    with monkeypatch.context() as fault:
        fault.setattr(Path, 'open', Mock(side_effect=ValueError('bad path')))
        assert not rx.set_record(True)[0]
    rx._playback = Mock()
    rx._playback.view.return_value = dict(active=True, message='playing', detail='other', vars={})
    assert 'bad path' in rx.snapshot()['detail']
    assert not rx.set_record(True)[0] and 'bad path' in rx.snapshot()['detail']
    rx._playback.view.return_value = None  # back on the live feed
    assert rx.set_record(True)[0] and rx.snapshot()['recording']
    rx._on_unit(VIDEO, time.monotonic())
    rx._finish()
    assert rx.snapshot()['recordings'][0]['result'] == 'saved'
    assert 'bad path' in rx.snapshot()['detail']


def test_late_result_does_not_replace_active_path(tmp_path, monkeypatch):
    rx = live(tmp_path)
    entered, go = threading.Event(), threading.Event()
    finish = record.Recording.finish

    def pause(rec, *a, **k):
        entered.set()
        assert go.wait(5)
        return finish(rec, *a, **k)
    monkeypatch.setattr(record.Recording, 'finish', pause)
    try:
        assert rx.set_record(True)[0]
        rx._on_unit(VIDEO, time.monotonic())
        rx.set_record(False)
        assert entered.wait(3)
        assert rx.set_record(True)[0]
        rx._on_unit(VIDEO, time.monotonic())
        path = rx.snapshot()['record_file']
        go.set()
        eventually(lambda: rx.snapshot()['recordings'])
        assert rx.snapshot()['record_file'] == path
    finally:
        go.set()
        rx._finish()
    assert len({row['file'] for row in rx.snapshot()['recordings']}) == 2


def test_notification_failure_after_commit_does_not_duplicate(tmp_path, monkeypatch):
    rx = live(tmp_path)
    report = rx._report

    def fail(*a):
        report(*a)
        raise RuntimeError('notification failed')
    monkeypatch.setattr(rx, '_report', fail)
    assert rx.set_record(True)[0]
    rx._on_unit(VIDEO, time.monotonic())
    rx._finish()
    assert len(rx.snapshot()['recordings']) == 1
    assert 'notification failed' in rx.snapshot()['detail']


@pytest.mark.parametrize('point', ['construct', 'start', 'started'])
def test_receive_launch_failure_rolls_back_claim(tmp_path, monkeypatch, point):
    rx = live(tmp_path)
    try:
        deny(monkeypatch, 'recv-session', point)
        with pytest.raises(Exception, match='recv-session'):
            rx.start()
        rx.stop(.1)
        assert rx.phase == 'error' and not session.receiving() and rx.hub.closed
    finally:
        rx.release()


def test_throwing_preview_cannot_strand_hub_or_claim(tmp_path):
    rx = live(tmp_path)
    rx.claim()
    rx._preview = Mock()
    rx._preview.close.side_effect = RuntimeError('preview close')
    try:
        rx._finish()
        assert rx.hub.closed and not session.receiving()
        assert 'preview close' in rx.snapshot()['detail']
    finally:
        rx.release()


@pytest.mark.parametrize('point', ['construct', 'start', 'started'])
def test_launch_failure_releases_service_hold(tmp_path, monkeypatch, point):
    app = api.ReceiveApi(folder=str(tmp_path), platform='win32')
    monkeypatch.setattr(app, '_reach_run', Mock(side_effect=AssertionError))
    deny(monkeypatch, 'recv-service-mode', point)
    before = set(session._RUNNING)
    try:
        assert not app._reach_then_start('fake', False)['ok']
        assert not app._reaching and app._refused() is None
        assert set(session._RUNNING) == before
    finally:
        for claim in session._RUNNING - before:
            claim.release()


def test_silent_source_log_does_not_hold_stop(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def log(_):
        entered.set()
        release.wait(4)
    src = source.UdpLiveSource(clock=lambda: 100, log=log)
    src._opened_at = 1
    rx = session.ReceiveSession(src, folder=tmp_path)
    rx.phase = 'waiting_picture'
    reader = threading.Thread(target=rx.snapshot)
    reader.start()
    assert entered.wait(2)
    stop = threading.Thread(target=rx.stop)
    stop.start()
    try:
        stop.join(.5)
        reader.join(.5)
        assert not stop.is_alive() and not reader.is_alive()
    finally:
        release.set()
        stop.join(2)
        reader.join(2)
        rx._finish()


@pytest.mark.parametrize('count', [0, 1, None, -1, 9])
def test_bad_write_count_is_not_success(count):
    f = Mock()
    f.write.return_value = count
    w = rawwriter.RawWriter(f)
    w.offer(b'123', time.monotonic())
    w.end()
    ok, cause = w.wait_done(time.monotonic() + 2)
    assert ok is False and 'writ' in cause
    f.close.assert_called_once()


@pytest.mark.parametrize('point', ['construct', 'start', 'started'])
def test_cli_launch_failure_closes_everything(tmp_path, monkeypatch, capsys, point):
    sock, sink = Mock(), Mock()
    monkeypatch.setattr(recv, '_link_address', lambda *a: 'fake')
    monkeypatch.setattr(recv, '_open_socket', lambda *a: sock)
    monkeypatch.setattr(recv, '_receive', Mock(side_effect=AssertionError))
    deny(monkeypatch, 'recv-rawwrite', point)
    assert recv.record_live('fake', 0, 0, tmp_path / 'a.h264', 1, 1, [sink]) == 1
    assert not list(tmp_path.iterdir())
    sock.close.assert_called_once()
    sink.close.assert_called_once()
    out = capsys.readouterr().out
    assert 'recv-rawwrite' in out and 'Recorded' not in out



@pytest.mark.parametrize('cli', [True, False])
def test_real_open_deadline_then_late_close(tmp_path, monkeypatch, cli):
    original = Path.open
    release = threading.Event()
    files = []

    def blocked(path, mode='r', *a, **k):
        if mode == 'xb':
            assert release.wait(10)
        f = original(path, mode, *a, **k)
        files.append(f)
        return f

    rx = live(tmp_path)
    monkeypatch.setattr(Path, 'open', blocked)
    t = time.monotonic()
    try:
        if cli:
            with pytest.raises(OSError, match='5 s limit'):
                recv._Recorder(tmp_path / 'late.h264')
        else:
            assert not rx.set_record(True)[0]
            snap = rx.snapshot()
            assert not snap['recording'] and not snap['recordings']
            assert '5 s limit' in snap['detail']
        assert 4.9 <= time.monotonic() - t < 7
        assert not files
    finally:
        release.set()
        eventually(lambda: files and files[0].closed)
        rx._finish()
    assert len(list(tmp_path.glob('*.h264'))) == 1


def test_three_cancelled_creates_still_count_until_closed(tmp_path, monkeypatch):
    rx = live(tmp_path)
    release = threading.Event()
    made = []
    init = record.Recording.__init__

    def delayed(rec, *a, **k):
        init(rec, *a, **k)
        made.append(rec)
        assert release.wait(6)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(record.Recording, '__init__', delayed)
            for i in range(3):
                assert not rx.set_record(True, wait=False)[0]
                eventually(lambda: len(made) == i + 1)
                assert rx.set_record(False)[0]
            assert not rx.set_record(True)[0]
            assert len(made) == 3
            assert rx.snapshot()['recordings'][0]['result'] == 'refused'
    finally:
        release.set()
        for job in rx._jobs:
            assert job.done.wait(3)
    assert all(r._writer._file.closed and r.path.exists() for r in made)
    assert rx.set_record(True)[0]
    rx._on_unit(VIDEO, time.monotonic())
    rx._finish()
    assert [r['result'] for r in rx.snapshot()['recordings']] == ['refused', 'saved']


def test_failure_before_write_with_no_more_arrivals(tmp_path, monkeypatch):
    rx = live(tmp_path)
    assert rx.set_record(True)[0]
    writer = rx._rec._writer
    monkeypatch.setattr(rawwriter, 'deque', Mock(side_effect=MemoryError('batch')))
    rx._on_unit(VIDEO, time.monotonic())
    eventually(lambda: rx.snapshot()['recordings'])
    row, = rx.snapshot()['recordings']
    assert row['result'] == 'failed' and 'batch' in row['detail']
    assert writer.accepted == len(VIDEO) and writer.written == 0
    rx._finish()
    eventually(lambda: writer._file.closed)


def test_silent_reporter_is_an_error(tmp_path, monkeypatch):
    rx = live(tmp_path)
    monkeypatch.setattr(rx, '_report', lambda *a: None)
    assert rx.set_record(True)[0]
    rx._on_unit(VIDEO, time.monotonic())
    rx._finish()
    row, = rx.snapshot()['recordings']
    assert row['result'] == 'failed' and 'without a result' in row['detail']


def test_a_failed_batch_stops_before_a_second_batch_and_still_closes():
    class Broken(Exception):
        def __str__(self):
            raise ValueError('formatter')

    entered, release = threading.Event(), threading.Event()

    def fail(data):
        entered.set()
        assert release.wait(3)
        raise Broken()

    f = Mock()
    f.write.side_effect = fail
    f.close.side_effect = ValueError('close too')
    w = rawwriter.RawWriter(f)
    w.offer(b'first', 0)
    try:
        assert entered.wait(2)
        assert not w.offer(b'second', .2)
        w.end()
    finally:
        release.set()
    ok, detail = w.wait_done(time.monotonic() + 3)
    assert ok is False and 'Broken' in detail
    f.write.assert_called_once_with(b'first')
    f.close.assert_called_once()
    assert w.accepted == 11 and w.written == 0


@pytest.mark.parametrize('cli', [True, False])
def test_seven_bytes_written_never_saved(tmp_path, monkeypatch, capsys, cli):
    original = Path.open

    def short(path, mode='r', *a, **k):
        f = original(path, mode, *a, **k)
        if mode == 'xb':
            return Mock(write=lambda data: f.write(data[:7]), close=f.close, fileno=f.fileno)
        return f

    monkeypatch.setattr(Path, 'open', short)
    data = VIDEO.ljust(43733, b'x')
    if cli:
        sock = Mock()
        monkeypatch.setattr(recv, '_link_address', lambda *a: 'fake')
        monkeypatch.setattr(recv, '_open_socket', lambda *a: sock)

        def deliver(sock, recorder, *args):
            recv._deliver(data, time.monotonic(), recorder, [])
            return 0

        monkeypatch.setattr(recv, '_receive', deliver)
        path = tmp_path / 'cli.h264'
        assert recv.record_live('fake', 0, 0, path, 1, 1) == 1
        out = capsys.readouterr().out
        assert out.count('short write') == 1 and 'Recorded' not in out
        sock.close.assert_called_once()
    else:
        rx = live(tmp_path)
        assert rx.set_record(True)[0]
        rx._on_unit(data, time.monotonic())
        rx._finish()
        row, = rx.snapshot()['recordings']
        assert row['result'] == 'failed' and 'short write' in row['detail']
        path = Path(row['file'])
    assert path.read_bytes() == data[:7]


def test_stop_during_session_launch_then_real_restart(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    app = api.ReceiveApi(folder=str(tmp_path), platform='win32', ffmpeg=lambda: None,
                         make_source=lambda: SimpleNamespace(ready=lambda: False))
    original = threading.Thread.start

    def delay(thread):
        if thread.name == 'recv-session':
            entered.set()
            assert release.wait(4)
        original(thread)

    results = []
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, 'start', delay)
        worker = threading.Thread(target=lambda: results.append(app._begin('live', False, True)))
        worker.start()
        try:
            assert entered.wait(2)
            assert not app._begin('live', False, True)['ok']
            app.stop()
        finally:
            release.set()
            worker.join(3)
    assert results[0]['ok']
    app._rx._thread.join(3)
    assert not session.receiving() and not list(tmp_path.glob('*.h264'))
    try:
        assert app._begin('live', False, False)['ok']
    finally:
        app._close(wait=2)
    assert not session.receiving()


@pytest.mark.parametrize('point', ['construct', 'start', 'started'])
def test_preview_handoff_start_fails_cleanly(tmp_path, monkeypatch, point):
    preview = Mock()
    rx = session.ReceiveSession(None, folder=tmp_path, ffmpeg='fake', make_preview=lambda *_: preview)
    deny(monkeypatch, 'recv-preview-hand', point)
    rx.start()
    rx._thread.join(3)
    assert not rx.running() and not session.receiving() and rx.hub.closed
    assert rx.phase == 'error' and 'recv-preview-hand' in rx.snapshot()['detail']
    preview.close.assert_called_once()


@pytest.mark.parametrize('cancel', [True, False])
def test_cancel_before_and_after_conversion_decision(tmp_path, cancel, monkeypatch):
    rec = record.Recording(tmp_path)
    rec.write(VIDEO, time.monotonic())
    target = rec.path.with_suffix('.mp4')

    monkeypatch.setattr(rec, '_verify', lambda *a: None)  # simulated movie

    def convert(*a, **k):
        k['stdout'].write(VIDEO)
        if cancel:
            rec.cancel_conversion()
        return Mock(returncode=0, stderr=b'')

    status, path, detail = rec.finish('fake', 24, run=convert)
    rec.cancel_conversion()
    assert status == ('failed' if cancel else 'saved')
    assert Path(path) == (rec.path if cancel else target)
    assert rec.path.read_bytes() == VIDEO and target.exists() != cancel
    if cancel:
        assert 'cancelled' in detail and rec.path.read_bytes() == VIDEO


def test_reverse_completion_keeps_the_later_file(tmp_path, monkeypatch):
    rx = live(tmp_path)
    assert rx.set_record(True)[0]
    first = rx._rec
    rx._on_unit(VIDEO, time.monotonic())
    release = threading.Event()
    original = first.finish

    def hold(*args):
        assert release.wait(6)
        return original(*args)

    monkeypatch.setattr(first, 'finish', hold)
    try:
        assert rx.set_record(False)[0]
        assert rx.set_record(True)[0]
        second = rx._rec
        rx._on_unit(VIDEO, time.monotonic())
        rx.set_record(False)
        eventually(lambda: rx.snapshot()['recordings'])
        assert rx.snapshot()['recordings'][0]['file'] == str(second.path)
    finally:
        release.set()
        rx._finish()
    assert rx.snapshot()['record_file'] == str(second.path)
    assert [r['file'] for r in rx.snapshot()['recordings']] == [str(second.path), str(first.path)]


def test_broken_console_and_sink_still_close_remaining_resources(tmp_path, monkeypatch):
    sock, first, last = Mock(), Mock(), Mock()
    first.close.side_effect = ValueError('sink')
    monkeypatch.setattr(recv, '_link_address', lambda *a: 'fake')
    monkeypatch.setattr(recv, '_open_socket', lambda *a: sock)
    monkeypatch.setattr(recv, 'print', Mock(side_effect=BrokenPipeError()), raising=False)
    with pytest.raises(BrokenPipeError):
        recv.record_live('fake', 0, 0, tmp_path / 'empty.h264', 1, 1, [first, last])
    for resource in (sock, first, last):
        resource.close.assert_called_once()
    assert list(tmp_path.iterdir()) == [tmp_path / 'empty.h264']
    assert (tmp_path / 'empty.h264').read_bytes() == b'' and not rawwriter.ended_writers()


def test_counted_write_is_visible_before_close(tmp_path):
    path = tmp_path / 'first.h264'
    writer = rawwriter.RawWriter.create(path, 5, time.monotonic)
    try:
        assert not writer.offer(VIDEO, time.monotonic())
        eventually(lambda: writer.written == len(VIDEO))
        # A process exit can discard a Python buffer before close gets a turn.
        assert path.read_bytes() == VIDEO
    finally:
        writer.end()
        assert writer.wait_done(time.monotonic() + 5)[0]


def test_unknown_retry_does_not_hide_a_failed_open(tmp_path, monkeypatch):
    rx = live(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(rx, '_create', Mock(side_effect=OSError('destination unavailable')))
        assert not rx.set_record(True)[0]
    assert rx.set_record(True)[0]
    rx._on_unit(b'\0\0\1\x67\0\0\1\x65\x80', time.monotonic())
    rx.stop()
    rx._finish()
    state = rx.snapshot()
    row, = state['recordings']
    assert row['result'] == 'unknown' and Path(row['file']).is_file()
    assert state['message'] == 'shell.rx_msg_record_failed' and 'destination unavailable' in state['detail']


def test_delayed_run_log_line_stays_with_its_start(tmp_path, monkeypatch):
    from gui.recv import runlog, share_switch

    sl = SimpleNamespace(LOG={}, logs_folder=lambda: tmp_path)
    monkeypatch.setattr(runlog, '_launcher', lambda: sl)
    monkeypatch.setattr(runlog, '_CUR', {'path': None})
    first = runlog.begin('first')
    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    def gated(text):
        entered.set()
        release.wait(5)
        share_switch.run_log(text)
        done.set()

    runlog.post(gated, 'first warning')
    try:
        assert entered.wait(3)
        second = runlog.begin('second')
    finally:
        release.set()
    assert done.wait(3)
    runlog.post(share_switch.run_log, 'second warning', wait=3)
    assert 'first warning' not in second.read_text()
    assert 'second warning' in second.read_text()
    assert 'first warning' in first.read_text() and 'second warning' not in first.read_text()
