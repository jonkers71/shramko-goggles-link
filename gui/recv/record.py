"""Recording by copy: the received H.264 goes to a raw .h264 file as it arrives (a crash loses nothing written),
and on stop it is put into an .mp4 without re-encoding (`ffmpeg -r <measured fps> -i x.h264 -c copy x.mp4`).
Keep the .h264. Publish an MP4 only after checking the media duration, picture count and ordered sample content.

A stream that joined DJI's running encoder has no IDR (measured 18.12.2026, Goggles 3, service mode): the first
written unit then gets one standard recovery point SEI after its SPS/PPS (h264.with_recovery_point), so ffmpeg keeps
the pictures from there; streams with an IDR are written byte for byte.

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import hashlib
import math
import os
import secrets
import stat
import sys
import subprocess
import threading
import time
from array import array
from datetime import datetime
from pathlib import Path

from gui.recv import h264, mp4clock, sourceclock
from gui.recv import rawwriter

#: With no video unit for this long the time is not counted into the picture rate.
GAP_SECONDS = 3.0

#: The longest a remux may take before it is given up (the .h264 stays).
REMUX_TIMEOUT_S = 900


def default_folder():
    """The user's Videos folder (the Windows known folder, also when moved) / Shramko Goggles Link."""
    videos = None
    if os.name == 'nt':
        try:
            import ctypes
            import uuid
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD),
                            ('Data4', ctypes.c_ubyte * 8)]
            raw = uuid.UUID('{18989B1D-99B5-455B-841C-AB7C74E4DDFC}').bytes_le      # FOLDERID_Videos
            guid = GUID.from_buffer_copy(raw)
            out = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0:
                videos = out.value
            ctypes.windll.ole32.CoTaskMemFree(out)
        except Exception:  # noqa: BLE001 - the fallback below
            videos = None
    if not videos:
        videos = os.path.join(os.path.expanduser('~'), 'Videos')
    return os.path.join(videos, 'Shramko Goggles Link')


def new_path(folder, now=None):
    """A new goggles-YYYYMMDD-HHMMSS.h264 in `folder` whose .h264 and .mp4 names are both free."""
    stamp = (now or datetime.now()).strftime('%Y%m%d-%H%M%S')
    folder = Path(folder)
    for n in range(1, 1000):
        stem = 'goggles-%s' % stamp if n == 1 else 'goggles-%s-%d' % (stamp, n)
        if not any(os.path.lexists(folder / (stem + mark + ext))
                   for mark in ('', '.unknown', '.incomplete') for ext in ('.h264', '.mp4')):
            return folder / (stem + '.h264')
    raise OSError('no free file name in %s' % folder)


#: The MP4 must be at least this share of the .h264's size, else the remux counts as failed (the .h264 stays).
MIN_MP4_SHARE = 0.5


def remux_command(ffmpeg, source, target, fps):
    """ffmpeg [-r fps] -i x.h264 -c copy -copyinkf x.mp4 (never over an existing file). -copyinkf keeps the pictures
    before the first keyframe too (a second safety next to the recovery point SEI)."""
    rate = ['-r', '%.3f' % fps] if fps else []
    return [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-n',
            *rate, '-f', 'h264', '-i', str(source), '-map', '0:v:0', '-c', 'copy', '-copyinkf',
            *(['-f', 'mp4'] if target == 'fd:' else []), str(target)]


def _identity(info):
    if not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1:
        raise OSError('cannot establish a private regular file')
    return info.st_dev, info.st_ino


def _check(path, expected):
    info = path.lstat()
    if _identity(info) != expected:
        raise OSError('file replaced: %s' % path)
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _readback(path, expected, check):
    """A path and an open file must both identify the original. Stream even long recordings."""
    stamp = _check(path, expected)
    digest = hashlib.sha256()
    with path.open('rb') as file:
        info = os.fstat(file.fileno())
        if _identity(info) != expected:
            raise OSError('file changed before reading: %s' % path)
        while True:
            check()
            block = file.read(1 << 20)
            if not block:
                break
            digest.update(block)
        if file.tell() != info.st_size:
            raise OSError('file size changed: %s' % path)
    if _check(path, expected) != stamp:
        raise OSError('file changed during readback: %s' % path)
    return info.st_size, digest.digest()


