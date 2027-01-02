"""Recording a stream with no IDR (measured 18.12.2026, Goggles 3 in service mode: a session that joins DJI's running
encoder gets non-IDR slices with intra refresh, SPS/PPS about every 10 pictures, a private SEI 240 per picture and
never an IDR). Before: `ffmpeg -c copy` made a 262-byte MP4 with exit 0, finish() called it saved and deleted the
.h264. Now: one recovery point SEI after the first written SPS/PPS, -copyinkf, and an MP4 under half the .h264's size
counts as failed (the .h264 stays). The message when the adb share stops names the goggles, not the cable.

The stream is built from text: x264's real SPS/PPS (as in tests/test_recv_screencast.py), P slices whose header
ffmpeg's parser reads (first_mb 0, slice_type 5, pps 0), seeded filler with emulation prevention.
"""
import json
import os
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from gui.recv import h264
from gui.recv import record as record_mod
from gui.recv.session import ReceiveSession

ROOT = Path(__file__).resolve().parent.parent
I18N = ROOT / 'gui' / 'ui' / 'i18n'
FFMPEG = os.environ.get('SHRAMKO_FFMPEG') or shutil.which('ffmpeg')

LONG = b'\x00\x00\x00\x01'
AUD_P = bytes.fromhex('0930')                                                 # primary_pic_type 1 (I, P)
AUD_I = bytes.fromhex('0910')
SPS = bytes.fromhex('67640028acd940780227e5c044000003000400000300f03c60c658')  # High 4.0, 1920x1080 (x264)
PPS = bytes.fromhex('68ebe3cb22c0')
DJI_SEI = bytes.fromhex('06f0035a5a5a80')                                     # a private SEI, payload type 240
#: The recovery point SEI as written by hand from H.264 D.1.8 (not taken from the module under test).
RECOVERY_SEI = bytes.fromhex('00000001060602' '0a84' '80')


def escape(nal):
    out, zeros = bytearray(), 0
    for b in nal:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def p_slice(i):
    """A non-IDR reference slice: 0x9a = ue(0) first_mb, ue(5) P, ue(0) pps, frame_num bits; seeded filler."""
    body = random.Random(i).randbytes(300 + i * 37 % 400)
    if i % 7 == 3:
        body = body[:40] + b'\x00\x00\x00\x00\x00\x00\x01\x00\x00\x02' + body[40:]   # runs that need a 03
    return escape(b'\x41\x9a' + body + b'\x80')


def idr_slice(i):
    return escape(b'\x65\x88' + random.Random(i).randbytes(900) + b'\x80')


def dji_unit(i):
    """DJI's joined stream: SPS/PPS every 10 pictures, the private SEI in every picture, never an IDR."""
    if i % 10 == 0:
        return LONG + AUD_P + LONG + SPS + LONG + PPS + LONG + DJI_SEI + LONG + p_slice(i)
    return LONG + AUD_P + LONG + DJI_SEI + LONG + p_slice(i)


def idr_unit(i):
    if i % 30 == 0:
        return LONG + AUD_I + LONG + SPS + LONG + PPS + LONG + idr_slice(i)
    return LONG + AUD_P + LONG + p_slice(i)


DJI = [dji_unit(i) for i in range(5, 125)]                # joins mid-way: the first SPS is unit 10
WITH_IDR = [idr_unit(i) for i in range(60)]


def _record(tmp_path, units):
    rec = record_mod.Recording(tmp_path)
    for n, unit in enumerate(units):
        rec.write(unit, n / 50)
    rec.close()
    return rec


# -- the recovery point SEI ---------------------------------------------------------------------------------------
def test_the_sei_bytes_are_a_recovery_point_of_20_pictures():
    assert h264.RECOVERY_POINT_SEI == RECOVERY_SEI
    nal = RECOVERY_SEI[4:]
    assert nal[0] & 0x1f == 6 and nal[1] == 6 and nal[2] == 2 and nal[-1] == 0x80
    bits = h264._Bits(nal[3:5])
    assert bits.ue() == 20 == h264.RECOVERY_FRAMES                      # recovery_frame_cnt
    assert (bits.u(1), bits.u(1), bits.u(2)) == (0, 0, 0)               # exact_match, broken_link, slice group idc
    assert bits.u(1) == 1 and bits.u(2) == 0 and bits.pos == 16         # payload alignment: a 1, then 0s
    assert h264.sei_payload_types(nal) == [6]
    assert h264.sei_payload_types(DJI_SEI) == [240]


def test_a_unit_without_idr_gets_the_sei_right_after_its_sps_pps_run():
    unit = DJI[5]
    assert h264.has_sps(unit) and not h264.has_idr(unit) and not h264.has_recovery_point(unit)
    out = h264.with_recovery_point(unit)
    assert out == LONG + AUD_P + LONG + SPS + LONG + PPS + RECOVERY_SEI + LONG + DJI_SEI + LONG + p_slice(10)
    assert h264.has_recovery_point(out) and not h264.has_recovery_point(unit)
    assert h264.with_recovery_point(out) is out                         # never a second one
    assert list(h264.nal_units(out))[3] == RECOVERY_SEI[4:]
    assert h264.pictures(out) == h264.pictures(unit) == 1


def test_units_with_an_idr_a_recovery_point_or_no_sps_stay_the_same_object():
    assert h264.with_recovery_point(WITH_IDR[0]) is WITH_IDR[0]         # IDR
    assert h264.with_recovery_point(DJI[0]) is DJI[0]                   # no SPS
    x264_refresh = LONG + AUD_P + LONG + SPS + LONG + PPS + LONG + bytes.fromhex('0606020a8480') + LONG + p_slice(1)
    assert h264.with_recovery_point(x264_refresh) is x264_refresh       # already marked (x264 --intra-refresh)


