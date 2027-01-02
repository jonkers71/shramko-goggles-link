"""A missing MP4 converter is different from selecting raw output. Offline, no device."""
import io
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gui.recv.session import ReceiveSession
from test_recv_api import make_api as api_fixture
from test_recv_ingress import IDR

make_api = api_fixture


@pytest.mark.parametrize('route', ['desktop', 'mac'])
@pytest.mark.parametrize('case', ['complete', 'unknown', 'loss', 'empty'])
def test_missing_requested_converter(tmp_path, monkeypatch, make_api, route, case):
    data = b'' if case == 'empty' else IDR

    def receive(rx):
        # Drive the real recording worker synchronously from the session's start seam.
        # A converter available at preflight can disappear before the receiver starts.
        rx.ffmpeg = None
        rx.phase = 'live'
        rx._prepare()
        if not rx.snapshot()['recording']:
            assert rx.set_record(True)[0]  # Record pressed after starting the preview
        if case == 'unknown':
            rx._rec.uncertainty = 'coverage unknown'
        elif case == 'loss':
            rx._rec.loss = 'missing picture'
        if data:
            rx._on_unit(data, time.monotonic())
        rx.stop()
        rx._finish()

    monkeypatch.setattr(ReceiveSession, 'start', receive)
    initial = case in ('complete', 'empty')
    if route == 'desktop':
        api = make_api(ffmpeg=lambda: None)
        assert api._begin('live', False, initial)['ok']
        state = api.state()
    else:
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'mac-app/backend'))
        import gl_receive
        monkeypatch.setattr(gl_receive, 'gl_backend', Mock())
        monkeypatch.setattr(gl_receive, 'add_core_to_path', Mock())
        monkeypatch.setattr(gl_receive, 'take_guard', Mock())
        monkeypatch.setattr(gl_receive, 'signal', Mock())
        monkeypatch.setattr(gl_receive, 'choose_source', lambda *_: SimpleNamespace(name='fake', dropped=0))
        monkeypatch.setattr(gl_receive, 'find_ffmpeg', lambda: sys.executable if initial else None)
        monkeypatch.setattr(sys, 'stdout', SimpleNamespace(buffer=io.BytesIO()))
        events = Mock()
        args = [gl_receive.CONSENT_FLAG, '--folder', str(tmp_path)] + (['--record'] if initial else [])
        code = gl_receive.main(args, events)
        state = [call.kwargs for call in events.emit.call_args_list if call.args == ('receive',)][-1]
    row, = state['recordings']
    assert row['result'] == 'failed', row
    assert 'ffmpeg' in row['detail'].lower() and 'MP4' in row['detail']
    assert state['message'].endswith('record_failed') and 'saved' not in state['detail'].lower()
    path = Path(row['file'])
    assert path.suffix == '.h264' and path.read_bytes() == data
    assert not list(path.parent.glob('*.mp4'))
    if route == 'mac':
        assert code == gl_receive.EXIT_PROBLEM


def test_deliberate_raw_still_works(tmp_path):
    rx = ReceiveSession(None, ffmpeg=None, folder=tmp_path)
    rx.phase = 'live'
    assert rx.set_record(True)[0]
    rx._on_unit(IDR, time.monotonic())
    rx.stop()
    rx._finish()
    row, = rx.snapshot()['recordings']
    assert row['result'] == 'saved' and Path(row['file']).read_bytes() == IDR