def _publish(stage, target):
    """Atomic no-replace move within the recording folder, even on volumes without hard links."""
    if os.name == 'nt':
        os.rename(stage, target)  # Windows rename never replaces an existing path
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(stage), os.fsencode(target)
    if sys.platform == 'darwin':
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError('exclusive rename is unavailable on this platform')
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def _packet_digest(stream, check):
    """Expected MP4 payloads. Replace each Annex B delimiter by a four-byte AVC length.
    Keep at most one unfinished NAL across reads, including a split start code.
    """
    digest = hashlib.sha256()
    pending = b''
    while True:
        check()
        block = stream.read(1 << 20)
        data = pending + block
        cut = data.rfind(b'\x00\x00\x01') if block else len(data)
        if cut < 0:
            cut = 0
        elif block and cut and not data[cut - 1]:
            cut -= 1
        pending = data[cut:]
        if len(pending) > 16 << 20:
            raise ValueError('oversized H.264 unit')
        for nal in h264.nal_units(data[:cut]):
            digest.update(len(nal).to_bytes(4, 'big'))
            digest.update(nal)
        if not block:
            return digest.hexdigest()


def _require_ok(done):
    if done.returncode or done.stderr:
        reason = (done.stderr or b'')[:512].decode('utf-8', 'replace').strip()
        raise OSError('ffmpeg exit %d: %s' % (done.returncode, reason))


class PictureRate:
    """Nominal arrival rate. Count only picture intervals whose elapsed time is included."""
    def __init__(self, gap):
        self.gap = gap
        self.last = None
        self.elapsed = 0.0
        self.intervals = 0

    def observe(self, pictures, now):
        if not pictures:
            return
        if self.last is not None and 0 <= now - self.last < self.gap:
            self.elapsed += now - self.last
            self.intervals += pictures
        self.last = now

    def rate(self):
        if self.elapsed >= 0.5:
            return self.intervals / self.elapsed
        return None


def _valid_rate(value):
    return (type(value) in (float, int) and math.isfinite(value)
            and value > 0 and float('%.3f' % value) > 0)


