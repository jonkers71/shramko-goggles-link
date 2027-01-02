"""Goggles -> Mac: gl_receive.py against pretend goggles behind a fake USB link (what usbnet.open_usb_udp_socket
gives on a Mac). The units reach the app framed and unchanged, the status lines carry the measured numbers, a slow
app never holds up the receiver, recording is a copy, and a running sender blocks receiving. No USB, no goggles."""
import hashlib
import importlib
import io
import json
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(REPO))

import gl_events  # noqa: E402
import gl_receive  # noqa: E402
import gl_session  # noqa: E402
from gui.recv import h264, loss, rawwriter, share_switch  # noqa: E402
from gui.recv import record as record_mod  # noqa: E402
from gui.recv import usbnet  # noqa: E402
from gui.recv.live_protocol import LiveProtocol  # noqa: E402
from gui.recv.session import ReceiveSession  # noqa: E402
from gui.recv.source import RELAY_REMOTE, AdbLiveSource, ServiceGoggles, UdpLiveSource  # noqa: E402

PART = 1200
START = b'\x00\x00\x00\x01'


def _emulation_prevented(raw):
    out, zeros = bytearray(), 0
    for b in raw:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def sps_1920x1080():
    """A baseline SPS of a 1920x1080 picture (120 x 68 macroblocks, 8 rows cropped)."""
    bits = []

    def u(n, v):
        bits.extend((v >> (n - 1 - i)) & 1 for i in range(n))

    def ue(v):
        v += 1
        u(2 * v.bit_length() - 1, v)

    u(8, 66), u(8, 0), u(8, 40)
    ue(0), ue(0), ue(2), ue(1), u(1, 0)
    ue(119), ue(67)
    u(1, 1), u(1, 1), u(1, 1)
    ue(0), ue(0), ue(0), ue(4)
    u(1, 0), u(1, 1)
    while len(bits) % 8:
        bits.append(0)
    raw = bytes(int(''.join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))
    return START + b'\x67' + _emulation_prevented(raw)


def payload(n, size):
    return bytes((n * 7 + i) % 200 + 20 for i in range(size))


def make_units(count=75, key_every=10):
    """A key unit (SPS, PPS, IDR) every `key_every` units, P pictures between; several datagrams each."""
    units = []
    for n in range(count):
        if n % key_every == 0:
            units.append(sps_1920x1080() + START + b'\x68\xce\x38\x80' + START + b'\x65\x88\x84' + payload(n, 2999))
        else:
            # First macroblock, P slice, PPS 0, four-bit frame_num since the last IDR.
            frame = (n % key_every) & 15
            units.append(START + bytes((0x41, 0xe1 | (frame << 1))) + payload(n, 1500))
    return units


def packets(session, base, unit):
    chunks = [unit[i:i + PART] for i in range(0, len(unit), PART)]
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


class FakeLink:
    """The socket-like USB link with pretend goggles behind it: after the stream request they confirm and send
    `units` at `fps`, each cut into LiveView datagrams, and count the acknowledgements."""

    def __init__(self, units, fps=50.0):
        self.units, self.fps = list(units), fps
        self.requests, self.acks = [], 0
        self.connected = self.timeout = None
        self.closed = False
        self._queue = deque()
        self._session = self._due = None
        self._next = 0

    def connect(self, address):
        self.connected = address

    def settimeout(self, value):
        self.timeout = value

    def send(self, data):
        if len(data) == 48:
            self.requests.append(bytes(data))
            if self._session is None:
                self._session = struct.unpack_from('<H', data, 2)[0]
                confirm = bytearray(8)
                struct.pack_into('<HH', confirm, 0, 8 | 0x8000, self._session)
                confirm[7] = LiveProtocol.header_xor(confirm)
                self._queue.append(bytes(confirm))
                self._due = time.monotonic()
        elif len(data) == 30 and data[6] == 4:
            self.acks += 1
        return len(data)

    def recv(self, size):
        if not self._queue and self._due is not None and self._next < len(self.units):
            wait = self._due - time.monotonic()
            if wait > 0:
                time.sleep(min(wait, self.timeout or 0.25))
            if time.monotonic() >= self._due:
                self._queue.extend(packets(self._session, self._next * 256, self.units[self._next]))
                self._next += 1
                self._due += 1.0 / self.fps
        if self._queue:
            return self._queue.popleft()
        time.sleep(0.01)
        raise socket.timeout('timed out')

    def close(self):
        self.closed = True


class Output(io.RawIOBase):
    """The app's end of stdout: keeps every byte."""

    def __init__(self):
        self.data = bytearray()
        self.lock = threading.Lock()

    def writable(self):
        return True

    def write(self, b):
        with self.lock:
            self.data += b
        return len(b)


def frames(data):
    """The units in the framed stdout bytes."""
    out, at = [], 0
    while at + 4 <= len(data):
        (n,) = struct.unpack_from('>I', data, at)
        out.append(bytes(data[at + 4:at + 4 + n]))
        at += 4 + n
    assert at == len(data), 'a unit was cut off'
    return out


def events_of(stream, kind):
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    return [e for e in lines if e['event'] == kind]


class Run:
    """gl_receive.run in a thread against a FakeLink; stop() asks it to end like SIGINT would."""

    def __init__(self, units, folder, record=False, ffmpeg=None):
        self.link = FakeLink(units)
        self.out, self.err = Output(), io.StringIO()
        self.events = gl_events.Emitter(stream=self.err)
        self.controls = gl_receive.Controls()
        if record:
            self.controls.record(True)
        self.args = gl_receive.parse_cli(['--folder', str(folder)])
        self.source = UdpLiveSource(platform='darwin', usb_opener=lambda port: self.link)
        self.code = None
        self._patch = mock.patch('gui.recv.source.link_address', return_value=None)
        self._patch.start()
        self.thread = threading.Thread(target=self._run, args=(ffmpeg,), daemon=True)
        self.thread.start()

    def _run(self, ffmpeg):
        self.code = gl_receive.run(self.args, self.out, self.events, self.source, ffmpeg, self.controls,
                                   tick_s=0.1, stop_wait_s=20)

    def wait_until_sent(self, timeout=15):
        end = time.monotonic() + timeout
        while self.link._next < len(self.link.units) and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.3)

    def stop(self):
        self.controls.request_stop()
        self.thread.join(30)
        self._patch.stop()
        assert not self.thread.is_alive()


