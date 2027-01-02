"""lane 181-recv: gui/recv ReceiveSession against a fake Goggles 3 on 127.0.0.1 that speaks the LiveView UDP protocol
and streams a real H.264 clip made by ffmpeg. Phases, stats from the SPS, re-request after a stall, recording by
copy into an MP4 that ffprobe reads, the preview's JPEGs. No goggles, no USB, no adb."""
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest

from gui.recv import h264
from gui.recv import session as session_mod
from gui.recv.live_protocol import LiveProtocol
from gui.recv.session import ReceiveSession
from gui.recv.source import UdpLiveSource

FFMPEG = os.environ.get('SHRAMKO_FFMPEG') or shutil.which('ffmpeg')
PART = 1200


def make_clip(folder, size='640x360', rate=30, seconds=4):
    """[Annex-B access units] of a real H.264 clip (libx264, no B-frames, an IDR with SPS every second)."""
    if not FFMPEG or not os.path.isfile(FFMPEG):
        pytest.skip('ffmpeg is not installed (set SHRAMKO_FFMPEG)')
    out = Path(folder) / ('clip-%s.h264' % size)
    made = subprocess.run([FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=%s:rate=%d' % (size, rate),
                           '-t', str(seconds), '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
                           '-g', str(rate), '-bf', '0', '-bsf:v', 'h264_metadata=aud=insert', '-f', 'h264', str(out)],
                          capture_output=True)
    if made.returncode:
        pytest.skip('this ffmpeg cannot make an H.264 test file (no libx264)')
    data = out.read_bytes()
    starts = [m.start() for m in re.finditer(re.escape(b'\x00\x00\x00\x01\x09'), data)]
    return [data[a:b] for a, b in zip(starts, starts[1:] + [len(data)])]


def packets(session, base, unit):
    """The type-2 datagrams of one unit, as the goggles send them."""
    chunks = [unit[i:i + PART] for i in range(0, len(unit), PART)]
    assert len(chunks) <= 127
    out = []
    for part, chunk in enumerate(chunks):
        b = bytearray(bytes(20) + chunk)
        struct.pack_into('<HHH', b, 0, len(b) | 0x8000, session, (base + part * 8) & 0xffff)
        b[6] = 2
        b[7] = LiveProtocol.header_xor(b)
        b[17] = len(chunks) | ((part & 1) << 7)
        b[18] = (part >> 1) & 0xff
        b[19] = part >> 9
        out.append(bytes(b))
    return out


class FakeGoggles:
    """Streams `units` at `fps` to whoever asked last; with `pause_after` it goes quiet after that many units until
    a request with a new session id comes (a picture that stopped and is asked for again)."""

    def __init__(self, units, fps=30, pause_after=None, resume_delay=0.6):
        self.units, self.fps, self.pause_after, self.resume_delay = units, fps, pause_after, resume_delay
        self.sessions = 0
        self.sent = 0
        self._session = self._peer = None
        self._paused = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.settimeout(0.005)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name='fake-goggles', daemon=True)
        self._thread.start()

    def _serve(self):
        due = 0.0
        while not self._stop.is_set():
            try:
                data, peer = self.sock.recvfrom(4096)
                if len(data) == 48 and data[6] == 0:
                    sid = struct.unpack_from('<H', data, 2)[0]
                    if sid != self._session:
                        self._session, self._peer, self._paused = sid, peer, False
                        self.sessions += 1
                        if self.sessions > 1:       # a re-request: answer it a little later, as goggles waking up
                            due = time.monotonic() + self.resume_delay
            except OSError:
                pass
            if self._session is None or self._paused:
                continue
            now = time.monotonic()
            if now < due:
                continue
            unit = self.units[self.sent % len(self.units)]
            for p in packets(self._session, (self.sent * 1024) & 0xffff, unit):
                try:
                    self.sock.sendto(p, self._peer)
                except OSError:
                    pass
            self.sent += 1
            due = now + 1.0 / self.fps
            if self.pause_after and self.sent % self.pause_after == 0:
                self._paused = True

    def close(self):
        self._stop.set()
        self._thread.join(5)
        self.sock.close()


@pytest.fixture(scope='module')
def clip(tmp_path_factory):
    return make_clip(tmp_path_factory.mktemp('clip'))


@pytest.fixture
def goggles():
    made = []

    def make(units, **kw):
        made.append(FakeGoggles(units, **kw))
        return made[-1]
    yield make
    for g in made:
        g.close()


