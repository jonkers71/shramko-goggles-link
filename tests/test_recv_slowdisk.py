"""Acceptance tests: a slow or stuck disk and backpressure in the Goggles -> PC receiver.

Product under test: the window's receiver (gui/recv/session.py ReceiveSession + gui/recv/record.py Recording +
gui/recv/rawwriter.py RawWriter), the window's API surface (gui/recv/api.py ReceiveApi state/record/stop) and the
console recorder (tools/goggles-recv/recv.py main / record_live exit code).

Everything here is SIMULATED, no hardware, no network, no FFmpeg binary: the goggles are an in-memory stand-in
source (the read() boundary of gui/recv/source.py Source) or, for the console recorder, a stand-in socket at the
_open_socket boundary; the disk is a stand-in file object injected at the Python file-system boundary (io.open
for write-opens of *.h264 in the test folder; os.stat only where a test says so); the MP4 converter is a stand-in
python script (its argv/input/output and invocation count are observable through a log file); a hung run-log
append is a stand-in log function gated on an event. Nothing depends on the real disk being slow.

The tests observe what a caller/user observes: files and their
bytes, result words (the message keys of state(), the printed lines), the exit code, whether receiving (source
reads / protocol acknowledgements) goes on, and whether status/Record/Stop answer at all.

No test may hang: every gate of the simulated disk and of the hung-log/preview stand-ins is released by an
independent watchdog timer (WATCHDOG_S) and again by the rig teardown; every join/wait is bounded.

Limits the requirements fix come from the product: rawwriter.WAIT_LIMIT_S (the one approved provisional per-wait
value, five seconds) and rawwriter.STUCK_WRITERS_MAX. Where a scenario does not need the shipped
value it passes a smaller one (backlog_s/store_s stand-ins), so the suite stays fast; two scenarios run with the
shipped defaults to prove them.
"""
import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from settings_guard import real_settings_untouched, real_settings_watch  # noqa: F401

from gui.recv import rawwriter, record
from gui.recv import api as api_mod
from gui.recv import share_switch
from gui.recv.live_protocol import LiveProtocol
from gui.recv.session import ReceiveSession

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT / 'tools' / 'goggles-recv'),):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import recv  # noqa: E402  (tools/goggles-recv/recv.py: the console recorder)

# ----------------------------------------------------------------------------------------------------------------------
# words and bounds the tests assert: the product's own constants and message keys
# ----------------------------------------------------------------------------------------------------------------------
WAIT_S = rawwriter.WAIT_LIMIT_S                 # the one approved provisional per-wait value
STUCK_MAX = rawwriter.STUCK_WRITERS_MAX         # stuck writers tolerated before Record is refused
MSG_SAVED = 'shell.rx_msg_saved'
MSG_FAILED = 'shell.rx_msg_record_failed'
MSG_REFUSED = 'shell.rx_msg_record_refused'
MSG_INCOMPLETE = 'shell.rx_msg_record_incomplete'
CLI_FAIL_WORDS = 'failed'

WATCHDOG_S = 60.0                               # independent backstop: releases every gate in a wedging build
ANSWER_S = 2.5                                  # an answer must be far inside the one limit of 5 s


def wait_for(check, timeout, poll=0.02):
    """The first truthy value of check() within `timeout`, else the last value."""
    end = time.monotonic() + timeout
    value = check()
    while not value and time.monotonic() < end:
        time.sleep(poll)
        value = check()
    return value


