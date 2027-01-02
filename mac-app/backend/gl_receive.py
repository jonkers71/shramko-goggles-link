#!/usr/bin/env python3
"""Goggles -> Mac: the helper behind the app's "Goggles -> Mac" tab. Receives the DJI Goggles 3 live view over USB.

    gl_receive.py --consent-service-mode [--watch-parent] [--folder PATH] [--record]

--consent-service-mode (CONSENT_FLAG) is required: the app passes it only after the user confirmed, in the tab's
dialog before the first Start of an app session, what Start does to the goggles (service mode until they are
powered off; the share tile switched on, and off again at Stop when this program switched it; ggl_lvrelay copied
to /data/local/tmp and deleted at Stop). Without it nothing starts and nothing reaches the goggles.

Two ways to the picture, chosen once at Start (choose_source):

1. Service mode, no hands in the goggles' menu (as the Windows program does): the goggles are put into this
   program's temporary service mode the way the sending helper does it (gl_session.reach_service_mode, checking
   REACH_LIMIT_S between waits; a blocking call can take longer; already in service mode = nothing to do), then the core's gui/recv/source.AdbLiveSource streams
   DJI's live view through the goggles-side relay (tools/goggles-recv/lvrelay, bundled by scripts/build_app.sh only
   when its SHA-256 is RELAY_SHA256) over the app's adb, and switches DJI's tile "Share Liveview to Mobile Device via
   Wi-Fi" on with DJI's own test_binder (gui/recv/share_switch.py; back off at the end only when it switched it on).
2. Otherwise (no relay in the app, or another one; no adb; service mode not reached), exactly as before, with one
   `receive` line (message 'usb_fallback') that says why: the goggles must be on *OTG Wired Connection to Computer*.
   macOS has no RNDIS driver, so gui/recv/source.UdpLiveSource speaks RNDIS itself over libusb (gui/recv/usbnet.py)
   and runs the LiveView protocol (gui/recv/live_protocol.py): the stream request and one acknowledgement per video
   unit are all that go to the goggles.

gui/recv/session.ReceiveSession runs either (phases, re-request after a stall, measured size / fps / Mbit/s,
recording).

stdout  the picture, copied: for each video unit of the goggles a 4-byte big-endian length, then the unit's H.264
        Annex-B bytes exactly as they came. Nothing is decoded or re-encoded here. A length in front of each unit
        (instead of one raw Annex-B stream) lets the app hand each unit to the decoder the moment it is whole,
        instead of waiting for the next start code.
stderr  JSON lines in the gl_events format: `receive` (phase, size, fps, Mbit/s, recording, file, and
        `recordings`: the run's outcome of every ended recording as result/file/detail, with one 'refused'
        entry per Record the run refused; plus `tile_warning` and its `tile_warn_seq`, when this program switched
        the share tile on but could not confirm it off again -- gui/recv/source.py `tile_warning`; the app
        keeps it apart from the messages until dismissed), `tile_warning` (compact copies identified
        by the same number), `log`, `exit`.

The receiving thread never waits for the app: units go to stdout through a short queue; when it is full a unit is
dropped (counted as `pipe_dropped`) and the next ones wait for a unit with an SPS, where a decoder can start again.

Recording: the raw .h264 is written while it arrives and put into an .mp4 by copy (ffmpeg -c copy) when it ends
(gui/recv/record.py). SIGUSR1 starts recording, SIGUSR2 ends it. SIGINT / SIGTERM / the end of stdin with
--watch-parent stop (a recording is finished first).

Paths come from the environment, like gl_backend.py: GL_UPSTREAM (the core; default this repository), GL_PYDEPS,
GL_LIBUSB, SHRAMKO_FFMPEG, SHRAMKO_ADB (the app's adb, found by the core's deploy_goggles3.find_adb).

Exit codes: 0 only for a clean run -- the receiver ended inside its stop wait and every recording of it was
saved (none failed, refused or incomplete, no Record without a file, the receiver's phase not 'error');
1 problem (the last `receive` line keeps the specific reason: its phase, message and recording outcomes);
3 Goggles Link already runs on this Mac (sending to the goggles and receiving from them never run at the
same time).

Part of Goggles Link for Mac (AGPL-3.0-or-later), built on Shramko Goggles Link.
"""
import argparse
import dataclasses
import hashlib
import os
import queue
import shutil
import signal
import struct
import sys
import time
from collections import deque
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gl_backend  # noqa: E402
import gl_events  # noqa: E402
import gl_session  # noqa: E402

