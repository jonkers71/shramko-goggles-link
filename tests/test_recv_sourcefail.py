"""A video source that fails during a recording must fail that recording -- never end it 'saved'.

Baseline behaviour pinned here (FAT-R-20): "the source ends by itself mid-recording" means the recording ends
Failed (cut short) with the reason and where the stored part is, and no video is made from it. So a Screen
Cast DONE that arrives while the Record interval is open -- a natural `tg_ended` one included -- is such a
failure, not a clean finish; a DONE that arrives after a Stop sealed the interval changes nothing. Every
boundary that can seal an open interval is covered: the session's own end after a fatal source error (a
Screen Cast framing error, a failed adb reopen), and a Stop or a Record off that races the failure. What must
not change: an ordinary Stop stays Saved, a recording sealed before the failure stays Saved byte-identical,
the failed interval keeps its raw and is never converted, no new result word appears, and the one bounded
close deadline of a stopped recording stays as it was.

Everything is SIMULATED, no hardware, no network, no FFmpeg binary: the Screen Cast bridge is an in-memory
pipe injected into ScreencastSource (its documented test seam, the pattern of tests/test_recv_screencast.py),
the adb relay is a ServiceGoggles-shaped fake (the pattern of tests/test_recv_adb_relay.py), the MP4 converter
is a stand-in python script (the pattern of tests/test_recv_slowdisk.py). The stream is hand-built Annex-B
with a real x264 SPS, as in the other receiver tests.
"""
import hashlib
import queue
import random
import re
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import shramko_goggles_link  # noqa: F401 - puts orchestrator/ and eyepiece-pc/ on sys.path, as the tab does
from test_recv_adb_relay import FakeAdb, Pipe, Proc, video

from gui.recv import rawwriter
from gui.recv import record as record_mod
from gui.recv import screencast as sc
from gui.recv import source as source_mod
from gui.recv.session import ReceiveSession

# ----------------------------------------------------------------------------------------------------------------------
# the stream: hand-built Annex-B units (the real x264 SPS/PPS of tests/test_recv_slowdisk.py, dummy slices with
# no zero bytes so emulation prevention never fires and the stored bytes equal the accepted units exactly)
# ----------------------------------------------------------------------------------------------------------------------
LONG = b'\x00\x00\x00\x01'
AUD_I = bytes.fromhex('0910')
AUD_P = bytes.fromhex('0930')
SPS = bytes.fromhex('67640028acd940780227e5c044000003000400000300f03c60c658')   # High 4.0, 1920x1080
PPS = bytes.fromhex('68ebe3cb22c0')


def filler(seed, n):
    return bytes(random.Random(seed).randrange(1, 256) for _ in range(n))


def idr_unit(seed, n):
    # Set pic_parameter_set_id to 0 before the variable filler (the PPS above).
    return LONG + AUD_I + LONG + SPS + LONG + PPS + LONG + b'\x65\x88\x84' + filler(seed, n - 1) + b'\x80'


def p_unit(seed, n):
    # P2 follows the IDR with PPS 0 and four-bit frame_num 1.
    return LONG + AUD_P + LONG + b'\x41\xe3' + filler(seed, n) + b'\x80'


P1 = idr_unit(1, 220)          # a GOP start: the unit a recording begins with
P2 = p_unit(2, 300)
P4 = idr_unit(4, 240)          # a second GOP start: the unit a SECOND recording begins with

# ----------------------------------------------------------------------------------------------------------------------
# the Screen Cast side: the bridge's wire records and an in-memory pipe at ScreencastSource's injected seams
# ----------------------------------------------------------------------------------------------------------------------
NONCE = 0xABCD
DONE_ENDED = 'liveview: stopped by the goggles'
DONE_BUSY = 'the USB video interface is in use by pcdisplay (pid 812, start 4410)'
BROKEN_CAUSE = 'the Screen Cast bridge sent a record of 2 bytes'


def sc_rec(tag, body=b''):
    return struct.pack('>I', 4 + len(body)) + tag + body


SC_INFO = sc_rec(b'INFO', struct.pack('>6I', sc.VERSION, NONCE, 1920, 1080, 30, sc.PIXFMT_H264))


