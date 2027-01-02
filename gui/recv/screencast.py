"""Goggles -> PC from tinkerglass' Screen Cast mod: the whole goggles screen, menus and file playback included.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

Screen Cast (https://github.com/tinkerglass-org/tinkerglass, mods/screencast, by rodrigoniebla-cyber,
AGPL-3.0-or-later) runs a bridge on goggles in tinkerglass' USB mode. Its "liveview" source is DJI's own H.264
stream from the media data service, forwarded unchanged (1920x1080, High profile, IDR every 30 frames, SPS/PPS in
front of every IDR). This file is a new implementation of its PC side from the wire format in
mods/screencast/bridge/bridge.h (version 5, upstream commit 8a21dc90, PR #190); no code of theirs is copied.
docs/goggles-to-device/SCREENCAST-RECEIVE.md has what was read and what is not verified on real goggles.

Transport, as PC Display uses it (eyepiece-pc/tg_usb.py, goggles_link.ControlClient): the USB video interface is
claimed first (a busy one launches nothing), the bridge is started with one Launch request on the control link
(entry `screencast`, replace), then HELO goes out on the video interface and the bridge answers INFO, FRAM (one
Annex-B access unit each), STAT once a second, PONG and DONE.

What goes to the goggles: the control link's Hello and one Launch (and, after a refused launch, one read of the
bridge's log); on the video interface HELO, PING once a second and QUIT. Nothing here switches the goggles' USB
mode, installs anything or uses adb.
"""
import secrets
import struct
import time
from collections import deque

from gui.recv.ingress import Ingress, Lost
from gui.recv.source import Source, opening_failed

VERSION = 5
PIXFMT_H264, PIXFMT_NV12 = 1, 2
HELO_BODY, INFO_BODY, STAT_BODY = 20, 24, 52
FRAM_HEAD = 12                       # pts_us u64, seq u32 (after the length and the tag)
RECORD_MAX = 16 * 1024 * 1024        # contract/device.json limits.screencast_record_max

ENTRY = 'screencast'                 # mods/screencast/mod.json: the app entry the control link launches
LAUNCH_READY_MS = 10000
BRIDGE_LOG = '/data/tinkerglass/run/screencast/bridge.log'   # paths.run + files.bridge_log

INFO_S = 5.0                         # the bridge answers HELO with INFO within this (web/cast.ts INFO_MS)
FIRST_FRAME_S = 4.0                  # a liveview that gives no frame within this is unavailable (FIRST_FRAME_MS)
PING_S = 1.0
SILENT_S = 4.0                       # STAT comes every second: this long without a byte, the bridge is gone
QUIT_MS = 1000

STAT_FIELDS = ('interval_ms', 'in', 'sent', 'dropped', 'queue', 'bytes', 'min_frame', 'max_frame', 'keys',
               'lag_us', 'write_max_us')

_LEN = struct.Struct('>I')
_U64 = 0xFFFFFFFFFFFFFFFF


class ScreencastRefused(OSError):
    """The cast cannot go on; `key` is the shell.rx_msg_ suffix the window shows, the text is the detail."""

    def __init__(self, key, detail):
        super().__init__(detail)
        self.key = key


# ---------------------------------------------------------------------------------------------
# the wire format (bridge.h): u32 big-endian length, then a 4-byte ASCII tag and the body
# ---------------------------------------------------------------------------------------------

def record(tag, body=b''):
    return _LEN.pack(4 + len(body)) + tag + body


def hello(nonce, pixfmt=PIXFMT_H264, scale=0, fps=0):
    """HELO: the liveview (H264) takes scale 0 and fps 0, the size and rate are the goggles' encoder's."""
    return record(b'HELO', struct.pack('>5I', VERSION, nonce & 0xFFFFFFFF, pixfmt, scale, fps))


def ping(pc_us):
    return record(b'PING', struct.pack('>Q', int(pc_us) & _U64))


def quit_record():
    return record(b'QUIT')


def new_nonce():
    return secrets.randbits(32) or 1


