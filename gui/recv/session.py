"""ReceiveSession: the Goggles -> PC receiver in one background thread, its phases, stats, preview and recording.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

Phases: idle -> preparing -> waiting_link (no address on the goggles' network yet) -> waiting_picture (asking the
goggles for the stream) -> live (units arrive) -> stopping -> idle; error ends a session with the reason. When the
picture stops for STALL_SECONDS the stream is asked for again with a new protocol session, as recv.py does.

The receiving thread never waits for the preview or a viewer: the preview takes units through a bounded queue
(gui/recv/preview.py), handed over on a thread of its own here (a preview that restarts its ffmpeg can hang on a
slow or stuck disk; the receiving thread never waits for that). The recording is written on one writer thread
per file (gui/recv/rawwriter.py: offer() is memory-only, the queued backlog has age and byte limits, the
writer never continues beyond a failed batch). One worker per request opens the file and waits for its end
before remux. A five-second create limit bounds the caller, not a blocked syscall. A recording begins at
attachment. The raw store has a separate deadline from its first end mark. Conversion has its own timeout,
subject to cancellation by the Mac helper at its outer Stop limit. Failed recordings keep their raw.
snapshot()['recordings'] lists completed nonempty outcomes and refusals in completion order. An open error
has no file row and stays visible until the next run.

`receiving()` is True from a claim through the session's final bounded waits: gui/stream.py refuses a PC ->
goggles session meanwhile, and ReceiveApi refuses a start while that Session is busy.
"""
import queue as queue_mod
import secrets
import threading
import time
from collections import deque
from datetime import datetime

from gui.recv import h264, loss
from gui.recv import rawwriter
from gui.recv import record as record_mod
from gui.recv import preview as preview_mod
from gui.recv.preview import FrameHub, Preview
from gui.recv.source import STALL_SECONDS, open_source

PHASES = ('idle', 'preparing', 'waiting_link', 'waiting_picture', 'live', 'stopping', 'error')
RUNNING_PHASES = ('preparing', 'waiting_link', 'waiting_picture', 'live')

#: How long a notice (saved, record failed) replaces the live message.
NOTICE_S = 10.0

#: The window over which fps and Mbit/s are measured.
WINDOW_S = 2.0

PREVIEW_PATH = '/recv/live.mjpg'

_RUNNING = set()
_RUNNING_LOCK = threading.Lock()


def receiving():
    """True while a ReceiveSession of this process runs (from its start until its thread and remux ended)."""
    with _RUNNING_LOCK:
        return bool(_RUNNING)


def _key(name):
    return 'shell.rx_msg_' + name


class _PreviewFeed:
    """Hands units to the preview on a thread of its own, through a bounded queue of the preview's own capacity.
    A preview that restarts its ffmpeg (a process start over a slow or stuck disk) can hang: with the hand-off
    that hang stalls only this thread, never the receiving thread, and the live view just skips units meanwhile.
    The preview keeps its own drop count."""

    def __init__(self, preview):
        self._preview = preview
        self._queue = queue_mod.Queue(preview_mod.QUEUE_UNITS)
        self._closed = False
        self.problem = ''               # the preview's failed text, once seen by the hand-off thread
        self._thread = rawwriter.launch('recv-preview-hand', self._pump)

    def write(self, unit):
        if self._closed:
            return
        try:
            self._queue.put_nowait(unit)
        except queue_mod.Full:
            try:
                self._preview.dropped += 1      # counts as "ffmpeg is behind", as the preview says it
            except (AttributeError, TypeError):
                pass                            # a preview without a drop count (the Mac app's NoPreview)

    def _pump(self):
        while True:
            unit = self._queue.get()
            if unit is None or self._closed:
                return
            try:
                self._preview.write(unit)       # may restart the preview's ffmpeg: a hang stalls only here
            except Exception:  # noqa: BLE001 - a preview problem never ends the receiving (recorded by it)
                pass
            failed = getattr(self._preview, 'failed', '')
            if failed and not self.problem:
                self.problem = failed

    def close(self):
        self._closed = True
        try:
            self._queue.put_nowait(None)
        except queue_mod.Full:
            pass                        # the pump leaves at its next unit's end at the latest


