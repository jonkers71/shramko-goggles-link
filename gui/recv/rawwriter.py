"""The writer of one raw .h264 recording: one thread per file, fed through a memory queue.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

Why this exists: the receiving thread must never wait for the
disk, so offer() only appends to memory and every write/flush/close of the file happens on the writer's own
thread. Offers check queued and in-flight data by age and bytes. Once a bound fires, the writer drains
accepted data in order. On a write fault the file keeps its prefix and no later batch crosses the gap.
A close is still attempted. After completion, accepted minus written counts bytes for which the file
did not acknowledge a write. Neither count guarantees durability.

Every writer whose recording already ended (a stop or a failure) while it is still writing out is counted
process-wide in ended_writers(). Admission also counts pending starts and live jobs through conversion.
"""
import hashlib
import os
import stat
import threading
import time
from collections import deque

#: provisional -- the one approved per-wait value: unwritten
#: video may wait this long before its recording is failed (the backlog limit and the stop store limit).
#: Set once per wait, never renewed by progress.
WAIT_LIMIT_S = 5.0

#: Count starts and finishers across sessions, including raw writers still closing after failure.
STUCK_WRITERS_MAX = 3

#: provisional: the memory backstop of the unwritten backlog -- far above what WAIT_LIMIT_S
#: of the real stream could ever be (about 6 MB/s from the goggles, so about 30 MB per limit), so a healthy disk
#: never reaches it and a burst's arrival size alone never fires it; it ends only a pathological flood over
#: a disk that takes nothing (the backlog is bounded in bytes as well as in time).
QUEUE_BYTES_MAX = 256 * 1024 * 1024

_ENDED = set()
_ENDED_LOCK = threading.Lock()


def ended_writers():
    """Writers of this process whose recording already ended (stopped or failed) while they are still writing
    out or closing their file: they hold a slow or stuck disk and keep unwritten data in memory."""
    with _ENDED_LOCK:
        return len(_ENDED)


def describe(error):
    """Even a broken exception formatter must not turn a storage error into success."""
    try:
        return str(error) or type(error).__name__
    except Exception:
        return type(error).__name__


def launch(name, target, *args, publish=None):
    """A start that raises even after spawning must leave the target unclaimed."""
    ready = threading.Event()
    committed = False

    def run():
        ready.wait()
        if committed:
            target(*args)

    thread = threading.Thread(target=run, name=name, daemon=True)
    try:
        thread.start()
        if publish is not None:
            publish(thread)
        committed = True
    finally:
        ready.set()
        if not committed and thread.ident is not None:
            thread.join()
    return thread


# One reservation per file, including a create that is still blocked after cancellation.
# Count a writer awaiting close and its own finisher only once.
_OPERATIONS = set()