@pytest.fixture
def sessions():
    made = []
    yield made
    for rx in made:
        rx.stop(wait=30)
    assert not session_mod.receiving()


def wait_for(check, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    return check()


def receive(sessions, fake, tmp_path, **kw):
    kw.setdefault('ffmpeg', FFMPEG)
    rx = ReceiveSession(UdpLiveSource(host='127.0.0.1', port=fake.port, local_port=0), folder=tmp_path, **kw)
    sessions.append(rx)
    rx.start()
    return rx


def ffprobe(path):
    probe = Path(FFMPEG).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
    if not probe.is_file():
        probe = shutil.which('ffprobe')
    if not probe:
        pytest.skip('no ffprobe next to ffmpeg')
    out = subprocess.run([str(probe), '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                          'stream=codec_name,width,height,nb_read_frames', '-count_frames', '-of', 'json', str(path)],
                         capture_output=True, check=True)
    return json.loads(out.stdout)['streams'][0]


def test_the_tool_and_the_program_share_one_protocol_implementation():
    import live_protocol
    import recv
    from gui.recv import live_protocol as program
    assert recv.LiveProtocol is program.LiveProtocol is live_protocol.LiveProtocol
    from gui.recv import source
    assert recv._link_address is source.link_address and recv._pictures is h264.pictures
    assert 'knpuma' in Path(program.__file__).read_text(encoding='utf-8')
    assert (Path(program.__file__).parent / 'goggle-3-liveview-LICENSE.txt').is_file()


def test_the_picture_size_comes_from_the_sps(clip):
    assert h264.unit_size(clip[0]) == (640, 360)          # 360 = 23 macroblocks cropped by 8 lines
    assert h264.unit_size(clip[1]) is None                  # a P picture carries no SPS
    assert h264.pictures(clip[0]) == 1 and h264.pictures(b''.join(clip[:5])) == 5


def test_phases_and_stats_from_a_fake_goggles(clip, goggles, sessions, tmp_path):
    fake = goggles(clip)
    rx = receive(sessions, fake, tmp_path, ffmpeg=None)
    assert session_mod.receiving()
    assert wait_for(lambda: rx.snapshot()['phase'] == 'live')
    time.sleep(1.5)
    snap = rx.snapshot()
    stats = snap['stats']
    assert (stats['width'], stats['height']) == (640, 360)
    assert 20 <= stats['fps'] <= 40, stats
    assert stats['mbps'] > 0 and stats['pictures'] >= 30 and stats['dropped'] == 0 and stats['seconds'] >= 1
    assert snap['message'] == 'shell.rx_msg_no_ffmpeg' and snap['preview_url'] == ''
    rx.stop(wait=10)
    assert rx.snapshot()['phase'] == 'idle' and not session_mod.receiving()
    assert list(tmp_path.iterdir()) == []                   # nothing recorded unless asked


def test_without_an_address_on_the_goggles_network_it_waits_and_sends_nothing(sessions, tmp_path):
    # 192.0.2.1 (TEST-NET) is reached only through the default route, like 192.168.60.2 before the setup
    rx = ReceiveSession(UdpLiveSource(host='192.0.2.1', port=9003, local_port=0), folder=tmp_path,
                        net=lambda: 'needs_setup')
    sessions.append(rx)
    rx.start()
    assert wait_for(lambda: rx.snapshot()['phase'] == 'waiting_link')
    assert rx.snapshot()['message'] == 'shell.rx_msg_needs_setup' and rx.source._sock is None


def test_a_picture_that_stops_is_asked_for_again(clip, goggles, sessions, tmp_path):
    fake = goggles(clip, pause_after=20)
    rx = receive(sessions, fake, tmp_path, ffmpeg=None, stall_s=0.5)
    seen = set()
    end = time.monotonic() + 8
    while time.monotonic() < end and not (fake.sessions >= 2 and rx.snapshot()['phase'] == 'live'):
        seen.add(rx.snapshot()['message'])
        time.sleep(0.02)
    assert fake.sessions >= 2 and rx.snapshot()['phase'] == 'live'
    assert 'shell.rx_msg_picture_stopped' in seen


def test_a_recording_is_saved_as_an_mp4_by_copy(clip, goggles, sessions, tmp_path):
    fake = goggles(clip)
    rx = receive(sessions, fake, tmp_path, record=True)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 60, 15)
    snap = rx.snapshot()
    assert snap['recording'] and re.search(r'goggles-\d{8}-\d{6}\.h264$', snap['record_file'])
    rx.stop(wait=60)
    files = sorted(p.name for p in tmp_path.iterdir())
    assert len(files) == 2 and re.fullmatch(r'goggles-\d{8}-\d{6}\.unknown\.mp4', files[1]), files
    assert files[1].replace('.unknown.mp4', '.h264') == files[0]
    snap = rx.snapshot()
    assert snap['message'] == 'shell.rx_msg_record_unknown' and snap['record_file'].endswith('.unknown.mp4')
    info = ffprobe(tmp_path / files[1])
    assert (info['codec_name'], info['width'], info['height']) == ('h264', 640, 360)
    assert int(info['nb_read_frames']) >= 50


def test_recording_starts_and_stops_while_live(clip, goggles, sessions, tmp_path):
    fake = goggles(clip)
    rx = receive(sessions, fake, tmp_path)
    assert wait_for(lambda: rx.snapshot()['phase'] == 'live')
    ok, _, _ = rx.set_record(True)
    assert ok and rx.snapshot()['recording']
    time.sleep(1.5)
    ok, _, _ = rx.set_record(False)
    assert ok and not rx.snapshot()['recording']
    # On lands mid-GOP. The leading pictures before the next SPS could not enter the recording.
    assert wait_for(lambda: rx.snapshot()['message'] == 'shell.rx_msg_record_incomplete', 30), rx.snapshot()
    assert rx.snapshot()['phase'] == 'live' and rx.snapshot()['record_file'].endswith('.incomplete.mp4')
    assert sorted(p.suffix for p in tmp_path.iterdir()) == ['.h264', '.mp4']


def test_without_ffmpeg_the_recording_stays_raw_h264(clip, goggles, sessions, tmp_path):
    fake = goggles(clip)
    rx = receive(sessions, fake, tmp_path, ffmpeg=None, record=True)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 30, 10)
    rx.stop(wait=20)
    files = list(tmp_path.iterdir())
    assert [p.suffix for p in files] == ['.h264'] and h264.has_sps(files[0].read_bytes()[:4096])
    assert rx.snapshot()['message'] == 'shell.rx_msg_record_unknown'
    assert files[0].name.endswith('.unknown.h264')