class Receiving(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_units_reach_the_app_framed_and_unchanged(self):
        units = make_units()
        run = Run(units, self.tmp.name)
        run.wait_until_sent()
        run.stop()
        self.assertEqual(run.code, gl_receive.EXIT_OK)
        self.assertEqual(frames(run.out.data), units)            # every unit, in order, byte for byte
        self.assertEqual(run.link.connected, ('192.168.60.2', 9003))
        self.assertTrue(run.link.requests)                       # the stream request went to the goggles
        self.assertEqual(run.link.acks, len(units))              # one acknowledgement per unit
        self.assertTrue(run.link.closed)
        final = events_of(run.err, 'receive')[-1]
        self.assertEqual(final['phase'], 'idle')

    def test_status_lines_show_the_measured_size_fps_and_mbps(self):
        run = Run(make_units(), self.tmp.name)
        run.wait_until_sent()
        run.stop()
        live = [e for e in events_of(run.err, 'receive') if e['phase'] == 'live' and e['fps']]
        self.assertTrue(live, 'no live status line with a rate')
        last = live[-1]
        self.assertEqual((last['width'], last['height']), (1920, 1080))
        self.assertGreater(last['fps'], 30)
        self.assertLess(last['fps'], 70)
        self.assertGreater(last['mbps'], 0.3)
        self.assertEqual(last['via'], 'usb')
        self.assertEqual(last['message'], 'live')
        self.assertFalse(last['recording'])

    def test_recording_is_a_copy_of_the_stream(self):
        units = make_units(key_every=1)
        run = Run(units, self.tmp.name, record=True, ffmpeg=None)
        run.wait_until_sent()
        run.stop()
        final = events_of(run.err, 'receive')[-1]
        self.assertEqual(final['message'], 'record_unknown')
        self.assertEqual(run.code, gl_receive.EXIT_PROBLEM)
        self.assertEqual([r['result'] for r in final['recordings']], ['unknown'])
        path = Path(final['record_file'])
        self.assertEqual(path.parent, Path(self.tmp.name))
        self.assertEqual(path.suffix, '.h264')                   # no ffmpeg: the raw stream stays, never re-encoded
        data = path.read_bytes()
        self.assertTrue(h264.has_sps(data[:200]))                # starts where a player can start
        self.assertIn(data, b''.join(units))                     # the same bytes the goggles sent
        self.assertGreater(len(data), len(b''.join(units)) // 2)


# -- the run's recording outcomes and its exit code (the Mac route) ---------
# Everything SIMULATED: the goggles are FakeLink, the disk is SimFile/SimDiskFile behind io.open (only write-opens
# of *.h264 in the run's folder); no real slow disk, no FFmpeg, no USB. No test may hang: gates open by watchdog
# and by the rig's cleanup, every join and wait is bounded.

WATCHDOG_S = 60.0
CHUNK = 8192
REAL_OPEN = io.open


def receive_events(err):
    """The complete `receive` lines in the helper's stderr so far (a half-written last line is passed by)."""
    out = []
    for raw in err.getvalue().splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if event.get('event') == 'receive':
            out.append(event)
    return out


def wait_event(check, timeout=20, poll=0.02):
    """The first truthy value of check() within `timeout`, else the last (falsy) one."""
    end = time.monotonic() + timeout
    value = check()
    while not value and time.monotonic() < end:
        time.sleep(poll)
        value = check()
    return value


class SimDiskFile:
    """A write-mode binary file on the stand-in disk (what Path.open('xb') hands the recording), buffering like
    a real file: its chunk writes and flushes wait on the disk's write_gate (a disk that never answers) and
    fail while the disk's fail_writes is on (a disk error)."""

    def __init__(self, disk, path, mode):
        self.disk = disk
        self.path = str(path)
        self._real = REAL_OPEN(path, mode)
        self.pending = bytearray()
        self.closed = False

    def fileno(self):
        return self._real.fileno()

    def _wait_disk(self):
        if self.disk.write_gate.is_set():
            return
        self.disk.write_entered.set()           # proof a thread really is waiting on the disk
        while not self.disk.write_gate.wait(0.05):
            pass

    def _chunk(self, payload):
        self._wait_disk()
        if self.disk.fail_writes:
            raise OSError(28, 'No space left on device (simulated)')
        if payload:
            self._real.write(payload)

    def write(self, data):
        data = bytes(data)
        if not data:
            return 0
        self.pending += data
        while len(self.pending) >= CHUNK:
            self._chunk(bytes(self.pending[:CHUNK]))
            del self.pending[:CHUNK]
        return len(data)

    def flush(self):
        self._wait_disk()
        while self.pending:
            self._chunk(bytes(self.pending[:CHUNK]))
            del self.pending[:CHUNK]
        self._real.flush()

    def close(self):
        if self.closed:
            return
        try:
            self.flush()
        finally:
            self._real.close()
            self.closed = True


class SimDisk:
    """The stand-in disk of one test: create can fail `create_errors` times in a row (a Record whose file is
    not creatable), or block on create_gate (a disk that never answers -- create_entered proves a thread is
    waiting at the gate); chunk writes and flushes of a recording block on write_gate (write_entered proves
    the wait) and fail while fail_writes is on (the write error)."""

    def __init__(self, folder):
        self.folder = str(folder)
        self.fail_writes = False
        self.files = []
        self.create_errors = 0
        self.create_gate = threading.Event()
        self.create_gate.set()
        self.create_entered = threading.Event()
        self.write_gate = threading.Event()     # cleared: every chunk write and flush of a recording waits
        self.write_gate.set()                   # (a disk that never answers; opened by release()/watchdog)
        self.write_entered = threading.Event()
        self._watchdog = threading.Timer(WATCHDOG_S, self.release)
        self._watchdog.daemon = True
        self._watchdog.start()

    def release(self):
        self.fail_writes = False
        self.create_errors = 0
        self.create_gate.set()
        self.write_gate.set()

    def open(self, file, mode='r', *args, **kwargs):
        """io.open's stand-in: only write-opens of *.h264 in the run's folder go to the stand-in disk."""
        name = str(file)
        if name.startswith(self.folder) and name.endswith('.h264') and any(m in mode for m in 'xwa'):
            self.create_entered.set()
            while not self.create_gate.wait(0.05):
                pass
            if self.create_errors > 0:
                self.create_errors -= 1
                raise OSError(13, 'Permission denied (simulated)')
            opened = SimDiskFile(self, file, mode)
            self.files.append(opened)
            return opened
        return REAL_OPEN(file, mode, *args, **kwargs)


class StuckWriter:
    """One writer whose recording ended while its disk never answered (rawwriter counts it): its file's
    write waits for the gate; the gate opens at the test's cleanup or the watchdog."""

    def __init__(self):
        self.gate = threading.Event()
        watchdog = threading.Timer(WATCHDOG_S, self.gate.set)
        watchdog.daemon = True
        watchdog.start()
        stuck = self

        class StuckFile:
            def write(self, data):
                while not stuck.gate.wait(0.05):
                    pass
                return len(data)

            def close(self):
                pass

        self.writer = rawwriter.RawWriter(StuckFile())
        self.writer.offer(b'x' * 16, time.monotonic())
        self.writer.end()                        # the recording ended; the disk has taken nothing since

    def release(self):
        self.gate.set()


REAL_POPEN = subprocess.Popen


class StandInPopen(REAL_POPEN):
    """The stand-in converters are python scripts. Windows cannot launch a script by its name, so they are
    started with this interpreter, on every system; anything else is launched unchanged."""

    def __init__(self, args, *a, **k):
        if isinstance(args, (list, tuple)) and args and str(args[0]).endswith('.py'):
            args = [sys.executable, *args]
        super().__init__(args, *a, **k)


class RunOutcomes(unittest.TestCase):
    """The whole run's outcome through the helper's own exit (gl_receive.run): every recording's outcome is in
    the `receive` lines the app reads and the exit code is non-zero for any failed, refused or incomplete
    recording, for a Record that could not create its file, and for work still unfinished when the helper
    leaves; 0 for a clean run and for a receive-only run. Each adverse outcome here is followed by a saved
    one: the earlier one keeps its own word and is never hidden by the later success."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = os.path.join(self.tmp.name, 'rec')
        os.mkdir(self.folder)
        # This battery controls storage outcomes. Its synthetic producer
        # supplies whole pictures and known coverage. Keep the actual loss
        # assessment, including refusals and transport faults. Receiving above
        # tests the same helper without this evidence.
        assess = loss.assess
        proof = mock.patch.object(loss, 'assess', lambda account: assess(account, coverage=True, end_proven=True))
        proof.start()
        self.addCleanup(proof.stop)
        self.disk = SimDisk(self.folder)
        patch = mock.patch('io.open', self.disk.open)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.disk.release)
        launcher = mock.patch('subprocess.Popen', StandInPopen)
        launcher.start()
        self.addCleanup(launcher.stop)
        self.stuck = []
        self.addCleanup(self._free_stuck)

    def _free_stuck(self):
        for stuck in self.stuck:
            stuck.release()
        self.stuck = []

    def start(self, units=None, record=False, stop_wait_s=20, ffmpeg=None):
        """gl_receive.run in a thread (as the app starts it), over FakeLink. -> the observers and controls."""
        box = {'code': None}
        link = FakeLink(list(units if units is not None else make_units(300)))
        out, err = Output(), io.StringIO()
        events = gl_events.Emitter(stream=err)
        controls = gl_receive.Controls()
        argv = ['--folder', self.folder] + (['--record'] if record else [])
        args = gl_receive.parse_cli(argv)
        source = UdpLiveSource(platform='darwin', usb_opener=lambda port: link)
        patch = mock.patch('gui.recv.source.link_address', return_value=None)
        patch.start()
        self.addCleanup(patch.stop)

        def work():
            box['code'] = gl_receive.run(args, out, events, source, ffmpeg, controls,
                                         tick_s=0.1, stop_wait_s=stop_wait_s)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return err, controls, box, thread

    def wait_line(self, err, check, after=0, timeout=20):
        """The newest `receive` line beyond index `after` passing check, within `timeout` (else None). Only
        newer lines are seen: a queued signal can never pass on a line from before it was queued."""
        def scan():
            for line in reversed(receive_events(err)[after:]):
                if check(line):
                    return line
            return None
        return wait_event(scan, timeout)

    def stop_run(self, controls, thread):
        controls.request_stop()
        thread.join(30)
        self.assertFalse(thread.is_alive(), 'the helper did not leave')

    def test_a_finisher_exception_cannot_leave_a_clean_exit_without_a_result(self):
        # The worker can die after conversion, while reporting the result. Neither
        # a live thread nor a failed conversion would then warn the helper.
        with mock.patch.object(ReceiveSession, '_report', side_effect=RuntimeError('report interrupted')):
            err, controls, box, thread = self.start(record=True)
            try:
                live = self.wait_line(err, lambda e: e['recording'] and e['pictures'] >= 5)
                self.assertIsNotNone(live)
            finally:
                self.stop_run(controls, thread)
        final = receive_events(err)[-1]
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM, final)
        self.assertEqual(final['message'], 'record_failed')
        row, = final['recordings']
        self.assertEqual((row['result'], row['file']), ('failed', live['record_file']))
        self.assertIn('report interrupted', row['detail'])
        self.assertGreater(Path(row['file']).stat().st_size, 0)

    def test_a_failed_recording_then_a_saved_one_keeps_both_and_exits_nonzero(self):
        self.disk.fail_writes = True                            # the first recording's write fails
        err, controls, box, thread = self.start(units=make_units(300, key_every=1))
        self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live'), 'the run never went live')
        at = len(receive_events(err))
        controls.record(True)
        failed = self.wait_line(err, lambda e: (e['message'] == 'record_failed'
                                                and any(r['result'] == 'failed' for r in e['recordings'])),
                                after=at)
        self.assertIsNotNone(failed, 'the failed recording never reached the app')
        self.disk.fail_writes = False                           # the disk answers again: the next Record saves
        at = len(receive_events(err))
        controls.record(True)
        self.assertIsNotNone(self.wait_line(err, lambda e: e['recording'], after=at),
                             'the second recording never started')
        time.sleep(0.5)                                         # some units land in it (a key unit among them)
        controls.record(False)
        saved = self.wait_line(err, lambda e: any(r['result'] == 'saved' for r in e['recordings']), after=at)
        self.assertIsNotNone(saved, 'the second recording was never saved')
        self.assertEqual(saved['message'], 'record_failed')     # the saved one does not hide the failure
        self.stop_run(controls, thread)
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
        final = receive_events(err)[-1]
        self.assertEqual(final['message'], 'record_failed')
        self.assertEqual([r['result'] for r in final['recordings']], ['failed', 'saved'])
        adverse, kept = final['recordings']
        self.assertTrue(adverse['file'].endswith('.h264') and adverse['detail'])      # kept raw, first cause
        self.assertTrue(Path(adverse['file']).is_file())
        self.assertTrue(kept['file'].endswith('.h264') and Path(kept['file']).stat().st_size > 0)

    def test_a_refused_record_then_a_saved_one_keeps_both_and_exits_nonzero(self):
        err, controls, box, thread = self.start(units=make_units(300, key_every=1))
        self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live'), 'the run never went live')
        for _ in range(rawwriter.STUCK_WRITERS_MAX):
            self.stuck.append(StuckWriter())                    # earlier recordings still stuck on their disk
        at = len(receive_events(err))
        controls.record(True)
        refused = self.wait_line(err, lambda e: e['message'] == 'record_refused', after=at)
        self.assertIsNotNone(refused, 'the refused Record never reached the app')
        entry = [r for r in refused['recordings'] if r['result'] == 'refused']
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]['file'], '')                  # a refused Record never got a file
        self.assertTrue(entry[0]['detail'])
        self._free_stuck()                                      # the stuck disks answer again
        self.assertTrue(wait_event(lambda: rawwriter.ended_writers() == 0), 'the stuck writers never ended')
        at = len(receive_events(err))
        controls.record(True)
        self.assertIsNotNone(self.wait_line(err, lambda e: e['recording'], after=at),
                             'the recording after the stuck writers freed never started')
        time.sleep(0.5)
        controls.record(False)
        self.assertIsNotNone(self.wait_line(err, lambda e: any(r['result'] == 'saved' for r in e['recordings']),
                                            after=at),
                             'the recording after the refusal was never saved')
        self.stop_run(controls, thread)
        self.assertTrue(any('did not start' in e['text'] for e in events_of(err, 'log')))
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
        final = receive_events(err)[-1]
        self.assertEqual(final['message'], 'record_refused')    # the refusal stays visible
        self.assertEqual([r['result'] for r in final['recordings']], ['refused', 'saved'])
        self.assertEqual(rawwriter.ended_writers(), 0)

    def test_an_incomplete_recording_then_a_saved_one_stays_distinct_and_exits_nonzero(self):
        made = []
        real_recording = record_mod.Recording

        def factory(*args, **kwargs):
            """The first recording of the run lost pictures on the way (the MP4 package's `loss` seam, stood in
            for here): it saves, but not whole. The next one is whole."""
            rec = real_recording(*args, **kwargs)
            if not made:
                rec.loss = 'the units with pictures 4 and 5 never arrived (simulated)'
            made.append(rec)
            return rec

        with mock.patch.object(record_mod, 'Recording', factory):
            err, controls, box, thread = self.start(units=make_units(300, key_every=1))
            self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live'), 'the run never went live')
            at = len(receive_events(err))
            controls.record(True)
            self.assertIsNotNone(self.wait_line(err, lambda e: e['recording'], after=at),
                                 'the first recording never started')
            time.sleep(0.5)
            controls.record(False)
            incomplete = self.wait_line(err, lambda e: any(r['result'] == 'incomplete' for r in e['recordings']),
                                        after=at)
            self.assertIsNotNone(incomplete, 'the incomplete recording never reached the app')
            self.assertEqual(incomplete['message'], 'record_incomplete')
            self.assertNotEqual(incomplete['message'], 'record_failed')     # distinct from failed
            at = len(receive_events(err))
            controls.record(True)
            self.assertIsNotNone(self.wait_line(err, lambda e: e['recording'], after=at),
                                 'the second recording never started')
            time.sleep(0.5)
            controls.record(False)
            self.assertIsNotNone(self.wait_line(err, lambda e: any(r['result'] == 'saved'
                                                                   for r in e['recordings']), after=at),
                                 'the second recording was never saved')
            self.stop_run(controls, thread)
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
        final = receive_events(err)[-1]
        self.assertEqual(final['message'], 'record_incomplete')
        self.assertEqual([r['result'] for r in final['recordings']], ['incomplete', 'saved'])
        words = {r['result'] for r in final['recordings']}
        self.assertNotIn('failed', words)                       # nothing here was Failed either
        self.assertTrue(final['recordings'][0]['file'].endswith('.h264'))

    def test_a_record_whose_file_cannot_be_created_then_a_saved_one_exits_nonzero(self):
        self.disk.create_errors = 1                             # the first Record's file is refused by the disk
        err, controls, box, thread = self.start(units=make_units(300, key_every=1))
        self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live'), 'the run never went live')
        at = len(receive_events(err))
        controls.record(True)
        failed = self.wait_line(err, lambda e: e['message'] == 'record_failed', after=at)
        self.assertIsNotNone(failed, 'the Record that got no file never reached the app')
        self.assertIn('could not create the file', failed['detail'])
        self.assertEqual(failed['recordings'], [])              # no file, so no outcome entry (the message says)
        at = len(receive_events(err))
        controls.record(True)
        self.assertIsNotNone(self.wait_line(err, lambda e: e['recording'], after=at),
                             'the retry never started a recording')
        time.sleep(0.5)
        controls.record(False)
        self.assertIsNotNone(self.wait_line(err, lambda e: any(r['result'] == 'saved' for r in e['recordings']),
                                            after=at),
                             'the retry was never saved')
        self.stop_run(controls, thread)
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
        final = receive_events(err)[-1]
        self.assertEqual(final['message'], 'record_failed')     # the create failure stays visible
        self.assertEqual([r['result'] for r in final['recordings']], ['saved'])

    def test_a_disk_that_never_answers_the_create_leaves_the_run_unfinished_and_exits_nonzero(self):
        self.disk.create_gate.clear()                           # the create of the file never answers
        err, controls, box, thread = self.start(record=True, stop_wait_s=1.0)
        self.assertTrue(wait_event(lambda: self.disk.create_entered.is_set()),
                        'the recording never reached the stuck create')
        controls.request_stop()                                 # the helper leaves while the session waits
        self.assertTrue(wait_event(lambda: box['code'] is not None), 'the helper never left')
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)  # work still unfinished: not a clean run
        self.assertEqual(receive_events(err)[-1]['phase'], 'stopping')
        self.assertTrue(any('unfinished work' in e['text'] for e in events_of(err, 'log')))
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.disk.release()                                     # the disk answers again: the session can end
        self.assertTrue(wait_event(lambda: self.disk.files and self.disk.files[0].closed))
        late, = Path(self.folder).glob('*.h264')
        self.assertEqual(late.read_bytes(), b'')
        self.assertEqual(receive_events(err)[-1]['recordings'], [])

    def _sleeping_converter(self, name='fake_ffmpeg_sleep.py'):
        """A stand-in converter (no FFmpeg binary): sleeps GL_RX_FAKEFF_SLEEP seconds, then writes a fake MP4
        of a passable size (the conversion phase of a recording's finish, at a pace a test can observe)."""
        script = Path(self.tmp.name) / name
        script.write_text('#!%s\nimport os, sys, time\n'
                          'time.sleep(float(os.environ["GL_RX_FAKEFF_SLEEP"]))\n'
                          'sys.stdout.buffer.write(b"MP4-SIM" + b"\\0" * 65536)\n' % sys.executable,
                          encoding='utf-8')
        script.chmod(0o755)
        return str(script)

    def test_a_conversion_longer_than_the_raw_store_limit_is_waited_for_and_saved_and_exits_zero(self):
        # A healthy conversion that runs longer than the 5 s raw-store limit (8 s here, the shipped store
        # limit stands): the limit is only for storing and closing the raw -- once the raw is stored, the
        # conversion is waited for as upstream does, so the recording ends 'saved' and a run whose stop wait
        # covers it (the helper's own 120 s, 20 s in this rig) exits 0, the MP4 made, the raw put into it.
        script = self._sleeping_converter()
        with mock.patch('gui.recv.record.Recording._verify', return_value=None), \
                mock.patch.dict(os.environ, {'GL_RX_FAKEFF_SLEEP': '8'}):    # raw store limit: 5 s (shipped value)
            err, controls, box, thread = self.start(record=True, ffmpeg=script)
            self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live' and e['recording']),
                                 'the run never went live recording')
            time.sleep(0.5)
            t0 = time.monotonic()
            self.stop_run(controls, thread)
            took = time.monotonic() - t0
            self.assertGreaterEqual(took, 6.0)          # past the store limit: the conversion was waited for
            self.assertLess(took, 20)                   # ...inside the helper's own stop wait, never past it
            self.assertEqual(box['code'], gl_receive.EXIT_OK)
            final = receive_events(err)[-1]
            self.assertEqual((final['phase'], final['message']), ('idle', 'saved'))
            outcomes = final['recordings']
            self.assertEqual([r['result'] for r in outcomes], ['saved'])
            mp4 = Path(outcomes[0]['file'])
            self.assertEqual((mp4.suffix, mp4.parent), ('.mp4', Path(self.folder)))
            self.assertGreater(mp4.stat().st_size, 0)
            self.assertEqual(final['record_file'], str(mp4))
            self.assertGreater(mp4.with_suffix('.h264').stat().st_size, 0)
            self.assertFalse(any('unfinished work' in e['text'] for e in events_of(err, 'log')))

    def test_a_failure_at_the_stop_limit_cannot_disappear_with_a_clean_exit(self):
        # The finisher can return while the helper writes either its last status or its warning.
        for point in ('receive', 'log', 'after return'):
            with self.subTest(point=point):
                self._fail_at_stop(point)

    def _fail_at_stop(self, point):
        release = threading.Event()
        waiting = threading.Event()
        sessions = []
        stop = ReceiveSession.stop
        emit = gl_events.Emitter.emit

        def remember(session, wait):
            sessions.append(session)
            stop(session, wait)

        def finish(rec, *_):
            waiting.set()
            if not release.wait(10):
                raise AssertionError('the test did not release the finisher')
            return 'failed', str(rec.path), 'delayed failure'

        def write(emitter, event, **fields):
            if event == point and waiting.is_set() and not release.is_set():
                release.set()
                sessions[0]._thread.join(5)
            emit(emitter, event, **fields)

        with mock.patch.object(ReceiveSession, 'stop', remember), \
                mock.patch.object(record_mod.Recording, 'finish', finish), \
                mock.patch.object(gl_events.Emitter, 'emit', write):
            err, controls, box, thread = self.start(record=True, stop_wait_s=0.2)
            try:
                live = self.wait_line(err, lambda e: e['recording'] and e['pictures'] >= 5)
                self.assertIsNotNone(live)
                controls.request_stop()
                thread.join(5)
                self.assertFalse(thread.is_alive(), 'Stop waited for the gated conversion')
                self.assertTrue(waiting.is_set())
                self.assertEqual(release.is_set(), point != 'after return')
            finally:
                release.set()
                self.stop_run(controls, thread)
                for session in sessions:
                    session._thread.join(5)
        self.assertFalse(sessions[0].running())
        row, = sessions[0].snapshot()['recordings']
        self.assertEqual((row['result'], row['file'], row['detail']), ('failed', live['record_file'], 'delayed failure'))
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
        self.assertTrue(any('unfinished work' in e['text'] for e in events_of(err, 'log')))
        final = receive_events(err)[-1]
        if point == 'after return':
            self.assertEqual(final['recordings'], [])  # no verdict yet
            self.assertEqual(final['message'], 'error')
            self.assertIn('stop limit', final['detail'])
            self.assertEqual(final['record_file'], live['record_file'])
        else:
            self.assertEqual(final['recordings'], [row])
            self.assertEqual(final['message'], 'record_failed')
            self.assertIn('delayed failure', final['detail'])

    def test_a_conversion_past_the_helpers_own_stop_limit_is_unfinished_and_exits_nonzero(self):
        # Observe the actual child and its owning session, even if the result lands after the last line.
        script = self._sleeping_converter()
        children, sessions = [], []
        stop = ReceiveSession.stop

        def remember(session, wait):
            sessions.append(session)
            stop(session, wait)

        def launch(*a, **k):
            child = StandInPopen(*a, **k)
            children.append(child)
            return child

        with mock.patch.dict(os.environ, {'GL_RX_FAKEFF_SLEEP': '8'}), \
                mock.patch.object(ReceiveSession, 'stop', remember), mock.patch('subprocess.Popen', launch):
            err, controls, box, thread = self.start(record=True, ffmpeg=script, stop_wait_s=2.0)
            self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live' and e['recording']),
                                 'the run never went live recording')
            time.sleep(0.5)
            t0 = time.monotonic()
            controls.request_stop()
            self.assertTrue(wait_event(lambda: box['code'] is not None, 30), 'the helper never left')
            self.assertLess(time.monotonic() - t0, 5.0)     # it left at its own limit, not the conversion's
            self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
            final = receive_events(err)[-1]
            self.assertTrue(any('unfinished work' in e['text'] for e in events_of(err, 'log')))
            child, = children
            self.assertIsNotNone(child.returncode)
            self.assertNotEqual(child.returncode, 0)
            self.assertTrue(wait_event(lambda: not gl_receive.unfinished(sessions[0])))
            row, = sessions[0].snapshot()['recordings']
            self.assertIn(final['recordings'], ([], [row]))
            self.assertEqual(row['result'], 'failed')
            self.assertIn('cancelled', row['detail'])
            self.assertGreater(Path(row['file']).stat().st_size, 0)
            thread.join(30)
            self.assertFalse(thread.is_alive())
        self.assertEqual(list(Path(self.folder).glob('*.mp4')), [])

    def test_a_failed_session_start_still_closes_the_pipe(self):
        args = gl_receive.parse_cli([])
        pipes = []
        close = gl_receive.UnitPipe.close

        def remember(pipe):
            close(pipe)
            pipes.append(pipe)

        with mock.patch.object(gl_receive.UnitPipe, 'close', remember), \
                mock.patch.object(ReceiveSession, 'start', side_effect=RuntimeError('no thread')), \
                self.assertRaisesRegex(RuntimeError, 'no thread'):
            gl_receive.run(args, Output(), None, types.SimpleNamespace(name='fake'), None, gl_receive.Controls())
        pipe, = pipes
        self.assertFalse(pipe._thread.is_alive())

    def test_stop_does_not_wait_for_a_manual_open_on_the_control_thread(self):
        self.disk.create_gate.clear()
        err, controls, box, thread = self.start(stop_wait_s=.3)
        try:
            self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live'))
            controls.record(True)
            self.assertTrue(self.disk.create_entered.wait(3))
            controls.request_stop()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
            self.assertFalse(any(e['recording'] for e in receive_events(err)))
        finally:
            self.disk.release()
            self.stop_run(controls, thread)
        self.assertTrue(wait_event(lambda: self.disk.files and self.disk.files[0].closed))

    def test_foreign_workers_do_not_own_this_run(self):
        release = threading.Event()
        worker = threading.Thread(name='recv-finish', target=release.wait, args=(10,))
        worker.start()
        try:
            err, controls, box, thread = self.start()
            self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live'))
            self.stop_run(controls, thread)
            self.assertTrue(worker.is_alive())
            self.assertEqual(box['code'], gl_receive.EXIT_OK)
        finally:
            release.set()
            worker.join()

    def test_stuck_storage_at_the_stop_fails_on_time_without_a_conversion_and_does_not_hold_stop(self):
        # The 5 s limit applies to storing and closing the raw: storage that never answers fails the
        # recording on time, counted once from the Stop (never the helper's 120 s); no conversion is even
        # started; the raw is kept (it completes when the disk answers) and reported failed, exit non-zero.
        marker = Path(self.tmp.name) / 'converter-ran'
        script = Path(self.tmp.name) / 'fake_ffmpeg_marker.py'
        script.write_text('#!%s\nopen(%r, "w").write("ran")\n' % (sys.executable, str(marker)),
                          encoding='utf-8')
        script.chmod(0o755)
        err, controls, box, thread = self.start(record=True, ffmpeg=str(script))
        self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live' and e['recording']),
                             'the run never went live recording')
        time.sleep(0.5)
        self.disk.write_gate.clear()                        # the disk answers nothing from here
        t0 = time.monotonic()
        controls.request_stop()
        self.assertTrue(wait_event(lambda: box['code'] is not None, 30), 'the helper never left')
        took = time.monotonic() - t0
        self.assertLessEqual(took, 2 * rawwriter.WAIT_LIMIT_S + 1.0)    # on time: the one limit, not held
        self.assertTrue(self.disk.write_entered.is_set(), 'the disk was never waited on: the scenario is off')
        self.assertEqual(box['code'], gl_receive.EXIT_PROBLEM)
        final = receive_events(err)[-1]
        self.assertEqual(final['message'], 'record_failed')
        self.assertIn('5 s limit', final['detail'])         # the one store limit counted from the Stop
        outcomes = final['recordings']
        self.assertEqual([r['result'] for r in outcomes], ['failed'])
        raw = Path(outcomes[0]['file'])
        self.assertEqual(raw.suffix, '.h264')               # the raw is kept
        self.assertFalse(marker.exists())                   # no conversion was even started
        self.assertEqual(list(Path(self.folder).glob('*.mp4')), [])
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.disk.release()                                 # the disk answers again: the raw completes
        self.assertTrue(wait_event(lambda: rawwriter.ended_writers() == 0, timeout=10),
                        'the stuck writer never drained after the disk answered')
        joined = b''.join(make_units(300))
        data = raw.read_bytes()
        self.assertTrue(len(data) > 0 and data == joined[:len(data)],
                        'the kept raw is not an exact prefix of the accepted stream')

    def test_a_clean_run_records_saves_and_exits_zero(self):
        err, controls, box, thread = self.start(record=True)
        self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live' and e['recording']),
                             'the run never went live recording')
        time.sleep(0.5)
        self.stop_run(controls, thread)
        self.assertEqual(box['code'], gl_receive.EXIT_OK)
        final = receive_events(err)[-1]
        self.assertEqual((final['phase'], final['message']), ('idle', 'saved'))
        outcomes = final['recordings']
        self.assertEqual([r['result'] for r in outcomes], ['saved'])
        self.assertTrue(Path(outcomes[0]['file']).is_file() and Path(outcomes[0]['file']).stat().st_size > 0)

    def test_a_receive_only_run_exits_zero_with_no_outcomes(self):
        err, controls, box, thread = self.start()
        self.assertIsNotNone(self.wait_line(err, lambda e: e['phase'] == 'live'), 'the run never went live')
        time.sleep(0.3)
        self.stop_run(controls, thread)
        self.assertEqual(box['code'], gl_receive.EXIT_OK)
        for line in receive_events(err):
            self.assertEqual(line['recordings'], [])            # nothing was recorded, nothing to report
        final = receive_events(err)[-1]
        self.assertEqual((final['phase'], final['message']), ('idle', 'idle'))
        self.assertEqual(list(Path(self.folder).glob('*.h264')), [])