def sc_fram(seq, unit):
    return sc_rec(b'FRAM', struct.pack('>QI', 1000 * seq, seq) + unit)


def sc_done(reason):
    return sc_rec(b'DONE', reason.encode())


# a record length the format does not allow (n < 4): gui/recv/screencast.py Reader.feed refuses it fatally
SC_BROKEN = struct.pack('>I', 2) + b'FR' + b'\x55' * 4


class FakePipe:
    """The USB video interface: bytes the test injects; recv(timeout_ms) as tg_usb.TcpPipe has it."""

    def __init__(self):
        self._q = queue.Queue()
        self.sent = []
        self.closed = False

    def inject(self, data):
        self._q.put(bytes(data))

    def recv(self, timeout_ms=250):
        try:
            return self._q.get(timeout=max(0.001, timeout_ms / 1000.0))
        except queue.Empty:
            return b''

    def send(self, data, timeout_ms=None):
        self.sent.append(bytes(data))

    def close(self):
        self.closed = True


class FakeControlClient:
    """The control link: every Launch answers OK (goggles_link.ControlClient shape)."""

    def request(self, fn, timeout_s=None):
        return {'code_name': 'OK', 'message': '', 'body': ['launch', {'pid': 4242}]}


def make_screencast():
    pipe = FakePipe()
    src = sc.ScreencastSource(choose=lambda: 'FAKE-DEV', open_video=lambda dev: pipe,
                              control=lambda dev: FakeControlClient(), nonce=NONCE)
    return src, pipe


class GatedSource:
    """Wraps a real Source; with hold_next() the NEXT read() freezes until release() -- a boundary (Stop)
    then lands while an injected record is demonstrably received-but-unread."""

    def __init__(self, src):
        self._src = src
        self._hold = threading.Event()
        self._release = threading.Event()
        self._release.set()
        self.parked = False

    def hold_next(self):
        self._release.clear()
        self._hold.set()

    def release(self):
        self._hold.clear()
        self._release.set()

    def read(self):
        if self._hold.is_set():
            self.parked = True
            try:
                assert self._release.wait(15), 'the gate was never released'
            finally:
                self.parked = False
        return self._src.read()

    def ready(self):
        return self._src.ready()

    def open(self):
        return self._src.open()

    def restart(self):
        return self._src.restart()

    def close(self):
        return self._src.close()

    def __getattr__(self, name):
        return getattr(self._src, name)


# ----------------------------------------------------------------------------------------------------------------------
# the adb side: a ServiceGoggles-shaped fake whose relay pipe the test feeds and EOFs, and whose reopen fails
# ----------------------------------------------------------------------------------------------------------------------
class RelayAdb(FakeAdb):
    """The relay process starts empty and waits for what the test injects (no auto-end); after break_link()
    the current pipe ends (EOF) and every push fails as adb does with the device offline."""

    def __init__(self, remote_sha):
        super().__init__(remote_sha=remote_sha, stream=b'', end=False)
        self.push_error = None

    def exec_out(self, cmd):
        self.calls.append(('exec-out', cmd))
        proc = Proc(Pipe())
        self.procs.append(proc)
        return proc

    def push(self, local, remote):
        if self.push_error is not None:
            self.calls.append(('push', remote))
            raise self.push_error
        return super().push(local, remote)

    def inject(self, data):
        self.procs[-1].stdout.feed(data)

    def eof(self):
        self.procs[-1].stdout.end()

    def break_link(self):
        self.files[source_mod.RELAY_REMOTE] = '0' * 64          # the reopen will not match the pin...
        self.push_error = RuntimeError('device offline')        # ...and the copy fails
        self.eof()                                              # the relay ends (EOF mid-stream)


def make_adb(tmp_path):
    helper = tmp_path / 'ggl_lvrelay'
    helper.write_bytes(b'relay built by build.sh (a stand-in file, never executed)')
    sha = hashlib.sha256(helper.read_bytes()).hexdigest()
    adb = RelayAdb(remote_sha=sha)
    src = source_mod.AdbLiveSource(find=lambda: adb, helper=str(helper), helper_sha256=sha, switch_share=False)
    return src, adb