EXIT_OK, EXIT_PROBLEM, EXIT_BUSY = 0, 1, 3

#: Longest way to service mode at Start (goggles found and asked, switched, adb sees them); then RNDIS as before.
REACH_LIMIT_S = 90.0

FALLBACK_TEXT = 'Receiving over the USB network (RNDIS) as before: %s'
#: review aba57bae #5: the reason when the way to service mode ended while the goggles were silent (the same words as
#: the Windows tab's, shramko_goggles_link.REACH_SILENT_TEXT); no RNDIS path then: goggles that are off answer nothing.
SILENT_TEXT = ('the goggles are on USB but silent for %d s: most likely switched off, only charging; switch them on '
               '(if they are on, switch them off and on again)')

#: Units waiting for the app. Small on purpose: a slow reader loses units, never adds delay.
PIPE_DEPTH = 8

#: How often a `receive` status line is written.
TICK_S = 0.5

#: Longest wait for the receiving thread (and a recording's remux by copy) at the end.
STOP_WAIT_S = 120.0

#: The app's word that the user agreed to what Start does to the goggles (ReceiveConsent.flag in the Swift core).
CONSENT_FLAG = '--consent-service-mode'
CONSENT_TEXT = ('Start refused: the app did not pass the consent to service mode, the share tile and the relay copy '
                '(%s). Nothing was sent to the goggles.' % CONSENT_FLAG)

BUSY_TEXT = ('Goggles Link already runs on this Mac (sending to the goggles or receiving from them). '
             'Stop it first: both at once would fight over the goggles.')


def default_folder():
    return str(Path.home() / 'Movies' / 'Goggles Link')


def find_ffmpeg(env=None, which=shutil.which):
    """The ffmpeg for the remux by copy: the app's (SHRAMKO_FFMPEG), else one on PATH, else None (cannot make MP4)."""
    env = os.environ if env is None else env
    path = env.get('SHRAMKO_FFMPEG')
    if path and os.path.isfile(path):
        return path
    return which('ffmpeg')


def add_core_to_path(root):
    """The core's gui/recv package (and orchestrator/ for the one-copy guard) importable from `root`."""
    root = Path(root)
    if not (root / 'gui' / 'recv' / 'source.py').is_file():
        raise OSError('the receiving part of the core is not there: %s' % (root / 'gui' / 'recv'))
    for folder in (root, root / 'orchestrator'):
        if folder.is_dir() and str(folder) not in sys.path:
            sys.path.insert(0, str(folder))


def take_guard(guard_module, log):
    """The same one-copy guard the sending helper takes: None while the sender (or another receiver) runs."""
    return guard_module.acquire(log=log)