class Reader:
    """The bridge's records from the INFO that answers this session's HELO on (web/wire.ts Reader). Bytes before
    it (an earlier session's, left in the endpoints) are skipped and counted in `skipped`."""

    def __init__(self, nonce):
        self.magic = _LEN.pack(4 + INFO_BODY) + b'INFO' + struct.pack('>II', VERSION, nonce & 0xFFFFFFFF)
        self.buf = bytearray()
        self.synced = False
        self.skipped = 0

    def _sync(self):
        at = self.buf.find(self.magic)
        if at < 0:
            keep = min(len(self.buf), len(self.magic) - 1)      # a magic split across reads
            self.skipped += len(self.buf) - keep
            del self.buf[:len(self.buf) - keep]
            return False
        self.skipped += at
        del self.buf[:at]
        return True

    def feed(self, data):
        """[(kind, fields)]: ('info', {version, nonce, w, h, fps, pixfmt}), ('frame', {pts_us, seq, data}),
        ('pong', {pc_us, device_us}), ('stat', {device_us, ...STAT_FIELDS}), ('done', {reason}).
        ScreencastRefused on a record length the format does not allow."""
        return list(self.records(data))

    def records(self, data):
        """Deliver each record before parsing the next. A bad length cannot erase earlier frames."""
        self.buf.extend(data)
        if not self.synced:
            self.synced = self._sync()
            if not self.synced:
                return
        while len(self.buf) >= 8:
            n = _LEN.unpack_from(self.buf, 0)[0]
            if n < 4 or n > RECORD_MAX:
                raise ScreencastRefused('error', 'the Screen Cast bridge sent a record of %d bytes' % n)
            if len(self.buf) < 4 + n:
                break
            tag = bytes(self.buf[4:8])
            body = bytes(self.buf[8:4 + n])
            del self.buf[:4 + n]
            if tag == b'INFO' and len(body) >= INFO_BODY:
                v = struct.unpack_from('>6I', body)
                yield ('info', dict(zip(('version', 'nonce', 'w', 'h', 'fps', 'pixfmt'), v)))
            elif tag == b'FRAM' and len(body) >= FRAM_HEAD:
                pts, seq = struct.unpack_from('>QI', body)
                yield ('frame', {'pts_us': pts, 'seq': seq, 'data': body[FRAM_HEAD:]})
            elif tag == b'PONG' and len(body) >= 16:
                yield ('pong', dict(zip(('pc_us', 'device_us'), struct.unpack_from('>QQ', body))))
            elif tag == b'STAT' and len(body) >= STAT_BODY:
                v = struct.unpack_from('>Q11I', body)
                yield ('stat', dict(zip(('device_us',) + STAT_FIELDS, v)))
            elif tag == b'DONE':
                yield ('done', {'reason': body.decode('utf-8', 'replace').strip()})


# ---------------------------------------------------------------------------------------------
# the goggles: tinkerglass' USB mode through eyepiece-pc's modules
# ---------------------------------------------------------------------------------------------

def _tg():
    import shramko_goggles_link  # noqa: F401 - puts orchestrator/ and eyepiece-pc/ on sys.path
    import goggles_link
    import tg_usb
    import tg_wire
    return tg_usb, tg_wire, goggles_link


def available(choose=None):
    """True when goggles in tinkerglass' USB mode are on USB (read-only: nothing is opened or claimed). Two such
    goggles count as found: the start then says why it cannot pick one."""
    try:
        tg_usb = _tg()[0]
    except Exception:  # noqa: BLE001 - no pyusb / winpnp here: no tinkerglass source on this PC
        return False
    try:
        if tg_usb.tcp_override():
            return True
    except tg_usb.TcpRefused:
        pass
    try:
        (choose or tg_usb.choose)()
    except tg_usb.TwoTinkerglass:
        return True
    except Exception:  # noqa: BLE001 - NotInTinkerglassMode, or an unreadable bus: not found
        return False
    return True


def _open_video(device):
    tg_usb = _tg()[0]
    return tg_usb.open_interface(tg_usb.PROTO_VIDEO, device=device)


def _control(device):
    """The process' one control-1 client (goggles_link), on these goggles."""
    goggles_link = _tg()[2]
    goggles_link.use_device(device)
    return goggles_link.control()