# ----------------------------------------------------------------------------------------------------------------------
# the stand-in MP4 converter (no real FFmpeg): a python script that logs its call and copies the raw to the
# target big enough for MIN_MP4_SHARE, so a 'saved' publish would run for real (tests/test_recv_slowdisk.py)
# ----------------------------------------------------------------------------------------------------------------------
CONVERTER = r"""
import os, sys
args = sys.argv[1:]
src = next((a for a in args if a.endswith('.h264')), '')
dst = next((a for a in reversed(args) if a.endswith('.mp4')), '')
log = os.environ.get('SIMFF_LOG')
if log:
    with open(log, 'a', encoding='utf-8') as f:
        f.write(' '.join(args) + '\n')
if src and dst:
    data = open(src, 'rb').read()
    with open(dst, 'wb') as f:
        f.write(b'MP4-SIM' + b'\0' * max(1024, int(len(data) * 0.8)))
sys.exit(0)
"""

REAL_POPEN = subprocess.Popen


class StandInPopen(REAL_POPEN):
    """The stand-in converter is a python script: started with this interpreter on every system."""

    def __init__(self, args, *a, **k):
        if isinstance(args, (list, tuple)) and args and str(args[0]).endswith('.py'):
            args = [sys.executable, *args]
        super().__init__(args, *a, **k)


def install_converter(tmp_path, monkeypatch):
    script = tmp_path / 'fake_ffmpeg_sim.py'
    script.write_text('#!%s\n%s' % (sys.executable, CONVERTER), encoding='utf-8')
    script.chmod(0o755)
    monkeypatch.setenv('SIMFF_LOG', str(tmp_path / 'converter-log.txt'))
    monkeypatch.setattr(subprocess, 'Popen', StandInPopen)
    return str(script), Path(str(tmp_path / 'converter-log.txt'))


class FakePreview:
    def __init__(self):
        self.writes = 0
        self.dropped = 0
        self.failed = ''

    def write(self, unit):
        self.writes += 1

    def close(self):
        pass


# ----------------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------------
def wait_for(check, timeout=10.0, what=''):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    raise AssertionError('timeout waiting for %s' % (what or 'condition'))


def make_session(source, folder, ffmpeg=None, record=True, **kw):
    rx = ReceiveSession(source, ffmpeg=ffmpeg, folder=str(folder), record=record, net=lambda: 'ready',
                        stall_s=60.0, make_preview=lambda ff, hub: FakePreview(), link_poll_s=0.02, **kw)
    rx.start()
    return rx


def accepted_bytes(rx):
    with rx._lock:
        return rx._rec.bytes if rx._rec is not None else -1


def wait_accepted(rx, n, what):
    wait_for(lambda: accepted_bytes(rx) == n, what=what)


def entries(rx):
    return rx.snapshot()['recordings']


def wait_entries(rx, n, what='the entries'):
    wait_for(lambda: len(entries(rx)) == n, what=what)
    return entries(rx)


def writers_quiet():
    """Every writer of an ended recording has drained and closed its file (they are process-wide)."""
    wait_for(lambda: rawwriter.ended_writers() == 0, what='the writers to finish')


def read_raw(entry):
    return Path(entry['file']).read_bytes()


@pytest.fixture(autouse=True)
def _no_tg_pipe_tcp_from_the_shell(monkeypatch):
    monkeypatch.delenv('TG_PIPE_TCP', raising=False)


@pytest.fixture(autouse=True)
def _writers_end_in_their_test():
    yield
    end = time.monotonic() + 10
    while rawwriter.ended_writers() and time.monotonic() < end:
        time.sleep(0.02)
    assert rawwriter.ended_writers() == 0, 'a writer of this test is still writing out'


def gate_the_finish(rx):
    """Hold the session thread in _finish() after its failure, so a boundary (Stop, Record off) provably
    lands after the fatal cut but before session shutdown."""
    gate = threading.Event()
    real_finish = rx._finish

    def gated():
        assert gate.wait(15), 'the _finish gate was never released'
        real_finish()
    rx._finish = gated
    return gate