def test_a_folder_that_cannot_be_written_is_a_record_failure_not_a_stop(clip, goggles, sessions, tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_bytes(b'x')
    fake = goggles(clip)
    rx = receive(sessions, fake, blocker / 'sub', ffmpeg=None)
    assert wait_for(lambda: rx.snapshot()['phase'] == 'live')
    ok, message, detail = rx.set_record(True)
    assert not ok and message == 'shell.rx_msg_record_failed' and detail
    assert rx.snapshot()['phase'] == 'live'


def test_the_preview_token_check_refuses_every_other_token(tmp_path):
    """The check in preview_feed alone, without ffmpeg or goggles (review 18.12: a mutation that always accepts
    survived, because the test below needs ffmpeg). Wrong, missing, empty, near and another session's: refused."""
    import types
    rx = ReceiveSession(object(), folder=tmp_path)
    rx._preview = object()                          # what _prepare() sets while the preview runs
    token = rx.token
    other = ReceiveSession(object(), folder=tmp_path).token
    flipped = token[:-1] + ('A' if token[-1] != 'A' else 'B')
    for wrong in ('wrong', '', None, token[:-1], token + 'x', ' ' + token, flipped, token.encode('utf-8'), other):
        assert rx.preview_feed(wrong) is None, wrong
    feed = rx.preview_feed(token)
    assert isinstance(feed, types.GeneratorType)
    feed.close()
    rx.hub.close()
    assert rx.preview_feed(token) is None           # a closed hub serves no one, even with the token


def test_the_session_preview_gives_jpeg_pictures_only_with_its_token(clip, goggles, sessions, tmp_path):
    fake = goggles(clip)
    rx = receive(sessions, fake, tmp_path)
    assert wait_for(lambda: rx.snapshot()['phase'] == 'live')
    snap = rx.snapshot()
    assert snap['preview_url'] == '/recv/live.mjpg?k=' + rx.token and snap['message'] == 'shell.rx_msg_live'
    assert rx.preview_feed('wrong') is None and rx.preview_feed('') is None and rx.preview_feed(None) is None
    feed = rx.preview_feed(rx.token)
    jpeg = next(feed)
    feed.close()
    assert jpeg[:2] == b'\xff\xd8' and jpeg[-2:] == b'\xff\xd9'