class UnitPipe:
    """Writes units to the app as length + bytes, in a thread of its own; `put` never blocks."""

    def __init__(self, stream, depth=PIPE_DEPTH, start=True):
        self._stream = stream
        self._queue = queue.Queue(depth)
        self.sent = self.dropped = 0
        self.closed = False
        self.problem = ''
        self._resync = False
        from gui.recv.rawwriter import launch
        self._thread = launch('unit-pipe', self._write_loop) if start else None

    def put(self, unit):
        """Queue one unit for the app. False when it was dropped (queue full, or waiting for an SPS after a drop)."""
        if self.closed:
            return False
        from gui.recv import h264
        if self._resync:
            if not h264.has_sps(unit):
                self.dropped += 1
                return False
            self._resync = False
        try:
            self._queue.put_nowait(bytes(unit))
        except queue.Full:
            self.dropped += 1
            self._resync = True
            return False
        return True

    def _write_loop(self):
        while True:
            unit = self._queue.get()
            if unit is None:
                return
            try:
                frame = struct.pack('>I', len(unit)) + unit
                if self._stream.write(frame) != len(frame):
                    raise OSError('short video pipe write')
                self._stream.flush()
            except Exception as error:
                from gui.recv.rawwriter import describe
                self.problem = 'The video pipe failed: ' + describe(error)
                self.closed = True
                return
            self.sent += 1

    def close(self, wait=2.0):
        if self._thread is None or not self._thread.is_alive():
            self.closed = True
            return
        deadline = time.monotonic() + wait
        self.closed = True
        try:
            self._queue.put(None, timeout=wait)
        except queue.Full:
            # The blocked write can return after the deadline. Ensure it still sees EOF.
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            self._queue.put_nowait(None)
        self._thread.join(max(0, deadline - time.monotonic()))
        if self._thread.is_alive():
            self.problem = 'The video pipe did not finish within %g s.' % wait


def tee_source(inner, pipe):
    """A Source that hands every unit `inner` reads to the pipe as well (gui/recv/source.Source interface)."""
    from gui.recv.source import Source

    class TeeSource(Source):
        name = inner.name

        @property
        def dropped(self):
            return inner.dropped

        def ready(self):
            return inner.ready()

        def open(self):
            inner.open()

        def read(self):
            unit = inner.read()
            if unit is not None:
                pipe.put(unit)
            return unit

        def restart(self):
            inner.restart()

        def close(self):
            inner.close()

        def __getattr__(self, attr):    # what the session asks a source for (wait_key, waiting_key, stopped_key)
            return getattr(inner, attr)

    return TeeSource()


# -- the way to the picture: service mode (adb relay) when it can be had, else RNDIS as before ----------------------

class GiveUp(Exception):
    """The way to service mode ended early: its time limit, or Stop."""


class GogglesOff(Exception):
    """review aba57bae #5: the way to service mode ended while the goggles were on USB and silent (switched off, only
    charging): the run ends with that reason (message 'goggles_off'), without the RNDIS path."""


class ReachStatus:
    """gl_session's events on the way to service mode, as the tab's lines: each state a `receive` line (phase
    'waiting_link' while no goggles are on USB, else 'preparing'; message = the state; detail = the last text), each
    text a `log` line. The app reads both already (GogglesLinkCore/ReceiveStream.swift)."""

    def __init__(self, events, clock=time.monotonic):
        self._events, self._clock = events, clock
        self.detail = ''
        self.states = []
        self.silent_since = None    # set once the silent detection is sure (service_mode.reach on_silent)

    def log(self, text='', level='info'):
        text = str(text)
        if text.strip():
            self.detail = text.strip().splitlines()[-1]
        self._events.log(text, level=level)

    def warn(self, text=''):
        self.log(text, level='warn')

    def state(self, name, detail=None):
        self.states.append(name)
        self._events.emit('receive', phase='waiting_link' if name == 'waiting_usb' else 'preparing', message=name,
                          detail=detail or self.detail)

    def silent(self, seconds):
        """service_mode.reach is sure the goggles are silent (SILENT_HINT_S): a `receive` line with message
        'goggles_off' (the tab's "switched off, only charging: switch them on"); a later state replaces it."""
        self.silent_since = self._clock() - seconds
        self._events.emit('receive', phase='preparing', message='goggles_off', detail=SILENT_TEXT % seconds)

    def off(self):
        """The reason when the way ends now, '' unless the goggles were still silent (the last state)."""
        if self.silent_since is None or self.states[-1:] != ['goggles_silent']:
            return ''
        return SILENT_TEXT % max(0, self._clock() - self.silent_since)

    def emit(self, event, **fields):    # 'device' (model, firmware): a log line, not a line the tab would not know
        self.log('%s: %s' % (event, ', '.join('%s %s' % pair for pair in fields.items())))