class _Interval(rawwriter.FileJob):
    """Identity is the request itself. The same worker opens and finishes this one file."""

    def __init__(self, lock, clock, ingress):
        super().__init__(lock, clock)
        self.ingress = ingress
        self.wake = threading.Event()
        self.reported = False
        self.problem = ''

    def attach(self, product):
        if self.ingress is not None:
            self.ingress.open(id(self))
        super().attach(product)


class ReceiveSession:
    def __init__(self, source, ffmpeg=None, folder=None, record=False, net=None, stall_s=None,
                 make_preview=None, clock=time.monotonic, link_poll_s=0.5, make_playback=None,
                 backlog_s=None, store_s=None, *, require_mp4=False):
        self.source = source
        self._ingress = getattr(source, 'ingress', None)
        self.ffmpeg = ffmpeg or None
        self._require_mp4 = require_mp4
        self.folder = str(folder or record_mod.default_folder())
        self._initial = bool(record)
        self._net = net or (lambda: 'unknown')
        self._stall_s = STALL_SECONDS if stall_s is None else stall_s
        self._make_preview = make_preview or (lambda ffmpeg, hub: Preview(ffmpeg, hub))
        self._clock = clock
        self._link_poll_s = link_poll_s
        self._make_playback = make_playback  # gui/recv/playback.for_source: the adb source's Album playback
        self._playback = None
        self.hub = FrameHub()
        self.token = secrets.token_urlsafe(18)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self.phase = 'idle'
        self._stalled = False
        self._error = ''
        self._fatal_job = None
        self._error_key = ''         # a source's own message key for the error, else rx_msg_error
        self._notice = None          # (message key, detail, clock time)
        self._pinned = None          # (message key, detail) of a failure/refusal/incomplete: until the next run
        self._open_errors = []  # no file, so no history row. Keep each cause through subsequent failures.
        self._recordings = []        # {'result', 'file', 'detail'} of every ended recording of this run, and
                                     # one 'refused' entry per Record the run refused (the run reports
                                     # success only if every recording ended well and no Record was refused)
        self._backlog_s = rawwriter.WAIT_LIMIT_S if backlog_s is None else backlog_s
        self._store_s = rawwriter.WAIT_LIMIT_S if store_s is None else store_s
        self._preview = None
        self._feed = None            # the hand-off thread of the preview, while a preview exists
        self.preview_problem = ''
        self._current = None
        self._jobs = []
        self._latest = None
        self.record_file = ''
        self._window = deque()       # (time, bytes, pictures) of the units of the last WINDOW_S
        self.width = self.height = None
        self.units = self.pictures = 0
        self.seconds = 0.0
        self._last_unit = None
        self._arrival = record_mod.PictureRate(self._stall_s)

    # -- control ------------------------------------------------------------------------------------------
    def claim(self):
        """Count this session as receiving (before the caller checks the PC -> goggles Session)."""
        with _RUNNING_LOCK:
            _RUNNING.add(self)

    def release(self):
        with _RUNNING_LOCK:
            _RUNNING.discard(self)

    def start(self):
        self.claim()
        with self._lock:
            self.phase = 'stopping' if self._stop.is_set() else 'preparing'
        try:
            self._thread = rawwriter.launch('recv-session', self._run)
        except BaseException as error:
            self._fail(rawwriter.describe(error))
            try:
                self.hub.close()
            finally:
                self.release()
            raise

    def stop(self, wait=None):
        mark = self._clock()
        self._stop.set()
        with self._lock:
            if self.phase in RUNNING_PHASES:
                self.phase = 'stopping'
            self._seal(mark)
        if wait is not None and self._thread is not None:
            self._thread.join(max(0, wait - (self._clock() - mark)))

    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def cancel_conversions(self, deadline):
        """Stop pending remuxes, including ones still waiting on storage. Share one reap budget."""
        with self._lock:
            files = [j.value for j in self._jobs if j.value is not None and not j.done.is_set()]
        for rec in files:
            try:
                rec.cancel_conversion()
            except OSError as error:
                self._fail(rawwriter.describe(error))
        for rec in files:
            # Includes a child whose Popen has not returned yet. Its worker kills and reaps it.
            if not rec.reaped.wait(max(0, deadline - time.monotonic())):
                self._fail('could not confirm converter exit')

    def unfinished(self):
        with self._lock:
            return self.running() or any(not job.done.is_set() for job in self._jobs)

    @property
    def _rec(self):
        return self._current.value if self._current else None

    def _check_open(self):
        job = self._current
        if job is not None and not job.ready.is_set():
            job.expire()
        if job is not None and job.error:
            self._current = None
            self._reject(job)

    def _reject(self, job):
        if job.refused:
            self._recordings.append(dict(result='refused', file='', detail=job.error))
            self._pinned = (_key('record_refused'), job.error)
        else:
            detail = 'could not create the file in %s: %s' % (self.folder, job.error)
            self._open_errors.append(detail)
            self._pinned = (_key('record_failed'), detail)
        self._notice = None

    def set_record(self, on, *, wait=True, initial=False):
        """One request per interval. Only a real attachment answers a synchronous On positively.

        The helper submits and observes via status so a blocked open cannot hold its control loop.
        """
        with self._lock:
            if initial and not self._initial:
                return
            self._initial = False
            self._check_open()
            if not on:
                self._seal(self._clock())
                return True, self._message(self.phase, self._clock())[0], ''
            if self._stop.is_set() or self.phase not in RUNNING_PHASES:
                return False, _key('idle'), 'the session is ending'
            if self._rec is not None:
                return True, self._message(self.phase, self._clock())[0], ''
            if self._current is not None:
                return False, _key('record_refused'), 'the recording file is still opening'
            view = self._playback.view() if self._playback is not None else None
            if view and (view['active'] or view['message'] or view['detail']):
                # Album playback shows a separate file, even while its copy is in progress.
                return False, 'shell.rx_help_album', 'No recording started.'
            job = _Interval(self._lock, self._clock, self._ingress)
            if not job.reserve():
                self._reject(job)
                return False, *self._pinned
            self._jobs = [old for old in self._jobs if not old.done.is_set()]
            self._jobs.append(job)
            self._current = self._latest = job
            self.record_file = ''
            self._notice = None

        job.start(lambda: self._create(job), self._complete)
        if wait:
            job.wait()
        with self._lock:
            self._check_open()
            if job.error:
                return False, _key('record_failed'), job.error
            if job is not self._current:
                return False, _key('idle'), 'the recording ended'
            return self._rec is not None, self._message(self.phase, self._clock())[0], ''

    def _create(self, job):
        rec = record_mod.Recording(self.folder, backlog_s=self._backlog_s, clock=self._clock)
        rec._writer.failed = job.wake
        return rec, rec._writer

    def _seal(self, mark, problem=''):
        """Off, Stop, failure and teardown have the same cut. No file operation or launch here."""
        self._initial = False
        self._check_open()
        job, self._current = self._current, None
        if job is None:
            return
        rec = job.value
        if rec is None:
            job.until = min(job.until, mark + self._store_s)
            job.cancel('the recording was cancelled while opening; any late file is kept')
            self._open_errors.append(job.error)
            self._pinned = (_key('record_failed'), job.error)
            return
        job.at = datetime.now()
        job.deadline = mark + self._store_s
        job.fps = self._rate()
        if self._ingress is not None:
            # Seal the evidence at the same boundary as input, before any worker
            # can decide a result. An eviction during a later interval is too late.
            decision = loss.assess(self._ingress.seal())
            if decision.verdict == 'incomplete':
                rec.loss = rec.loss or '; '.join(decision.causes)
            elif decision.verdict == 'unknown':
                rec.uncertainty = '; '.join(decision.causes)
        job.problem = self._boundary_problem() or problem or rec.problem or rec._writer.cause
        self.record_file = str(rec.path)
        rec.end_input()
        job.wake.set()

    def preview_feed(self, token):
        """The JPEG stream for one viewer when `token` is this session's, else None."""
        if not isinstance(token, str) or self._preview is None or self.hub.closed:
            return None
        if not secrets.compare_digest(token.encode('utf-8'), self.token.encode('utf-8')):
            return None
        return self.hub.stream()

    # -- the thread ---------------------------------------------------------------------------------------
    def _run(self):
        try:
            if self._stop.is_set():
                return
            self._prepare()
            while not self._stop.is_set():
                if not self.source.ready():
                    self._set('waiting_link')
                    self._stop.wait(self._link_poll_s)
                    continue
                try:
                    open_source(self.source, self._fail_open)
                except Exception as error:
                    self._fail_open(error)
                    self.source.close()  # any secondary failure reaches the outer handler
                    return
                self._set('waiting_picture')
                try:
                    self._pump()
                except OSError as error:
                    if getattr(error, 'key', None):        # the source ended the session (gui/recv/screencast.py)
                        self._fail(rawwriter.describe(error), error.key)
                        return
                    if self._ingress is not None:
                        self._ingress.broke('link')
                    self._stalled = True       # the link ended (cable out): wait for it again
                except Exception as error:
                    self._fail_error(error)  # latch before a blocked or throwing close
                    raise
                finally:
                    self.source.close()
        except Exception as error:  # noqa: BLE001 - the window shows the reason, never a trace
            self._fail_error(error)
        finally:
            self._finish()

    def _fail_open(self, error):
        """Opening is fatal even for a keyless OSError. Publish before any cleanup."""
        if isinstance(error, OSError) and not getattr(error, 'key', None):
            self._fail('could not open the goggles link: ' + rawwriter.describe(error))
        else:
            self._fail_error(error)

    def _prepare(self):
        if self.ffmpeg:
            try:
                self._preview = self._make_preview(self.ffmpeg, self.hub)
            except (OSError, ValueError) as error:
                self.preview_problem = 'the preview could not start: %s' % error
        if self._preview is not None:
            self._feed = _PreviewFeed(self._preview)
            if self._make_playback is not None and getattr(self.source, 'name', '') == 'adb':
                try:
                    self._playback = self._make_playback(self.source, self.ffmpeg, self.hub)
                    self._playback.start()
                except (OSError, ValueError):
                    self._playback = None
        self.set_record(True, initial=True)

    def _pump(self):
        while not self._stop.is_set():
            unit = self.source.read()
            now = self._clock()
            if unit is None:
                if self.phase == 'live' and self._last_unit is not None and now - self._last_unit >= self._stall_s:
                    if self._ingress is not None:
                        self._ingress.broke('stall')
                    self.source.restart()
                    with self._lock:
                        self._stalled = True
                        self._set('waiting_picture')
                continue
            self._on_unit(unit, now)

    def _on_unit(self, unit, now):
        pics = h264.pictures(unit)
        with self._lock:
            self.units += 1
            self.pictures += pics
            self._arrival.observe(pics, now)
            if self._last_unit is not None and now - self._last_unit < self._stall_s:
                self.seconds += now - self._last_unit
            self._last_unit = now
            self._window.append((now, len(unit), pics))
            while self._window and now - self._window[0][0] > WINDOW_S:
                self._window.popleft()
            if unit.find(b'\x00\x00\x01') >= 0 and h264.has_sps(unit):
                size = h264.unit_size(unit)
                if size:
                    self.width, self.height = size
            self._stalled = False
            if self.phase not in ('stopping', 'error'):
                self.phase = 'live'
            account = self._ingress.take() if self._ingress is not None else None
            rec = self._rec if self._ingress is None or account is not None else None
            if rec is not None:
                try:
                    if account is not None and account.unit_pts is not None:
                        rec.write(unit, now, pts=account.unit_pts)
                    else:
                        rec.write(unit, now)
                    if account is not None:
                        account.observe(unit, now)
                        account.place('admitted' if rec.started else 'before_start', pictures=pics)
                except Exception as error:
                    self._seal(now, problem=rec.problem or 'writing the file failed: ' + rawwriter.describe(error))
        feed = self._feed
        if feed is not None:
            feed.write(unit)
            if feed.problem and not self.preview_problem:
                self.preview_problem = feed.problem

    def _finish(self):
        try:
            with self._lock:
                self._stop.set()
                self._seal(self._clock())
                jobs = list(self._jobs)
            for service, method in ((self._feed, 'close'), (self._playback, 'stop'),
                                    (self._preview, 'close'), (self.hub, 'close')):
                if service is not None:
                    try:
                        getattr(service, method)()
                    except Exception as error:
                        self._fail(rawwriter.describe(error))
            self._feed = None
            for job in jobs:
                until = job.until if job.value is None else job.deadline + record_mod.REMUX_TIMEOUT_S
                if not job.done.wait(max(0, until - self._clock())):
                    self._fail('a recording has unfinished work')
                elif job.value is not None and not job.reported:
                    self._fail('a recording ended without a result')
            with self._lock:
                if self.phase != 'error':
                    self.phase = 'idle'
        finally:
            self.release()

    def _finish_interval(self, job):
        job.wake.wait()
        with self._lock:
            if self._current is job:   # a write failed with no further input
                self._seal(self._clock(), job.value._writer.cause)
        return self._recording_result(job.value, job.fps, job.problem, job.deadline)

    @staticmethod
    def _failed_path(rec, detail):
        # Check the original identity off the session lock. A failed or still
        # closing writer need not have reached its final size yet.
        try:
            record_mod._check(rec.path, rec._writer.identity)
        except Exception:
            return '', detail + '; raw file identity unconfirmed'
        return str(rec.path), detail

    def _complete(self, job):
        """A worker may fail on either side of the seal or the report."""
        path = None
        detail = ''
        try:
            outcome = self._finish_interval(job)
            if outcome is None:
                raise RuntimeError('the recording ended without a result')
            result, path, detail = outcome
            if result == 'failed' and path:
                path, detail = self._failed_path(job.value, detail)
            self._report(job, result, path, detail)
            if not job.reported:
                raise RuntimeError('the recording ended without a result')
        except BaseException as error:
            cause = 'finishing the recording failed: ' + rawwriter.describe(error)
            path, cause = self._failed_path(job.value, cause)
            with self._lock:
                if self._current is job:
                    self._seal(self._clock(), cause)
                if job.reported:
                    self._pinned = (_key('record_failed'), cause)
                else:
                    first = detail or job.problem
                    self._commit(job, 'failed', path, first + '; ' + cause if first and first != cause else cause)
        finally:
            # Report a full queue immediately. The worker still owns the raw
            # drain until close or the original cut deadline. Otherwise an
            # exiting helper can leave accepted bytes in a daemon thread.
            if job.problem:
                job.value._writer.wait_done(job.deadline)

    def _recording_result(self, rec, fps, problem, deadline):
        """The outcome of one ended recording: with a problem the raw is kept and never converted or deleted;
        else the store gets the recording's one deadline (set once at its end), and only a sound raw
        is remuxed to .mp4. Reported with its own result word, cause and path."""
        if problem:
            if not rec.pictures:
                problem += '; no pictures were recorded'
            store_fault = rec.problem or rec._writer.cause
            if store_fault and store_fault not in problem:
                problem += '; ' + store_fault
            rec.problem = rec.problem or problem
            if not store_fault:
                stored = rec.wait_stored(deadline)
                if stored == 'timeout':
                    problem += ('; the disk had not stored and closed the file within the %g s limit'
                                % self._store_s)
                elif stored != 'ok' and stored not in problem:
                    problem += '; %s' % stored      # the store's own first error, beside the first cause
            return 'failed', str(rec.path), problem
        stored = rec.wait_stored(deadline)
        if stored != 'ok':
            if stored == 'timeout':
                rec.problem = ('the disk did not store and close the file within the %g s limit after the stop'
                               % self._store_s)
            else:
                rec.problem = rec.problem or stored
            return 'failed', str(rec.path), rec.problem
        try:
            if self._require_mp4:
                result, path, detail = rec.finish(self.ffmpeg, fps, require_mp4=True)
            else:
                result, path, detail = rec.finish(self.ffmpeg, fps)
        except Exception as error:  # noqa: BLE001 - e.g. checking the fresh MP4 faulted half way: never 'saved',
            result = 'failed'       # nothing verified; whatever exists (the raw, the unchecked MP4) is kept
            path, detail = str(rec.path), 'checking the result failed: %s' % error
        if getattr(rec, 'timing', ''):
            detail = (detail + ' ' + rec.timing).strip()
        if result == 'saved' and getattr(rec, 'loss', ''):
            result = 'incomplete'   # the MP4 package's finish names the file ".incomplete"; reported either way
        return result, path, detail

    def _report(self, job, result, path, detail):
        with self._lock:
            self._commit(job, result, path, detail)

    def _commit(self, job, result, path, detail):
        if job.reported:
            return
        if result == 'failed':
            # Include cleanup failures already known at publication. Later ones
            # stay on the session and never rewrite a delivered recording.
            if job is self._fatal_job and self._error.startswith(job.problem):
                detail += self._error[len(job.problem):]
            ended = 'the recording ended at %s' % job.at.strftime('%Y-%m-%d %H:%M:%S')
            detail = '%s (%s)' % (detail, ended) if detail else ended
        if result == 'empty':
            if job is self._latest:
                self.record_file = path
        else:
            if result == 'saved':
                if job is self._latest:
                    self._notice = (_key('saved'), detail, self._clock())
            else:
                # Only the checked, published movie earns this wording. Keep the
                # result key and the original reason, including in helper history.
                if result == 'unknown' and path and path == getattr(job.value, 'playable_path', None):
                    detail = 'MP4 saved and playback verified. Recording completeness is unknown. ' + detail
                said = (detail + ' File: ' + path).strip() if path else detail
                key = {'incomplete': 'record_incomplete', 'unknown': 'record_unknown'}.get(result, 'record_failed')
                # An open failure has no history row. A later uncertain recording
                # must not erase the only visible explanation of that failure.
                if not self._pinned or self._pinned[0] != _key('record_failed') or key == 'record_failed':
                    self._pinned = (_key(key), said)
            if self._current is None and job is self._latest:
                self.record_file = path
            self._recordings.append({'result': result, 'file': path, 'detail': detail})
        job.reported = True

    # -- state --------------------------------------------------------------------------------------------
    def _set(self, phase):
        with self._lock:
            if self.phase not in ('stopping', 'error') or phase == 'error':
                self.phase = phase

    def _fail(self, why, key=None):
        """The FIRST cause is the one this session reports: an error met on the way out -- the source's
        close() raising in the pump's `finally` after the fatal read that already ended the session --
        reaches this too, and stays visible as a secondary cause instead of replacing the first one."""
        with self._lock:
            if not self._error:
                self._error = why
                self._error_key = _key(key) if key else ''
            elif why and why not in self._error:
                self._error += '; then: %s' % why
            self.phase = 'error'
            # Cleanup may never return. End input under the same lock as the
            # first fatal notification, before close or an operator can race it.
            if self._current is not None:
                self._fatal_job = self._current
                self._seal(self._clock())

    def _fail_error(self, error):
        """Latch one caught exception as the reason (_fail above keeps the first). Both of _run's handlers go
        through this so an error latched early -- the fatal read, before the pump's teardown -- and the same
        error reaching the outer handler again dedupe to the one cause."""
        if getattr(error, 'key', None):
            self._fail(rawwriter.describe(error), error.key)
        else:
            self._fail('%s: %s' % (type(error).__name__, rawwriter.describe(error)))

    def _boundary_problem(self):
        """Under self._lock: the session's own fatal failure as the problem of a Record interval still open at
        ANY of its boundaries (Record off, Stop, the source ending) -- a source that ends fatally on its own
        while the recording runs must not seal its open interval as a plain Saved; its first cause becomes the
        interval's, the raw is kept and never converted. The Screen Cast DONE that ends the stream while the
        recording is active is such a fatal end ("the source ends by itself mid-recording"), not a clean
        finish; a failure that lands after the interval was sealed finds no open recording and changes
        nothing. '' while the session did not fail."""
        if self.phase != 'error':
            return ''
        return self._error or 'the source failed'

    def _rate(self):
        return self._arrival.rate()

    def _message(self, phase, now, hint=None):
        if phase == 'error':
            return self._error_key or _key('error'), self._error
        if self._pinned is not None:    # a recording's failure/refusal/incomplete stays visible
            return self._pinned
        notice = self._notice
        if notice and (phase in ('idle', 'stopping') or now - notice[2] <= NOTICE_S):
            return notice[0], notice[1]
        if phase in ('idle', 'stopping'):
            return _key('idle'), ''
        if phase == 'waiting_link':
            wait = getattr(self.source, 'wait_key', '')
            if wait:                    # the source knows why it waits (gui/recv/screencast.py: no goggles found)
                return _key(wait), ''
            net = self._net()
            # #437: the source's own user-facing reason for waiting (macOS RNDIS over libusb: two matching devices
            # refused as ambiguous, a malformed or stale SHRAMKO_USB_PORT choice; usb_notice, gui/recv/source.py)
            # reaches the window as the message's detail. Ordinary open diagnostics stay on the wire only
            # (usb_problem), so an absent device -- and every source without a notice (Windows, Linux, adb,
            # screencast) -- keeps the empty detail it had on the base.
            detail = str(getattr(self.source, 'usb_notice', '') or '')
            if net in ('several', 'needs_setup'):
                return _key(net), detail
            return _key('no_adapter'), detail
        if phase in ('preparing', 'waiting_picture'):
            if hint:
                return hint
            if self._stalled:           # a source that knows why the picture stops names it (AdbLiveSource)
                return _key(getattr(self.source, 'stopped_key', '') or 'picture_stopped'), ''
            return _key('waiting_picture'), ''
        if not self.ffmpeg:
            return _key('no_ffmpeg'), ''
        return _key('live'), self.preview_problem

    def _stats(self, now):
        fps = mbps = None
        recent = [w for w in self._window if now - w[0] <= WINDOW_S]
        if self.phase == 'live' and len(recent) >= 2:
            span = recent[-1][0] - recent[0][0]
            if span >= 0.5:
                fps = round(sum(w[2] for w in recent[1:]) / span, 2)
                mbps = round(sum(w[1] for w in recent[1:]) * 8 / span / 1e6, 2)
        return {'width': self.width, 'height': self.height, 'fps': fps, 'mbps': mbps,
                'pictures': self.pictures, 'dropped': int(getattr(self.source, 'dropped', 0) or 0),
                'seconds': round(self.seconds, 1)}

    def snapshot(self):
        """The state of this session in the shape of ReceiveApi.state() (without net and can_start)."""
        # A source may post a once-only diagnostic. Never launch a logger under the session lock.
        hint = None
        if self.phase in ('preparing', 'waiting_picture') and self._pinned is None:
            waiting = getattr(self.source, 'waiting_status', None) or getattr(self.source, 'waiting_key', None)
            key = waiting() if callable(waiting) else ''
            if key:
                detail = getattr(self.source, 'waiting_detail', None)
                hint = _key(key), (str(detail() or '') if callable(detail) else '')
        with self._lock:
            self._check_open()
            now = self._clock()
            phase = self.phase
            message, detail = self._message(phase, now, hint)
            if self._open_errors:
                prior = self._open_errors
                if detail == prior[-1]:
                    prior = prior[:-1]
                detail = '\n'.join([*prior, detail])
            words = {}
            pb = self._playback.view() if self._playback is not None and phase in RUNNING_PHASES else None
            if pb is not None:          # Album playback on the goggles (gui/recv/playback.py): its file, its words
                if pb['message'] and self._pinned is None:
                    message, detail, words = pb['message'], pb['detail'], dict(pb['vars'])
                elif pb['detail'] and self._pinned is None:
                    detail = pb['detail']
                if pb['active'] and phase in ('waiting_picture', 'live'):
                    phase = 'live'
            show = (self._preview is not None and not self.preview_problem and phase in ('waiting_picture', 'live'))
            return {'phase': phase, 'message': message, 'detail': detail or '', 'vars': words,
                    'preview_url': '%s?k=%s' % (PREVIEW_PATH, self.token) if show else '',
                    'recording': self._rec is not None, 'folder': self.folder,
                    'record_file': str(self._rec.path) if self._rec else self.record_file,
                    'recordings': [dict(r) for r in self._recordings],      # every outcome of this run
                    'stats': self._stats(now)}
