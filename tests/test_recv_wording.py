"""Offline wording controls. Use the actual recording job, status and result history."""
import json
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

import recv
from gui.recv import session
from test_recv_ingress import IDR
from test_recv_verified_copy import FFMPEG, clip as movie_fixture

clip = movie_fixture
ROOT = Path(__file__).resolve().parents[1]
CHECKED = 'MP4 saved and playback verified. Recording completeness is unknown.'


@pytest.mark.parametrize('case,word', [
    ('checked', 'unknown'), ('complete', 'saved'), ('loss', 'incomplete'),
    ('raw', 'unknown'), ('no-proof', 'unknown'), ('cut', 'failed'),
    ('empty', 'unknown'), ('fault', 'failed'), ('report', 'failed'),
])
def test_file_claim_requires_the_finished_verified_movie(tmp_path, clip, monkeypatch, case, word):
    monkeypatch.syspath_prepend(str(ROOT / 'mac-app/backend'))
    import gl_receive
    rx = session.ReceiveSession(None, folder=tmp_path, ffmpeg=None if case == 'raw' else FFMPEG)
    rx.phase = 'live'
    assert rx.set_record(True)[0]
    rec = rx._rec
    rx._rate = lambda: 24  # One burst. Supply an established session rate for the wording cases.
    if case != 'complete':
        rec.uncertainty = 'coverage unproved'
    if case == 'loss':
        rec.loss = 'missing pictures'
    if case == 'fault':
        monkeypatch.setattr(rec, '_verify', Mock(side_effect=ValueError('verification failed')))
    if case == 'no-proof':
        monkeypatch.setattr(rec, '_verify', lambda *args: None)
    if case == 'report':
        monkeypatch.setattr(rx, '_report', Mock(side_effect=RuntimeError('report failed')))
    data = b'' if case == 'empty' else clip[:-200] if case == 'cut' else clip
    if data:
        rx._on_unit(data, time.monotonic())
    rx.stop()
    rx._finish()
    state = rx.snapshot()
    row, = state['recordings']
    assert set(row) == {'file', 'detail', 'result'}
    assert row['result'] == word
    assert rec.path.read_bytes() == data
    line = gl_receive.status(rx, None, Mock(dropped=0))
    assert line['recordings'] == [row] and line['detail'] == state['detail']
    assert line['message'] == ('saved' if word == 'saved' else 'record_' + word)
    assert gl_receive.outcome_code(line, False) == (0 if word == 'saved' else 1)
    if case == 'checked':
        assert row['file'].endswith('.unknown.mp4') and Path(row['file']).stat().st_size
        assert row['detail'] == CHECKED + ' coverage unproved Measured session rate: 24.000 fps (nominal).'
        assert line['detail'] == row['detail'] + ' File: ' + row['file']
    else:
        assert CHECKED not in json.dumps(line)


@pytest.mark.parametrize('case', ['raw', 'incomplete', 'empty', 'failed'])
def test_console_does_not_promise_playback(tmp_path, monkeypatch, capsys, case):
    monkeypatch.setattr(recv, '_link_address', lambda *a: 'fixture')
    monkeypatch.setattr(recv, '_open_socket', lambda *a: Mock())

    def feed(sock, rec, *args):
        if case != 'empty':
            rec.write(IDR, 0)
        if case == 'failed':
            rec.failed = 'disk'
            rec.check_store()
        rec.dropped = int(case == 'incomplete')
        return 0

    monkeypatch.setattr(recv, '_receive', feed)
    rc = recv.record_live('fixture', 0, 0, tmp_path / 'raw.h264', 1, 1)
    text = capsys.readouterr().out
    assert rc == (0 if case == 'raw' else 1)
    assert CHECKED not in text and 'VLC plays' not in text
    assert ('Raw recorded' in text) == (case == 'raw')
    assert {'raw': 'Playback was not checked', 'empty': 'No picture', 'failed': 'Recording failed',
            'incomplete': 'Raw capture incomplete'}[case] in text
    if case == 'incomplete':
        assert f'exit {rc}.' in text and 'exit 0' not in text
        assert str(tmp_path / 'raw.h264') in text
        assert (tmp_path / 'raw.h264').read_bytes() == IDR


PICTURELESS = [b'', b'\0\0\0\1\x09\xf0', b'\0\0\1\x67\x42\0\x1e\0\0\1\x68\xce', b'unrecognised']


@pytest.mark.parametrize('data', PICTURELESS, ids=['empty-unit', 'aud', 'sps-pps', 'unrecognised'])
def test_console_rejects_a_recording_without_detected_pictures(tmp_path, monkeypatch, capsys, data):
    monkeypatch.setattr(recv, '_link_address', lambda *a: 'fixture')
    monkeypatch.setattr(recv, '_open_socket', lambda *a: Mock())

    def feed(sock, rec, *args):
        rec.write(data, 0)
        return 0

    monkeypatch.setattr(recv, '_receive', feed)
    path = tmp_path / 'raw.h264'
    rc = recv.record_live('fixture', 0, 0, path, 1, 1)
    text = capsys.readouterr().out
    assert path.read_bytes() == data
    assert rc == 1, text
    assert 'No picture' in text and str(path) in text.split('No picture')[-1]
    assert ('Check the empty recording path: %s' % path in text) == (not data)
    assert 'Raw recorded' not in text and 'Raw H.264 file' not in text
    assert 'corrupt' not in text and 'unplayable' not in text