# ----------------------------------------------------------------------------------------------------------------------
# a fatal source end while the recording is open: the interval fails with the first cause, the raw is kept,
# nothing is converted and no MP4 is published
# ----------------------------------------------------------------------------------------------------------------------
def test_a_fatal_source_error_mid_recording_fails_the_interval_and_keeps_the_raw(tmp_path):
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        pipe.inject(sc_fram(1, P2))
        wait_accepted(rx, len(P1) + len(P2), 'P2 accepted')
        pipe.inject(SC_BROKEN)                                  # the fatal framing error, before any Stop
        wait_for(lambda: not rx.running(), what='the session to end by itself')
        writers_quiet()
        snap = rx.snapshot()
        assert snap['message'] == 'shell.rx_msg_error' and BROKEN_CAUSE in snap['detail'], snap
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs              # never 'saved' for a source that died
        assert BROKEN_CAUSE in recs[0]['detail'], recs          # the entry itself names the first cause
        assert read_raw(recs[0]) == P1 + P2                     # the raw is kept, the exact accepted prefix
        assert list(folder.glob('*.mp4')) == []
    finally:
        rx.stop(wait=10)


def test_a_fatal_source_error_never_converts_and_publishes_no_mp4(tmp_path, monkeypatch):
    folder = tmp_path / 'rec'
    converter, conv_log = install_converter(tmp_path, monkeypatch)
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=converter, record=True)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        pipe.inject(sc_fram(1, P2))
        wait_accepted(rx, len(P1) + len(P2), 'P2 accepted')
        pipe.inject(SC_BROKEN)
        wait_for(lambda: not rx.running(), what='the session to end by itself')
        writers_quiet()
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs
        assert not conv_log.exists(), 'the converter ran for a recording that failed at its source'
        assert list(folder.glob('*.mp4')) == []                 # no MP4 is published from the cut raw
        assert list(folder.glob('*.h264')) != []                # the raw is NOT deleted
        assert read_raw(recs[0]) == P1 + P2
    finally:
        rx.stop(wait=10)


@pytest.mark.parametrize('reason, key', [(DONE_ENDED, 'tg_ended'), (DONE_BUSY, 'tg_busy')])
def test_a_done_mid_recording_is_a_source_failure_not_a_clean_finish(tmp_path, reason, key):
    """FAT-R-20: the source ending by itself mid-recording -- the bridge's DONE included, a natural
    `tg_ended` one as much as a `tg_busy` one -- is Failed (cut short) with the reason and the stored part;
    the session's own end message keeps the DONE's class."""
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        pipe.inject(sc_done(reason))                            # DONE while the interval is open, before Stop
        wait_for(lambda: not rx.running(), what='the session to end by itself')
        writers_quiet()
        snap = rx.snapshot()
        assert snap['message'] == 'shell.rx_msg_' + key and snap['detail'] == reason, snap
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs              # never 'saved': the source ended by itself
        assert reason in recs[0]['detail'], recs
        assert read_raw(recs[0]) == P1                          # the stored part is kept and named
        assert list(folder.glob('*.mp4')) == []
    finally:
        rx.stop(wait=10)


def test_a_fatal_adb_reopen_failure_mid_recording_fails_the_interval(tmp_path):
    """The adb route: the relay pipe ends (EOF) mid-recording and the reopen fails ('device offline') --
    a fatal source end like any other."""
    folder = tmp_path / 'rec'
    src, adb = make_adb(tmp_path)
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        wait_for(lambda: adb.procs, what='the relay to start')
        adb.inject(video(P1.hex(), 0, 1, 0x0100))
        wait_accepted(rx, len(P1), 'P1 accepted')
        adb.break_link()                                        # EOF, and the reopen will fail fatally
        wait_for(lambda: not rx.running(), what='the session to end (EOF -> failed reopen -> fatal)')
        writers_quiet()
        snap = rx.snapshot()
        assert snap['message'] == 'shell.rx_msg_error'
        assert 'could not open the goggles link: device offline' in snap['detail'], snap
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs
        assert 'could not open the goggles link: device offline' in recs[0]['detail'], recs
        assert read_raw(recs[0]) == P1
        assert list(folder.glob('*.mp4')) == []
    finally:
        rx.stop(wait=10)


