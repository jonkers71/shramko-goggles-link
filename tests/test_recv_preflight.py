"""Check application startup order on simulated sources. No USB or adb."""
import io
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import recv
from gui.recv import preflight, rawwriter, runlog
from test_recv_api import make_api as api_fixture
from test_recv_lifecycle import live
from test_recv_ingress import IDR

make_api = api_fixture


def helper(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'mac-app/backend'))
    import gl_receive
    for name in ('gl_backend', 'add_core_to_path', 'take_guard', 'signal'):
        monkeypatch.setattr(gl_receive, name, Mock())
    monkeypatch.setattr(sys, 'stdout', SimpleNamespace(buffer=io.BytesIO()))
    return gl_receive


@pytest.mark.parametrize('route', ['desktop', 'mac'])
@pytest.mark.parametrize('case', ['missing', 'not-executable', 'bad-folder', 'preview', 'healthy', 'consent'])
def test_requested_movie_before_service(tmp_path, make_api, monkeypatch, route, case):
    occupied = tmp_path / 'occupied'
    occupied.write_bytes(b'prior')
    folder = occupied / 'video' if case == 'bad-folder' else tmp_path / 'new'
    tool = {'missing': None, 'not-executable': str(occupied), 'preview': None}.get(case, sys.executable)
    choose = Mock(return_value=None)
    valid = case in ('preview', 'healthy')
    monkeypatch.setattr(runlog, 'begin', Mock())
    if route == 'desktop':
        api = make_api(folder=folder, ffmpeg=lambda: tool, platform='darwin', service_goggles=choose)
        monkeypatch.setattr(api, '_network_first', lambda: None)
        monkeypatch.setattr(api, '_begin', lambda *args, **kw: {'ok': True})
        state = api.start({'consent': case != 'consent', 'record': case != 'preview'})
        assert state['ok'] == valid
        if not valid:
            assert state['detail']
    else:
        gl = helper(monkeypatch)
        events = Mock()
        monkeypatch.setattr(gl, 'choose_source', choose)
        monkeypatch.setattr(gl, 'find_ffmpeg', lambda: tool)
        monkeypatch.setattr(gl, 'run', Mock(return_value=0))
        args = ['--folder', str(folder)]
        if case != 'preview':
            args.append('--record')
        if case != 'consent':
            args.append(gl.CONSENT_FLAG)
        assert gl.main(args, events) == int(not valid)
        if not valid:
            failed, = [c.kwargs for c in events.emit.call_args_list if c.args == ('receive',)]
            assert failed['phase'] == 'error' and failed['detail']
            assert not failed.get('recording') and not failed.get('pictures')
            events.emit.assert_called_with('exit', code=1)
    assert choose.called == valid
    assert occupied.read_bytes() == b'prior'


@pytest.mark.parametrize('case', ['bad-folder', 'occupied', 'late-collision', 'healthy'])
def test_raw_preflight_before_socket(tmp_path, case, monkeypatch, capsys):
    existing = tmp_path / 'taken'
    existing.write_bytes(b'foreign')
    target = {'bad-folder': existing / 'x', 'occupied': existing}.get(case, tmp_path / 'flight.h264')
    select = Mock(return_value='fixture')
    sock = Mock()

    def open_socket(*args):
        if case == 'late-collision':
            target.write_bytes(b'foreign')
        return sock

    def feed(sock, rec, *args):
        rec.write(IDR, time.monotonic())
        return 0

    monkeypatch.setattr(recv, '_link_address', select)
    monkeypatch.setattr(recv, '_open_socket', open_socket)
    monkeypatch.setattr(recv, '_receive', feed)
    assert recv.record_live('fixture', 0, 0, target, 1, 1) == int(case != 'healthy')
    assert select.called == (case in ('healthy', 'late-collision'))
    assert sock.close.called == select.called
    assert existing.read_bytes() == b'foreign'
    if case == 'late-collision':
        assert target.read_bytes() == b'foreign'
    if case == 'healthy':
        assert target.read_bytes() == IDR
    else:
        assert 'Raw recorded' not in capsys.readouterr().out


@pytest.mark.parametrize('second', ['create', 'write'])
def test_two_causes_reach_the_window_and_helper(tmp_path, monkeypatch, second):
    gl = helper(monkeypatch)
    rx = live(tmp_path)
    for why in (['first create', 'second create'] if second == 'create' else ['first create']):
        with monkeypatch.context() as patch:
            patch.setattr(rx, '_create', Mock(side_effect=OSError(why)))
            assert not rx.set_record(True)[0]
    if second == 'write':
        assert rx.set_record(True)[0]
        writer = rx._rec._writer
        failed = Mock(wraps=writer._file)
        failed.write.side_effect = OSError('second write')
        writer._file = failed
        rx._on_unit(IDR, time.monotonic())
        assert writer._done.wait(2)
    rx.stop()
    rx._finish()
    for state in (rx.snapshot(), gl.status(rx, None, Mock(dropped=0))):
        assert state['message'].endswith('record_failed')
        assert 'first create' in state['detail'] and 'second ' + second in state['detail']
        assert 'could not create the file' in state['detail']
        assert len(state['recordings']) == int(second == 'write')
    assert gl.outcome_code(state, False) == 1


def test_no_stream_worker_for_known_bad_file(monkeypatch, tmp_path):
    path = tmp_path / 'occupied'
    path.write_bytes(b'sentinel')
    sink = Mock()
    monkeypatch.setattr(recv, 'StreamSink', sink)
    monkeypatch.setattr(recv, '_link_address', lambda *args: None)
    assert recv.main(['--stream', 'udp://127.0.0.1:4567', '--record', str(path)]) == 1
    assert path.read_bytes() == b'sentinel'
    sink.assert_not_called()


@pytest.mark.parametrize('cancel', [True, False])
def test_slow_check_holds_no_lock_and_cannot_start_late(make_api, monkeypatch, cancel):
    started, release = threading.Event(), threading.Event()
    choose = Mock(return_value=None)

    def slow():
        started.set()
        release.wait(3)
        return sys.executable

    api = make_api(ffmpeg=slow, platform='darwin', service_goggles=choose)
    monkeypatch.setattr(runlog, 'begin', Mock())
    if not cancel:
        monkeypatch.setattr(rawwriter, 'WAIT_LIMIT_S', 0.5)
    opts = dict(consent=True, record=True)
    replies = []
    worker = threading.Thread(target=lambda: replies.append(api.start(opts)))
    worker.start()
    try:
        assert started.wait(2)
        assert not api.state()['can_start'] and not api.start(opts)['ok']
        if cancel:
            api.stop()
            release.set()
        worker.join(2)
        assert not worker.is_alive() and not replies[0]['ok']
        assert ('cancelled' if cancel else 'within') in replies[0]['detail']
    finally:
        release.set()
    choose.assert_not_called()
    assert api.state()['can_start']


def test_unwritable_parent_before_file_creation(monkeypatch, tmp_path):
    monkeypatch.setattr(preflight.os, 'access', lambda *args: False)
    with pytest.raises(OSError, match='not writable'):
        preflight.raw(tmp_path / 'new' / 'record.h264')
    assert not (tmp_path / 'new').exists()