def call_with_timeout(fn, timeout):
    """fn() on a daemon thread: ('ok', value) | ('raised', error) | ('timeout', None)."""
    box = {}

    def work():
        try:
            box['value'] = fn()
        except BaseException as error:
            box['error'] = error

    t = threading.Thread(target=work, name='test-probe', daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return 'timeout', None
    if 'error' in box:
        return 'raised', box['error']
    return 'ok', box.get('value')


def wait_message(rx, words, timeout):
    """True once rx.snapshot()['message'] is one of `words`, probed from a bounded worker thread: a build where
    the stuck disk wedges the status path must read as a failure, never hang the test."""
    if isinstance(words, str):
        words = (words,)
    state, value = call_with_timeout(lambda: wait_for(lambda: rx.snapshot()['message'] in words, timeout),
                                     timeout + WAIT_S)
    return bool(value) if state == 'ok' else False


# ----------------------------------------------------------------------------------------------------------------------
# the video units (Annex-B, hand-built as in tests/test_recv_record_keyframe.py; the SPS is a real x264 one)
# ----------------------------------------------------------------------------------------------------------------------
LONG = b'\x00\x00\x00\x01'
AUD_I = bytes.fromhex('0910')
AUD_P = bytes.fromhex('0930')
SPS = bytes.fromhex('67640028acd940780227e5c044000003000400000300f03c60c658')   # High 4.0, 1920x1080
PPS = bytes.fromhex('68ebe3cb22c0')


def _filler(i, n=2048):
    return bytes(((j * 31 + i) % 254) + 1 for j in range(n))


def escape(nal):
    out, zeros = bytearray(), 0
    for b in nal:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def _slice_unit(i):
    return LONG + AUD_P + LONG + escape(b'\x41\x9a' + _filler(i) + b'\x80')


UNIT_FIRST = (LONG + AUD_I + LONG + SPS + LONG + PPS +
              LONG + escape(b'\x65\x88\x84' + _filler(7)[1:] + b'\x80'))     # SPS/PPS + IDR: where a recording starts
UNITS = [UNIT_FIRST] + [_slice_unit(i) for i in range(1, 64)]        # one GOP, cycled forever
EMPTY_UNITS = [b'']


def stream_prefix(n):
    """The first n bytes of the cycled unit stream (what an exact, in-order recording of it looks like)."""
    out, i = bytearray(), 0
    while len(out) < n:
        out += UNITS[i % len(UNITS)]
        i += 1
    return bytes(out[:n])


# ----------------------------------------------------------------------------------------------------------------------
# the stand-in disk: a buffering file object injected at io.open for write-opens of *.h264 in the test folder;
# the disk's chunk writes / flushes / closes wait for a gate, can be delayed, or can fail, on the test's command.
# ----------------------------------------------------------------------------------------------------------------------
REAL_OPEN = io.open
REAL_STAT = os.stat
CHUNK = 8192


class DiskSim:
    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()                      # cleared gate = the disk does not answer
        self.fail_ops = set()                # 1-based disk-write op numbers of a file that raise ENOSPC
        self.flush_error = None              # raised by flush (data already committed, as on a real delayed error)
        self.close_error = None              # raised by close after the flush
        self.write_delay = 0.0               # each write() call of a file takes this long (a slow but moving disk)
        self.flush_delay = 0.0
        self.close_delay = 0.0
        self.mp4_stats_allowed = None        # after this many os.stat calls on new .mp4 files they raise
        self.mp4_stats_done = 0
        self.blocked = []                    # (path, op#) that had to wait for the disk
        self.files = {}                      # path -> SimFile
        self.lock = threading.Lock()

    def release(self):
        self.gate.set()
        self.fail_ops.clear()
        self.flush_error = self.close_error = None
        self.write_delay = self.flush_delay = self.close_delay = 0.0
        self.mp4_stats_allowed = None
        self.mp4_stats_done = 0

    def wait_gate(self, f):
        if self.gate.is_set():
            return
        with self.lock:
            self.blocked.append((f.path, f.ops + 1))
        while not self.gate.wait(0.05):
            pass


class SimFile:
    """A write-mode binary file on the simulated disk (what Path.open('xb') hands the recorder)."""

    def __init__(self, sim, path, mode):
        self.sim = sim
        self.path = str(path)
        self._real = REAL_OPEN(self.path, mode)
        self.pending = bytearray()
        self.ops = 0
        self.closed = False

    def fileno(self):
        return self._real.fileno()

    def _disk_write(self, payload):
        self.sim.wait_gate(self)
        self.ops += 1
        if self.ops in self.sim.fail_ops:
            raise OSError(28, 'No space left on device (simulated)')
        if payload:
            self._real.write(payload)

    def write(self, data):
        data = bytes(data)
        if not data:
            return 0
        if self.sim.write_delay:
            time.sleep(self.sim.write_delay)    # a slow but moving disk: each write() call takes this long
        self.pending += data
        while len(self.pending) >= CHUNK:
            self._disk_write(bytes(self.pending[:CHUNK]))
            del self.pending[:CHUNK]
        return len(data)

    def flush(self):
        if self.closed:
            return
        if self.sim.flush_delay:
            time.sleep(self.sim.flush_delay)
        if self.pending:
            self._disk_write(bytes(self.pending))
            self.pending = bytearray()
        if self.sim.flush_error is not None:
            raise self.sim.flush_error
        self._real.flush()

    def close(self):
        if self.closed:
            return
        if self.sim.close_delay:
            time.sleep(self.sim.close_delay)
        try:
            self.flush()
            if self.sim.close_error is not None:
                raise self.sim.close_error
        finally:
            self._real.close()
            self.closed = True


# ----------------------------------------------------------------------------------------------------------------------
# stand-in goggles (the Source boundary of ReceiveSession), stand-in preview, stand-in run log
# ----------------------------------------------------------------------------------------------------------------------
class FeedSource:
    """An in-memory source of video units, the gui/recv/source.py Source interface. Counts what was read."""

    name = 'fake'
    dropped = 0

    def __init__(self, units=UNITS, pace_s=0.0):
        self.units = list(units)
        self.i = self.reads = self.opens = self.closes = 0
        self.pace_s = pace_s                 # a real link's pace: at most this many units a second
        self.close_gate = threading.Event()
        self.close_gate.set()                # cleared: teardown (source.close) blocks, data already read is in

    def ready(self):
        return True

    def open(self):
        self.opens += 1

    def read(self):
        if self.pace_s:
            time.sleep(self.pace_s)
        unit = self.units[self.i % len(self.units)]
        self.i += 1
        self.reads += 1
        return unit

    def restart(self):
        pass

    def close(self):
        self.closes += 1
        while not self.close_gate.wait(0.05):
            pass


class FakePreview:
    """The live view stand-in (gui/recv/preview.py Preview): fed every unit, can hang like a wedged restart."""

    def __init__(self):
        self.writes = 0
        self.dropped = 0
        self.failed = ''
        self.hang_at = None                  # from this many writes on, write() waits for hang_gate (a wedged
        self.hang_gate = threading.Event()   # ffmpeg restart, SIMULATED: no process, no disk)
        self.hang_gate.set()

    def write(self, unit):
        self.writes += 1
        if self.hang_at is not None and self.writes > self.hang_at:
            self.hang_gate.wait(60)

    def close(self):
        pass


class HangLog:
    """A run-log append that hangs (the disk holding the log answers nothing), SIMULATED: a gate, no disk."""

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        self.lines = []

    def __call__(self, text):
        while not self.gate.wait(0.05):
            pass
        self.lines.append(text)

    def release(self):
        self.gate.set()


# ----------------------------------------------------------------------------------------------------------------------
# the stand-in MP4 converter (no real FFmpeg): a python script; argv, input hash and run count land in a log file
# ----------------------------------------------------------------------------------------------------------------------
CONVERTER = r"""
import hashlib, json, os, sys, time
time.sleep(float(os.environ.get('SIMFF_SLEEP') or 0))
args = sys.argv[1:]
src = args[args.index('-i') + 1]
dst = args[-1]
mode = os.environ.get('SIMFF_MODE', 'ok')
data = sys.stdin.buffer.read()
if dst == 'fd:' and mode == 'ok':
    sys.stdout.buffer.write(b'MP4-SIM' + b'\0' * max(1024, int(len(data) * 0.8)))
log = os.environ.get('SIMFF_LOG')
if log:
    with open(log, 'a', encoding='utf-8') as f:
        f.write(json.dumps({'mode': mode, 'src': src, 'dst': dst, 'in_size': len(data),
                            'sha': hashlib.sha256(data).hexdigest(), 'argv': args}) + '\n')
sys.exit(0 if mode == 'ok' else 3)
"""


REAL_POPEN = subprocess.Popen


class StandInPopen(REAL_POPEN):
    """The stand-in converter is a python script. Windows cannot launch a script by its name, so it is started
    with this interpreter, on every system; anything else is launched unchanged."""

    def __init__(self, args, *a, **k):
        if isinstance(args, (list, tuple)) and args and str(args[0]).endswith('.py'):
            args = [sys.executable, *args]
        super().__init__(args, *a, **k)


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.folder = tmp_path / 'rec'
        self.sim = DiskSim()
        self.sessions = []
        self.sources = []
        self.apis = []
        self.hanglog = None
        self.previews = []
        self.folder.mkdir()
        script = tmp_path / 'fake_ffmpeg_sim.py'
        script.write_text('#!%s\n%s' % (sys.executable, CONVERTER), encoding='utf-8')
        script.chmod(0o755)
        self.converter = str(script)
        self.conv_log = tmp_path / 'converter-log.jsonl'
        monkeypatch.setenv('SIMFF_LOG', str(self.conv_log))
        # Bursts here test storage and stop races, with an already measured session rate.
        monkeypatch.setattr(ReceiveSession, '_rate', lambda self: 30)
        monkeypatch.setattr(record.Recording, '_verify', lambda *a: None)  # stand-in movie
        monkeypatch.setattr(io, 'open', self._open)
        monkeypatch.setattr(os, 'stat', self._stat)
        monkeypatch.setattr(subprocess, 'Popen', StandInPopen)
        self._watchdog = threading.Timer(WATCHDOG_S, self.release)
        self._watchdog.daemon = True
        self._watchdog.start()

    # -- patched file-system boundary (this rig's folder only, write-opens of .h264; .mp4 stat on demand) -------
    def _open(self, file, mode='r', *a, **k):
        name = str(file)
        if (name.startswith(str(self.folder)) and name.endswith('.h264')
                and any(m in mode for m in ('x', 'w', 'a'))):
            f = SimFile(self.sim, file, mode)
            self.sim.files[f.path] = f
            return f
        return REAL_OPEN(file, mode, *a, **k)

    def _stat(self, path, *a, **k):
        name = str(path)
        if (self.sim.mp4_stats_allowed is not None and name.startswith(str(self.folder))
                and name.endswith('.part')):
            if self.sim.mp4_stats_done >= self.sim.mp4_stats_allowed:
                raise OSError(5, 'checking the MP4 failed (simulated)')
            self.sim.mp4_stats_done += 1
        return REAL_STAT(path, *a, **k)

    # -- builders the tests use --
    def source(self, units=UNITS, pace_s=0.0):
        self.sources.append(FeedSource(units, pace_s))
        return self.sources[-1]

    def session(self, source=None, preview=None, **kw):
        kw.setdefault('ffmpeg', self.converter)
        kw.setdefault('folder', str(self.folder))
        kw.setdefault('link_poll_s', 0.05)
        if preview is None:
            preview = FakePreview()
        self.previews.append(preview)
        kw.setdefault('make_preview', lambda _f, _h: preview)
        rx = ReceiveSession(source if source is not None else self.source(pace_s=0.0005), **kw)   # a link's pace
        self.sessions.append(rx)
        rx.start()
        return rx

    def api(self, source, **kw):
        """A ReceiveApi driving the session the way the window does (recordings folder = the rig's)."""
        kw.setdefault('net_setup', lambda: {'result': 'ok'})      # never the elevated PowerShell of netsetup
        kw.setdefault('make_source', lambda: source)
        kw.setdefault('tg_present', lambda: False)
        kw.setdefault('ffmpeg', lambda: None)
        kw.setdefault('folder', str(self.folder))
        kw.setdefault('settings_base', self.tmp)
        api = api_mod.ReceiveApi(net_status=lambda: 'ready', **kw)
        self.apis.append(api)
        return api

    # -- observers --
    def converter_calls(self):
        if not self.conv_log.is_file():
            return []
        return [json.loads(line) for line in self.conv_log.read_text(encoding='utf-8').splitlines() if line.strip()]

    def raw_files(self):
        return [(p, REAL_OPEN(f.path, 'rb').read()) for p, f in sorted(self.sim.files.items())
                if os.path.isfile(f.path)]

    def message(self, rx):
        return rx.snapshot()['message']

    def release(self):
        self.sim.release()
        for s in self.sources:
            s.close_gate.set()
        for p in self.previews:
            p.hang_gate.set()
        if self.hanglog is not None:
            self.hanglog.release()

    def close(self):
        self._watchdog.cancel()
        self.release()                       # every gate open before any stop(), so nothing wedges
        for api in self.apis:
            api._close(wait=10)
        for rx in self.sessions:
            rx.stop(wait=10)
        deadline = time.monotonic() + 15
        for rx in self.sessions:
            while rx.running() and time.monotonic() < deadline:
                time.sleep(0.05)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    made = Rig(tmp_path, monkeypatch)
    try:
        yield made
    finally:
        made.close()


def start_stuck_recording(rig, **kw):
    """A recording whose first real disk write never returns; waits until the disk really is being waited on."""
    rig.sim.gate.clear()
    rx = rig.session(**kw)
    assert wait_for(lambda: rig.sim.blocked, 5.0), 'the simulated disk was never waited on: the scenario is off'
    return rx


def answers(rig, rx):
    """A snapshot() call and how long it took (status answers while the disk is stuck)."""
    t0 = time.monotonic()
    state, snap = call_with_timeout(rx.snapshot, ANSWER_S)
    return state, snap, time.monotonic() - t0


# ======================================================================================================================
# RawWriter (gui/recv/rawwriter.py): the one-writer-per-file unit underneath every recording
# ======================================================================================================================
def test_rawwriter_writes_everything_in_order_and_closes_clean(rig):
    f = SimFile(rig.sim, rig.folder / 'one.h264', 'xb')
    w = rawwriter.RawWriter(f)
    t0 = time.monotonic()
    for i, unit in enumerate(UNITS):
        assert w.offer(unit, t0 + i * 0.01) == ''
    w.end()
    ok, cause = w.wait_done(time.monotonic() + 5)
    assert (ok, cause) == (True, '')
    assert f.closed and (rig.folder / 'one.h264').read_bytes() == b''.join(UNITS)   # exact bytes, once, in order
    assert rawwriter.ended_writers() == 0          # a writer that finished does not count as stuck


def test_rawwriter_backlog_limit_fires_and_every_accepted_byte_survives(rig, monkeypatch):
    """The backlog is bounded by time; at the limit offer() names the problem; every byte accepted before
    it is written once the disk answers (the file is an exact prefix of the accepted stream)."""
    f = SimFile(rig.sim, rig.folder / 'two.h264', 'xb')
    w = rawwriter.RawWriter(f, backlog_s=0.6)
    rig.sim.gate.clear()
    t0 = time.monotonic()
    problem = ''
    i = 0
    deadline = time.monotonic() + 5
    while not problem and time.monotonic() < deadline:
        problem = w.offer(_slice_unit(i), time.monotonic() - t0)
        i += 1
    assert 'fell behind' in problem and '0.6' in problem
    accepted = i                                  # the triggering unit is accepted too: nothing is dropped
    assert w.offer(b'later', time.monotonic() - t0) == problem     # after the limit nothing more is accepted
    rig.sim.release()
    w.end()
    ok, cause = w.wait_done(time.monotonic() + 5)
    assert (ok, cause) == (True, '')
    data = (rig.folder / 'two.h264').read_bytes()
    assert data == b''.join(_slice_unit(n) for n in range(accepted))


def test_rawwriter_limit_covers_the_batch_already_handed_to_a_slow_write(rig):
    """The backlog limit counts the batch already handed to a slow write, not only still-queued video: with each
    write taking 4 s, the oldest not-yet-written unit waits ~one write in the queue plus ~one write in flight,
    so the recording must fail around the limit (not at ~8 s, and not run on past it)."""
    f = SimFile(rig.sim, rig.folder / 'slow.h264', 'xb')
    rig.sim.write_delay = 4.0
    w = rawwriter.RawWriter(f, backlog_s=5.0)
    w.offer(_slice_unit(0), 0.0)                    # handed to the write at once: in flight for 4 s
    assert wait_for(lambda: w._writing_bytes > 0, 5.0), 'the first write never went in flight'
    # the still-queued video is young; the limit fires on the in-flight unit once it is 5 s old
    problem = w.offer(_slice_unit(1), 5.0)
    assert 'fell behind' in problem and '5' in problem, problem
    rig.sim.release()
    w.end()
    assert w.wait_done(time.monotonic() + 15) == (True, '')     # the 4 s write already started still has to end
    assert (rig.folder / 'slow.h264').read_bytes() == _slice_unit(0) + _slice_unit(1)


def test_rawwriter_limit_covers_a_single_blocked_write(rig):
    """One write blocked (the disk answers nothing) fails the recording once the video already handed to it has
    waited the limit, with no queue behind it -- a queue-only check would never fire."""
    f = SimFile(rig.sim, rig.folder / 'blocked.h264', 'xb')
    rig.sim.gate.clear()
    w = rawwriter.RawWriter(f, backlog_s=1.0)
    unit = _slice_unit(0) * 8                       # one batch that reaches the disk and blocks there
    w.offer(unit, 0.0)
    assert wait_for(lambda: w._writing_bytes > 0, 5.0), 'the write never went in flight'
    problem = w.offer(_slice_unit(1), 1.0)          # 1 s later the in-flight unit is over the limit
    assert 'fell behind' in problem and '1' in problem, problem
    rig.sim.release()
    w.end()
    assert w.wait_done(time.monotonic() + 5) == (True, '')
    assert (rig.folder / 'blocked.h264').read_bytes() == unit + _slice_unit(1)


def test_rawwriter_memory_limit_counts_the_bytes_in_flight(rig, monkeypatch):
    """The memory backstop counts the bytes already handed to the write, not only the still-queued bytes: a batch
    in flight keeps counting against the limit, so a flood that stays under the limit while queued fails once it
    is handed to a blocked write and the next batch joins it."""
    monkeypatch.setattr(rawwriter, 'QUEUE_BYTES_MAX', 20 * 1024)
    f = SimFile(rig.sim, rig.folder / 'mem.h264', 'xb')
    rig.sim.gate.clear()
    w = rawwriter.RawWriter(f, backlog_s=30)        # a long backlog: only the memory limit can fire
    first = _slice_unit(0) * 6                      # ~12 KB: over a chunk, so it reaches the disk and blocks
    w.offer(first, 0.0)
    assert wait_for(lambda: w._writing_bytes > 0, 5.0), 'the write never went in flight'
    # in flight and under the limit on its own: no failure yet
    assert w._queued_bytes == 0 and 0 < w._writing_bytes < rawwriter.QUEUE_BYTES_MAX
    second = _slice_unit(1) * 6                     # ~12 KB more: queued alone is still under the limit...
    problem = w.offer(second, 0.5)
    # ...but with the in-flight batch counted the unwritten bytes pass the limit and fail the recording
    assert 'fell behind' in problem, problem
    assert len(second) < rawwriter.QUEUE_BYTES_MAX < len(first) + len(second)
    rig.sim.release()
    w.end()
    assert w.wait_done(time.monotonic() + 5) == (True, '')
    assert (rig.folder / 'mem.h264').read_bytes() == first + second


def test_rawwriter_in_flight_count_clears_after_a_write(rig):
    """A completed write stops counting against the limit: a unit offered well past the limit, on a disk that
    keeps up, does not fail the recording."""
    f = SimFile(rig.sim, rig.folder / 'healthy.h264', 'xb')
    w = rawwriter.RawWriter(f, backlog_s=5.0)
    first = _slice_unit(0)
    assert w.offer(first, 0.0) == ''
    assert wait_for(lambda: w.written == len(first), 5.0), 'the first write never returned'
    time.sleep(0.2)                                 # let the writer thread go back to waiting
    assert w.offer(_slice_unit(1), 60.0) == ''
    w.end()
    assert w.wait_done(time.monotonic() + 5) == (True, '')
    assert (rig.folder / 'healthy.h264').read_bytes() == first + _slice_unit(1)


def test_slow_but_moving_disk_fails_under_a_steady_stream(rig):
    """A disk that is slow but moving (each write ~4 s) still fails the recording at the limit under a steady
    stream: the limit covers the video already handed to the write, so the oldest not-yet-written unit (one
    write queued plus one in flight) fails the recording instead of it running past 5 s. Receiving goes on."""
    rig.sim.write_delay = 4.0
    src = rig.source(pace_s=0.02)                    # a steady stream: ~50 units a second
    rx = rig.session(source=src, record=True)        # the shipped 5 s limit
    assert wait_for(lambda: rx.snapshot()['recording'], 10)
    assert wait_message(rx, MSG_FAILED, 3 * WAIT_S), (
        'a slow-but-moving disk never failed the recording: the limit ignores the batch already handed to the write')
    snap = rx.snapshot()
    assert snap['recordings'] and snap['recordings'][0]['result'] == 'failed', snap['recordings']
    reads0 = src.reads
    time.sleep(1.0)
    assert src.reads > reads0, 'receiving stopped once the recording failed'
    rx.stop(wait=10)
    rig.sim.release()
    assert wait_for(lambda: all(f.closed for f in rig.sim.files.values()), 10)
    raws = rig.raw_files()
    assert raws and 0 < len(raws[0][1]) and raws[0][1] == stream_prefix(len(raws[0][1])), \
        'the kept raw is not an exact prefix of the accepted stream'


def test_rawwriter_write_error_first_cause_and_the_file_stays_a_prefix(rig):
    """The first error is the reported one; after a write error nothing later is written over the gap."""
    f = SimFile(rig.sim, rig.folder / 'three.h264', 'xb')
    rig.sim.fail_ops = {2}
    rig.sim.close_error = OSError(5, 'close failed too (simulated)')
    w = rawwriter.RawWriter(f)
    t0 = time.monotonic()
    problem = ''
    i = 0
    while not problem and i < 400:
        problem = w.offer(_slice_unit(i), t0 + i * 0.01)
        i += 1
    assert problem.startswith('writing the file failed'), problem          # not the later close error
    w.end()
    ok, cause = w.wait_done(time.monotonic() + 5)
    assert ok is False and cause == problem                                  # the first error
    data = (rig.folder / 'three.h264').read_bytes()
    assert 0 < len(data) and data == b''.join(_slice_unit(n) for n in range(i))[:len(data)]


def test_rawwriter_wait_done_times_out_when_the_close_outlasts_the_deadline(rig):
    """A wait has one deadline, set once; a close beyond it reports the wait as not done."""
    f = SimFile(rig.sim, rig.folder / 'four.h264', 'xb')
    rig.sim.close_delay = 3.0
    w = rawwriter.RawWriter(f)
    w.offer(_slice_unit(0), 0.0)
    w.end()
    assert w.wait_done(time.monotonic() + 0.5) == (None, '')                 # one deadline, not renewed
    assert w.wait_done(time.monotonic() + 5) == (True, '')
    assert f.closed and rawwriter.ended_writers() == 0


def test_stuck_writers_are_registered_process_wide_until_they_drain(rig):
    """A writer whose recording ended while it still waits for the disk is counted; once it has
    stored and closed its file it is no longer stuck."""
    rig.sim.gate.clear()
    files = [SimFile(rig.sim, rig.folder / ('w%d.h264' % n), 'xb') for n in range(2)]
    writers = [rawwriter.RawWriter(f, backlog_s=30) for f in files]
    for w in writers:
        w.offer(_slice_unit(0) * 20, 0.0)
        w.end()
    assert wait_for(lambda: rawwriter.ended_writers() == 2, 5.0)
    rig.sim.release()
    assert wait_for(lambda: rawwriter.ended_writers() == 0, 5.0)
    for n, f in enumerate(files):
        assert f.closed and (rig.folder / ('w%d.h264' % n)).read_bytes() == _slice_unit(0) * 20


def test_rawwriter_end_registers_before_the_writer_thread_can_unregister(rig, monkeypatch):
    """end()'s registration of an ended writer must happen-before the writer thread's possible
    unregistration (its close). The stand-in registry lock below forces the worst-case interleaving open: the
    ending thread is held at the registry lock (bounded) so the writer thread can reach its discard first. If
    the registration can still come later (add after the lock's release, not before notify), the discard runs
    first and the registry keeps a stale entry for ever: ended_writers() overcounts, and once the ghosts reach
    STUCK_WRITERS_MAX a later Record is refused by them."""
    real_lock = rawwriter._ENDED_LOCK

    class RegistryRace:
        """The registry lock (_ENDED_LOCK) stand-in: the writer thread's acquire (its discard right after the
        close) passes at once and is marked; every other thread's acquire (end()'s registration, the test's own
        ended_writers()) is held until the writer was there -- the discard is given the whole window a plain
        thread switch between end()'s condition release and its registry lock could ever give it (bounded)."""
        def __init__(self):
            self.writer_was_there = threading.Event()

        def __enter__(self):
            if threading.current_thread().name == 'recv-rawwrite':
                real_lock.acquire()
                self.writer_was_there.set()
            else:
                self.writer_was_there.wait(1.0)     # nothing to wait for once any writer discarded
                real_lock.acquire()
            return real_lock

        def __exit__(self, *_exc):
            real_lock.release()
            return False

    race = RegistryRace()
    monkeypatch.setattr(rawwriter, '_ENDED_LOCK', race)
    writers = []
    for n in range(STUCK_MAX):
        f = SimFile(rig.sim, rig.folder / ('race%d.h264' % n), 'xb')
        w = rawwriter.RawWriter(f)
        w.offer(_slice_unit(0), 0.0)
        writers.append(w)
    for w in writers:
        race.writer_was_there.clear()
        w.end()                                     # with the race forced open, the close can win it
        assert w.wait_done(time.monotonic() + 5) == (True, '')
    assert wait_for(lambda: rawwriter.ended_writers() == 0, 5.0), (
        'a writer whose close won the race stayed registered for ever: ended_writers() overcounts (%d) and a '
        'later Record is refused by ghosts' % rawwriter.ended_writers())
    rx = rig.session(source=rig.source([UNIT_FIRST], pace_s=0.0005))  # On at SPS
    assert wait_for(lambda: rx.snapshot()['phase'] == 'live', 5)
    ok, msg, detail = rx.set_record(True)           # a Record answered by the registry, not by ghosts
    assert ok and msg != MSG_REFUSED, (
        'a later Record was refused though every writer had drained: %s %s' % (msg, detail))
    assert wait_for(lambda: rx._rec is not None and rx._rec.units >= 3, 5), 'the new recording got no video'
    ok, _, _ = rx.set_record(False)
    assert ok
    assert wait_message(rx, MSG_SAVED, 10)


# ======================================================================================================================
# guards: the healthy behaviour stays, hollow units are no backlog
# ======================================================================================================================
def test_guard_healthy_gui_recording_is_saved_as_an_mp4(rig):
    """GUARD: today's good behaviour must stay — every byte once, in order; the MP4 by copy; the raw
    retained; 'saved'; the outcome is in the snapshot's recordings with its result word and path."""
    rx = rig.session(record=True)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 40, 10)
    ok, _, _ = rx.set_record(False)
    assert ok
    assert wait_message(rx, MSG_SAVED, 10)
    calls = rig.converter_calls()
    assert len(calls) == 1 and calls[0]['dst'] == 'fd:' and calls[0]['src'] == 'pipe:0'
    expected = stream_prefix(calls[0]['in_size'])
    assert calls[0]['sha'] == hashlib.sha256(expected).hexdigest()           # exact bytes, once, in order
    files = sorted(p.name for p in rig.folder.iterdir())
    assert len(files) == 2 and files[0].endswith('.h264') and files[1].endswith('.mp4')
    assert (rig.folder / files[0]).read_bytes() == expected
    snap = rx.snapshot()
    recs = snap['recordings']
    assert len(recs) == 1 and recs[0]['result'] == 'saved' and recs[0]['file'].endswith('.mp4'), recs
    assert rig.sim.files[str(rig.folder / files[0])].closed                             # the raw was closed properly
    rx.stop(wait=10)
    assert not rx.running()