class TrackedUsb:
    """goggles_usb with every Goggles it opens remembered, so their DUML links are closed after the way to service
    mode (the RNDIS fallback then finds the device as it did before)."""

    def __init__(self, module, selection=None):
        from gui.recv.usbnet import UsbSelection
        self._module = module
        self.opened = []
        self.selection = selection or UsbSelection()
        tracked = self

        class Goggles:
            @staticmethod
            def open(*a, **k):
                tracked.check()
                if tracked.selection.port:
                    bus, ports = tracked.selection.port
                    k['port'] = '%s-%s' % (bus, '.'.join(map(str, ports)))
                goggles = module.Goggles.open(*a, **k)
                tracked.opened.append(goggles)
                return goggles

        self.Goggles = Goggles

    def __getattr__(self, attr):        # NotConnected, UsbBusy, NotGoggles3, ...
        return getattr(self._module, attr)

    def check(self):
        backend = getattr(self._module, 'libusb1_backend', None)
        if backend is None:             # simulated transport without USB discovery
            return
        locations = self.selection.check(backend())
        if locations:
            # Only the physical RNDIS path can honour this choice among several adb candidates.
            raise GiveUp('the chosen USB port requires the USB network path (%s)' % locations)

    def close_all(self):
        for goggles in self.opened:
            for link in getattr(goggles, 'links', None) or ():
                try:
                    link.close()
                except Exception:  # noqa: BLE001 - already gone with the switch to service mode
                    pass
        self.opened = []


