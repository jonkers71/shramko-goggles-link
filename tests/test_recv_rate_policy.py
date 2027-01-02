"""Automatic MP4 timing policy. Synthetic arrivals and the bundled Annex B clip only."""
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gui.recv import record, session
from gui.recv.ingress import Ingress
from test_recv_verified_copy import FFMPEG

CLIP = (Path(__file__).resolve().parents[1] / 'mac-app/player-recorder/Tests/GogglesLinkPlaybackTests/Fixtures'
        / 'a_idr_start.h264').read_bytes()
STARTS = [m.start() for m in re.finditer(b'\x00\x00\x00?\x01[\x41\x65]', CLIP)]
UNITS = [CLIP[a:b] for a, b in zip([0] + STARTS[1:], STARTS[1:] + [len(CLIP)])]


@pytest.mark.parametrize('rate', [None, 0, -1, float('nan'), float('inf'), True, 0.0001])
def test_no_known_rate_keeps_raw_and_never_runs_converter(tmp_path, rate):
    rec = record.Recording(tmp_path)
    rec.write(CLIP, time.monotonic())
    run = Mock(side_effect=AssertionError('unknown timing must fail before conversion'))
    word, path, detail = rec.finish('unused-converter', rate, run=run, require_mp4=True)
    assert word == 'failed' and 'No known recording frame rate' in detail
    assert Path(path).read_bytes() == CLIP and not list(tmp_path.glob('*.mp4'))
    run.assert_not_called()


@pytest.mark.parametrize('case', ['unknown', 'session', 'measured', 'paused', 'drift', 'source', 'invalid'])
def test_measured_session_and_per_picture_priority(tmp_path, case):
    if case != 'unknown' and not FFMPEG:
        pytest.skip('real MP4 conversion and timestamp checks require FFmpeg and FFprobe')
    # Unknown timing must fail before launching a converter, even on hosts without FFmpeg.
    converter = 'unused-converter' if case == 'unknown' else FFMPEG
    ingress = Ingress(waiting=lambda: ([], 0))
    rx = session.ReceiveSession(SimpleNamespace(ingress=ingress), folder=tmp_path, ffmpeg=converter, require_mp4=True)
    rx.phase = 'live'
    now = time.monotonic()
    if case != 'unknown':
        for i in range(20):
            rx._on_unit(UNITS[i], now + i / 25)
    assert rx.set_record(True)[0]
    pts = []
    tick = 1_000_000
    size = 6 if case in ('session', 'unknown') else len(UNITS)
    for i, unit in enumerate(UNITS[:size]):
        tick += 30000 + (i % 7) * 1091
        pts.append(tick)
        pos = ingress.step()
        stamp = tick if case == 'source' else 0 if case == 'invalid' else None
        ingress.give(pos, pos, size=len(unit), pts=stamp)
        dt = i / (25 if case == 'session' else 30)
        if case == 'drift':
            dt += i * i / 36000
        if case == 'paused' and i >= 22:
            if i == 22:
                # Advance the synthetic arrival clock only after the disk has drained.
                before = time.monotonic()
                while rx._rec._writer.written != rx._rec.bytes and time.monotonic() - before < 3:
                    time.sleep(.001)
            dt += 5
        rx._on_unit(unit, now + 20 / 25 + dt)
    rx.stop()
    rx._finish()
    state = rx.snapshot()
    row, = state['recordings']
    path = Path(row['file'])
    raw, = tmp_path.glob('*.h264')
    assert raw.read_bytes() == b''.join(UNITS[:size])
    print(case, row)
    if case == 'unknown':
        assert row['result'] == 'failed' and path == raw and not list(tmp_path.glob('*.mp4'))
        assert 'No known recording frame rate' in state['detail'] and str(raw) in state['detail']
        return
    assert path.suffix == '.mp4' and row['result'] in ('unknown', 'saved')
    probe = os.environ.get('SHRAMKO_FFPROBE') or str(Path(FFMPEG).with_name('ffprobe'))
    info = json.loads(subprocess.check_output([probe, '-v', 'error', '-show_entries',
                                             'packet=pts_time:stream=nb_frames', '-of', 'json', path]))
    actual = [float(p['pts_time']) for p in info['packets']]
    assert len(actual) == size
    if case == 'source':
        assert 'source timestamps' in row['detail']
        assert actual == pytest.approx([(p - pts[0]) / 1e6 for p in pts], abs=1e-6)
    else:
        origin = 'session' if case == 'session' else 'recording'
        expected = 25 if case == 'session' else (size - 1) / dt if case == 'drift' else 30
        assert 'nominal' in row['detail'] and origin in row['detail']
        assert actual[-1] == pytest.approx((size - 1) / expected, abs=.001)


def test_b_picture_cannot_be_timed_as_ordered(tmp_path):
    rec = record.Recording(tmp_path)
    rec.write(UNITS[0], 0, pts=500)
    # first_mb_in_slice=0 and slice_type=1 (B). No presentation-order proof.
    rec.write(b'\x00\x00\x01\x41\xa0', .04, pts=40500)
    run = Mock()
    word, path, detail = rec.finish('unused-converter', 25, run=run)
    assert word == 'failed' and 'reordered' in detail and Path(path).is_file()
    run.assert_not_called()