def test_guard_many_empty_units_never_fail_the_recording(rig):
    """GUARD: empty units while the disk is stuck are no backlog — nothing unwritten exists, so no failure
    may be invented and Stop ends cleanly."""
    rig.sim.gate.clear()
    src = rig.source(EMPTY_UNITS)
    rx = rig.session(source=src, record=True, backlog_s=0.6)
    seen = set()
    end = time.monotonic() + 2.5
    while time.monotonic() < end:
        seen.add(rig.message(rx))
        time.sleep(0.05)
    assert src.reads > 1000, src.reads                                       # receiving went on at full speed
    assert MSG_FAILED not in seen and MSG_SAVED not in seen, seen
    state, _ = call_with_timeout(rx.stop, ANSWER_S)
    assert state == 'ok', state
    assert wait_for(lambda: not rx.running(), 10)
    rig.sim.release()
    empty, = rig.folder.iterdir()
    assert empty.suffix == '.h264' and empty.stat().st_size == 0


# ======================================================================================================================
# with storage slow or stuck, receiving, the live view, status, Record and Stop keep working
# ======================================================================================================================
def test_receiving_preview_status_record_and_stop_all_work_while_the_disk_is_stuck(rig):
    """No file wait on the receiving thread or under a shared lock: reads go on, the live view is fed,
    snapshot()/set_record()/stop() all answer far inside the one limit."""
    src = rig.source()
    preview = FakePreview()
    rx = rig.session(source=src, preview=preview, record=True, backlog_s=1.0)
    assert wait_for(lambda: rig.message(rx) == 'shell.rx_msg_live', 5), 'the session never went live'
    rig.sim.gate.clear()                                         # the disk answers nothing from here on
    assert wait_for(lambda: rig.sim.blocked, 5.0), 'the simulated disk was never waited on: scenario off'
    reads0, fed0 = src.reads, preview.writes
    time.sleep(1.0)
    assert src.reads > reads0, 'receiving stalled with the disk: the write blocked the receiving thread'
    assert preview.writes > fed0, 'the live view froze with the disk'
    state, snap, took = answers(rig, rx)
    assert state == 'ok' and snap['phase'] and took < ANSWER_S, (state, took)
    state, answer = call_with_timeout(lambda: rx.set_record(False), ANSWER_S)
    assert state == 'ok' and answer[0], state
    state, _ = call_with_timeout(rx.stop, ANSWER_S)
    assert state == 'ok', state


