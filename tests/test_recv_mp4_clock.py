"""Shared copy only. No device. Exercise the recording job and the MP4 clock separately."""
import io
import struct
import time
from pathlib import Path

import pytest

from gui.recv import session
from test_recv_verified_copy import FFMPEG, clip as movie_fixture

clip = movie_fixture


@pytest.mark.parametrize('evidence', ['clean', 'unknown', 'loss'])
@pytest.mark.parametrize('fault', ['none', 'delta', 'duration', 'missing'])
def test_clock_at_stop(tmp_path, clip, evidence, fault):
    rx = session.ReceiveSession(None, folder=tmp_path, ffmpeg=FFMPEG, require_mp4=True)
    rx._rate = lambda: 24  # One burst. Supply an established session rate for the clock challenge.
    rx.phase = 'live'
    assert rx.set_record(True)[0]
    rec = rx._rec
    if evidence == 'unknown':
        rec.uncertainty = 'coverage unproved'
    if evidence == 'loss':
        rec.loss = 'lost picture'
    convert = rec._convert
    staged = []

    def inject(argv, **kwargs):
        result = convert(argv, **kwargs)
        if argv[-1] == 'fd:':
            movie = Path(kwargs['stdout'].name)
            data = bytearray(movie.read_bytes())
            assert data.count(b'stts') == data.count(b'mdhd') == 1
            if fault == 'missing':
                offset = data.index(b'stts')
                data[offset:offset + 4] = b'free'
            elif fault != 'none':
                offset = data.index(b'stts') + 16 if fault == 'delta' else data.index(b'mdhd') + 20
                value, = struct.unpack_from('>I', data, offset)
                struct.pack_into('>I', data, offset, value + 1)
            if fault != 'none':
                movie.write_bytes(data)
            staged.append(movie)
        return result

    rec._convert = inject
    rx._on_unit(clip, time.monotonic())
    rx.stop()
    rx._finish()
    row, = rx.snapshot()['recordings']
    assert len(staged) == 1 and rec.path.read_bytes() == clip
    if fault == 'none':
        assert row['result'] == {'clean': 'saved', 'unknown': 'unknown', 'loss': 'incomplete'}[evidence]
        assert Path(row['file']).is_file() and row['file'].endswith('.mp4')
    else:
        assert row['result'] == 'failed' and 'clock' in row['detail']
        assert 'playback verified' not in row['detail'] and not rec.playable_path
        assert Path(row['file']) == rec.path and not list(tmp_path.glob('*.mp4'))


def box(kind, body, extended=False):
    if extended:
        return struct.pack('>I4sQ', 1, kind, 16 + len(body)) + body
    return struct.pack('>I4s', 8 + len(body), kind) + body


def movie(duration, runs, *, version=0, extended=False, scale=30000, issue=''):
    pack = struct.pack
    mdhd = (pack('>B3x', version) + bytes(16 if version else 8) + pack('>I', scale)
            + pack('>Q' if version else '>I', duration) + bytes(4))
    stts = pack('>II', int(issue == 'flags'), len(runs)) + b''.join(pack('>II', *r) for r in runs)
    handler = bytes(8) + (b'soun' if issue == 'audio' else b'vide') + bytes(12)

    def wrap(kind, data):
        if issue == 'no-' + kind:
            return b''
        if issue == 'short-' + kind:
            data = data[:-1]
        if issue == 'extra-' + kind:
            data += b'\0'
        return box(kind.encode(), data, extended) * (2 if issue == 'two-' + kind else 1)

    count = sum(n for n, _ in runs) + int(issue == 'wrong-count')
    stsz = pack('>III', 0, 100, count)
    table = wrap('minf', wrap('stbl', wrap('stts', stts) + wrap('stsz', stsz)))
    media = wrap('mdia', wrap('mdhd', mdhd) + wrap('hdlr', handler) + table)
    return box(b'mdat', b'sttsmdhd') + wrap('moov', wrap('trak', media))


def check(data, pictures, tick=lambda: None):
    from gui.recv import mp4clock
    mp4clock.verify(io.BytesIO(data), pictures, tick)


@pytest.mark.parametrize('extended', [False, True])
@pytest.mark.parametrize('version', [0, 1])
def test_fractional_rate_and_extended_boxes(extended, version):
    check(movie(48048, [(48, 1001)], version=version, extended=extended), 48)


def test_long_duration_is_exact_and_run_table_is_streamed():
    check(movie(5_000_000_000, [(5_000_000, 1000)], version=1), 5_000_000)
    runs = [(1, 1001), (1, 1000)] * 10000
    data = movie(20010000, runs)
    check(data, len(runs))

    class Bounded(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 65536
            return super().read(size)

    from gui.recv import mp4clock
    stream = Bounded(data)

    def deadline():
        if stream.tell() > 65536:
            raise TimeoutError('existing deadline')

    with pytest.raises(TimeoutError, match='existing deadline'):
        mp4clock.verify(stream, len(runs), deadline)


@pytest.mark.parametrize('issue', [
    'no-moov', 'no-trak', 'no-mdia', 'no-mdhd', 'no-hdlr', 'no-minf', 'no-stbl', 'no-stts',
    'two-moov', 'two-trak', 'two-mdhd', 'two-stts', 'two-stbl', 'two-hdlr',
    'no-stsz', 'two-stsz', 'short-stsz', 'extra-stsz', 'wrong-count',
    'short-mdhd', 'short-stts', 'extra-mdhd', 'extra-stts', 'audio', 'flags',
])
def test_missing_ambiguous_or_malformed_clock(issue):
    with pytest.raises(ValueError, match='clock'):
        check(movie(3003, [(3, 1001)], issue=issue), 3)


@pytest.mark.parametrize('data', [
    movie(3003, [(3, 1001)], scale=0), movie(3003, [(3, 1001)], version=2),
    movie(0, [(3, 0)]), movie(3003, [(0, 1), (3, 1001)]), movie(3002, [(1, 0), (2, 1501)]),
    movie(3003, [(1, 3003)]), movie(3003, []), movie(3004, [(3, 1001)]),
    movie(0xffffffff, [(3, 0x55555555)]), movie(3003, [(3, 1001)])[:-1],
    struct.pack('>I4sQ', 1, b'moov', 2**64 - 1), struct.pack('>I4s', 4, b'moov'),
    box(b'moov', struct.pack('>I4s', 999, b'trak')) + box(b'free', bytes(1024)),
])
def test_bad_clock_or_extent(data):
    with pytest.raises(ValueError, match='clock'):
        check(data, 3)