# ----------------------------------------------------------------------------------------------------------------------
# A fatal cut precedes Stop or Record off. A recording sealed before the failure keeps its Saved.
# ----------------------------------------------------------------------------------------------------------------------
def test_stop_racing_the_failure_seals_the_open_interval_failed(tmp_path):
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    gate = gate_the_finish(rx)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        pipe.inject(SC_BROKEN)
        wait_for(lambda: rx.snapshot()['phase'] == 'error', what='the fatal cut (_finish held)')
        job, = rx._jobs
        assert rx._rec is None and job.at and job.deadline
        cut = job.at, job.deadline
        rx.stop()                                               # Stop lands AFTER the failure: it must not save
        recs = wait_entries(rx, 1)
        assert (job.at, job.deadline) == cut
        assert recs[0]['result'] == 'failed', recs
        assert BROKEN_CAUSE in recs[0]['detail'], recs
        writers_quiet()
        assert read_raw(recs[0]) == P1
    finally:
        gate.set()
        rx.stop(wait=10)


def test_record_off_racing_the_failure_seals_the_open_interval_failed(tmp_path):
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    gate = gate_the_finish(rx)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        pipe.inject(SC_BROKEN)
        wait_for(lambda: rx.snapshot()['phase'] == 'error', what='the fatal cut (_finish held)')
        job, = rx._jobs
        assert rx._rec is None and job.at and job.deadline
        cut = job.at, job.deadline
        ok, message, _ = rx.set_record(False)                   # Record off lands AFTER the failure
        assert ok and message == 'shell.rx_msg_error'
        recs = wait_entries(rx, 1)
        assert (job.at, job.deadline) == cut
        assert recs[0]['result'] == 'failed', recs
        assert BROKEN_CAUSE in recs[0]['detail'], recs
        writers_quiet()
        assert read_raw(recs[0]) == P1
    finally:
        gate.set()
        rx.stop(wait=10)


@pytest.fixture
def complete_input(monkeypatch):
    # These gates supply exactly the synthetic pictures inside the interval.
    # Live links cannot assume this. Exercise their Unknown path separately.
    from gui.recv import loss
    assess = loss.assess
    monkeypatch.setattr(loss, 'assess', lambda account: assess(account, coverage=True, end_proven=True))


def test_a_done_after_the_stop_sealed_the_recording_changes_nothing(complete_input, tmp_path):
    """The other ordering: Stop seals the recording first, the DONE arrives only after -- the sealed Saved
    stays, the DONE adds no second entry and keeps its own message class."""
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    gated = GatedSource(src)
    rx = make_session(gated, folder, ffmpeg=None, record=True)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        gated.hold_next()
        wait_for(lambda: gated.parked, what='the session thread frozen in read()')
        pipe.inject(sc_done(DONE_ENDED))                        # received, NOT yet read: Stop seals first
        rx.stop()
        gated.release()
        rx._thread.join(10)
        assert not rx.running()
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'saved', recs               # the entry Stop sealed stays Saved
        assert read_raw(recs[0]) == P1
        snap = rx.snapshot()
        assert snap['message'] == 'shell.rx_msg_tg_ended' and snap['detail'] == DONE_ENDED, snap
    finally:
        gated.release()
        rx.stop(wait=10)


# ----------------------------------------------------------------------------------------------------------------------
# what must not change: an ordinary Stop stays Saved, an earlier Saved stays Saved byte-identical, and the
# one bounded close deadline stays the only wait of a stopped recording
# ----------------------------------------------------------------------------------------------------------------------
def test_an_ordinary_stop_stays_saved(complete_input, tmp_path):
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=True)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        pipe.inject(sc_fram(1, P2))
        wait_accepted(rx, len(P1) + len(P2), 'P2 accepted')
        rx.stop(wait=10)                                        # the user's Stop, no failure anywhere
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'saved', recs
        assert read_raw(recs[0]) == P1 + P2
    finally:
        rx.stop(wait=10)


