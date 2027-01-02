"""Offline recording safety. All files are private fixtures, never a camera or USB source."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gui.recv import record
from test_recv_ingress import IDR

FFMPEG = os.environ.get('SHRAMKO_FFMPEG') or shutil.which('ffmpeg')
VIDEO = b'\x00\x00\x01\x67\x42\x00\x1e\x00\x00\x01\x65\x80'
EARLY = b'\x00\x00\x01\x41\x88\x80'


def capture(folder, data=VIDEO):
    rec = record.Recording(folder)
    if data:
        rec.write(data, 0)
    rec.close()
    return rec


@pytest.mark.parametrize('later', [False, True])
def test_pre_sps_picture_is_loss_even_if_later_data_is_sound(tmp_path, later):
    rec = record.Recording(tmp_path)
    rec.write(EARLY, 0)
    if later:
        rec.write(VIDEO, 1)
    result, path, reason = rec.finish(None)
    assert result == 'incomplete' and 'SPS' in reason
    assert Path(path).read_bytes() == (VIDEO if later else b'')


def test_non_video_before_sps_is_not_a_lost_picture(tmp_path):
    rec = record.Recording(tmp_path)
    rec.write(b'\x00\x00\x01\x09\xf0', 0)
    rec.write(IDR, 1)
    result, path, reason = rec.finish(None)
    assert result == 'saved' and 'raw H.264' in reason
    assert Path(path).read_bytes() == IDR


@pytest.mark.parametrize('data', [b'', VIDEO])
@pytest.mark.parametrize('swap', ['identical', 'foreign', 'missing', 'link'])
def test_raw_substitution_is_never_accepted_or_cleaned(tmp_path, data, swap):
    rec = capture(tmp_path, data)
    original = rec.path.rename(tmp_path / 'original')
    if swap == 'link':
        try:
            rec.path.symlink_to(original)
        except OSError:
            pytest.skip('symlinks unavailable')
    elif swap != 'missing':
        rec.path.write_bytes(data if swap == 'identical' else b'foreign')
    result, path, reason = rec.finish(None)
    assert result == 'failed' and reason
    assert original.read_bytes() == data
    if swap == 'link':
        assert rec.path.is_symlink()
    elif swap != 'missing':
        assert rec.path.read_bytes() == (data if swap == 'identical' else b'foreign')


def test_change_in_place_never_reaches_remux(tmp_path):
    rec = capture(tmp_path)
    rec.path.write_bytes(VIDEO[:-1] + b'x')
    calls = []

    def launch(*args, **kwargs):
        calls.append(args)
        raise OSError('launch')

    assert rec.finish('fake', run=launch)[0] == 'failed'
    assert not calls and rec.path.read_bytes()[-1:] == b'x'


@pytest.mark.parametrize('kind', ['file', 'directory', 'symlink'])
def test_occupied_movie_survives_launch_failure(tmp_path, kind):
    rec = capture(tmp_path)
    target = rec.path.with_suffix('.mp4')
    if kind == 'file':
        target.write_bytes(b'other')
    elif kind == 'directory':
        target.mkdir()
    else:
        try:
            target.symlink_to(rec.path)
        except OSError:
            pytest.skip('symlinks unavailable')

    attempts = []

    def launch(*args, **kwargs):
        attempts.append(args)
        raise OSError('launch')

    assert rec.finish('fake', 24, run=launch)[0] == 'failed'
    assert len(attempts) == 1
    assert rec.path.read_bytes() == VIDEO
    if kind == 'file':
        assert target.read_bytes() == b'other'
    elif kind == 'directory':
        assert target.is_dir()
    else:
        assert target.is_symlink()


@pytest.fixture(scope='module')
def clip(tmp_path_factory):
    if not FFMPEG:
        pytest.skip('set SHRAMKO_FFMPEG for real conversion')
    out = tmp_path_factory.mktemp('copy') / 'sample.h264'
    subprocess.run([FFMPEG, '-v', 'error', '-nostdin', '-n', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=24',
                    '-frames:v', '48', '-c:v', 'libx264', '-threads', '1', '-bf', '0', '-g', '12',
                    '-pix_fmt', 'yuv420p', '-f', 'h264', str(out)], check=True)
    return out.read_bytes()


@pytest.mark.parametrize('fault', ['none', 'prefix', 'collision', 'swap', 'stderr', 'bad-byte', 'exit'])
def test_real_copy(tmp_path, clip, fault):
    rec = capture(tmp_path, clip)
    target = rec.path.with_suffix('.mp4')

    def launch(argv, **kwargs):
        assert '-n' in argv and 'copy' in argv
        if fault == 'prefix':
            argv[1:1] = ['-v', 'error']
            argv[argv.index('-copyinkf'):argv.index('-copyinkf')] = ['-frames:v', '32']
        result = subprocess.run(argv, **kwargs)
        assert not result.returncode
        if fault == 'collision':
            target.write_bytes(b'foreign')
        elif fault == 'swap':
            rec.path.rename(tmp_path / 'original')
            rec.path.write_bytes(clip)
        elif fault == 'stderr':
            result.stderr = b'failed to write video'
        elif fault == 'exit':
            result.returncode = 1
        elif fault == 'bad-byte':
            movie = Path(kwargs['stdout'].name) if hasattr(kwargs['stdout'], 'name') else target
            data = bytearray(movie.read_bytes())
            data[data.index(b'mdat') + 1000] ^= 1
            movie.write_bytes(data)
        return result

    result, path, detail = rec.finish(FFMPEG, 24, run=launch)
    if fault == 'none':
        assert result == 'saved', detail
        assert Path(path) == target and target.stat().st_size >= len(clip) // 2
    else:
        assert result == 'failed' and detail
        if fault == 'collision':
            assert target.read_bytes() == b'foreign'
        else:
            assert not target.exists()
    assert rec.path.read_bytes() == clip


@pytest.mark.parametrize('word', ['incomplete', 'unknown'])
@pytest.mark.parametrize('convert', [True, False])
def test_adverse_word_and_name_survive_an_exact_copy(tmp_path, clip, word, convert):
    rec = capture(tmp_path, clip)
    rec.uncertainty = 'unconfirmed'
    if word == 'incomplete':
        rec.loss = 'missing'
    result, path, detail = rec.finish(FFMPEG if convert else None, 24)
    assert result == word and detail == ('missing' if rec.loss else 'unconfirmed')
    assert path.endswith('.' + word + ('.mp4' if convert else '.h264')) and Path(path).is_file()
    assert rec.path.read_bytes() == clip


@pytest.mark.parametrize('point', ['stage', 'publish'])
@pytest.mark.parametrize('change', ['same', 'truncate', 'foreign', 'gone', 'corrupt'])
def test_changes_at_publication_are_not_saved(tmp_path, clip, monkeypatch, point, change):
    rec = capture(tmp_path, clip)
    original = rec._verify if point == 'stage' else record._publish

    def interfere(*args):
        original(*args)
        path = args[1]
        data = path.read_bytes()
        if change == 'same':
            path.rename(tmp_path / 'other')
            path.write_bytes(data)
        elif change == 'gone':
            path.rename(tmp_path / 'other')
        elif change == 'foreign':
            path.write_bytes(b'foreign')
        elif change == 'truncate':
            path.write_bytes(data[:-1])
        else:
            path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))

    if point == 'stage':
        monkeypatch.setattr(rec, '_verify', interfere)
    else:
        monkeypatch.setattr(record, '_publish', interfere)
    result, path, detail = rec.finish(FFMPEG, 24)
    assert result == 'failed' and detail and Path(path).read_bytes() == clip
    if change == 'foreign':
        assert any(p.read_bytes() == b'foreign' for p in tmp_path.iterdir())


def test_packet_comparison_across_chunk_boundaries():
    import hashlib
    import io

    for n in range(10):
        body = b'a' * ((1 << 20) - n)
        data = b'\0\0\0\1' + body + b'\0\0\1' + b'b' + b'\0\0\0\1' + b'c'
        wanted = hashlib.sha256(len(body).to_bytes(4, 'big') + body + b'\0\0\0\1b\0\0\0\1c').hexdigest()
        assert record._packet_digest(io.BytesIO(data), lambda: None) == wanted


def test_malformed_tail_does_not_publish(tmp_path, clip):
    rec = capture(tmp_path, clip[:-200])
    result, path, _ = rec.finish(FFMPEG, 24)
    assert result == 'failed' and Path(path).read_bytes() == clip[:-200]
    assert not list(tmp_path.glob('*.mp4'))


@pytest.mark.parametrize('suffix', ['.unknown.h264', '.incomplete.h264', '.unknown.mp4', '.incomplete.mp4'])
def test_an_adverse_recording_still_reserves_the_stem(tmp_path, suffix):
    from datetime import datetime

    when = datetime(2026, 12, 31, 1, 2, 3)
    first = record.new_path(tmp_path, when)
    adverse = first.with_suffix(suffix)
    adverse.write_bytes(b'other')
    assert record.new_path(tmp_path, when).stem == first.stem + '-2'
    assert adverse.read_bytes() == b'other'


def test_change_during_last_raw_read_cannot_hide_behind_movie_identity(tmp_path, clip, monkeypatch):
    rec = capture(tmp_path, clip)
    target = rec.path.with_suffix('.mp4')
    readback = record._readback

    def change(path, *args):
        result = readback(path, *args)
        if path == rec.path and target.exists():
            with target.open('r+b') as stream:
                stream.write(b'junk')
            os.utime(target, (0, 0))
        return result

    monkeypatch.setattr(record, '_readback', change)
    result, path, detail = rec.finish(FFMPEG, 24)
    assert result == 'failed' and 'changed' in detail and Path(path).read_bytes() == clip


def test_parameters_alone_do_not_prove_a_recorded_picture(tmp_path):
    rec = capture(tmp_path, VIDEO[:7])
    result, path, reason = rec.finish(None)
    assert result == 'unknown' and 'picture' in reason and Path(path).is_file()


def test_one_conversion_limit_covers_both_workers(tmp_path, clip, monkeypatch):
    rec = capture(tmp_path, clip)
    assert record.REMUX_TIMEOUT_S == 900
    clock = [12.0]
    from types import SimpleNamespace

    monkeypatch.setattr(record, 'time', SimpleNamespace(monotonic=lambda: clock[0]))

    def delayed(argv, **kw):
        assert kw['timeout'] == 900
        done = subprocess.run(argv, **kw)
        clock[0] += 901
        return done

    result, path, reason = rec.finish(FFMPEG, 24, run=delayed)
    assert result == 'failed' and 'time limit' in reason and Path(path).read_bytes() == clip
    assert not list(tmp_path.glob('*.mp4'))


def test_killed_child_does_not_hide_the_cancellation(tmp_path):
    rec = capture(tmp_path)

    def kill(argv, **kwargs):
        rec.cancel_conversion()
        return subprocess.CompletedProcess(argv, -9)

    result, path, reason = rec.finish('fake', 24, run=kill)
    assert result == 'failed' and 'cancelled' in reason and Path(path).read_bytes() == VIDEO
    assert not list(tmp_path.glob('*.mp4'))


@pytest.mark.parametrize('injected', [False, True])
def test_recovery_copy_preserves_all_packets_without_promising_playback(tmp_path, injected):
    from gui.recv import h264

    if not FFMPEG:
        pytest.skip('set SHRAMKO_FFMPEG for real conversion')
    raw = subprocess.check_output([FFMPEG, '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                                   'testsrc2=size=320x180:rate=24', '-frames:v', '96',
                                   '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-threads', '1',
                                   '-x264-params', 'intra-refresh=1:ref=1:aud=1:keyint=24:min-keyint=24:scenecut=0:bframes=0',
                                   '-f', 'h264', '-'])
    positions = [i for i, j, _ in h264._nal_spans(raw) if raw[j] & 31 == h264.NAL_SPS]
    joined = raw[positions[1]:]
    if injected:
        joined = b''.join(b'\0\0\0\1' + n for n in h264.nal_units(joined) if n[0] & 31 != h264.NAL_SEI)
    assert not h264.has_idr(joined)
    rec = capture(tmp_path, joined)
    assert rec.recovery_point == injected
    word, path, reason = rec.finish(FFMPEG, 24)
    assert word == 'unknown' and 'recovery' in reason, reason
    assert 'playback verified' not in reason and not getattr(rec, 'playable_path', None)
    assert rec.path.is_file() and path.endswith('.unknown.mp4')
    assert Path(path).stat().st_size >= len(joined) // 2 and rec.pictures == h264.pictures(joined)