class FileJob:
    """A single cancellable open. Its worker can also finish the recording after Off.

    The owner lock orders attachment against cancellation. No file work under that
    lock. A late answer can only close its own file, never attach it or remove a name.
    """

    def __init__(self, lock, clock=time.monotonic):
        self.lock = lock
        self.clock = clock
        self.until = clock() + WAIT_LIMIT_S
        self.ready = threading.Event()
        self.done = threading.Event()
        self.value = None
        self.error = ''
        self.refused = False

    def reserve(self):
        with _ENDED_LOCK:
            count = len(_OPERATIONS | {w.owner for w in _ENDED})
            if count >= STUCK_WRITERS_MAX:
                self.refused = True
                self.cancel('the disk has not finished %d earlier recordings; wait for them and try again' % count)
                return False
            _OPERATIONS.add(self)
            return True

    def _release(self):
        with _ENDED_LOCK:
            _OPERATIONS.discard(self)
        self.done.set()

    def cancel(self, detail):
        # Called under the owner lock, or before the job is shared.
        if not self.ready.is_set():
            self.error = detail
            self.ready.set()

    def expire(self):
        if self.clock() >= self.until:
            self._timeout()

    def _timeout(self):
        self.cancel('the disk did not create the recording within the %g s limit; any late file is kept'
                    % WAIT_LIMIT_S)

    def wait(self):
        self.ready.wait(max(0, self.until - self.clock()))
        with self.lock:
            if not self.ready.is_set():
                self._timeout()
            return self.value

    def start(self, make, finish=None):
        try:
            launch('recv-finish', self._work, make, finish)
        except BaseException as error:
            with self.lock:
                self.cancel(describe(error))
            self._release()
            if not isinstance(error, Exception):
                raise

    def attach(self, product):
        """Publish under the owner lock, never after cancellation."""
        self.value = product

    def _work(self, make, finish):
        try:
            if self.ready.is_set():
                return
            try:
                value = make()
            except BaseException as error:
                with self.lock:
                    self.expire()
                    self.cancel(describe(error))
                return
            # make returns the recording and its sole writer (the same object for raw-only).
            product, writer = value
            writer.owner = self
            with self.lock:
                self.expire()
                late = self.ready.is_set()
                if not late:
                    try:
                        self.attach(product)
                    except BaseException as error:
                        late = True
                        self.cancel(describe(error))
                    else:
                        self.ready.set()
            if late:
                writer.end()
                writer.wait_done()  # keep ownership even after the caller timed out
            elif finish is not None:
                finish(self)
        finally:
            self._release()