def test_an_earlier_saved_recording_stays_saved_when_the_source_fails_later(complete_input, tmp_path):
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=False)
    try:
        pipe.inject(SC_INFO)
        wait_for(lambda: rx.snapshot()['phase'] in ('waiting_picture', 'live'), what='the source to open')
        assert rx.set_record(True)[0]
        pipe.inject(sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        rx.set_record(False)                                    # the first interval ends cleanly
        entry1 = wait_entries(rx, 1)[0]
        assert entry1['result'] == 'saved', entry1
        raw1 = read_raw(entry1)
        pipe.inject(SC_BROKEN)                                  # the fatal error, no interval open
        wait_for(lambda: not rx.running(), what='the session to end by itself')
        recs = wait_entries(rx, 1)                              # exactly one entry: the failure adds none
        assert recs[0] == entry1 and read_raw(recs[0]) == raw1 == P1
        assert rx.snapshot()['message'] == 'shell.rx_msg_error'  # the failure stays the session message
    finally:
        rx.stop(wait=10)


def test_a_fatal_error_with_a_second_interval_open_fails_only_that_interval(complete_input, tmp_path):
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=False)
    try:
        pipe.inject(SC_INFO)
        wait_for(lambda: rx.snapshot()['phase'] in ('waiting_picture', 'live'), what='the source to open')
        assert rx.set_record(True)[0]
        pipe.inject(sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        rx.set_record(False)
        entry1 = wait_entries(rx, 1)[0]
        assert entry1['result'] == 'saved', entry1
        raw1 = read_raw(entry1)
        assert rx.set_record(True)[0]                           # the second interval
        pipe.inject(sc_fram(1, P4))
        wait_accepted(rx, len(P4), 'P4 accepted')
        pipe.inject(SC_BROKEN)                                  # fatal with the second interval open
        wait_for(lambda: not rx.running(), what='the session to end by itself')
        recs = wait_entries(rx, 2)
        assert recs[0] == entry1 and read_raw(recs[0]) == raw1  # the earlier Saved stays byte-identical
        assert recs[1]['result'] == 'failed', recs              # the open interval fails with the cause
        assert BROKEN_CAUSE in recs[1]['detail'], recs
        assert {r['result'] for r in recs} <= {'saved', 'failed'}   # no new result word
        writers_quiet()
        raws = list(folder.glob('*.h264'))
        assert len(raws) == 2                                   # both raws kept ...
        assert Path(recs[1]['file']).read_bytes() == P4         # ... the failed one exactly P4
    finally:
        rx.stop(wait=10)


def test_the_failed_boundary_keeps_the_one_close_deadline_and_adds_no_second_wait(complete_input, tmp_path, monkeypatch):
    """The deadline discipline is unchanged: a stopped recording waits its ONE bounded store deadline
    (set once, never renewed) exactly as before, and a failed interval waits for its raw on that SAME one
    deadline -- never a second one, never a longer one -- so a sound store is confirmed and reported at
    once, well inside it."""
    calls = []
    real_wait_stored = record_mod.Recording.wait_stored

    def counted(self, deadline):
        calls.append(deadline - time.monotonic())
        return real_wait_stored(self, deadline)
    monkeypatch.setattr(record_mod.Recording, 'wait_stored', counted)

    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=True, store_s=2.0)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        rx.stop(wait=10)                                        # an ordinary Stop: the one bounded wait
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'saved', recs
        assert len(calls) == 1 and 0.0 < calls[0] <= 2.0, calls  # one deadline, counted from the boundary
    finally:
        rx.stop(wait=10)

    calls.clear()
    folder2 = tmp_path / 'rec2'
    src2, pipe2 = make_screencast()
    rx2 = make_session(src2, folder2, ffmpeg=None, record=True, store_s=2.0)
    try:
        pipe2.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx2, len(P1), 'P1 accepted')
        pipe2.inject(SC_BROKEN)                                 # fatal with the interval open
        t0 = time.monotonic()
        wait_for(lambda: not rx2.running(), what='the session to end by itself')
        recs = wait_entries(rx2, 1)
        took = time.monotonic() - t0
        assert recs[0]['result'] == 'failed', recs
        assert BROKEN_CAUSE in recs[0]['detail'], recs          # the first cause, not a timeout cause
        assert len(calls) == 1 and 0.0 < calls[0] <= 2.0, (
            'a failed interval did not confirm its raw on the same ONE deadline: %r' % (calls,))
        assert took < 2.0, took                                 # a sound store is confirmed well inside it
        writers_quiet()
        assert read_raw(recs[0]) == P1
    finally:
        rx2.stop(wait=10)


