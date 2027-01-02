"""Offline Screen Cast clock. Compare every packet with its input time and every decoded picture with the raw."""
import io
import json
import os
import struct
import subprocess
from array import array
from pathlib import Path

import pytest

from gui.recv import mp4clock, sourceclock
from test_recv_verified_copy import FFMPEG, clip as movie_fixture

clip = movie_fixture
PTS = array('Q', [(1 << 63) + i * 41000 + (i % 3) * 5017 for i in range(48)])


def remaining():
    return 30


def remux(path, clip):
    subprocess.run([FFMPEG, '-v', 'error', '-n', '-r', '24', '-f', 'h264', '-i', '-', '-map', '0:v:0',
                    '-c', 'copy', '-copyinkf', '-video_track_timescale', '1000000', '-movie_timescale',
                    '1000000', '-use_editlist', '0', str(path)], input=clip, check=True, timeout=30)
    return path.read_bytes()


@pytest.fixture(scope='module')
def stage(tmp_path_factory, clip):
    return remux(tmp_path_factory.mktemp('screen') / 'staged.mp4', clip)


def test_equal_size_samples(tmp_path, clip):
    key = subprocess.check_output([FFMPEG, '-v', 'error', '-f', 'h264', '-i', '-', '-frames:v', '1',
                                   '-c', 'copy', '-f', 'h264', '-'], input=clip, timeout=30)
    data = remux(tmp_path / 'equal.mp4', key * 3)
    pts = array('Q', [0, 20000, 90000])
    movie = io.BytesIO(data)
    sourceclock.apply(movie, pts, remaining)
    sourceclock.verify(movie, pts, remaining)


def test_every_picture(tmp_path, stage, clip):
    path = tmp_path / 'staged.mp4'
    path.write_bytes(stage)
    with path.open('r+b', buffering=0) as movie:
        sourceclock.apply(movie, PTS, remaining)
    with path.open('rb') as movie:
        sourceclock.verify(movie, PTS, remaining)
        assert movie.tell() == 0

    # No changes to any media payload or its file offset.
    data = path.read_bytes()
    assert data[:stage.index(b'moov') - 4] == stage[:stage.index(b'moov') - 4]

    def decode(fmt, source, payload=None):
        return subprocess.check_output([FFMPEG, '-v', 'error', '-xerror', '-threads', '1', '-f', fmt, '-i', source,
                                        '-fps_mode', 'passthrough', '-f', 'rawvideo', '-'], input=payload, timeout=30)

    raw = decode('h264', '-', clip)
    assert len(raw) == len(PTS) * 320 * 180 * 3 // 2 and decode('mp4', str(path)) == raw
    probe = os.environ.get('SHRAMKO_FFPROBE') or Path(FFMPEG).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
    if not Path(probe).is_file():
        pytest.skip('set SHRAMKO_FFPROBE for independent timestamp readback')
    report = json.loads(subprocess.check_output([probe, '-v', 'error', '-of', 'json', '-show_entries',
                                                'packet=pts,dts,duration:stream=time_base,duration_ts', str(path)],
                                               timeout=30))
    expected = [t - PTS[0] for t in PTS]
    end = expected[-1] + expected[-1] - expected[-2]
    assert report['streams'][0]['time_base'] == '1/1000000'
    assert report['streams'][0]['duration_ts'] == end
    assert [p['pts'] for p in report['packets']] == expected
    assert [p['dts'] for p in report['packets']] == expected
    assert [p['duration'] for p in report['packets']] == [b - a for a, b in zip(expected, expected[1:] + [end])]


@pytest.mark.parametrize('case', ['too short', 'count', 'duplicate', 'reverse', 'overflow', 'moof', 'ctts',
                                   'edts', 'codec', 'tail', 'scale', 'tkhd', 'mvhd', 'mdhd', 'stts', 'stsz',
                                   'stsc', 'stco', 'count-field'])
def test_refuse_before_any_write(stage, case):
    data, pts = bytearray(stage), PTS[:]
    if case == 'too short':
        pts = pts[:1]
    elif case == 'count':
        pts.pop()
    elif case in ('duplicate', 'reverse'):
        pts[1] = pts[0] - int(case == 'reverse')
    elif case == 'overflow':
        pts[-1] += 1 << 31
    elif case == 'tail':
        data.extend(struct.pack('>I4s', 8, b'free'))
    elif case in ('moof', 'ctts', 'edts', 'codec'):
        marker = dict(moof=b'free', ctts=b'stss', edts=b'tkhd', codec=b'avc1')[case]
        pos = data.rindex(marker)
        data[pos:pos + 4] = b'hvc1' if case == 'codec' else case.encode()
    else:
        tag = {'scale': b'mdhd', 'count-field': b'stsz'}.get(case, case.encode())
        pos = data.rindex(tag) + {'scale': 16, 'tkhd': 24, 'stts': 16, 'stsz': 16,
                                  'count-field': 12, 'stsc': 16, 'stco': 12}.get(case, 20)
        data[pos + 3] ^= 1
    movie = io.BytesIO(data)
    with pytest.raises(ValueError, match='clock'):
        sourceclock.apply(movie, pts, remaining)
    assert movie.getvalue() == data


def test_same_duration_wrong_middle_picture(stage):
    movie = io.BytesIO(stage)
    sourceclock.apply(movie, PTS, remaining)
    mp4clock.verify(movie, len(PTS), remaining)
    other = PTS[:]
    other[17] += 1
    with pytest.raises(ValueError, match='clock'):
        sourceclock.verify(movie, other, remaining)


def test_deadline_and_short_write(stage):

    class ShortWrite(io.BytesIO):
        def write(self, data):
            return super().write(data[:-1])

    with pytest.raises(OSError):
        sourceclock.apply(ShortWrite(stage), PTS, remaining)

    def expired():
        raise TimeoutError('existing deadline')

    with pytest.raises(TimeoutError):
        sourceclock.apply(io.BytesIO(stage), PTS, expired)
    with pytest.raises(TimeoutError):
        sourceclock.verify(io.BytesIO(stage), PTS, expired)