def test_a_hung_run_log_append_never_holds_a_stop(rig, monkeypatch):
    """The tab's run-log append hanging on a stuck disk (here a stand-in log function on a gate) must not
    hold the Stop: the Stop is issued first and the log line lands when the log answers again."""
    if sys.platform == 'win32':
        # Preflight uses shutil.which before StandInPopen launches the script with Python.
        monkeypatch.setenv('PATHEXT', (os.environ.get('PATHEXT') or '.COM;.EXE;.BAT;.CMD') + ';.PY')
    rig.hanglog = HangLog()
    monkeypatch.setattr(share_switch, 'run_log', rig.hanglog)    # what api._run_log falls back to
    src = rig.source()
    api = rig.api(src, ffmpeg=lambda: rig.converter, session_options={'make_preview': lambda *_: FakePreview()})
    start = api.start({'consent': True, 'record': True})
    assert start['ok'], start
    assert wait_for(lambda: api.state()['phase'] == 'live', 10)
    rig.hanglog.gate.clear()                                     # the run log's disk answers nothing now
    t0 = time.monotonic()
    out = api.stop()
    took = time.monotonic() - t0
    assert out['ok'] and took < WAIT_S, 'a Stop with a hung run-log append took %.1f s' % took
    assert wait_for(lambda: not api._rx.running(), 5)
    rig.hanglog.release()
    assert wait_for(lambda: 'Goggles -> PC: Stop pressed' in rig.hanglog.lines, 5), 'the line never landed'