class SlowApp(unittest.TestCase):
    def test_a_slow_app_never_holds_up_the_receiver(self):
        key, p = make_units(2, key_every=2)[0], make_units(2)[1]
        pipe = gl_receive.UnitPipe(io.BytesIO(), depth=2, start=False)    # nobody reads
        t0 = time.monotonic()
        results = [pipe.put(u) for u in (key, p, p, p, key, p)]
        self.assertLess(time.monotonic() - t0, 0.5)              # put never waits
        # full after two: the third is dropped, the next P waits for an SPS, the key unit would fit again only when
        # there is room, so it is dropped too and resync goes on
        self.assertEqual(results, [True, True, False, False, False, False])
        self.assertEqual(pipe.dropped, 4)
        pipe._queue.get_nowait()
        pipe._queue.get_nowait()
        self.assertFalse(pipe.put(p))                            # still waiting for a key unit after the loss
        self.assertTrue(pipe.put(key))
        self.assertTrue(pipe.put(p))


class Setup(unittest.TestCase):
    def test_without_the_core_it_says_where_it_looked(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError) as raised:
                gl_receive.add_core_to_path(tmp)
        self.assertIn('recv', str(raised.exception))

    def test_a_running_sender_blocks_receiving(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(gl_receive.gl_backend, 'prime_libusb'), \
                mock.patch.object(gl_receive, 'take_guard', return_value=None), \
                mock.patch.object(gl_receive, 'run') as run:
            code = gl_receive.main(['--consent-service-mode', '--folder', tmp], events=gl_events.Emitter(stream=err))
        self.assertEqual(code, gl_receive.EXIT_BUSY)
        run.assert_not_called()
        last = events_of(err, 'receive')[-1]
        self.assertEqual((last['phase'], last['message']), ('error', 'busy'))
        self.assertEqual(events_of(err, 'exit')[-1]['code'], gl_receive.EXIT_BUSY)

    def test_the_guard_is_the_senders_guard(self):
        module = types.SimpleNamespace(acquire=mock.Mock(return_value='held'))
        self.assertEqual(gl_receive.take_guard(module, print), 'held')
        module.acquire.assert_called_once_with(log=print)

    def test_command_line(self):
        args = gl_receive.parse_cli([])
        self.assertTrue(args.folder.replace('\\', '/').endswith('Movies/Goggles Link'))
        self.assertFalse(args.record)
        self.assertFalse(args.consent)
        args = gl_receive.parse_cli(['--watch-parent', '--record', '--folder', '/x', '--consent-service-mode'])
        self.assertEqual((args.watch_parent, args.record, args.folder, args.consent), (True, True, '/x', True))


class Consent(unittest.TestCase):
    """The app passes --consent-service-mode only after the user confirmed the tab's dialog; without it the helper
    starts nothing: no core, no guard, no adb, no USB."""

    def start(self, argv):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(gl_receive.gl_backend, 'add_pydeps_to_path') as pydeps, \
                mock.patch.object(gl_receive.gl_backend, 'prime_libusb'), \
                mock.patch.object(gl_receive, 'take_guard', return_value=None) as guard, \
                mock.patch.object(gl_receive, 'choose_source') as choose, \
                mock.patch.object(gl_receive, 'run') as run:
            code = gl_receive.main(argv + ['--folder', tmp], events=gl_events.Emitter(stream=err))
        return code, err, (pydeps, guard, choose, run)

    def test_problem_exit_does_not_claim_a_completed_stop(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(gl_receive.gl_backend, 'prime_libusb'), \
                mock.patch.object(gl_receive, 'take_guard', return_value=mock.Mock()), \
                mock.patch.object(gl_receive, 'signal', mock.MagicMock()), \
                mock.patch.object(gl_receive, 'choose_source'), mock.patch.object(gl_receive, 'find_ffmpeg'), \
                mock.patch.object(gl_receive, 'run', return_value=gl_receive.EXIT_PROBLEM):
            code = gl_receive.main(['--consent-service-mode', '--folder', tmp], events=gl_events.Emitter(stream=err))
        self.assertEqual(code, gl_receive.EXIT_PROBLEM)
        self.assertEqual(events_of(err, 'exit')[-1]['code'], code)
        self.assertNotIn('Receiver stopped.', err.getvalue())

    def test_without_the_flag_nothing_starts(self):
        for argv in ([], ['--watch-parent'], ['--watch-parent', '--record']):
            code, err, touched = self.start(argv)
            self.assertEqual(code, gl_receive.EXIT_PROBLEM, argv)
            for part in touched:
                part.assert_not_called()
            last = events_of(err, 'receive')[-1]
            self.assertEqual((last['phase'], last['message']), ('error', 'error'))
            self.assertIn('--consent-service-mode', last['detail'])
            self.assertEqual(events_of(err, 'exit')[-1]['code'], gl_receive.EXIT_PROBLEM)

    def test_with_the_flag_it_goes_on_to_the_guard(self):
        code, _err, (pydeps, guard, choose, run) = self.start(['--watch-parent', '--consent-service-mode'])
        self.assertEqual(code, gl_receive.EXIT_BUSY)                  # the fake guard says busy: it got that far
        pydeps.assert_called_once_with()
        guard.assert_called_once()
        choose.assert_not_called()

    def test_the_app_sends_the_same_flag_only_after_its_dialog(self):
        sources = REPO / 'mac-app' / 'app' / 'Sources'
        core = (sources / 'GogglesLinkCore' / 'ReceiveStream.swift').read_text(encoding='utf-8')
        model = (sources / 'GogglesLink' / 'AppModel.swift').read_text(encoding='utf-8')
        tab = (sources / 'GogglesLink' / 'ReceiveTab.swift').read_text(encoding='utf-8')
        self.assertIn('public static let flag = "%s"' % gl_receive.CONSENT_FLAG, core)
        self.assertIn('guard isGiven else { return nil }', core)
        start = model[model.index('func startReceiving()'):]
        start = start[:start.index('receiver.start(command: command)')]
        self.assertIn('let arguments = receiveConsent.arguments(folder: ReceiveModel.folder)', start)
        self.assertNotIn('"--watch-parent"', start)                   # the arguments come from ReceiveConsent only
        self.assertIn('if model.needsReceiveConsent {\n                        showsReceiveConsent = true', tab)
        self.assertIn('Button("Start", action: model.confirmReceiving)', tab)
        joined = re.sub(r'\\\r?\n[ \t]*', '', tab)                    # Swift multi-line literals joined at the "\"
        german = dict(re.findall(r'^"(.*)" = "(.*)";\s*$', (REPO / 'mac-app/app/Resources/de.lproj/'
                                                              'Localizable.strings').read_text(encoding='utf-8'), re.M))
        for text in ('Start receiving from the goggles?',
                     'Start changes three things on the goggles. Service mode: the goggles stay in it until you '
                     'switch them off. The “Share Liveview to Mobile Device via Wi-Fi” tile is switched on; Stop '
                     'switches it back off if this app switched it on. The small program ggl_lvrelay is copied to '
                     '/data/local/tmp on the goggles; Stop deletes it. If the app crashes or the cable is pulled, ggl_lvrelay '
                     'stays on the goggles until the next Start and Stop, or until you delete it; switching the '
                     'goggles off still ends service mode and switches the tile off.'):
            self.assertIn(text, joined)
            self.assertTrue(german.get(text) and german[text] != text, text)


def confirm_datagram(session):
    b = bytearray(8)
    struct.pack_into('<HH', b, 0, 8 | 0x8000, session)
    b[7] = LiveProtocol.header_xor(b)
    return bytes(b)


class FakePipe:
    """The stdout of `adb exec-out` (blocks until a chunk comes; b'' when the process ended)."""

    def __init__(self):
        self.chunks = queue.Queue()

    def read(self, _size):
        return self.chunks.get()

    def close(self):
        pass


class FakeProc:
    def __init__(self):
        self.stdout = FakePipe()

    def terminate(self):
        self.stdout.chunks.put(b'')

    kill = terminate

    def wait(self, timeout=None):
        return 0


class FakeServiceGoggles:
    """What service_finder's `wrap` gives: the goggles in service mode as the relay and the share tile see them.
    test_binder answers like DJI's (tile off after power-on), the relay sends `units` paced at 50 a second."""

    def __init__(self, units, want, tile=0, off_ok=True, read_answers=None):
        self.units, self.want, self.tile = list(units), want, tile
        self.off_ok = off_ok                              # False: the OFF set is refused (Album playback)
        self.read_answers = list(read_answers) if read_answers else None   # one scripted READ answer per read
        self.commands, self.pushed, self.relays = [], [], []
        self.fed = 0
        self._remote = ''

    def identity(self):
        return 'fake', '1'

    def shell(self, cmd, timeout=30):
        self.commands.append(cmd)
        if cmd == share_switch.MENU_COMMAND:      # as DJI's test_binder prints it (Goggles 3, 01.00.1600, 18.12.2026)
            return ('            5 : Format storage dev with index   \r\n            8 : Set parameter       \r\n'
                    '            9 : Get parameter       \r\n')
        if cmd == share_switch.READ_COMMAND:
            return (self.read_answers.pop(0) if self.read_answers
                    else 'get param succeed: valInt %d valBool %d\n' % (self.tile, self.tile))
        if cmd in (share_switch.ON_COMMAND, share_switch.OFF_COMMAND):
            if cmd == share_switch.OFF_COMMAND and not self.off_ok:
                return 'cmd excute failed\n'
            self.tile = 1 if cmd == share_switch.ON_COMMAND else 0
            return 'cmd excute succeed\n'
        if cmd.startswith('sha256sum '):
            return '%s  file\n' % self.want if cmd.split()[1].endswith('.tmp') or self._remote else ''
        if cmd.startswith('mv -f '):
            self._remote = self.want
        return ''

    def push(self, local, remote):
        self.pushed.append((local, remote))

    def exec_out(self, cmd):
        proc = FakeProc()
        self.relays.append(cmd)
        if len(self.relays) == 1:       # the first relay sends the picture; one started after a stall sends nothing
            threading.Thread(target=self._feed, args=(proc.stdout.chunks,), daemon=True).start()
        return proc

    def _feed(self, chunks):
        session = 0x1234
        chunks.put(confirm_datagram(session))
        for n, unit in enumerate(self.units):
            time.sleep(0.02)
            chunks.put(b''.join(packets(session, n * 256, unit)))
            self.fed += 1


class FakeAdb:
    """deploy_goggles3.Adb as the finder uses it: find_goggles answers while the goggles are in service mode."""

    def __init__(self, path, service=False):
        self.adb, self.service = path, service

    def find_goggles(self):
        return 'goggles' if self.service else None


class Refused(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


class FakeLinkEnd:
    closed = False

    def close(self):
        self.closed = True


def fake_deps(reach, adb):
    """gl_session.Deps with the parts the way to service mode uses; `reach` stands for service_mode.reach."""
    usb = types.SimpleNamespace(
        Goggles=types.SimpleNamespace(open=lambda: types.SimpleNamespace(links=[FakeLinkEnd()], adb_mode=False)),
        NotConnected=type('NotConnected', (Exception,), {}), UsbBusy=type('UsbBusy', (Exception,), {}),
        NotGoggles3=type('NotGoggles3', (Exception,), {}))
    service_mode = types.SimpleNamespace(reach=reach, Refused=Refused, BusyWait=lambda *a: None)
    deploy = types.SimpleNamespace(Adb=lambda path: adb, find_adb=lambda log=None: adb.adb, ADB_ENV={}, NO_WINDOW=0)
    return gl_session.Deps(goggles_usb=usb, deploy=deploy, eyepiece_pc=None, deadman=None,
                           device_profiles=types.SimpleNamespace(TwoGoggles=type('TwoGoggles', (Exception,), {})),
                           service_mode=service_mode, tinkerglass_guard=None)


class ServiceMode(unittest.TestCase):
    """Start: service mode (reached first from normal mode) -> the adb relay with DJI's share tile switched on by
    the program; anything missing on that way -> RNDIS exactly as before, with one line that says why."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        self.relay = Path(tmp.name) / 'ggl_lvrelay'
        self.relay.write_bytes(b'relay build for the test')
        self.want = hashlib.sha256(self.relay.read_bytes()).hexdigest()
        self.err = io.StringIO()
        self.events = gl_events.Emitter(stream=self.err)
        self.controls = gl_receive.Controls()
        self.reached = []
        patch = mock.patch.object(share_switch, 'run_log', share_switch.run_log)   # choose_source re-points it
        patch.start()
        self.addCleanup(patch.stop)

    def choose(self, reach, adb, goggles=None, **kw):
        kw.setdefault('relay', str(self.relay))
        kw.setdefault('want', self.want)
        return gl_receive.choose_source(self.events, self.controls, load=lambda: fake_deps(reach, adb),
                                        wrap=lambda pinned: goggles, sleep=lambda s: None, **kw)

    def already(self, adb, wait, say, **kw):
        self.reached.append('already')
        wait()
        say('Already in service mode.')
        return None

    def fallback_lines(self):
        return [e for e in events_of(self.err, 'receive') if e['message'] == 'usb_fallback']

    def test_in_service_mode_the_picture_comes_through_adb_with_the_tile_switched_on(self):
        units = make_units(40)
        adb = FakeAdb('/app/bin/adb', service=True)
        goggles = FakeServiceGoggles(units, self.want, tile=0)
        source = self.choose(self.already, adb, goggles)
        self.assertIsInstance(source, AdbLiveSource)
        self.assertEqual(self.fallback_lines(), [])
        out = Output()
        args = gl_receive.parse_cli(['--folder', self.folder])
        thread = threading.Thread(target=lambda: gl_receive.run(args, out, self.events, source, None, self.controls,
                                                                tick_s=0.1, stop_wait_s=20), daemon=True)
        thread.start()
        end = time.monotonic() + 15
        while goggles.fed < len(units) and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.4)
        self.controls.request_stop()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(frames(out.data), units)                     # every unit, in order, byte for byte
        self.assertEqual(goggles.pushed, [(str(self.relay), RELAY_REMOTE + '.tmp')])
        tile = [c for c in goggles.commands if 'test_binder' in c]
        self.assertEqual(tile, [share_switch.MENU_COMMAND, share_switch.READ_COMMAND, share_switch.ON_COMMAND,
                                share_switch.READ_COMMAND, share_switch.MENU_COMMAND,
                                share_switch.OFF_COMMAND, share_switch.READ_COMMAND])   # on at Start, back off, read back
        self.assertEqual(goggles.tile, 0)
        # the core's close() (gui/recv/source.py) deletes the relay from the goggles after the tile went back
        self.assertEqual(goggles.commands[-3:], [share_switch.OFF_COMMAND, share_switch.READ_COMMAND,
                                                 'rm -f /data/local/tmp/ggl_lvrelay /data/local/tmp/ggl_lvrelay.tmp'])
        live = [e for e in events_of(self.err, 'receive') if e['phase'] == 'live']
        self.assertTrue(live)
        self.assertEqual(live[-1]['via'], 'adb')
        tile_logs = [e['text'] for e in events_of(self.err, 'log') if e['text'].startswith('share tile:')]
        self.assertEqual(tile_logs, ['share tile: switched on by this program (it was off)',
                                     'share tile: switched back off'])

    def test_a_tile_not_confirmed_on_warns_once_in_the_status_lines_and_the_log(self):
        # gl-wp3-fix1, defect 1: the ON lands but the confirming read never parses -- the tile may still be on. The
        # helper delivers the warning in the `receive` lines (the app's card) and in its `log` (the command line).
        units = make_units(30)
        adb = FakeAdb('/app/bin/adb', service=True)
        goggles = FakeServiceGoggles(units, self.want, tile=0,
                                     read_answers=['get param succeed: valInt 0 valBool 0\n',
                                                   'a torn answer without a state line\n'])
        source = self.choose(self.already, adb, goggles)
        self.assertIsInstance(source, AdbLiveSource)
        out = Output()
        args = gl_receive.parse_cli(['--folder', self.folder])
        thread = threading.Thread(target=lambda: gl_receive.run(args, out, self.events, source, None, self.controls,
                                                                tick_s=0.1, stop_wait_s=20), daemon=True)
        thread.start()
        end = time.monotonic() + 15
        while goggles.fed < len(units) and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.4)
        self.controls.request_stop()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        warned = [e for e in events_of(self.err, 'receive') if e.get('tile_warning')]
        self.assertGreater(len(warned), 1)
        self.assertEqual({e['tile_warn_seq'] for e in warned}, {1})
        self.assertEqual(len({e['tile_warning'] for e in warned}), 1)
        self.assertIn('may still be on', warned[0]['tile_warning'])
        tile_logs = [e['text'] for e in events_of(self.err, 'log') if e['text'].startswith('share tile:')]
        self.assertEqual(len(tile_logs), 1)                        # ... and one line on the command line (the log)
        self.assertIn('may still be on', tile_logs[0])
        tile = [c for c in goggles.commands if 'test_binder' in c]
        self.assertEqual(tile, [share_switch.MENU_COMMAND, share_switch.READ_COMMAND, share_switch.ON_COMMAND,
                                share_switch.READ_COMMAND])        # never an OFF: the switch-on stayed unconfirmed
        self.assertEqual(goggles.tile, 1)

    def test_the_tile_warning_repeats_with_its_incident_number(self):
        snap = {'phase': 'live', 'message': 'shell.rx_msg_live', 'detail': '', 'recording': False, 'record_file': '',
                'folder': '/x', 'stats': {}, 'tile_warning': 'share tile: ... it may still be on', 'tile_warn_seq': 1}
        session = types.SimpleNamespace(snapshot=lambda: dict(snap))
        source, pipe = types.SimpleNamespace(via='adb', usb_problem=''), types.SimpleNamespace(dropped=0)
        for number, text in [(1, 'first'), (2, 'second')]:
            snap.update(tile_warn_seq=number, tile_warning=text)
            for _ in range(3):  # losing the first status leaves two copies with the same identity
                line = gl_receive.status(session, source, pipe)
                self.assertEqual((line['tile_warn_seq'], line['tile_warning']), (number, text))
        snap['tile_warning'] = ''
        self.assertNotIn('tile_warning', gl_receive.status(session, source, pipe))

    def test_multiple_warnings_between_polls_keep_order_and_reasons(self):
        from gui.recv.session import ReceiveSession
        source = AdbLiveSource(find=lambda: None, switch_share=False)
        session = ReceiveSession(source, folder=self.folder)
        pipe = types.SimpleNamespace(dropped=0)
        source._tile_warn('first')
        source._tile_warn('second')
        for n in range(3):
            line = gl_receive.status(session, source, pipe)
            self.assertEqual((line['tile_warn_seq'], line['tile_warning']), (2, 'second'))
            gl_receive.emit_status(self.events, source, line)
        copies = events_of(self.err, 'tile_warning')
        self.assertEqual([(e['tile_warn_seq'], e['tile_warning']) for e in copies],
                         [(1, 'first'), (1, 'first'), (2, 'second'), (2, 'second')])

    def test_first_warning_at_final_close_does_not_depend_on_final_status(self):
        goggles = FakeServiceGoggles(make_units(1), self.want, off_ok=False)
        source = self.choose(self.already, FakeAdb('/app/bin/adb', service=True), goggles)
        args = gl_receive.parse_cli(['--folder', self.folder])
        end = time.monotonic() + 5

        def stop_when_live(_seconds):
            if goggles.fed or time.monotonic() >= end:
                self.controls.request_stop()
            time.sleep(0.01)

        gl_receive.run(args, Output(), self.events, source, None, self.controls, sleep=stop_when_live)
        warnings = [e for e in events_of(self.err, 'receive') if e.get('tile_warning')]
        self.assertEqual(len(warnings), 1)
        copies = events_of(self.err, 'tile_warning')
        self.assertEqual(len(copies), 2)
        for copy in copies:
            self.assertEqual(copy['tile_warn_seq'], warnings[0]['tile_warn_seq'])
            self.assertEqual(copy['tile_warning'], warnings[0]['tile_warning'])
            self.assertIn('switching it back off failed', copy['tile_warning'])
            self.assertNotIn('recordings', copy)

    def test_the_tile_commands_are_exactly_the_fixed_ones(self):
        goggles = FakeServiceGoggles([], self.want, tile=0)
        source = self.choose(self.already, FakeAdb('/app/bin/adb', service=True), goggles)
        self.assertTrue(source.ready())
        source.open()
        source.close()
        tile = [c for c in goggles.commands if 'test_binder' in c]
        self.assertTrue(tile)
        self.assertTrue(set(tile) <= set(share_switch.COMMANDS), tile)
        self.assertEqual(set(tile), set(share_switch.COMMANDS))
        others = [c for c in goggles.commands if c not in share_switch.COMMANDS]
        self.assertTrue(all(c.split()[0] in ('sha256sum', 'mv', 'chmod', 'rm') for c in others), others)
        self.assertEqual([c for c in others if c.startswith('rm ')],
                         ['rm -f /data/local/tmp/ggl_lvrelay /data/local/tmp/ggl_lvrelay.tmp'])

    def test_normal_mode_is_switched_to_service_mode_first_then_adb(self):
        adb = FakeAdb('/app/bin/adb', service=False)
        opened = []

        def enable(adb_, wait, say, on_state, on_device, sleep, clock, usb, guard, on_silent=None):
            opened.append(wait())
            on_device({'model': 'DJI Goggles 3', 'firmware': '01.00.16.00'})
            on_state('enabling_service')
            say('Enabling temporary service mode (undone by rebooting the goggles)...')
            on_state('waiting_adb')
            adb.service = True
            self.reached.append('enabled')
            return {'model': 'DJI Goggles 3'}

        goggles = FakeServiceGoggles([], self.want)
        source = self.choose(enable, adb, goggles)
        self.assertEqual(self.reached, ['enabled'])
        self.assertIsInstance(source, AdbLiveSource)
        self.assertTrue(source.ready())                               # adb finds them after the switch
        states = [(e['phase'], e['message']) for e in events_of(self.err, 'receive')]
        self.assertEqual(states, [('preparing', 'enabling_service'), ('preparing', 'waiting_adb')])
        self.assertIn('service mode', events_of(self.err, 'receive')[-1]['detail'])
        self.assertTrue(opened[0].links[0].closed)                    # the DUML link is not left open
        self.assertEqual(self.fallback_lines(), [])

    def test_service_mode_not_reached_falls_back_to_rndis(self):
        def refuse(*a, **k):
            raise Refused('service_mode_failed', 'The goggles did not switch to service mode.')

        source = self.choose(refuse, FakeAdb('/app/bin/adb'), udp=lambda: 'rndis')
        self.assertEqual(source, 'rndis')
        lines = self.fallback_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['phase'], 'preparing')
        self.assertIn('did not switch to service mode', lines[0]['detail'])

    def test_the_way_to_service_mode_has_a_time_limit(self):
        now = [0.0]

        def forever(adb, wait, say, on_state, on_device, sleep, clock, usb, guard, on_silent=None):
            while True:                                               # goggles that stay silent
                sleep(2)
                now[0] += 2

        source = self.choose(forever, FakeAdb('/app/bin/adb'), udp=lambda: 'rndis', limit_s=10, clock=lambda: now[0])
        self.assertEqual(source, 'rndis')
        self.assertLessEqual(now[0], 12)
        self.assertIn('not reached within 10 s', self.fallback_lines()[0]['detail'])

    def silent_goggles(self, now, answer_after=None):
        """service_mode.reach's own silent branch, on a fake clock: on USB, no answer; on_silent at SILENT_HINT_S;
        with answer_after the goggles answer from then on (the next state) and stay in the reach."""
        def reach(adb, wait, say, on_state, on_device, sleep, clock, usb, guard, on_silent=None):
            wait()
            on_state('goggles_silent')
            start, hinted, answers = now[0], False, [answer_after]
            while True:
                quiet = now[0] - start
                if answers[0] is not None and quiet >= answers[0]:
                    on_state('enabling_service')
                    answers[0] = None
                if quiet >= 25 and not hinted:
                    hinted = True
                    on_silent(quiet)
                sleep(2)
                now[0] += 2
        return reach

    def test_goggles_off_is_shown_once_the_reach_is_sure_and_ends_without_the_rndis_path(self):
        # review aba57bae #5: the same detection as the Windows tab's rx_msg_goggles_off (service_mode.reach)
        now = [0.0]
        with self.assertRaises(gl_receive.GogglesOff) as end:
            self.choose(self.silent_goggles(now), FakeAdb('/app/bin/adb'),
                        udp=lambda: self.fail('the RNDIS path for silent goggles'), limit_s=90, clock=lambda: now[0])
        lines = [(e['phase'], e['message']) for e in events_of(self.err, 'receive')]
        self.assertEqual(lines, [('preparing', 'goggles_silent'), ('preparing', 'goggles_off')])
        off = [e for e in events_of(self.err, 'receive') if e['message'] == 'goggles_off'][0]
        self.assertIn('silent for 26 s', off['detail'])                 # the moment the reach was sure, not a guess
        self.assertIn('switched off, only charging; switch them on', str(end.exception))
        self.assertIn('silent for 90 s', str(end.exception))
        self.assertEqual(self.fallback_lines(), [])

    def test_neg_goggles_that_answer_after_the_hint_take_the_rndis_path_as_before(self):
        now = [0.0]
        source = self.choose(self.silent_goggles(now, answer_after=40), FakeAdb('/app/bin/adb'), udp=lambda: 'rndis',
                             limit_s=90, clock=lambda: now[0])
        self.assertEqual(source, 'rndis')
        self.assertIn('not reached within 90 s', self.fallback_lines()[0]['detail'])

    def test_neg_stop_during_goggles_off_is_the_old_stop(self):
        now = [0.0]
        reach = self.silent_goggles(now)

        def stopped(*a, **k):
            threading.Timer(0, self.controls.request_stop).run()
            return reach(*a, **k)
        self.assertEqual(self.choose(stopped, FakeAdb('/app/bin/adb'), udp=lambda: 'rndis', limit_s=90,
                                     clock=lambda: now[0]), 'rndis')
        self.assertEqual(self.fallback_lines(), [])

    def test_main_ends_on_goggles_off_with_that_message(self):
        err = io.StringIO()
        events = gl_events.Emitter(stream=err)
        guard = types.SimpleNamespace(release=lambda: None)

        def off(events_, controls):
            raise gl_receive.GogglesOff(gl_receive.SILENT_TEXT % 90)
        with mock.patch.object(gl_receive.gl_backend, 'prime_libusb'), \
                mock.patch.object(gl_receive, 'take_guard', return_value=guard), \
                mock.patch.object(gl_receive, 'signal', mock.MagicMock()), \
                mock.patch.object(gl_receive, 'choose_source', off), \
                mock.patch.object(gl_receive, 'run', lambda *a, **k: self.fail('a run for goggles that are off')):
            code = gl_receive.main(['--consent-service-mode', '--folder', self.folder], events=events)
        self.assertEqual(code, gl_receive.EXIT_PROBLEM)
        last = events_of(err, 'receive')[-1]
        self.assertEqual((last['phase'], last['message']), ('error', 'goggles_off'))
        self.assertIn('switched off, only charging', last['detail'])

    def test_stop_on_the_way_ends_it_without_a_fallback_line(self):
        def forever(adb, wait, say, on_state, on_device, sleep, clock, usb, guard, on_silent=None):
            self.controls.request_stop()
            while True:
                sleep(2)

        self.assertEqual(self.choose(forever, FakeAdb('/app/bin/adb'), udp=lambda: 'rndis'), 'rndis')
        self.assertEqual(self.fallback_lines(), [])

    def test_a_missing_or_other_relay_falls_back_before_any_goggles_contact(self):
        for relay, want, text in ((str(self.relay) + '.missing', self.want, 'not in this app'),
                                  (str(self.relay), '0' * 64, 'not the pinned build')):
            self.reached.clear()
            source = self.choose(self.already, FakeAdb('/app/bin/adb', service=True), relay=relay, want=want,
                                 udp=lambda: 'rndis')
            self.assertEqual(source, 'rndis')
            self.assertEqual(self.reached, [])                       # service mode never asked for
            self.assertIn(text, self.fallback_lines()[-1]['detail'])

    def test_no_adb_falls_back(self):
        deps = fake_deps(self.already, FakeAdb('/app/bin/adb'))

        def no_adb(log=None):
            raise SystemExit('no adb')

        deps.deploy.find_adb = no_adb
        source = gl_receive.choose_source(self.events, self.controls, load=lambda: deps, relay=str(self.relay),
                                          want=self.want, udp=lambda: 'rndis')
        self.assertEqual(source, 'rndis')
        self.assertIn('no adb', self.fallback_lines()[0]['detail'])

    def test_the_mac_finder_pins_the_goggles_adb_finds(self):
        deploy = types.SimpleNamespace(ADB_ENV={'ADB_MDNS': '0'}, NO_WINDOW=0)
        adb = FakeAdb('/app/bin/adb', service=False)
        find = gl_receive.service_finder(deploy, adb)
        self.assertIsNone(find())
        adb.service = True
        found = find()
        self.assertIsInstance(found, ServiceGoggles)
        self.assertIs(found._adb, adb)

    def test_the_session_sees_the_sources_own_wait_reasons(self):
        tee = gl_receive.tee_source(types.SimpleNamespace(name='adb', dropped=0, stopped_key='share_paused'), None)
        self.assertEqual(tee.stopped_key, 'share_paused')


def on_port(bus, ports):
    """A stand-in for a pyusb device at a physical position: the finder reads bus/port_numbers and nothing else."""
    return types.SimpleNamespace(bus=bus, port_numbers=tuple(ports))


class WaitingLinkReasons(unittest.TestCase):
    """#437: the waiting-link status lines of the wrapped backend, through the real usbnet enumeration
    against a fake pyusb module (no libusb, no USB, nothing opened). Only a real ambiguity reads as 'several';
    a malformed or stale SHRAMKO_USB_PORT choice stays 'no_adapter' but its reason reaches the app as the line's
    detail; an empty bus keeps the base's empty detail; a recovered route clears both reason fields."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def enumerate_as(self, devices, env_port=None):
        """Point the real gui.recv.usbnet at a fake pyusb whose usb.core.find enumerates `devices`."""
        usb = types.ModuleType('usb')
        core = types.ModuleType('usb.core')
        util = types.ModuleType('usb.util')
        core.NoBackendError = type('NoBackendError', (Exception,), {})
        core.find = lambda **kw: list(devices)
        usb.core, usb.util = core, util
        modules = mock.patch.dict(sys.modules, {'usb': usb, 'usb.core': core, 'usb.util': util})
        modules.start()
        env = mock.patch.dict(os.environ, {} if env_port is None else {'SHRAMKO_USB_PORT': env_port})
        env.start()
        if env_port is None:
            os.environ.pop('SHRAMKO_USB_PORT', None)      # inside patch.dict: restored at the stop below
        self.addCleanup(lambda: (env.stop(), modules.stop(), importlib.reload(usbnet)))
        importlib.reload(usbnet)                          # binds the fake pyusb (a real one is not here)

    def waiting_line(self, devices, env_port=None):
        """One waiting-link `receive` line of a real gl_receive.run (in a thread, as the app starts it)."""
        self.enumerate_as(devices, env_port)
        source = UdpLiveSource(platform='darwin')         # the real _open_usb -> the real usbnet chain
        out, err = Output(), io.StringIO()
        events = gl_events.Emitter(stream=err)
        controls = gl_receive.Controls()
        args = gl_receive.parse_cli(['--folder', self.tmp.name])
        with mock.patch('gui.recv.source.link_address', return_value=None):
            thread = threading.Thread(target=gl_receive.run, daemon=True,
                                      args=(args, out, events, source, None, controls),
                                      kwargs={'tick_s': 0.05, 'stop_wait_s': 20})
            thread.start()
            line, deadline = None, time.monotonic() + 15
            while line is None and time.monotonic() < deadline:
                for raw in err.getvalue().splitlines():
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue                          # a line the emitter is still writing
                    if event.get('event') == 'receive' and event.get('phase') == 'waiting_link':
                        line = event
                if line is None:
                    time.sleep(0.05)
            controls.request_stop()
            thread.join(30)
        self.assertIsNotNone(line, 'no waiting-link status line arrived')
        return line, source

    def test_two_matching_devices_read_as_several_with_the_reason(self):
        line, source = self.waiting_line([on_port(3, (1, 4)), on_port(3, (1, 5))])
        self.assertEqual(line['message'], 'several')
        self.assertEqual(source.net, 'several')
        self.assertIn('bus 3 port 1.4', line['detail'])
        self.assertIn('bus 3 port 1.5', line['detail'])
        self.assertIn('SHRAMKO_USB_PORT', line['detail'])
        self.assertFalse(line['detail'].startswith('[Errno'))            # the reason, without the errno prefix
        self.assertTrue(line['usb_problem'].startswith('[Errno 22]'))    # the raw diagnostic keeps it (as the base)

    def test_a_malformed_port_is_no_adapter_with_an_actionable_reason(self):
        line, source = self.waiting_line([], env_port='bad')             # zero devices: the parse fails first
        self.assertEqual(line['message'], 'no_adapter')                  # never 'several' (#437)
        self.assertEqual(source.net, 'no_adapter')
        self.assertIn('Not a USB port', line['detail'])                  # actionable: it shows the wanted form
        self.assertIn("'bad'", line['detail'])
        self.assertFalse(line['detail'].startswith('[Errno'))

    def test_a_stale_port_names_both_positions(self):
        line, _ = self.waiting_line([on_port(3, (1, 4))], env_port='bus 9 port 1')
        self.assertEqual(line['message'], 'no_adapter')                  # a stale choice is not 'several'
        self.assertIn('bus 9 port 1', line['detail'])                    # the choice...
        self.assertIn('bus 3 port 1.4', line['detail'])                  # ...and where the id is now

    def test_an_empty_bus_keeps_the_base_message_and_empty_detail(self):
        line, _ = self.waiting_line([])
        self.assertEqual(line['message'], 'no_adapter')
        self.assertEqual(line['detail'], '')                             # nothing is appended to the message
        self.assertIn('No DJI Goggles 3 network link on USB', line['usb_problem'])   # the diagnostic stays raw

    def test_a_recovered_route_clears_both_reason_fields_including_the_wire_one(self):
        self.enumerate_as([on_port(3, (1, 4)), on_port(3, (1, 5))])
        source = UdpLiveSource(platform='darwin')
        with mock.patch('gui.recv.source.link_address', return_value=None):
            self.assertFalse(source.ready())
        self.assertEqual(source.net, 'several')
        self.assertTrue(source.usb_problem)
        session = ReceiveSession(source, folder=self.tmp.name, net=lambda: source.net or 'no_adapter')
        pipe = types.SimpleNamespace(dropped=0)
        self.assertEqual(gl_receive.status(session, source, pipe)['usb_problem'], source.usb_problem)
        with mock.patch('gui.recv.source.link_address', return_value='192.168.60.1'):   # the OS network is back
            self.assertTrue(source.ready())
        self.assertEqual(source.net, 'ready')
        self.assertEqual(source.usb_problem, '')                         # #437: both fields...
        self.assertEqual(getattr(source, 'usb_notice', '<absent>'), '')  # ...on every ready path
        self.assertEqual(gl_receive.status(session, source, pipe)['usb_problem'], '')    # the raw wire field too


if __name__ == '__main__':
    unittest.main()