class RawWriter:
    """The thread that writes one file exactly once, in offer order.

    offer(data, at) -> the problem ('' while sound). It never waits for the disk. After a non-empty answer
    (the backlog limit fired, or a write/close error was already seen) the recording ends and nothing more is
    accepted. end() closes the input; the thread then writes out everything accepted, flushes and closes the
    file, and answers through wait_done().
    """

    def __init__(self, file, backlog_s=WAIT_LIMIT_S, clock=time.monotonic):
        self._file = file
        self.identity = None
        self.digest = hashlib.sha256()
        self._backlog_s = backlog_s
        self._clock = clock
        self._items = deque()                       # (bytes to write, offered-at) -- the only order there is
        self._queued_bytes = 0                      # the memory the backlog holds right now
        self._writing_bytes = 0
        self._writing_at = None
        self._cond = threading.Condition()
        self._ended = False
        self.problem = ''                           # the backlog limit fired (no disk error yet: it is behind)
        self.cause = ''                             # the first write or close error seen (the one reported)
        self.accepted = 0
        self.written = 0                            # bytes handed to the file so far (diagnostics)
        self._done = threading.Event()
        self.owner = self
        self.failed = None
        self._thread = launch('recv-rawwrite', self._work)

    @classmethod
    def create(cls, path, backlog_s, clock):
        """Start the idle writer before creating a recording. Only the caller opens the file."""
        try:
            writer = cls(None, backlog_s, clock)
        except Exception as error:
            raise OSError('could not start the recording writer: %s' % describe(error)) from error
        # No offer or end can reach the worker before we return. A start failure
        # therefore leaves no empty file to remove by a possibly reused name.
        try:
            # A process crash must not discard bytes already counted as written.
            # The queue batches writes. No second buffer between us and the OS.
            writer._file = path.open('xb', buffering=0)
            info = os.fstat(writer._file.fileno())
            writer.identity = info.st_dev, info.st_ino
        except BaseException:
            writer._cancel_open()
            raise
        return writer

    def check_file(self, path):
        """Match the exclusive open and size after close, without re-reading a long clip."""
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
                or (info.st_dev, info.st_ino) != self.identity or info.st_size != self.written):
            raise OSError('the recorded file changed: %s' % path)

    def _cancel_open(self):
        # The worker closes any file acquired before a failed descriptor check.
        with self._cond:
            self._ended = True
            self._cond.notify_all()
        self._thread.join()

    def offer(self, data, at):
        """Queue `data` (offered at the monotonic-ish time `at`) for writing, memory only. -> '' or the problem
        this recording ends with. The unit is queued before the problem answer: accepted data is never dropped
        just to make the bound look smaller."""
        data = bytes(data)
        with self._cond:
            if self.cause or self.problem or self._ended:
                return self.cause or self.problem or 'the recording already ended'
            if data:
                self._items.append((data, at))
                self._queued_bytes += len(data)
                self.accepted += len(data)
                self._cond.notify_all()
            oldest = self._writing_at
            if self._items and (oldest is None or self._items[0][1] < oldest):
                oldest = self._items[0][1]
            if oldest is not None and at - oldest >= self._backlog_s:
                self.problem = ('storing the recording fell behind: the disk has not taken the unwritten video for '
                                'at least %g s' % self._backlog_s)
            elif self._queued_bytes + self._writing_bytes >= QUEUE_BYTES_MAX:
                self.problem = ('storing the recording fell behind: more than %d MB of unwritten video are '
                                'waiting for the disk' % (QUEUE_BYTES_MAX // (1024 * 1024)))
            return self.problem

    def end(self):
        """No more input: everything accepted is written out, then the file is flushed and closed."""
        with self._cond:
            if self._ended:
                return
            with _ENDED_LOCK:
                _ENDED.add(self)    # until the close below has really happened. Inside the condition
                                    # lock, before the notify: the writer thread can run its discard only
                                    # after it, so no stale entry can be left behind to refuse a Record
            self._ended = True
            self._cond.notify_all()

    def wait_done(self, deadline=None):
        """(ok, cause): ok True -- everything accepted is stored and the file is closed; ok False -- the first
        store error stopped it (cause names it); ok None -- not done by `deadline` (a time of this writer's
        clock): the caller fails the recording at its stop limit while this thread writes on alone.
        Waits for ever with deadline None (used only where a wait cannot stall the receiving thread)."""
        if deadline is None:
            self._done.wait()
        else:
            # A timed event wait can expire before the monotonic deadline on Windows.
            while not self._done.is_set():
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                self._done.wait(remaining)
        if not self._done.is_set():
            return None, ''
        return not self.cause, self.cause

    # -- the writer thread ----------------------------------------------------------------------------------
    def _work(self):
        try:
            self._drain()
            if self.accepted != self.written:
                raise OSError('the file did not take all accepted bytes')
        except BaseException as error:
            self._first('writing the file failed: ' + describe(error))
        finally:
            try:
                if self._file is not None:
                    self._file.close()
            except BaseException as error:
                self._first('closing the file failed: ' + describe(error))
            finally:
                with self._cond:
                    self._writing_at = None
                    self._writing_bytes = 0
                    self._items.clear()
                    self._queued_bytes = 0
                    self._ended = True
                    with _ENDED_LOCK:
                        _ENDED.discard(self)
                    self._done.set()

    def _drain(self):
        while True:
            with self._cond:
                while not self._items and not self._ended:
                    self._cond.wait()
                if not self._items:
                    return
                self._writing_bytes = self._queued_bytes
                self._writing_at = self._items[0][1]
                parts, self._items = self._items, deque()
                self._queued_bytes = 0
            data = parts[0][0] if len(parts) == 1 else b''.join(d for d, _ in parts)
            count = self._file.write(data)
            with self._cond:
                self._writing_at = None
                self._writing_bytes = 0
            if type(count) is not int or not 0 <= count <= len(data):
                raise OSError('invalid write count')
            self.written += count
            if count != len(data):
                raise OSError('short write (%d of %d bytes)' % (count, len(data)))
            self.digest.update(data)
            del data, parts

    def _first(self, cause):
        with self._cond:
            if not self.cause:
                self.cause = cause
        # Wake this file's owner even if no more video arrives or close now blocks.
        if self.failed is not None:
            self.failed.set()