def relay_problem(path, want):
    """'' when the goggles-side relay file is there with the pinned SHA-256, else why not (one line)."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return 'the goggles-side relay is not in this app (%s)' % Path(path).name
    if hashlib.sha256(data).hexdigest() != want:
        return 'the goggles-side relay in this app is not the pinned build (its SHA-256 differs)'
    return ''


def service_finder(deploy, adb, wrap=None, ambiguous=(), check=None):
    """`find` for AdbLiveSource on a Mac (the core's find_service_goggles imports the Windows launcher): the goggles
    adb pins (Adb.find_goggles: only a Goggles 3, two refused, its transport id) as the ServiceGoggles the relay
    needs, or None. `adb` runs the adb find_adb chose: SHRAMKO_ADB, the app's own."""
    if wrap is None:
        from gui.recv.source import ServiceGoggles

        def wrap(pinned):
            return ServiceGoggles(pinned, env=deploy.ADB_ENV, flags=deploy.NO_WINDOW)

    def find():
        from gui.recv import usbnet
        from gui.recv.source import SelectionError, service_ambiguity
        if check is not None:
            try:
                check()
            except (usbnet.PortChoiceError, usbnet.AmbiguousUsbDevices, GiveUp) as error:
                raise SelectionError(str(error)) from None
        try:
            return wrap(adb) if adb.find_goggles() else None
        except ambiguous:
            raise service_ambiguity(adb) from None
    return find


def service_source(events, controls, load=None, relay=None, want=None, wrap=None, limit_s=REACH_LIMIT_S,
                   clock=time.monotonic, sleep=time.sleep, selection=None):
    """(AdbLiveSource, '') for goggles in service mode, put into it first when they are in normal mode; (None, why)
    when that cannot be had. Nothing touches the goggles before the relay file has passed its check."""
    from gui.recv import share_switch, usbnet
    from gui.recv import source as recv
    relay = relay or recv.relay_path()
    want = want or recv.RELAY_SHA256
    why = relay_problem(relay, want)
    if why:
        return None, why
    try:
        deps = (load or gl_backend.load_deps)()
        usb = TrackedUsb(deps.goggles_usb, selection)
        usb.check()
        adb = deps.deploy.Adb(deps.deploy.find_adb(log=events.log))
    except (usbnet.PortChoiceError, usbnet.AmbiguousUsbDevices):
        raise
    except GiveUp as error:
        return None, str(error)
    except SystemExit:                  # find_adb: no adb answers
        return None, 'no adb answers on this Mac'
    except Exception as e:  # noqa: BLE001 - pyusb missing, the core not there: RNDIS as before
        return None, 'the service-mode part did not load (%s: %s)' % (type(e).__name__, e)
    deadline = clock() + limit_s

    def limited_sleep(seconds):
        if controls.stop:
            raise GiveUp('Stop was pressed')
        left = deadline - clock()
        if left <= 0:
            raise GiveUp('service mode was not reached within %d s' % limit_s)
        sleep(min(seconds, left))

    status = ReachStatus(events, clock=clock)
    try:
        gl_session.reach_service_mode(dataclasses.replace(deps, goggles_usb=usb, sleep=limited_sleep, clock=clock),
                                      adb, status)
    except (usbnet.PortChoiceError, usbnet.AmbiguousUsbDevices):
        raise
    except (GiveUp, gl_session.Fatal) as e:
        if getattr(e, 'code', None) == 'two_goggles':
            raise recv.service_ambiguity(adb) from None
        off = '' if controls.stop else status.off()
        if off:
            raise GogglesOff(off) from None
        return None, str(e)
    except Exception as e:  # noqa: BLE001 - any other failure on the way: RNDIS as before
        return None, '%s: %s' % (type(e).__name__, e)
    finally:
        usb.close_all()
    share_switch.run_log = events.log   # the tile's lines to the app's log (the default is the Windows run log)
    events.log('Service mode: the picture comes through adb and the relay on the goggles; the share tile is '
               'switched on by this program when it is off.')
    find = service_finder(deps.deploy, adb, wrap, ambiguous=deps.device_profiles.TwoGoggles, check=usb.check)
    return recv.AdbLiveSource(find=find, helper=relay, helper_sha256=want, switch_share=True,
                              transport=getattr(adb, 'transport', None)), ''


def choose_source(events, controls, udp=None, **service):
    """The source for this run: service mode when it can be had (service_source), else RNDIS exactly as before, with
    one `receive` line that says why. After Stop during the way there: RNDIS too, the run then ends at once."""
    from gui.recv.usbnet import UsbSelection
    selection = UsbSelection()
    source, why = service_source(events, controls, selection=selection, **service)
    if source is not None:
        return source
    if not controls.stop:
        if udp is None:
            selection.check()
        events.emit('receive', phase='preparing', message='usb_fallback', detail=FALLBACK_TEXT % why)
    if udp is None:
        from gui.recv.source import UdpLiveSource
        return UdpLiveSource(usb_port=selection.port)
    return udp()


class NoPreview:
    """ReceiveSession's preview slot: the app decodes the units itself (VideoToolbox), so ffmpeg is only the remux."""

    failed = ''

    def write(self, unit):
        pass

    def close(self):
        pass


class Controls:
    """What the signals ask for, applied by the main loop (never inside a signal handler)."""

    def __init__(self):
        self.stop = False
        self._records = deque()

    def request_stop(self, *_):
        self.stop = True

    def record(self, on):
        self._records.append(bool(on))

    def take(self):
        out = []
        while self._records:
            out.append(self._records.popleft())
        return out


def status(session, source, pipe, warned=None, stop_problem=''):
    """One `receive` line: the session's snapshot in the shape the app reads (GogglesLinkCore/ReceiveStatus.swift).
    Every recording's outcome of the run travels in `recordings` as it is reported (an adverse one stays the
    line's pinned message until the next run, never hidden by a later saved one).

    The latest share-tile warning repeats with its sequence. Construction is not delivery.
    The app remembers which incidents it has seen. Older callers may still pass the warned cell."""
    snap = session.snapshot()
    message = snap['message'].rsplit('_msg_', 1)[-1]
    if message == 'no_ffmpeg':          # the window's "no preview" text; the app decodes by itself
        message = 'live'
    line = {'phase': snap['phase'], 'message': message, 'detail': snap['detail'],
            'recording': snap['recording'], 'record_file': snap['record_file'], 'folder': snap['folder'],
            'recordings': snap.get('recordings') or [],
            'via': getattr(source, 'via', ''), 'usb_problem': getattr(source, 'usb_problem', ''),
            'pipe_dropped': pipe.dropped}
    line.update(snap['stats'])
    text = str(snap.get('tile_warning') or '')
    if text:
        line['tile_warning'] = text
        line['tile_warn_seq'] = int(snap.get('tile_warn_seq') or 0)
    if stop_problem:
        # An earlier save says nothing about the work still outstanding. Keep any specific failure.
        if line['message'] in ADVERSE_MESSAGES or line['phase'] == 'error':
            line['detail'] = (line['detail'] + ' ' + stop_problem).strip()
        else:
            line.update(message='error', detail=stop_problem)
    return line


def emit_status(events, source, line):
    """Send pending incidents independently of recording history, even on the final poll.

    Two compact copies per incident tolerate a lost line even when the status itself is too large.
    Keep each pair together and in source order, including multiple incidents between polls.
    """
    take = getattr(source, 'take_tile_warnings', None)
    if take:
        for number, text in take(through=line.get('tile_warn_seq', 0)):
            for _ in range(2):
                events.emit('tile_warning', tile_warn_seq=number, tile_warning=text)
    events.emit('receive', **line)


#: The message words of a status line that say the run was not a success even with phase not 'error': the
#: session's pinned recording outcome; 'record_failed' also covers a Record that could not create its file
#: (that one never got a file, so it has no `recordings` entry).
ADVERSE_MESSAGES = ('record_failed', 'record_refused', 'record_incomplete', 'record_unknown')

#: The result words of one recording's outcome that are not a success.
ADVERSE_RESULTS = ('failed', 'refused', 'incomplete', 'unknown')


def unfinished(session):
    return session.unfinished()


def outcome_code(final, timed_out):
    """The exit code of a whole run, from its last `receive` line: EXIT_OK only when no work is still
    unfinished at the stop limit, the phase is not 'error', and no recording of the run
    failed, was refused or came out incomplete (a later saved one never makes up for an earlier adverse
    outcome), nor could a Record create its file. Otherwise EXIT_PROBLEM; the specific result is in the line
    the app already got and keeps."""
    if timed_out:
        return EXIT_PROBLEM
    if final['phase'] == 'error':
        return EXIT_PROBLEM
    if final.get('message') in ADVERSE_MESSAGES:
        return EXIT_PROBLEM
    for rec in final.get('recordings') or ():
        if rec.get('result') != 'saved':
            return EXIT_PROBLEM
    return EXIT_OK


def run(args, out, events, source, ffmpeg, controls, sleep=time.sleep, tick_s=TICK_S, stop_wait_s=STOP_WAIT_S,
        *, require_mp4=False):
    """Receive until `controls.stop` (or the session ends by itself). -> exit code."""
    from gui.recv.session import ReceiveSession
    pipe = UnitPipe(out)
    try:
        session = ReceiveSession(tee_source(source, pipe), ffmpeg=ffmpeg, folder=args.folder, record=args.record,
                                 require_mp4=require_mp4,
                                 net=lambda: getattr(source, 'net', None) or 'no_adapter',
                                 make_preview=lambda _ffmpeg, _hub: NoPreview())
        session.start()
        try:
            while not controls.stop and session.running():
                for on in controls.take():
                    ok, _message, detail = session.set_record(on, wait=False)
                    if not ok and detail:
                        events.warn('Recording did not start. %s' % detail)
                emit_status(events, source, status(session, source, pipe))
                sleep(tick_s)
        finally:
            session.stop(wait=stop_wait_s)
            # Latch failure before pipe close, cancellation or status can race completion.
            timed_out = unfinished(session)
            if timed_out:
                session.cancel_conversions(time.monotonic() + 2)
    finally:
        pipe.close()
    problem = ''
    if timed_out:
        problem = ('The run is leaving with unfinished work: the receiver or a recording did not finish '
                   'within the %g s stop limit.' % stop_wait_s)
    if pipe.problem:
        problem = (problem + ' ' + pipe.problem).strip()
    final = status(session, source, pipe, stop_problem=problem)
    emit_status(events, source, final)
    if timed_out:
        events.warn(problem)
        # Forward a result that landed during either write. Never wait again or invent a file verdict.
        latest = status(session, source, pipe, stop_problem=problem)
        if latest != final:
            emit_status(events, source, latest)
    return outcome_code(final, timed_out or bool(pipe.problem))


def parse_cli(argv):
    p = argparse.ArgumentParser(prog='gl_receive', description=__doc__.split('\n')[0])
    p.add_argument('--watch-parent', action='store_true', help='stop when stdin ends (the app is gone)')
    p.add_argument('--folder', default=default_folder(), help='where recordings go')
    p.add_argument('--record', action='store_true', help='record from the start')
    p.add_argument(CONSENT_FLAG, dest='consent', action='store_true',
                   help='the user confirmed service mode, the share tile and the relay copy (the app sends it)')
    return p.parse_args(argv)


def fail(events, text, code=EXIT_PROBLEM, message=None):
    events.emit('receive', phase='error', message=message or ('busy' if code == EXIT_BUSY else 'error'), detail=text)
    events.emit('exit', code=code)
    return code


def main(argv=None, events=None):
    events = events or gl_events.Emitter(stream=sys.stderr)
    args = parse_cli(sys.argv[1:] if argv is None else argv)
    if not args.consent:            # before the core, the guard, adb or USB: nothing is touched
        return fail(events, CONSENT_TEXT)
    try:
        add_core_to_path(gl_backend.upstream_root())
        from gui.recv import runlog
    except (ImportError, OSError) as e:
        return fail(events, str(e))
    return runlog.logged('Mac', events.log, _start, args, events)


def _start(args, events):
    events.log('Receiver started (pid %d).' % os.getpid())
    try:
        gl_backend.add_pydeps_to_path()
        gl_backend.prime_libusb(gl_backend.libusb_path())
    except ImportError as e:
        return fail(events, 'the Python package pyusb is missing (%s)' % e)
    except OSError as e:
        return fail(events, str(e))
    import instance_guard
    guard = take_guard(instance_guard, events.log)
    if guard is None:
        return fail(events, BUSY_TEXT, EXIT_BUSY)
    controls = Controls()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, controls.request_stop)
    signal.signal(signal.SIGUSR1, lambda *_: controls.record(True))
    signal.signal(signal.SIGUSR2, lambda *_: controls.record(False))
    if args.watch_parent:
        gl_backend.watch_parent(gl_backend.parent_pipe(), controls.request_stop)
    try:
        if args.record:
            from gui.recv import preflight
            try:
                _, ffmpeg = preflight.movie(lambda: args.folder, find_ffmpeg)
            except OSError as error:
                return fail(events, str(error), message='record_failed')
        else:
            ffmpeg = find_ffmpeg()
        if controls.stop:
            return fail(events, 'Start cancelled')
        try:
            source = choose_source(events, controls)
        except GogglesOff as e:         # review aba57bae #5: switched off, only charging: no RNDIS path, the reason
            return fail(events, str(e), message='goggles_off')
        code = run(args, sys.stdout.buffer, events, source, ffmpeg, controls, require_mp4=True)
    except Exception as e:  # noqa: BLE001 - the app must always get a reason, never a silent end
        return fail(events, '%s: %s' % (type(e).__name__, e))
    finally:
        guard.release()
    events.log('Receiver stopped.' if code == 0 else 'Receiver exiting with code %d.' % code)
    events.emit('exit', code=code)
    return code


if __name__ == '__main__':
    sys.exit(main())