def test_a_hung_preview_restart_from_the_receiving_path_still_lets_stop_work(rig):
    """A preview restart reached from the receiving path (its process start hanging, SIMULATED by a gated
    preview write) wedges neither receiving nor a real concurrent Stop."""
    src = rig.source(pace_s=0.01)                                # a real link's pace: no backlog, healthy disk
    preview = FakePreview()
    preview.hang_at = 30                                         # the 31st feed hangs like a wedged restart
    preview.hang_gate.clear()
    rx = rig.session(source=src, preview=preview, record=True, backlog_s=30)
    assert wait_for(lambda: rig.message(rx) == 'shell.rx_msg_live', 5)
    time.sleep(0.5)                                              # the restart hang is reached from the pump
    reads0 = src.reads
    time.sleep(1.0)
    assert src.reads > reads0, 'the hung preview restart stalled the receiving thread'
    state, snap = call_with_timeout(rx.snapshot, ANSWER_S)
    assert state == 'ok' and snap['phase']
    state, _ = call_with_timeout(rx.stop, ANSWER_S)              # a real concurrent Stop
    assert state == 'ok'
    preview.hang_gate.set()
    assert wait_for(lambda: not rx.running(), 10)
    assert wait_for(lambda: len(rig.converter_calls()) == 1, 10)  # the healthy recording was saved normally
    assert wait_for(lambda: rig.message(rx) == MSG_SAVED, 10)


# ======================================================================================================================
# the bounded backlog, the failure at its limit, the kept data, receiving on; the healthy burst
# ======================================================================================================================
def test_stuck_disk_fails_at_the_backlog_limit_data_kept_receiving_on(rig):
    """With the shipped limits (the approved provisional 5 s): at the limit the recording is reported
    failed at once (never left filling memory, never called complete), the accepted bytes are kept in the raw,
    nothing is converted, receiving goes on."""
    assert WAIT_S == 5.0, 'the one approved provisional per-wait value'
    src = rig.source(pace_s=0.0005)          # a fast real link's pace (2000 units/s): pressure without a CPU flood
    rx = start_stuck_recording(rig, source=src, record=True)
    assert wait_message(rx, MSG_FAILED, 3 * WAIT_S), (
        'the disk was stuck and the recording was never reported failed: the backlog is unbounded, or its '
        'limit is not acted on, or the status hides behind a lock the stuck write holds')
    time.sleep(0.3)                                              # a decided failure must not flap to a success
    snap = rx.snapshot()
    assert snap['message'] == MSG_FAILED and not snap['recording']
    recs = snap['recordings']
    assert len(recs) == 1 and recs[0]['result'] == 'failed', recs   # its own result word
    assert recs[0]['file'].endswith('.h264') and Path(recs[0]['file']).is_file()   # an existing path
    reads0 = src.reads
    time.sleep(1.0)
    assert src.reads > reads0, 'receiving did not go on after the recording failed'
    rx.stop(wait=10)
    rig.sim.release()
    assert wait_for(lambda: all(f.closed for f in rig.sim.files.values()), 10)
    raws = rig.raw_files()
    assert len(raws) == 1 and 0 < len(raws[0][1])
    assert raws[0][1] == stream_prefix(len(raws[0][1])), 'accepted data was not kept byte-exact and in order'
    assert rig.converter_calls() == [], 'a failed recording was converted (it must stay the kept raw file)'


def test_a_large_batch_above_queue_scale_on_a_healthy_disk_is_stored_complete(rig):
    """Arrival size alone is not exhaustion — a valid batch far above the preview/queue scale (300 units of
    about 2.3 KB while the disk pauses for less than the backlog limit) is stored complete and saved. In a
    fixed-capacity queue more than half of it would have been dropped instead."""
    src = rig.source(pace_s=0.002)                               # a real link's pace: 500 units a second
    rx = rig.session(source=src, record=True, backlog_s=1.5)
    started = wait_for(lambda: rx.snapshot()['recording'], 5)
    assert started
    rig.sim.gate.clear()                                         # the disk pauses, less than the backlog limit
    assert wait_for(lambda: rig.sim.blocked, 5.0)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 300, 10)   # the batch arrived while it paused
    rig.sim.gate.set()
    ok, _, _ = rx.set_record(False)
    assert ok
    assert wait_message(rx, MSG_SAVED, 10), 'a healthy disk that catches up inside the limit must save the batch'
    calls = rig.converter_calls()
    assert len(calls) == 1
    assert calls[0]['sha'] == hashlib.sha256(stream_prefix(calls[0]['in_size'])).hexdigest()
    rx.stop(wait=10)


def test_after_the_failure_a_new_record_is_needed_and_does_not_hide_it(rig):
    """The failure stands (a new Record starts a new recording, which then works on the working disk),
    and the later success never hides the earlier failure from the status."""
    rx = start_stuck_recording(rig, source=rig.source(pace_s=0.0005), record=True, backlog_s=1.0)
    assert wait_message(rx, MSG_FAILED, 10), 'the backlog-limit failure was never reported'
    rig.sim.release()
    assert wait_for(lambda: all(f.closed for f in rig.sim.files.values()), 10)
    raws = rig.raw_files()
    assert len(raws) == 1 and raws[0][1] == stream_prefix(len(raws[0][1]))
    rx.source.units = [UNIT_FIRST] * len(UNITS)                 # next interval starts at an SPS
    ok, msg, detail = rx.set_record(True)                        # a new Record is needed — and suffices
    assert ok, (msg, detail)
    assert wait_for(lambda: len(rig.sim.files) == 2 and list(rig.sim.files.values())[1].ops >= 1, 5), \
        'the new recording never stored anything'
    ok, _, _ = rx.set_record(False)
    assert ok
    assert wait_for(lambda: len(rig.converter_calls()) >= 1, 10), 'the new recording was not converted after its Stop'
    assert wait_for(lambda: len(rig.converter_calls()) == 1
                    and len([p for p in rig.folder.iterdir() if p.suffix == '.mp4']) == 1
                    and os.path.basename(raws[0][0]) in os.listdir(rig.folder), 10), (
        'only the good recording was converted and the failed raw still stands: %s'
        % sorted(p.name for p in rig.folder.iterdir()))
    time.sleep(0.3)
    snap = rx.snapshot()
    assert snap['message'] == MSG_FAILED, 'the later success hid the earlier failure: %r' % snap['message']
    results = [r['result'] for r in snap['recordings']]
    assert results == ['failed', 'saved'], results               # every recording reported with its own word