@pytest.mark.parametrize('data', [None, *PICTURELESS], ids=['none', 'empty-unit', 'aud', 'sps-pps', 'unrecognised'])
def test_pictureless_session_reports_the_retained_file(tmp_path, monkeypatch, data):
    monkeypatch.syspath_prepend(str(ROOT / 'mac-app/backend'))
    import gl_receive
    rx = session.ReceiveSession(None, folder=tmp_path, ffmpeg=None)
    rx.phase = 'live'
    assert rx.set_record(True)[0]
    if data is not None:
        rx._on_unit(data, time.monotonic())
    rx.stop()
    rx._finish()
    line = gl_receive.status(rx, None, Mock(dropped=0))
    assert gl_receive.outcome_code(line, False) == 1, line
    row, = line['recordings']
    assert row['result'] == 'unknown' and line['message'] == 'record_unknown'
    assert 'picture' in row['detail'] and row['file'] in line['detail']
    assert CHECKED not in line['detail']
    # The window starts at the first SPS and adds a recovery point when needed.
    expected = session.h264.with_recovery_point(data) if data and session.h264.has_sps(data) else b''
    assert Path(row['file']).read_bytes() == expected


def test_desktop_history_and_summary():
    if not shutil.which('node'):
        pytest.skip('Node is unavailable')
    subprocess.run(['node', 'tests/rx_wording.js'], cwd=ROOT, check=True)


def test_catalogue_and_mac_wording():
    for path in (ROOT / 'gui/ui/i18n').glob('*.json'):
        strings = json.loads(path.read_text(encoding='utf-8'))
        checked = strings['shell.rx_verified_unknown']
        assert checked and checked != strings['shell.rx_msg_record_unknown']
        if path.stem == 'en':
            assert checked == CHECKED
            assert strings['shell.rx_msg_record_incomplete'].startswith('Recording incomplete')
    app = ROOT / 'mac-app/app'
    assert CHECKED in (app / 'Sources/GogglesLink/ReceiveTab.swift').read_text(encoding='utf-8')
    assert CHECKED in (app / 'Resources/de.lproj/Localizable.strings').read_text(encoding='utf-8')


# A start bit alone counts a picture. A recording also needs readable settings before it.
_HEADER = bytes.fromhex('0000016764000bacb416276022000003000200000300601e285540')
_PARAMETER = bytes.fromhex('00000168ef0fcb')
_START = bytes.fromhex('00000165888411ffdae3')


@pytest.mark.parametrize('units', [
    [b'\0\0\1\x65\x80'],
    [b'', b'\0\0\1\x65\x80', b''],
    [b'\0\0\1\x67\0\0\1\x65\x80'],
    [b'\0\0\1\x67\x42\0\x1e\0\0\1\x65\x80'],
    [_HEADER, _START],
    [_HEADER + b'\0\0\1\x68\xce' + _START],
    [_HEADER + _PARAMETER + b'\0\0\1\x65\x80'],
    [_HEADER + _PARAMETER + b'\0\0\1\x65\xb4\x01'],
    [_START + _HEADER + _PARAMETER + _START],
    [_START, _HEADER + _PARAMETER + _START],
    [_HEADER, _PARAMETER, _START],
    [_HEADER + _PARAMETER + _START],
], ids=['slice', 'mixed', 'short', 'level', 'no-pps', 'short-pps', 'short-slice', 'wrong-pps',
        'late', 'next', 'separate', 'together'])
@pytest.mark.parametrize('route', ['file', 'both', 'raw'])
def test_recording_needs_settings_before_the_picture(tmp_path, monkeypatch, capsys, route, units):
    data = b''.join(units)
    good = data == _HEADER + _PARAMETER + _START
    if route == 'raw':
        from gui.recv.h264 import RECOVERY_POINT_SEI
        from gui.recv.record import Recording

        rec = Recording(tmp_path)
        for i, unit in enumerate(units):
            rec.write(unit, i / 30)
        result, path, reason = rec.finish(None)
        expected = data[data.find(_HEADER):] if units[0] == _START else data
        if b'\0\0\1\x67' not in data:
            expected = b''
        if units[0] == _HEADER:
            expected = _HEADER + RECOVERY_POINT_SEI + b''.join(units[1:])
        assert Path(path).read_bytes() == expected
        if good:
            assert result == 'saved'
        elif not expected or data.startswith(_START):
            assert result == 'incomplete' and 'SPS' in reason
        else:
            assert result == 'unknown' and 'header' in reason
        return

    monkeypatch.setattr(recv, '_link_address', lambda *a: 'fixture')
    monkeypatch.setattr(recv, '_open_socket', lambda *a: Mock())
    sink = Mock(url='fake', units=len(units), dropped=0, format=next(iter(recv.FORMAT_NAMES)))

    def feed(sock, rec, duration, timeout, streams):
        for i, unit in enumerate(units):
            recv._deliver(unit, i / 30, rec, streams)
        return 0

    monkeypatch.setattr(recv, '_receive', feed)
    path = tmp_path / 'test.h264'
    code = recv.record_live('fixture', 0, 0, path, 1, 1, [sink] if route == 'both' else [])
    text = capsys.readouterr().out
    assert path.read_bytes() == data
    if route == 'both':
        assert [call.args[0] for call in sink.write.call_args_list] == units
        sink.close.assert_called_once()
    if good:
        assert code == 0 and 'Raw recorded' in text and 'Playback was not checked' in text
    else:
        assert code == 1, text
        assert 'header' in text and str(path) in text.split('header')[-1]
        assert 'Raw recorded' not in text and 'Raw H.264 file' not in text and '-c copy' not in text