def _last_log_line(client):
    try:
        f = client.read_file(BRIDGE_LOG, offset=-2048)
    except Exception:  # noqa: BLE001 - the log is a hint, never a second failure
        return ''
    if not f or not f.get('data'):
        return ''
    line = bytes(f['data']).decode('utf-8', 'replace').strip().split('\n')[-1].strip()
    head, _, rest = line.partition(' ')
    return rest if head.isdigit() and rest else line


class ScreencastSource(Source):
    """Screen Cast's liveview over tinkerglass' USB mode, as a ReceiveSession source (gui/recv/source.Source).

    `wait_key` is the message suffix while ready() is False ('tg_no_goggles'). The last four arguments are for tests:
    choose() -> device, open_video(device) -> opened pipe, control(device) -> a goggles_link.ControlClient."""

    name = 'screencast'

    def __init__(self, clock=time.monotonic, choose=None, open_video=None, control=None, nonce=None):
        self._clock = clock
        self._choose = choose
        self._open_video_fn = open_video
        self._control_fn = control
        self._nonce = nonce
        self.wait_key = ''
        self._device = None
        self._tcp = None
        self._pipe = None
        self.ingress = Ingress(self._still_waiting)
        self._reset()

    def _reset(self):
        self.info = None
        self.stat = None
        self.dropped = 0
        self.skipped = 0
        self.pid = None
        self.got_frame = False
        self._pending = deque()             # (access unit, its position, pts_us)
        self._sequence = None
        self._reader = None
        self._info_by = self._frame_by = None
        self._heard = self._last_ping = None

    # -- Source --------------------------------------------------------------------------------------------
    def ready(self):
        tg_usb = _tg()[0]
        try:
            self._tcp = tg_usb.tcp_override()
        except tg_usb.TcpRefused as e:
            raise ScreencastRefused('error', str(e)) from None
        if self._tcp:
            self.wait_key = ''
            return True
        try:
            self._device = (self._choose or tg_usb.choose)()
        except tg_usb.TwoTinkerglass as e:
            raise ScreencastRefused('error', str(e)) from None
        except tg_usb.NotInTinkerglassMode:
            self.wait_key = 'tg_no_goggles'
            return False
        self.wait_key = ''
        return True

    def open(self):
        tg_usb = _tg()[0]
        with self.ingress.lock:
            now = self.ingress.step()       # an event of its own: what it throws away was still wanted until now
            for _unit, at, _pts in self._pending:
                self.ingress.lose(Lost('queued', at, at, now, 1, 1))
            self.ingress.discard(self._still_waiting()[1])
            self._reset()
        if self._tcp:
            pipe = tg_usb.TcpPipe(*self._tcp, what='Screen Cast bridge')
            pipe.open()
        else:
            try:
                pipe = (self._open_video_fn or _open_video)(self._device)
            except tg_usb.UsbBusy as e:
                raise ScreencastRefused('tg_busy', str(e)) from None
            except tg_usb.NotInTinkerglassMode as e:
                raise ScreencastRefused('tg_no_goggles', str(e)) from None
            try:
                self._launch()
            except BaseException as error:
                opening_failed(error)
                pipe.close()
                raise
        self._pipe = pipe
        nonce = self._nonce or new_nonce()
        self._reader = Reader(nonce)
        now = self._clock()
        self._info_by = now + INFO_S
        self._heard = self._last_ping = now
        try:
            self._pipe.send(ping(time.perf_counter() * 1e6))
            self._pipe.send(hello(nonce))
        except OSError as error:
            opening_failed(error)
            self.close()
            raise

    def _launch(self):
        tg_usb, tg, goggles_link = _tg()
        try:
            client = (self._control_fn or _control)(self._device)
            r = client.request(lambda rid: tg.launch_frame(rid, ENTRY, [], True, LAUNCH_READY_MS),
                               timeout_s=LAUNCH_READY_MS / 1000.0 + 6.0)
        except goggles_link.TinkerglassError as e:
            raise ScreencastRefused('error', str(e)) from None
        except tg_usb.UsbBusy as e:
            raise ScreencastRefused('error', 'the control link is in use by another program: %s' % e) from None
        code = r['code_name']
        if code in ('OK', 'ALREADY_RUNNING'):
            body = r['body'][1] if r['body'] and r['body'][0] == 'launch' else {}
            self.pid = body.get('pid') or None
            return
        detail = '%s%s' % (code, ': ' + r['message'] if r['message'] else '')
        if code == 'NOT_INSTALLED':
            raise ScreencastRefused('tg_not_installed', detail)
        if code == 'NO_UI':
            raise ScreencastRefused('error', 'the tinkerglass mods are not running on the goggles (%s)' % detail)
        last = _last_log_line(client)
        if last:
            detail += ' (bridge log: %s)' % last
        if 'in use by' in last:
            raise ScreencastRefused('tg_busy', detail)
        raise ScreencastRefused('error', 'Screen Cast did not start on the goggles: %s' % detail)

    def read(self):
        pipe = self._pipe
        if pipe is None:
            raise OSError('the link is not open')
        if self._pending:
            return self._next_unit()
        now = self._clock()
        self._check(now)
        if now - self._last_ping >= PING_S:
            self._last_ping = now
            pipe.send(ping(time.perf_counter() * 1e6))
        data = pipe.recv(250)
        now = self._clock()
        if data:
            self._heard = now
            with self.ingress.lock:
                for kind, rec in self._reader.records(data):
                    self._on(kind, rec, now)
                self.skipped = self._reader.skipped
        if self._pending:
            return self._next_unit()
        self._check(now)
        return None

    def _next_unit(self):
        with self.ingress.lock:
            if not self._pending:
                return None
            unit, at, pts = self._pending.popleft()
            self.ingress.give(at, at, size=len(unit), pts=pts)
            return unit

    def _still_waiting(self):
        """For self.ingress, under its lock: what arrived and was not given out."""
        return [(at, at) for _unit, at, _pts in self._pending], len(self._reader.buf) if self._reader else 0

    def _on(self, kind, rec, now):
        if kind == 'info':
            if rec['pixfmt'] != PIXFMT_H264:
                raise ScreencastRefused('error', 'the Screen Cast bridge answered with format %d, not H.264'
                                        % rec['pixfmt'])
            if self.info is None:
                self._frame_by = now + FIRST_FRAME_S
            self.info = rec
        elif kind == 'frame':
            at = self.ingress.step()
            before, self._sequence = self._sequence, rec['seq']
            if before is not None and rec['seq'] != (before + 1) & 0xFFFFFFFF:
                self.ingress.sequence_break(before, rec['seq'])
            if rec['data']:
                self.got_frame = True
                self._pending.append((rec['data'], at, rec['pts_us']))
        elif kind == 'stat':
            self.stat = rec
            self.ingress.stat(rec)
            self.dropped += rec['dropped']
        elif kind == 'done':
            reason = rec['reason'] or 'no reason given'
            key = 'tg_busy' if 'in use by' in reason else 'tg_ended'
            raise ScreencastRefused(key, reason)

    def _check(self, now):
        if self.info is None:
            if now > self._info_by:
                raise ScreencastRefused('error', 'the Screen Cast bridge did not answer on the USB video interface '
                                        'within %d s' % INFO_S)
            return
        if not self.got_frame and now > self._frame_by:
            made = ' (the goggles made %d frames in the last second)' % self.stat['in'] if self.stat else ''
            raise ScreencastRefused('tg_no_frames', 'no frame within %d s%s' % (FIRST_FRAME_S, made))
        if now - self._heard > SILENT_S:
            raise ScreencastRefused('error', 'the Screen Cast bridge sent nothing for %d s' % SILENT_S)

    def restart(self):
        """The picture stopped while STAT still comes: nothing to ask. The bridge itself drops what is queued and
        resumes at the next IDR frame; a new HELO would only restart the same stream (bridge.h)."""

    def close(self):
        pipe, self._pipe = self._pipe, None
        if pipe is None:
            return
        if self.info is not None:        # only once answered: an unread QUIT would end the next PC's cast
            try:
                pipe.send(quit_record(), timeout_ms=QUIT_MS)
            except OSError:
                pass
        try:
            pipe.close()
        except OSError:
            pass