# ======================================================================================================================
# the stop store limit; write/flush/close errors are failures; the raw is kept; never converted
# ======================================================================================================================
def test_stop_store_limit_fails_the_recording_and_the_raw_is_kept(rig):
    """With the shipped 5 s: the disk holds the stop's flush/close longer than the one limit counted from the
    Stop (set once, never renewed): the recording is failed explicitly, the raw kept (it completes when the disk
    answers), the session is not left busy, and the outcome stays decided."""
    assert WAIT_S == 5.0, 'the one approved provisional per-wait value'
    rx = rig.session(record=True)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 30, 10)
    t0 = time.monotonic()
    rig.sim.gate.clear()                                         # the disk outlasts the limit from here
    rx.stop(wait=WAIT_S)
    assert wait_for(lambda: not rx.running(), 2 * WAIT_S), 'the Stop left the session busy past its one limit'
    took = time.monotonic() - t0
    assert took <= 2 * WAIT_S + 1.0, took
    assert wait_message(rx, MSG_FAILED, 2 * WAIT_S), 'no failure word for the overdue store'
    snap = rx.snapshot()
    assert snap['recordings'] and snap['recordings'][0]['result'] == 'failed'
    assert '5 s limit' in snap['detail'], snap['detail']
    later = rig.message(rx)
    rig.sim.release()                                            # the disk answers again: the raw completes
    assert wait_for(lambda: all(f.closed for f in rig.sim.files.values()), 3 * WAIT_S)
    raws = rig.raw_files()
    assert raws and raws[0][1] == stream_prefix(len(raws[0][1])), 'the kept raw is not the accepted prefix'
    assert rig.converter_calls() == [], 'a failed recording was converted'
    time.sleep(1.0)
    assert rig.message(rx) == later == MSG_FAILED, 'a decided failure flapped'


def test_a_close_error_at_stop_is_reported_failed_never_saved(rig):
    """A flush/close error while Stop stores the file means: failed (never saved/idle), the raw kept,
    never converted — and the first error is the one reported."""
    rig.sim.flush_error = OSError(5, 'flush failed (simulated)')
    rig.sim.close_error = OSError(5, 'close failed (simulated)')
    rx = rig.session(record=True)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 30, 10)
    rx.stop(wait=10)
    assert not rx.running()
    snap = rx.snapshot()
    assert snap['message'] == MSG_FAILED, snap['message']
    assert 'flush failed' in snap['detail'], snap['detail']          # the first error (flush ran first)
    raws = [p for p in rig.folder.iterdir() if p.suffix == '.h264']
    assert len(raws) == 1 and raws[0].stat().st_size > 0, 'the raw file of a failed recording must be kept'
    assert rig.converter_calls() == [] and not list(rig.folder.glob('*.mp4')), 'a failed recording was converted'


def test_a_write_error_then_stop_keeps_the_prefix_and_never_converts(rig):
    """A write error fails the recording at once; the raw with the accepted bytes (an exact prefix) is
    kept, never converted, never deleted; the first error is the one reported even when close also fails."""
    rig.sim.fail_ops = {2}
    rig.sim.close_error = OSError(5, 'close failed too (simulated)')
    rx = rig.session(record=True)
    assert wait_message(rx, MSG_FAILED, 10), 'the write error was not reported as a recording failure'
    detail = rx.snapshot()['detail']
    assert 'writing the file failed' in detail, detail               # the first error, not the close error
    rx.stop(wait=10)
    raws = [p for p in rig.folder.iterdir() if p.suffix == '.h264']
    assert len(raws) == 1, sorted(p.name for p in rig.folder.iterdir())
    data = raws[0].read_bytes()
    assert 0 < len(data) and data == stream_prefix(len(data)), 'the kept raw does not hold an exact prefix'
    assert rig.converter_calls() == [] and not list(rig.folder.glob('*.mp4'))
    assert rig.message(rx) == MSG_FAILED


def test_source_teardown_blocking_does_not_hold_the_recording(rig):
    """The source's close hangs (teardown); the recording must still store and close within its limit of
    the Stop — its end must not be hostage to the session thread's blocked close."""
    src = rig.source()
    rx = rig.session(source=src, record=True, store_s=1.5)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 40, 10)
    src.close_gate.clear()
    t0 = time.monotonic()
    rx.stop(wait=1.0)
    files = list(rig.sim.files.values())
    assert files and wait_for(lambda: files[0].closed, 5), (
        'the raw file was still not closed well after the stop store limit: it waited for the blocked teardown')
    assert wait_message(rx, (MSG_SAVED, MSG_FAILED), 5), 'no outcome word for the recording within the limit'
    assert time.monotonic() - t0 <= 3 * WAIT_S
    if rig.message(rx) == MSG_SAVED:
        assert wait_for(lambda: len(rig.converter_calls()) == 1, 10)
        calls = rig.converter_calls()
        assert calls[0]['sha'] == hashlib.sha256(stream_prefix(calls[0]['in_size'])).hexdigest()
    else:
        raws = rig.raw_files()
        assert raws and raws[0][1] == stream_prefix(len(raws[0][1]))
    src.close_gate.set()


def test_an_exception_while_checking_the_mp4_is_failed_and_keeps_both_files(rig):
    """The converter exits 0, the MP4 exists, but reading it back to check it faults: never saved (nothing
    was verified), and neither the raw nor the unchecked MP4 may be deleted."""
    rx = rig.session(record=True)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 30, 10)
    rig.sim.mp4_stats_allowed = 1                          # exists()/is_file() pass; the read-back of the size faults
    ok, _, _ = rx.set_record(False)
    assert ok
    assert wait_for(lambda: rig.converter_calls(), 10), 'the MP4 step did not run'
    assert wait_message(rx, (MSG_FAILED, MSG_SAVED), 10), 'the recording never got an outcome word'
    assert rig.message(rx) == MSG_FAILED, 'an MP4 whose check threw must not be called saved'
    assert not list(rig.folder.glob('*.mp4'))
    mp4s = list(rig.folder.glob('*.part'))
    assert len(mp4s) == 1, 'the unchecked MP4 the converter just made (exit 0) was deleted'
    raws = [p for p in rig.folder.iterdir() if p.suffix == '.h264']
    assert len(raws) == 1, 'the raw file is not kept after the failed MP4 check'
    recs = rx.snapshot()['recordings']
    assert recs and recs[0]['result'] == 'failed' and 'checking the MP4 failed' in recs[0]['detail'], recs
    rig.sim.release()
    rx.stop(wait=10)

# ======================================================================================================================
# a conversion slower than the raw store limit must not be abandoned
# ======================================================================================================================
def test_a_conversion_past_the_raw_store_limit_keeps_receiving_until_it_ends(rig, monkeypatch):
    """The finisher thread stores the raw, then converts it to MP4. Joining it only until the raw store
    deadline abandoned every slower conversion (the Mac helper left and cut it off; receiving() went False
    while it still ran). Fixed: the store keeps its one deadline (the tests above), and a stored raw's
    conversion is waited for as upstream's remux join was — receiving() stays True until it really ends,
    and status keeps answering meanwhile. SIMULATED converter, SIMFF_SLEEP past the shipped 5 s."""
    from gui.recv import session as session_mod
    monkeypatch.setenv('SIMFF_SLEEP', '%g' % (WAIT_S + 3))    # a conversion past the one raw store limit
    rx = rig.session(record=True)
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 30, 10)
    rx.stop()                                                  # the asking itself never waits
    time.sleep(WAIT_S + 1.5)                                   # past the store limit, the conversion runs
    assert rx.running() and session_mod.receiving(), (
        'receiving() went False while the conversion still ran: it would be abandoned (cut off unfinished)')
    state, _snap, _took = answers(rig, rx)
    assert state == 'ok', 'status did not answer during the conversion'   # and Stop above returned at once
    assert wait_message(rx, MSG_SAVED, WAIT_S + 5), 'the waited-for conversion never ended saved'
    assert wait_for(lambda: not session_mod.receiving() and not rx.running(), WAIT_S), \
        'receiving() never went False after the conversion really ended'
    calls = rig.converter_calls()
    assert len(calls) == 1 and calls[0]['mode'] == 'ok'
    assert calls[0]['sha'] == hashlib.sha256(stream_prefix(calls[0]['in_size'])).hexdigest()
    assert list(rig.folder.glob('*.mp4')) and list(rig.folder.glob('*.h264')), \
        'the stored raw was not converted into the MP4'