# ----------------------------------------------------------------------------------------------------------------------
# a close() that raises on the way out: the first cause stays the reported one, the teardown error is kept
# beside it as a secondary cause (FAT-FA-07: terminal outcomes with their causes)
# ----------------------------------------------------------------------------------------------------------------------
CLOSE_CAUSE = 'the USB video interface would not close'


class ThrowingCloseSource:
    """A real Source whose close() does its work and then raises -- the teardown error the session meets in
    the pump's `finally: self.source.close()` (gui/recv/session.py) after the fatal read that ended it."""

    def __init__(self, src, message):
        self._src = src
        self._message = message
        self.closes = 0

    def close(self):
        self.closes += 1
        try:
            self._src.close()
        finally:
            raise RuntimeError(self._message)

    def __getattr__(self, name):
        return getattr(self._src, name)


def test_a_close_error_after_the_fatal_read_never_replaces_the_first_cause(tmp_path):
    """The fatal read fails the session, then the source's close() raises on the way out and reaches the
    session's own handler: the FIRST cause must survive on every surface (the session's message and the
    failed recording's entry), with the close error kept as a secondary cause, never as the reason."""
    folder = tmp_path / 'rec'
    src, pipe = make_screencast()
    throwing = ThrowingCloseSource(src, CLOSE_CAUSE)
    rx = make_session(throwing, folder, ffmpeg=None, record=True)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        pipe.inject(SC_BROKEN)                                  # the fatal read; close() then raises
        wait_for(lambda: not rx.running(), what='the session to end by itself')
        assert throwing.closes == 1, throwing.closes            # the teardown ran, once
        writers_quiet()
        snap = rx.snapshot()
        assert snap['phase'] == 'error' and snap['message'] == 'shell.rx_msg_error', snap
        assert BROKEN_CAUSE in snap['detail'], 'the close error replaced the first cause: %r' % snap['detail']
        assert CLOSE_CAUSE in snap['detail'], 'the close error was dropped: %r' % snap['detail']
        assert snap['detail'].index(BROKEN_CAUSE) < snap['detail'].index(CLOSE_CAUSE), snap['detail']
        recs = wait_entries(rx, 1)
        assert recs[0]['result'] == 'failed', recs
        assert BROKEN_CAUSE in recs[0]['detail'], recs          # the interval's cause is still the first one
        assert CLOSE_CAUSE in recs[0]['detail'], recs           # the secondary cause is not lost either
        assert recs[0]['detail'].index(BROKEN_CAUSE) < recs[0]['detail'].index(CLOSE_CAUSE), recs
        assert read_raw(recs[0]) == P1                          # the raw is kept, never converted
        assert list(folder.glob('*.mp4')) == []
    finally:
        rx.stop(wait=10)


# ----------------------------------------------------------------------------------------------------------------------
# what the Failed entry itself must carry (FAT-R-20): the time, the reason, and where the stored part is --
# the stored part confirmed, not merely named: the entry is published once the raw is stored and closed
# inside the recording's ONE deadline, so the named file already holds the accepted prefix
# ----------------------------------------------------------------------------------------------------------------------
TIME_STAMP = re.compile(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}')


class HeldFile:
    """The raw's file object with every write held on a gate: at the recording's boundary the store is
    demonstrably unfinished (the stand-in-disk seam of tests/test_recv_slowdisk.py)."""

    def __init__(self, file, gate):
        self._file = file
        self._gate = gate

    def write(self, data):
        assert self._gate.wait(20), 'the store gate was never released'
        return self._file.write(data)

    def __getattr__(self, name):
        return getattr(self._file, name)