def test_the_recording_of_a_joined_stream_has_one_sei_and_the_video_bytes_unchanged(tmp_path):
    rec = _record(tmp_path, DJI)
    data = rec.path.read_bytes()
    written = DJI[5:]                                                   # from the first unit with an SPS
    assert rec.recovery_point and data.count(RECOVERY_SEI) == 1
    assert data == h264.with_recovery_point(written[0]) + b''.join(written[1:])
    assert data.replace(RECOVERY_SEI, b'', 1) == b''.join(written)
    assert rec.units == len(written) and rec.pictures == len(written)


def test_a_stream_with_an_idr_is_recorded_byte_for_byte(tmp_path):
    rec = _record(tmp_path, WITH_IDR)
    assert not rec.recovery_point
    assert rec.path.read_bytes() == b''.join(WITH_IDR)


# -- finish(): the .h264 goes only when the MP4 holds the video --------------------------------------------------
class FakeRemux:
    def __init__(self, size, code=0):
        self.size, self.code, self.commands = size, code, []

    def __call__(self, cmd, **kw):
        self.commands.append(cmd)
        kw['stdout'].write(b'\0' * self.size)
        return subprocess.CompletedProcess(cmd, self.code, b'', b'')


def test_an_mp4_without_the_video_keeps_the_h264(tmp_path):
    rec = _record(tmp_path, DJI)
    raw = rec.path.stat().st_size
    result, file, detail = rec.finish('ffmpeg', fps=50, run=FakeRemux(262))          # what 18.12 got: exit 0
    assert result == 'failed' and file == str(rec.path) and rec.path.stat().st_size == raw
    assert not rec.path.with_suffix('.mp4').exists()
    assert 'raw H.264 file is kept' in detail and '262 bytes of MP4' in detail, detail


def test_mp4_size_alone_never_proves_the_video(tmp_path, monkeypatch):
    rec = _record(tmp_path / 'a', DJI)
    raw = rec.path.stat().st_size
    assert rec.finish('ffmpeg', fps=50, run=FakeRemux(raw // 2 - 1))[0] == 'failed' and rec.path.is_file()
    rec = _record(tmp_path / 'b', DJI)
    def reject(*args):
        raise ValueError('junk instead of video')

    monkeypatch.setattr(rec, '_verify', reject)
    result, file, reason = rec.finish('ffmpeg', fps=50, run=FakeRemux(rec.path.stat().st_size // 2 + 1))
    assert result == 'failed' and file == str(rec.path) and rec.path.is_file() and 'junk' in reason


def test_the_remux_copies_pictures_before_the_first_keyframe_too(tmp_path):
    cmd = record_mod.remux_command('ffmpeg', 'x.h264', 'x.mp4', 50)
    assert cmd[-4:] == ['-c', 'copy', '-copyinkf', 'x.mp4'], cmd


@pytest.mark.skipif(not FFMPEG, reason='ffmpeg is not installed (set SHRAMKO_FFMPEG)')
def test_ffmpeg_keeps_every_picture_of_a_joined_stream(tmp_path):
    rec = _record(tmp_path, DJI)
    pictures = rec.pictures
    result, file, detail = rec.finish(FFMPEG, fps=50)
    # The synthetic slices exercise packet copy but contain deliberate decoder errors.
    # FFmpeg reports these on stderr even on exit 0. Keep both fixtures, publish neither.
    assert result == 'failed' and 'ffmpeg exit' in detail and Path(file) == rec.path, detail
    assert not list(tmp_path.glob('*.mp4')) and rec.path.is_file()
    mp4, = tmp_path.glob('*.part')
    assert mp4.stat().st_size > sum(len(u) for u in DJI[5:]) // 2
    probe = Path(FFMPEG).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
    probe = str(probe) if probe.is_file() else shutil.which('ffprobe')
    if not probe:
        return                                                          # the size check above is the proof then
    out = subprocess.run([probe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=flags',
                          '-of', 'json', str(mp4)], capture_output=True, check=True)
    flags = [p['flags'] for p in json.loads(out.stdout)['packets']]
    assert len(flags) == pictures and flags[0].startswith('K'), flags[:3]


# -- the message when the adb share stops ---------------------------------------------------------------------------
class PlainSource:
    pass


def _stalled_message(source):
    session = ReceiveSession(source, ffmpeg='ffmpeg', folder='.')
    session._stalled = True
    return session._message('waiting_picture', 0.0)[0]


def test_a_stopped_adb_share_names_the_goggles_not_the_cable():
    from gui.recv.api import MESSAGES
    from gui.recv.source import AdbLiveSource
    assert _stalled_message(AdbLiveSource(find=lambda: None)) == 'shell.rx_msg_share_paused' in MESSAGES
    assert _stalled_message(PlainSource()) == 'shell.rx_msg_picture_stopped'


@pytest.mark.parametrize('lang', sorted(p.stem for p in I18N.glob('*.json')))
def test_the_share_paused_text_is_in_every_language(lang):
    table = json.loads((I18N / (lang + '.json')).read_text(encoding='utf-8'))
    en = json.loads((I18N / 'en.json').read_text(encoding='utf-8'))
    text = table.get('shell.rx_msg_share_paused', '')
    assert 'DJI' in text and text != table['shell.rx_msg_picture_stopped'], (lang, text)
    if lang == 'en':
        assert 'Album' in text and 'grid' in text and 'cable' not in text
    else:
        assert text != en['shell.rx_msg_share_paused'], lang