def test_a_failure_is_not_hidden_after_the_notice_time(rig):
    """Past every notice window the failure must still be what the status shows, not silently 'live'."""
    clock = [1000.0]
    rig.sim.fail_ops = {2}
    rx = rig.session(record=True, clock=lambda: clock[0])
    assert wait_message(rx, MSG_FAILED, 10)
    clock[0] += 60.0                                       # far past every notice window
    time.sleep(0.1)
    assert rig.message(rx) == MSG_FAILED, 'the earlier failure was hidden once the notice window was over'
    rig.sim.release()
    rx.stop(wait=10)


def test_a_refused_record_is_part_of_the_runs_outcome_never_a_clean_success(rig):
    """A refused Record never got a file, but it is still an outcome of the run: the run's status data
    (snapshot()['recordings'], where a run's success is read from: every recording ended successfully, no
    Record refused, nothing unfinished) must name it with its own result word and cause -- a run with a
    refused Record can never read as a clean success -- and the shown status is a non-success word too."""
    rig.sim.gate.clear()
    rx = rig.session(source=rig.source(pace_s=0.0005), backlog_s=0.6)
    assert wait_for(lambda: rx.snapshot()['phase'] == 'live', 5)
    for n in range(1, STUCK_MAX + 1):
        ok, msg, detail = rx.set_record(True)
        assert ok, 'recording #%d did not even start: %s %s' % (n, msg, detail)
        assert wait_for(lambda: rawwriter.ended_writers() >= n, 10), 'stuck recording #%d never ended' % n
    state, answer = call_with_timeout(lambda: rx.set_record(True), ANSWER_S)
    assert state == 'ok' and not answer[0] and answer[1] == MSG_REFUSED, (
        'the Record with %d stuck writers was not refused' % STUCK_MAX)
    rig.sim.release()                                        # the disk answers again: the stuck writers drain
    assert wait_for(lambda: rawwriter.ended_writers() == 0, 15), 'the stuck writers never drained'
    rx.source.units = [UNIT_FIRST] * len(UNITS)              # healthy retry at an SPS
    ok, msg, detail = rx.set_record(True)                    # a new Record on the working disk: saved
    assert ok, (msg, detail)
    assert wait_for(lambda: list(rig.sim.files.values())[-1].ops >= 1, 10), 'the new recording stored nothing'
    ok, _, _ = rx.set_record(False)
    assert ok
    assert wait_for(lambda: len(rig.converter_calls()) == 1, 10), 'the good recording was not saved'
    rx.stop(wait=10)
    assert wait_for(lambda: not rx.running(), 10)
    snap = rx.snapshot()
    results = [r['result'] for r in snap['recordings']]
    assert 'refused' in results, (
        'a run whose Record was refused reads exactly like any run whose recordings all ended (%s): the '
        'terminal status must report success only if no Record was refused' % (results,))
    refused = [r for r in snap['recordings'] if r['result'] == 'refused']
    assert len(refused) == 1 and 'earlier recordings' in refused[0]['detail'] and refused[0]['file'] == '', (
        'the refusal is not reported with its own result word and plain cause: %r' % (refused,))
    assert results.count('failed') == STUCK_MAX and results.count('saved') == 1, results
    assert snap['message'] != MSG_SAVED, 'the shown terminal status reads as a success though a Record was refused'


def test_stuck_writers_are_limited_across_sessions_and_a_refusal_is_reported(rig):
    """Each stuck-disk recording leaves a stuck writer; at the process-wide limit the next Record is
    refused and reported (receiving unaffected), in this session and in a new one; after the writers drain,
    Record works again."""
    rig.sim.gate.clear()
    src = rig.source(pace_s=0.0005)
    rx = rig.session(source=src, backlog_s=0.6)
    assert wait_for(lambda: rx.snapshot()['phase'] == 'live', 5)
    for n in range(1, STUCK_MAX + 1):
        ok, msg, detail = rx.set_record(True)
        assert ok, 'recording #%d did not even start: %s %s' % (n, msg, detail)
        # the failed word stays pinned once set, so the wait is for this round's writer to be stuck and counted
        assert wait_for(lambda: rawwriter.ended_writers() >= n, 10), 'stuck recording #%d never ended' % n
        assert wait_message(rx, MSG_FAILED, ANSWER_S), 'stuck recording #%d was never reported failed' % n
    reads0 = src.reads
    time.sleep(1.0)
    assert src.reads > reads0, 'receiving stalled along with the stuck writers'
    state, answer = call_with_timeout(lambda: rx.set_record(True), ANSWER_S)
    assert state == 'ok', 'the Record with %d stuck writers never answered' % STUCK_MAX
    ok, msg, detail = answer
    assert not ok and msg == MSG_REFUSED, (ok, msg, detail)
    assert 'earlier recordings' in detail, detail                          # reported with a plain cause
    assert rx.snapshot()['message'] == MSG_REFUSED, 'the refusal was not reported as the status'
    # across sessions: a new session sees the same stuck writers and refuses too
    rx.stop(wait=5)
    assert wait_for(lambda: not rx.running(), 5)
    rx2 = rig.session(rig.source(pace_s=0.0005), backlog_s=0.6)
    assert wait_for(lambda: rx2.snapshot()['phase'] == 'live', 5)
    state, answer = call_with_timeout(lambda: rx2.set_record(True), ANSWER_S)
    assert state == 'ok' and not answer[0] and answer[1] == MSG_REFUSED, (
        'a new session started a recording while writers were still stuck from the old one')
    rig.sim.release()                                                      # the disk comes back; writers drain
    assert wait_for(lambda: all(f.closed for f in rig.sim.files.values()), 15)
    assert wait_for(lambda: rawwriter.ended_writers() == 0, 5)
    files_before = len(rig.sim.files)
    ok, msg, detail = rx2.set_record(True)
    assert ok, 'after the stuck writers drained, Record was still refused: %s %s' % (msg, detail)
    assert wait_for(lambda: len(rig.sim.files) == files_before + 1
                    and list(rig.sim.files.values())[-1].ops >= 1, 10), 'the new recording never stored anything'
    ok, _, _ = rx2.set_record(False)
    assert ok
    # The good recording was converted. Every raw, including that one, is kept.
    assert wait_for(lambda: len(rig.converter_calls()) == 1
                    and len([p for p in rig.folder.iterdir() if p.suffix == '.mp4']) == 1
                    and len(list(rig.folder.glob('*.h264'))) == STUCK_MAX + 1, 15), (
        rig.converter_calls(), sorted(p.name for p in rig.folder.iterdir()))
    rx2.stop(wait=10)


def test_an_incomplete_recording_is_distinguished_from_saved(rig):
    """A recording whose pictures are known missing (Recording.loss, per the interface contract) and that
    was published verified is reported 'incomplete' — on screen (its own message), in the snapshot data, and it
    stays visible; the failure/incomplete words exist in every maintained language."""
    rx = rig.session(rig.source(pace_s=0.0005), record=True)   # paced as a link is: unpaced, it starves the writer
    assert wait_for(lambda: rx.snapshot()['stats']['pictures'] >= 30, 10)
    assert rx._rec is not None
    rx._rec.loss = '3 video units did not arrive whole'              # what the loss detection sets (contract)
    ok, _, _ = rx.set_record(False)
    assert ok
    assert wait_message(rx, MSG_INCOMPLETE, 10), 'the incomplete recording was reported as something else'
    snap = rx.snapshot()
    assert snap['message'] != MSG_SAVED
    recs = snap['recordings']
    assert len(recs) == 1 and recs[0]['result'] == 'incomplete' and recs[0]['file'].endswith('.mp4'), recs
    en = json.loads((ROOT / 'gui' / 'ui' / 'i18n' / 'en.json').read_text(encoding='utf-8'))
    assert MSG_INCOMPLETE in en and MSG_REFUSED in en and en[MSG_INCOMPLETE] != en[MSG_SAVED]
    rx.stop(wait=10)