def hold_the_store(monkeypatch, gate):
    """Give every raw writer of this test a file whose writes wait for `gate`."""
    real = rawwriter.RawWriter

    class Held(real):
        @classmethod
        def create(cls, path, backlog_s, clock):
            writer = super().create(path, backlog_s, clock)
            # The worker starts idle. Gate the open file before the first offer.
            writer._file = HeldFile(writer._file, gate)
            return writer
    monkeypatch.setattr(record_mod.rawwriter, 'RawWriter', Held)


def test_the_failed_entry_names_a_confirmed_store_and_the_time_it_ended(tmp_path, monkeypatch):
    """The disk holds the raw's store while the source dies: no Failed entry may be published before the
    stored part is confirmed. Once it is, the entry carries the reason, the time the recording ended and the
    file -- which already holds the accepted prefix at that moment, with no writer left behind."""
    folder = tmp_path / 'rec'
    converter, conv_log = install_converter(tmp_path, monkeypatch)
    gate = threading.Event()
    hold_the_store(monkeypatch, gate)
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=converter, record=True, store_s=20.0)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        before = datetime.now()
        pipe.inject(SC_BROKEN)                                  # the source dies, the store still held
        wait_for(lambda: rx.snapshot()['phase'] == 'error', what='the fatal read to land')
        wait_for(lambda: rawwriter.ended_writers() == 1, what='the writer of the ended recording, still storing')
        assert entries(rx) == [], (
            'the Failed entry was published while nothing was stored yet: %r' % (entries(rx),))
        gate.set()                                              # the disk answers: the store completes
        recs = wait_entries(rx, 1)
        after = datetime.now()
        entry = recs[0]
        assert entry['result'] == 'failed', recs
        assert BROKEN_CAUSE in entry['detail'], recs            # the reason
        stamp = TIME_STAMP.search(entry['detail'])
        assert stamp, 'the Failed entry carries no time: %r' % entry['detail']
        ended = datetime.strptime(stamp.group(0), '%Y-%m-%d %H:%M:%S')
        assert before - timedelta(seconds=2) <= ended <= after + timedelta(seconds=2), (before, ended, after)
        assert rawwriter.ended_writers() == 0, 'the entry was published while its writer was still storing'
        assert Path(entry['file']).read_bytes() == P1           # the stored part, confirmed by the entry
        assert not conv_log.exists(), 'the converter ran for a recording that failed at its source'
        assert list(folder.glob('*.mp4')) == []
    finally:
        gate.set()
        rx.stop(wait=10)


def test_a_store_outlasting_the_one_deadline_is_reported_at_it_and_keeps_the_first_cause(tmp_path, monkeypatch):
    """Confirming the store adds no second wait: with the disk holding it past the recording's ONE deadline
    the Failed entry lands at that deadline (never before, never later than the bounded join allows), keeps
    the source's cause as the reason and says the store did not finish; the raw is kept as far as written."""
    folder = tmp_path / 'rec'
    gate = threading.Event()
    hold_the_store(monkeypatch, gate)
    src, pipe = make_screencast()
    rx = make_session(src, folder, ffmpeg=None, record=True, store_s=1.5)
    try:
        pipe.inject(SC_INFO + sc_fram(0, P1))
        wait_accepted(rx, len(P1), 'P1 accepted')
        t0 = time.monotonic()
        pipe.inject(SC_BROKEN)                                  # the source dies, the disk takes nothing
        recs = wait_entries(rx, 1)
        took = time.monotonic() - t0
        assert took >= 1.5, 'the entry was published before the store deadline: %.2f s' % took
        assert took < 1.5 + 5.0, 'the entry outlasted its one deadline: %.2f s' % took
        entry = recs[0]
        assert entry['result'] == 'failed', recs
        assert BROKEN_CAUSE in entry['detail'], recs            # the first cause stays the reason
        assert '1.5 s limit' in entry['detail'], recs           # the unfinished store is said as well
        assert TIME_STAMP.search(entry['detail']), recs
        assert list(folder.glob('*.mp4')) == []                 # nothing is made from an unfinished store
    finally:
        gate.set()
        rx.stop(wait=10)