class Recording:
    """One recording. Writing starts at the first unit with an SPS, keeping the received bytes from that unit."""

    def __init__(self, folder, now=None, backlog_s=None, clock=time.monotonic):
        Path(folder).mkdir(parents=True, exist_ok=True)
        self.path = new_path(folder, now)
        self.bytes = self.units = self.pictures = 0
        self._arrival = PictureRate(GAP_SECONDS)
        self._pts = array('Q')
        self._reordered = False
        self.timing = ''
        self.started = False
        self._first_slice = None
        self._header = h264.RecordingHeader()
        self.playable_path = None  # presentation only, after full decode and final publication checks
        self.recovery_point = False     # the first unit had no IDR: a recovery point SEI was put in
        self.problem = ''               # '' while the raw file is sound; a plain cause once it is not
        self.loss = ''                  # '' unless pictures are known to be missing
        self.uncertainty = ''
        self._conversion_lock = threading.Lock()
        self._child = None
        self.reaped = threading.Event()
        self.reaped.set()
        self._cancelled = self._decided = False
        self._writer = rawwriter.RawWriter.create(
            self.path, rawwriter.WAIT_LIMIT_S if backlog_s is None else backlog_s, clock)

    def write(self, unit, now, *, pts=None):
        """Accept one unit: queued for the writer thread, never a wait for the disk. OSError when this
        recording cannot go on -- the backlog limit (the disk keeps falling behind) or a store error the
        writer already met; self.problem names it and the unit is still queued to be written: nothing
        accepted is dropped just to make the bound look smaller."""
        if not self.started:
            for nal in h264.nal_units(unit):
                if nal[0] & 31 == h264.NAL_SPS:
                    break
                if nal[0] & 31 in (h264.NAL_IDR, h264.NAL_SLICE):
                    self.loss = self.loss or 'video arrived before the first SPS'
            else:
                return
            self.started = True
            marked = h264.with_recovery_point(unit)
            self.recovery_point = marked is not unit
            unit = marked
        self._header.observe(unit)
        if self._first_slice is None:
            self._first_slice = next((n[0] & 31 for n in h264.nal_units(unit)
                                      if n[0] & 31 in (h264.NAL_SLICE, h264.NAL_IDR)), None)
        problem = self._writer.offer(unit, now)
        self.bytes += len(unit)
        self.units += 1
        pics = h264.pictures(unit)
        self.pictures += pics
        self._arrival.observe(pics, now)
        # Only Screen Cast supplies microsecond timestamps (one FRAM per picture).
        # Never associate a stale timestamp with a later or missing picture.
        if pics and self._pts is not None:
            if (pics != 1 or type(pts) is not int or not 0 <= pts < 2**64
                    or (self._pts and pts <= self._pts[-1])):
                self._pts = None
            else:
                self._pts.append(pts)
                self._reordered |= h264.has_b_slice(unit)
        if problem:
            self.problem = self.problem or problem
            raise OSError(problem)              # the caller ends this recording; the cause is in self.problem

    def rate(self):
        """Pictures a second while video arrived, or None when too short to tell."""
        return self._arrival.rate()

    def _timing(self, fallback):
        if self._pts is not None and len(self._pts) == self.pictures >= 2:
            if self._reordered:
                raise ValueError('cannot verify source timestamps with reordered pictures')
            self.timing = 'Timing from source timestamps (last duration repeats the preceding interval).'
            # Initial copy only. The final clock is written and compared to every source timestamp.
            return (len(self._pts) - 1) * 1_000_000 / (self._pts[-1] - self._pts[0]), self._pts
        for origin, rate in (('recording', self.rate()), ('session', fallback)):
            if _valid_rate(rate):
                self.timing = 'Measured %s rate: %.3f fps (nominal).' % (origin, rate)
                return rate, None
        raise ValueError('No known recording frame rate')

    def close(self):
        """End the input and wait until everything accepted is written and the file is closed (the writer
        thread's own pace; called by finish() and by tests -- never from the receiving thread)."""
        self._writer.end()
        self._writer.wait_done()

    def end_input(self):
        """The producer's side: no more units. The writer drains what was accepted, then flushes and closes the
        file at its own pace (this never waits for the disk). Idempotent."""
        self._writer.end()

    def wait_stored(self, deadline):
        """Bounded wait for the accepted data to be stored and the file closed, until `deadline` (a time of
        this recording's clock, set once by the caller and never renewed by progress).
        -> 'ok' when stored and closed, 'timeout' at the deadline, else the first store error's cause."""
        ok, cause = self._writer.wait_done(deadline)
        if ok is None:
            return 'timeout'
        if not ok:
            return cause
        return 'ok'

    def cancel_conversion(self):
        """Cancel only our process. A completed decision wins over a later timeout."""
        with self._conversion_lock:
            if self._decided:
                return None
            self._cancelled = True
            child = self._child
        if child is not None:
            child.kill()

    def _decide(self):
        with self._conversion_lock:
            self._decided = not self._cancelled
            return self._decided

    def _convert(self, args, *, timeout, **kwargs):
        with self._conversion_lock:
            if self._cancelled:
                raise OSError('conversion cancelled')
            self.reaped.clear()
        try:
            with subprocess.Popen(args, **kwargs) as child:
                with self._conversion_lock:
                    self._child = child
                    cancelled = self._cancelled
                try:
                    if cancelled:
                        child.kill()
                    output, diagnostic = child.communicate(timeout=timeout)
                    return subprocess.CompletedProcess(args, child.returncode, stdout=output, stderr=diagnostic)
                except BaseException:
                    child.kill()
                    raise
        finally:
            with self._conversion_lock:
                self._child = None
                self.reaped.set()

    def _verify(self, ffmpeg, stage, identity, remaining):
        """Demux back through the same converter, independently compare the ordered AVC bytes and count."""
        with self.path.open('rb') as raw:
            if _identity(os.fstat(raw.fileno())) != self._writer.identity:
                raise OSError('raw replaced before verification')
            expected = _packet_digest(raw, remaining)
        # The raw itself can end mid-slice. A byte-perfect copy of it would still be damaged.
        # FFmpeg 6.1 skips stream-copy outputs in progress reports. Always report decoded frames.
        # The MP4 sample and time tables give the stored count, including pictures before recovery.
        decode = ['-map', '0:v:0', '-fps_mode', 'passthrough', '-f', 'null', '-']
        copy = ['-map', '0:v:0', '-c', 'copy', '-f', 'hash', '-hash', 'sha256', '-']
        args = [ffmpeg, '-nostdin', '-v', 'error', '-nostats', '-stats_period', str(REMUX_TIMEOUT_S),
                '-progress', 'pipe:1', '-xerror', '-err_detect', 'explode', '-threads', '1',
                '-f', 'mp4', '-i', 'fd:']
        args += decode + copy
        with stage.open('rb', buffering=0) as movie:
            if _identity(os.fstat(movie.fileno())) != identity:
                raise OSError('movie replaced before verification')
            if self._pts is not None and len(self._pts) >= 2:
                sourceclock.verify(movie, self._pts, remaining)
            else:
                mp4clock.verify(movie, self.pictures, remaining)
            done = self._convert(args, stdin=movie, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 timeout=remaining())
        remaining()
        _require_ok(done)
        fields = dict(line.split('=', 1) for line in done.stdout.decode('ascii').splitlines() if '=' in line)
        frames = fields.get('frame', '')
        recovery = self._first_slice == h264.NAL_SLICE
        if (not self.pictures or not frames.isdecimal() or int(frames) > self.pictures
                or (not recovery and int(frames) != self.pictures)
                or fields.get('SHA256') != expected or fields.get('progress') != 'end'):
            raise ValueError('MP4 picture count or content differs from the raw H.264')
        return self._first_slice == h264.NAL_IDR

    def finish(self, ffmpeg, fps=None, run=None, *, require_mp4=False):
        """Validate the closed raw and, when requested, an exclusive copy. Never remove an unverified path."""
        self.close()
        if self.problem or self._writer.cause:
            return 'failed', str(self.path), self.problem or self._writer.cause
        deadline = time.monotonic() + REMUX_TIMEOUT_S
        stage = published = None
        if not self.pictures:
            self.uncertainty = '; '.join(filter(None, ('no picture starts detected', self.uncertainty)))
        elif not ffmpeg and not self._header.usable:
            reason = 'no usable video header detected before the first picture'
            self.uncertainty = '; '.join(filter(None, (reason, self.uncertainty)))
        if ffmpeg and self._first_slice == h264.NAL_SLICE:
            recovery = 'the recording starts before recovery, so early pictures may not decode'
            self.uncertainty = '; '.join(filter(None, (self.uncertainty, recovery)))
        word = 'incomplete' if self.loss else 'unknown' if self.uncertainty else 'saved'
        suffix = '' if word == 'saved' else '.' + word
        reason = self.loss or self.uncertainty

        def remaining():
            if self._cancelled:
                raise OSError('conversion cancelled')
            left = deadline - time.monotonic()
            if left <= 0:
                raise OSError('conversion and verification time limit exceeded')
            return left

        def check_raw():
            if _readback(self.path, self._writer.identity, remaining) != (self.bytes, self._writer.digest.digest()):
                raise OSError('the recorded H.264 file changed')

        try:
            check_raw()
            if require_mp4 and not ffmpeg:
                raise OSError('MP4 requested but FFmpeg is unavailable')
            if not self.units or not ffmpeg:
                if suffix:
                    target = self.path.with_suffix(suffix + '.h264')
                    _publish(self.path, target)
                    self.path = target
                    check_raw()
                if not self._decide():
                    raise OSError('conversion cancelled')
                return word, str(self.path), reason or 'ffmpeg was not found, so the file stays raw H.264'

            # FFmpeg gets only descriptors. It cannot open, truncate or replace a recording by name.
            target = self.path.with_suffix(suffix + '.mp4')
            rate, pts = self._timing(fps)
            args = remux_command(ffmpeg, 'pipe:0', 'fd:', rate)
            if pts is not None:
                args[-1:-1] = ['-video_track_timescale', '1000000', '-movie_timescale', '1000000',
                              '-use_editlist', '0']
            stage = target.with_name('.' + target.name + '.' + secrets.token_hex(12) + '.part')
            with self.path.open('rb') as raw, stage.open('x+b' if pts is not None else 'xb') as movie:
                if _identity(os.fstat(raw.fileno())) != self._writer.identity:
                    raise OSError('raw replaced before conversion')
                identity = _identity(os.fstat(movie.fileno()))
                done = (run or self._convert)(args, stdin=raw, stdout=movie, stderr=subprocess.PIPE,
                                              timeout=remaining())
                remaining()  # a child killed by Stop can return a nonzero exit status
                _require_ok(done)
                if pts is not None:
                    if _identity(os.fstat(movie.fileno())) != identity:
                        raise OSError('movie replaced before timestamp copy')
                    sourceclock.apply(movie, pts, remaining)
                    movie.flush()
            proof = _readback(stage, identity, remaining)
            if not proof[0] or proof[0] < self.bytes * MIN_MP4_SHARE:
                raise ValueError('ffmpeg wrote %d bytes of MP4 from %d bytes of H.264' % (proof[0], self.bytes))
            decoded = self._verify(ffmpeg, stage, identity, remaining)
            check_raw()
            if _readback(stage, identity, remaining) != proof:
                raise OSError('movie changed during verification')
            remaining()
            _publish(stage, target)
            published, stage = target, None
            stamp = _check(target, identity)
            if _readback(target, identity, remaining) != proof:
                raise OSError('published movie changed')
            check_raw()
            if _check(target, identity) != stamp:
                raise OSError('published movie changed during final checks')
            if not self._decide():
                raise OSError('conversion cancelled')
            if decoded is True:
                self.playable_path = str(target)
            return word, str(target), reason or 'raw H.264 kept at %s' % self.path
        except Exception as error:
            detail = rawwriter.describe(error)
            if published or stage:
                detail += '; check %s' % (published or stage)
            try:
                self._writer.check_file(self.path)
            except OSError:
                return 'failed', '', detail + '; cannot confirm the original raw at %s' % self.path
            return 'failed', str(self.path), detail + '; the raw H.264 file is kept'