# ======================================================================================================================
# the console recorder (tools/goggles-recv/recv.py): exit codes, printed words, the kept file
# ======================================================================================================================
PART = 1200


def wire_datagrams(session, base, unit):
    """The type-2 datagrams of one unit, as the goggles send them (tests/test_recv_session.py's builder)."""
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


class FakeSocket:
    """The recv.py UDP socket stand-in: serves the unit stream as datagrams and counts acknowledgements (they
    prove receiving goes on). Like the real goggles it answers only after the handshake it adopts the id of.
    No real socket, no network. pace_s paces the datagrams to a real link's rate."""

    def __init__(self, units=UNITS, pace_s=0.0):
        self.units = list(units)
        self.session = None
        self.dgrams = []
        self._i = 0
        self.pace_s = pace_s
        self.acks = self.handshakes = 0

    def _build(self):
        self.dgrams = []
        for i, unit in enumerate(self.units):
            self.dgrams += wire_datagrams(self.session, (i * 1024) & 0xffff, unit)

    def recv(self, _n):
        if self.pace_s:
            time.sleep(self.pace_s)
        if self.session is None:
            raise socket.timeout('no handshake yet (simulated)')
        if self._i >= len(self.dgrams):
            self._i = 0
        d = self.dgrams[self._i]
        self._i += 1
        return d

    def send(self, data):
        if len(data) == 48:
            self.handshakes += 1
            if self.session is None:
                self.session = struct.unpack_from('<H', data, 2)[0]
                self._build()
        else:
            self.acks += 1

    def settimeout(self, *_a):
        pass

    def close(self):
        pass


class StdoutTap:
    def __init__(self):
        self._lock = threading.Lock()
        self._parts = []

    def write(self, s):
        with self._lock:
            self._parts.append(s)
        return len(s)

    def flush(self):
        pass

    def text(self):
        with self._lock:
            return ''.join(self._parts)


def cli(rig, monkeypatch, record_path, duration, pace_s=0.0):
    """recv.main(....) against the stand-in socket; returns (thread, box with the exit code, tap, sock)."""
    sock = FakeSocket(pace_s=pace_s)
    tap = StdoutTap()
    monkeypatch.setattr(recv, '_link_address', lambda host, port: '127.0.0.1')
    monkeypatch.setattr(recv, '_open_socket', lambda *a, **k: sock)
    monkeypatch.setattr(sys, 'stdout', tap)
    argv = ['--record', str(record_path), '--duration', str(duration), '--timeout', '60',
            '--host', '127.0.0.1', '--port', '9003', '--local-port', '0']
    box = {}

    def work():
        try:
            box['rc'] = recv.main(argv)
        except BaseException as error:
            box['error'] = error

    t = threading.Thread(target=work, name='cli-rec', daemon=True)
    t.start()
    return t, box, tap, sock


def test_guard_cli_healthy_records_the_exact_bytes_and_exits_0(rig, monkeypatch):
    """GUARD: the console recorder exits 0, keeps every byte in order and prints the copy-to-MP4 hint."""
    out = rig.folder / 'cli.h264'
    t, box, tap, _sock = cli(rig, monkeypatch, out, duration=1.5, pace_s=0.002)
    t.join(10)
    assert not t.is_alive()
    assert box.get('rc') == 0, (box, tap.text()[-400:])
    data = out.read_bytes()
    assert len(data) > 100_000 and data == stream_prefix(len(data))        # every accepted byte, in order
    text = tap.text()
    assert 'Raw recorded' in text and '-c copy' in text and '.mp4' in text     # today's MP4-by-copy hint stays
    assert CLI_FAIL_WORDS not in text.lower()


def test_cli_stuck_disk_receiving_goes_on_failure_reported_never_exit_0(rig, monkeypatch):
    """Console: with the disk stuck the tool keeps receiving (acknowledgements continue), reports the
    recording failed at its limit at once, never ends a failed recording with exit code 0, and keeps the
    accepted data (an exact prefix) on disk."""
    rig.sim.gate.clear()
    out = rig.folder / 'cli.h264'
    t, box, tap, sock = cli(rig, monkeypatch, out, duration=WAIT_S + 3.0)
    assert wait_for(lambda: rig.sim.blocked, 5.0), 'the write was never attempted — scenario inactive'
    fail_seen_at = acks_at_fail = None
    end = time.monotonic() + 3 * WAIT_S
    while time.monotonic() < end and fail_seen_at is None:
        if CLI_FAIL_WORDS in tap.text().lower():
            fail_seen_at, acks_at_fail = time.monotonic(), sock.acks
        time.sleep(0.05)
    assert fail_seen_at is not None, (
        'the console recorder never reported the recording failed though the disk was stuck; it stayed '
        'silent/stuck at the write instead of failing at the backlog limit')
    time.sleep(1.0)
    assert sock.acks > acks_at_fail, 'receiving (acknowledgements) stopped once the recording failed'
    rig.sim.release()
    t.join(WAIT_S + 8.0)
    assert not t.is_alive(), 'the console recorder did not end after its duration once the disk worked again'
    assert box.get('rc') != 0 and box.get('rc') is not None, (
        'a recording that failed at the backlog limit ended with exit code %r — a failed recording never ends '
        'as success; output tail: %r' % (box.get('rc'), tap.text()[-200:]))
    data = out.read_bytes()
    assert 0 < len(data) and data == stream_prefix(len(data)), 'the kept raw does not hold an exact prefix'


def test_cli_a_close_error_is_never_exit_code_0(rig, monkeypatch):
    """Console: a flush/close error at the end reaches the caller — non-zero exit, the raw kept — never
    a 'Recorded ...' exit 0."""
    rig.sim.flush_error = OSError(5, 'flush failed (simulated)')
    rig.sim.close_error = OSError(5, 'close failed (simulated)')
    out = rig.folder / 'cli.h264'
    t, box, tap, _sock = cli(rig, monkeypatch, out, duration=1.5, pace_s=0.002)
    t.join(10)
    assert not t.is_alive()
    text = tap.text()
    assert 'error' not in box, 'the CLI died: %r' % (box.get('error'),)
    assert 'finish the file' in text.lower(), 'the close failure was not even mentioned: %r' % text[-300:]
    assert box.get('rc') != 0 and box.get('rc') is not None, (
        'the file could not be finished but the tool exited %r (a failed recording ended as success)'
        % box.get('rc'))
    assert 'Raw recorded' not in text and 'Recorded' not in text, 'it printed its success line though the recording failed'
    assert out.is_file() and out.stat().st_size > 0, 'the raw of a failed recording must be kept'


def test_cli_stop_store_limit_bounded_when_close_outlasts_it(rig, monkeypatch):
    """Console: from the stop (the duration end) the tool answers inside its one limit — here the disk holds
    the close longer than that, so the recording is explicitly failed, the raw kept (it completes when the disk
    answers), and the run never ends as exit 0."""
    out = rig.folder / 'cli.h264'
    t0 = time.monotonic()
    t, box, tap, _sock = cli(rig, monkeypatch, out, duration=1.5, pace_s=0.005)
    assert wait_for(lambda: any(f.ops for f in rig.sim.files.values()), 5)   # units arriving, being stored
    time.sleep(0.5)
    rig.sim.gate.clear()                                         # the disk holds the stop's flush/close
    assert wait_for(lambda: rig.sim.blocked, 5), 'the close was never attempted — scenario inactive'
    t.join(1.5 + WAIT_S + 3.0)
    assert not t.is_alive(), (
        'the console recorder was still busy %.1f s after its duration ended: the close is not bounded by the '
        'one stop limit of %g s' % (WAIT_S + 2.0, WAIT_S))
    text = tap.text()
    assert box.get('rc') == 1, (box.get('rc'), text[-200:])
    assert 'Raw recorded' not in text and 'Recorded' not in text                                # a failed recording never prints its success
    assert CLI_FAIL_WORDS in text.lower() or 'finish the file' in text.lower()
    assert time.monotonic() - t0 <= 2 * WAIT_S + 4.0
    rig.sim.release()                                            # the disk answers: the kept raw completes
    box_wait = wait_for(lambda: out.stat().st_size > 0, 3 * WAIT_S)
    assert box_wait, 'the raw file of the failed recording has nothing'
    data = out.read_bytes()
    assert data == stream_prefix(len(data)), 'the kept raw is not an exact prefix of the accepted stream'
