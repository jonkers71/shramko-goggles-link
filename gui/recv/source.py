"""Where a ReceiveSession gets its H.264 Annex-B units from.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

`Source` is the small interface. Two sources of DJI's Goggles 3 liveview implement it:

- `UdpLiveSource`: stock goggles over the OTG / RNDIS USB network (the goggles at 192.168.60.2:9003, this PC on
  192.168.60.x). What goes to the goggles: the 48-byte stream request and the acknowledgement of each video unit.
- `AdbLiveSource`: goggles in this program's service mode (adb). The relay tools/goggles-recv/lvrelay (our own C,
  built by its build.sh, SHA-256 pinned here as RELAY_SHA256) runs on the goggles from /data/local/tmp, speaks the
  same protocol to the goggles' own service on 127.0.0.1:9003 and writes the datagrams to `adb exec-out`. No PC
  network, no administrator permission, no reboot.

The link helpers here are also what tools/goggles-recv/recv.py uses (one implementation).
"""
import hashlib
import os
import queue
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque

from gui.recv import runlog, share_switch
from gui.recv.ingress import Ingress, Lost
from gui.recv.live_protocol import LiveProtocol
from gui.recv.share_switch import ShareSwitch

GOGGLES_HOST = '192.168.60.2'
GOGGLES_PORT = 9003
LOCAL_PORT = 12346
PC_ADDRESS = '192.168.60.1'

#: With no video unit for this long the stream counts as stopped and is asked for again.
STALL_SECONDS = 3.0

#: What a UDP socket reports when the goggles are there but nothing listens on the port yet ("Share Liveview
#: to Mobile Device via Wi-Fi" is off, or restarting). Not the end of the session.
NOT_LISTENING = (ConnectionResetError, ConnectionRefusedError)

#: Service mode (adb): the relay on the goggles. Writes on the goggles go only to /data/local/tmp.
RELAY_REMOTE = '/data/local/tmp/ggl_lvrelay'
#: Where a copy goes first (checked, then moved to RELAY_REMOTE).
RELAY_TMP = RELAY_REMOTE + '.tmp'
#: The only deletions on the goggles, exact paths, no masks: a .tmp left by a failed push or a damaged copy, and at
#: close() the relay and its .tmp (the next open() copies the relay again: a missing file has no matching SHA-256).
REMOVE_TMP_COMMAND = 'rm -f ' + RELAY_TMP
REMOVE_COMMAND = 'rm -f %s %s' % (RELAY_REMOTE, RELAY_TMP)
#: `- 0` = every datagram to stdout until stdout closes; its counts (stderr) are not wanted on the PC.
RELAY_COMMAND = RELAY_REMOTE + ' - 0 2>/dev/null'
#: SHA-256 of tools/goggles-recv/lvrelay/dist/ggl_lvrelay as build.sh makes it from lvrelay.c (Android NDK r26d,
#: aarch64-linux-android24-clang -O2 -s -fno-ident -Wall -Wextra; the same bytes in any output folder). Windows and
#: macOS builds match (macOS arm64 and Intel: CI run 50328072604). The program copies no other file.
RELAY_SHA256 = '2a3f7c1bbb192fd6bef8479ae4d759b70fc3106d9049eaaf9a4694e2e35dfa7e'
#: Confirmed by the goggles but no video unit for this long: the share tile is off (message rx_msg_tile_off).
TILE_HINT_S = 4.0
#: OTG (UdpLiveSource): nothing at all from the goggles this long after open() (the request goes every 1 s): the tab
#: says so with the reason (message rx_msg_goggles_silent) and one run-log line, and keeps asking. Measured, not
#: guessed (18.12.2026, Goggles 3 firmware 01.00.16.00, the goggles' own service on 127.0.0.1:9003, the one OTG
#: reaches at 192.168.60.2:9003): request to the first video unit 0.10-0.29 s in 21 runs, 2.28-4.31 s in 3 cold starts
#: that also started adb and the relay, 1.47 s after switching the share tile on. Worst 4.31 s; 15 s is about 3.5
#: times that. Evidence: U:/Temp/goggles-video/181/train/g8-59c2805/otg-limit-source.txt (lane 181-recv).
OTG_ANSWER_S = 15.0

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def link_address(host, port):
    """This PC's address on the goggles' own network, or None when it has none.

    connect() on a UDP socket sends nothing, it only asks the routing table which address would be used. Anything
    outside the goggles' /24 means the packets would leave through Wi-Fi or Ethernet, not through the goggles' cable.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((host, port))
        mine, theirs = probe.getsockname()[0], probe.getpeername()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return mine if mine.rsplit('.', 1)[0] == theirs.rsplit('.', 1)[0] else None


def open_socket(address, host, port, local_port=None):
    """A UDP socket on this PC's own side of the link, that hears only the goggles.

    A client socket (G8 59c28050 F2b): connect() only, no bind(). Windows picks this PC's address on the goggles'
    network and a free port, and the goggles answer the port the handshake came from (gogglecast sends from 54321,
    knpuma's probe from 12346; both are answered). A bind() to an address and port of our choosing made Windows Firewall
    ask, on the first Start, whether to allow ShramkoGogglesLink on the network (measured 19.12 on a PC without a rule
    for the program: bind to 192.168.60.1:12346 then connect, a prompt in 3 s; connect only, none). The connected socket
    still hears only the goggles' address and port; a socket whose address is not `address` (the route changed between
    link_address() and here) is closed with OSError. `local_port` binds that port first: only the developer tool
    tools/goggles-recv/recv.py passes one (its --local-port); the window's UdpLiveSource never does on Windows (its
    local_port is for the macOS RNDIS socket of gui/recv/usbnet.py)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Windows would let a second program share the port and take half of the packets.
        exclusive = getattr(socket, 'SO_EXCLUSIVEADDRUSE', None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        if local_port is not None:      # tools/goggles-recv/recv.py --local-port only: the developer asked for it
            sock.bind((address, local_port))
        sock.connect((host, port))
        mine = sock.getsockname()[0]
        if mine != address:
            raise OSError('the route to %s now leaves through %s, not the goggles network (%s)' % (host, mine, address))
        sock.settimeout(0.25)
    except OSError:
        sock.close()
        raise
    return sock


class Source:
    """The interface a ReceiveSession reads from. `dropped` counts units that never arrived whole. A source
    that counts its arrivals also has `ingress` (gui/recv/ingress.py), which says to which Record interval each belongs;
    there is no default here, so a source that wraps another (mac-app/backend/gl_receive.py) passes the inner one on."""

    name = 'source'
    dropped = 0

    def ready(self):
        """True when the link exists and open() may be tried (it sends nothing)."""
        raise NotImplementedError

    def open(self):
        """Open the link; OSError with the reason when it cannot."""
        raise NotImplementedError

    def read(self):
        """One whole Annex-B unit, or None after a short wait (<= 0.25 s). OSError: the link ended."""
        raise NotImplementedError

    def restart(self):
        """The picture stopped: ask for it again, like a fresh start would."""
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


class UdpLiveSource(Source):
    """The Goggles 3 liveview over UDP (gui/recv/live_protocol.py), re-requested every second until a unit comes.

    On macOS (no RNDIS driver, #263), when no OS adapter has an address on the goggles' /24, the program speaks RNDIS
    itself: `usb_opener(local_port)` (gui/recv/usbnet.open_usb_udp_socket) gives a socket-like object that is
    connected and read exactly like the UDP socket. `net` is what this source learned: 'ready' (an address, or the
    RNDIS init succeeded), 'several' (two or more matching devices, refused rather than guessed, #437),
    'no_adapter' (macOS: none of these), None (not known here; Windows asks netsetup). `usb_notice` is the
    user-facing reason of a choice-related refusal ('' otherwise): the window shows it as the message's detail."""

    name = 'udp'

    def __init__(self, host=GOGGLES_HOST, port=GOGGLES_PORT, local_port=LOCAL_PORT, clock=time.monotonic,
                 platform=None, usb_opener=None, log=None, answer_s=OTG_ANSWER_S, usb_port=None):
        self.host, self.port, self.local_port = host, port, local_port
        self._clock = clock
        self._log = log or share_switch.run_log
        self._answer_s = answer_s
        self._platform = sys.platform if platform is None else platform
        self._usb_opener = usb_opener
        self._usb_port = usb_port
        self._usb_sock = None           # an opened USB link waiting for open()
        self.net = None
        self.via = ''                   # 'udp' (the OS network) or 'usb' (RNDIS over libusb, macOS)
        self.usb_problem = ''           # the raw open diagnostic, as the base: the wire field of gl_receive.py
        self.usb_notice = ''            # #437: the user-facing reason of a choice-related refusal (an ambiguity,
                                        # a malformed or stale SHRAMKO_USB_PORT); gui/recv/session.py shows it as the
                                        # window message's detail. Ordinary diagnostics never reach it (an absent
                                        # device keeps the base's empty detail).
        self._sock = None
        self.ingress = Ingress(lambda: ([], 0), lambda: self._protocol.unfinished())
        self._protocol = LiveProtocol(ingress=self.ingress)
        self._last_request = None
        self._streaming = False
        self.dropped = 0
        self.confirmed = False
        self._opened_at = None          # review 3ef20ed0 #1: when this link was opened (the no-answer limit)
        self._heard = False             # any datagram from the goggles since open()
        self._refused = 0               # requests the PC was told nobody listens on the port for (ICMP)
        self._confirmed_at = None
        self._had_video = False
        self._silent_said = False
        self._mine = ''                 # this PC's side of the link, for the reason

    def _open_usb(self):
        opener = self._usb_opener
        if opener is None:
            from gui.recv.usbnet import UsbSelection, open_usb_udp_socket
            selection = UsbSelection(self._usb_port)
            device = selection.device()
            self._usb_port = selection.port
            return open_usb_udp_socket(self.local_port, device=device)
        return opener(self.local_port)

    def _address(self):
        if self._platform == 'darwin' and self._usb_opener is None:
            from gui.recv import usbnet
            if os.environ.get(usbnet.USB_PORT_ENV, '').strip():
                return None  # the OS route cannot identify a chosen physical port
        return link_address(self.host, self.port)

    def ready(self):
        if self._address() is not None:
            if self._platform == 'darwin':
                self.net = 'ready'
            # #437: a route that recovered clears the stale reason on both fields (the window's notice and the
            # wire's raw usb_problem, mac-app/backend/gl_receive.py) -- every ready path clears, not only the USB one.
            self.usb_problem = self.usb_notice = ''
            return True
        if self._platform != 'darwin':
            return False
        if self._usb_sock is None:
            try:
                self._usb_sock = self._open_usb()
            except OSError as error:
                # #437: classified by the exception's own type, never by its errno or its message text (a malformed
                # SHRAMKO_USB_PORT shares EINVAL with a real ambiguity, an absent device shares ENODEV with a stale
                # choice): only a real ambiguity (two or more matching devices, refused rather than guessed) reads as
                # the window's `several`; everything else stays `no_adapter`, as on the base. usb_problem keeps the
                # raw diagnostic (the wire field of mac-app/backend/gl_receive.py); usb_notice carries the reason of
                # a choice-related refusal (an ambiguity, a malformed or stale port) to the window as the message's
                # detail (gui/recv/session.py), without the errno prefix str(OSError) would put in front of it.
                from gui.recv.usbnet import AmbiguousUsbDevices, PortChoiceError
                ambiguous = isinstance(error, AmbiguousUsbDevices)
                self.net = 'several' if ambiguous else 'no_adapter'
                self.usb_problem = str(error)
                self.usb_notice = ((error.strerror or str(error))
                                   if ambiguous or isinstance(error, PortChoiceError) else '')
                return False
        self.net, self.usb_problem, self.usb_notice = 'ready', '', ''
        return True

    def open(self):
        address = self._address()
        pending, self._usb_sock = self._usb_sock, None
        if address is not None:
            if pending is not None:
                pending.close()             # the OS network is there after all: the normal socket
            if self._platform == 'darwin' and self._usb_opener is None:
                from gui.recv import usbnet
                usbnet.UsbSelection(self._usb_port).check()  # a recovered route still needs a unique device
            self._sock, self.via = open_socket(address, self.host, self.port), 'udp'   # G8 F2b: no bind()
        elif pending is not None:
            try:
                pending.connect((self.host, self.port))
                pending.settimeout(0.25)
            except OSError:
                pending.close()
                raise
            self._sock, self.via = pending, 'usb'
        else:
            raise OSError('this PC has no address on the goggles network (%s)' % self.host)
        try:
            self._mine = '%s:%s' % self._sock.getsockname()[:2]
        except (OSError, TypeError, ValueError, AttributeError):
            self._mine = ''
        self._opened_at = self._clock()
        self._heard, self._refused, self._silent_said = False, 0, False
        self._confirmed_at, self._had_video = None, False
        self.restart()

    def restart(self):
        with self.ingress.lock:
            self.ingress.step()             # an event of its own: what it throws away was still wanted until now
            self._protocol.discard()
            self._protocol = LiveProtocol(ingress=self.ingress)
        self._last_request = None
        self._streaming = False

    def _silent(self):
        """review 3ef20ed0 #1: True once the goggles sent nothing at all for OTG_ANSWER_S since open()."""
        at = self._opened_at
        return at is not None and not self._heard and self._clock() - at >= self._answer_s

    def silent_reason(self):
        """Why no picture comes when the goggles sent nothing since open(): for the status line and the run log."""
        seconds = int(self._clock() - self._opened_at) if self._opened_at is not None else 0
        asked = 'asked from %s' % self._mine if self._mine else 'asked'
        if self._refused:
            why = 'the PC was told nothing listens on that port (%d times): their live view is not running yet' \
                  % self._refused
        else:
            why = ('no reply at all: the goggles may be switched off and only charging, or still starting, or Windows '
                   'Firewall or another security program drops the reply')
        return 'no answer from %s:%s in %d s (%s, every second); %s' % (self.host, self.port, seconds, asked, why)

    def waiting_status(self):
        return self.waiting_key(defer_log=True)

    def waiting_key(self, defer_log=False):
        """What the tab says while no picture comes (ReceiveSession._message): 'goggles_silent' after OTG_ANSWER_S
        with nothing from the goggles (written once to the run log too; the request still goes every second, so a
        late answer starts the picture by itself), 'tile_off' when the goggles confirmed the request but sent no video
        for TILE_HINT_S (the share tile is off, as with AdbLiveSource), else ''."""
        if self._had_video:
            return ''
        if self._silent():
            if not self._silent_said:
                self._silent_said = True
                text = 'Goggles -> PC (USB network): ' + self.silent_reason()
                if defer_log:
                    try:
                        runlog.post(self._log, text)
                    except Exception:  # noqa: BLE001 - a log worker cannot block reception
                        pass
                else:
                    self._log(text)
            return 'goggles_silent'
        at = self._confirmed_at
        if at is not None and self._clock() - at >= TILE_HINT_S:
            return 'tile_off'
        return ''

    def waiting_detail(self):
        """The reason shown under the message of waiting_key() ('' when it has none)."""
        return self.silent_reason() if not self._had_video and self._silent() else ''

    def read(self):
        sock = self._sock
        if sock is None:
            raise OSError('the link is not open')
        now = self._clock()
        if not self._streaming and (self._last_request is None or now - self._last_request >= 1.0):
            try:
                sock.send(self._protocol.create_handshake())
            except NOT_LISTENING:
                self._refused += 1
            self._last_request = now
        try:
            data = sock.recv(65536)
        except socket.timeout:
            return None
        except NOT_LISTENING:
            self._refused += 1
            return None
        if data:
            self._heard = True
        before = self._protocol.dropped_units
        with self.ingress.lock:
            result = self._protocol.accept(data)
            if result.video is not None:
                self.ingress.give(*self._protocol.completed, size=len(result.video))
        self.dropped += self._protocol.dropped_units - before
        if result.confirmed:
            self.confirmed = True
            if self._confirmed_at is None:
                self._confirmed_at = self._clock()
        if result.acknowledgement is not None:
            try:
                sock.send(result.acknowledgement)
            except OSError:
                pass
        if result.video is None:
            return None
        self._streaming = True
        self._had_video = True
        return result.video

    def close(self):
        for sock in (self._sock, self._usb_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._sock = self._usb_sock = None


# -- service mode (adb) --------------------------------------------------------------------------------------------
# Measured 18.12.2026 on a DJI Goggles 3, firmware 01.00.16.00: UDP 9003 on the goggles is owned by dji_sw_uav and
# bound to 0.0.0.0, on stock goggles and in service mode alike; the stream request sent from the goggles themselves
# to 127.0.0.1:9003 gets the same answers as over the USB network. "Share Liveview to Mobile Device via Wi-Fi" off:
# the session is confirmed (type 0) plus about 10 status datagrams a second (type 1), no video; on: about 570 video
# datagrams a second, about 7 Mbit/s, 1920x1080 High (DJI's dialog says USB sharing is then unavailable; that is not
# so for this path). The tile is off again after every goggles power-on. The picture is the goggles' own screen
# (menus, tile bar, OSD, Album grid), no aircraft needed; during full-screen Album playback DJI stops the share.

def relay_path():
    """The relay file this program copies to the goggles: bundled in the installer, else build.sh's output."""
    if getattr(sys, 'frozen', False):
        return os.path.join(getattr(sys, '_MEIPASS', _ROOT), 'goggles-recv', 'ggl_lvrelay')
    return os.path.join(_ROOT, 'tools', 'goggles-recv', 'lvrelay', 'dist', 'ggl_lvrelay')


def split_datagrams(buffer):
    """(datagrams, used): the whole datagrams at the start of `buffer` and how many bytes they take.

    The relay writes the datagrams back to back; each one's length is the first 15 bits of its header, little-endian
    (gui/recv/live_protocol.py). An incomplete one at the end waits for more bytes. ValueError: a length below the
    8-byte header, so the pipe lost its framing (the relay writes no such datagram)."""
    out, pos, end = [], 0, len(buffer)
    while end - pos >= 2:
        size = (buffer[pos] | buffer[pos + 1] << 8) & 0x7fff
        if size < 8:
            raise ValueError('the relay stream lost its framing (a datagram of %d bytes at %d)' % (size, pos))
        if end - pos < size:
            break
        out.append(bytes(buffer[pos:pos + size]))
        pos += size
    return out, pos


class ServiceGoggles:
    """adb pinned to the goggles in service mode (orchestrator/deploy_goggles3.Adb after find_goggles): the three
    things the relay needs. The fakes of tests/test_recv_adb_relay.py have the same three methods."""

    def __init__(self, adb, env=None, flags=0):
        self._adb, self._env, self._flags = adb, env, flags
        self.transport = getattr(adb, 'transport', None)

    def shell(self, cmd, timeout=30):
        return self._adb.shell(cmd, timeout=timeout)

    def push(self, local, remote):
        self._adb.push(local, remote)

    def exec_out(self, cmd):
        """The relay's output as a pipe: `adb exec-out` does no line-ending translation."""
        argv = [self._adb.adb] + self._adb._target() + ['exec-out', cmd]
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                bufsize=0, env=self._env, creationflags=self._flags)

    def identity(self):
        """The (serial, transport) that pins this connection to one goggles in service mode: what the share-tile
        duty belongs to. None when there is no adb behind this (a bare test fake)."""
        adb = self._adb
        if adb is None:
            return None
        return (getattr(adb, 'serial', None), getattr(adb, 'transport', None))


class _Chunks(queue.Queue):
    """The relay's output on its way to read(). `unread` also covers a chunk already taken out and not yet in the
    buffer, so what arrived is never missing from the count: read() takes it off once it is."""

    def __init__(self):
        super().__init__()
        self.unread = 0
        self._count = threading.Lock()

    def put(self, chunk, *args, **kwargs):
        self.add(len(chunk) if chunk else 0)
        super().put(chunk, *args, **kwargs)

    def add(self, size):
        with self._count:
            self.unread += size


class SelectionError(RuntimeError):
    """Device choice must be resolved before trying any transport."""


def service_ambiguity(adb):
    """Show transport locations, never adb serials (several devices can share a serial)."""
    locations = []
    try:
        for _serial, state, description in adb.devices():
            if state == 'device':
                location = ' '.join(t for t in description.split() if t.startswith(('usb:', 'transport_id:')))
                locations.append(location or 'position unknown')
    except Exception:  # noqa: BLE001 - a failed diagnostic must not undo the refusal
        pass
    return SelectionError('Multiple goggles in service mode. Connect only one. Service links: %s.'
                          % (', '.join(locations) or 'positions unavailable'))


_ADB_PATH = []


def find_service_goggles():
    """The goggles in this program's service mode as a ServiceGoggles, or None (no adb or none). Ambiguity refuses Start.

    The device is the one orchestrator/deploy_goggles3.Adb.find_goggles picks, never the first adb device: only
    `getprop ro.product.device` = e3t_zv902 counts, two Goggles 3 are refused, the launcher's --goggles choice
    (SHRAMKO_GOGGLES) is kept, and the commands go to its adb transport id. Runs adb, so not on the page thread."""
    try:
        import shramko_goggles_link  # noqa: F401 - puts orchestrator/ on sys.path, as gui/stream.py does
        import deploy_goggles3
        if not _ADB_PATH:
            _ADB_PATH.append(deploy_goggles3.find_adb(log=lambda *_a, **_k: None))
        adb = deploy_goggles3.Adb(_ADB_PATH[0])
        import device_profiles
        try:
            if not adb.find_goggles():
                return None
        except device_profiles.TwoGoggles:
            raise service_ambiguity(adb) from None
        return ServiceGoggles(adb, env=deploy_goggles3.ADB_ENV, flags=deploy_goggles3.NO_WINDOW)
    except SelectionError:
        raise
    except (Exception, SystemExit):  # noqa: BLE001 - no adb (find_adb ends with SystemExit)
        return None


def _remote_sha(adb, path):
    words = (adb.shell('sha256sum %s 2>/dev/null' % path) or '').split()
    return words[0].lower() if words else ''


def _remove_quietly(adb, command):
    """One of the two fixed rm lines on the goggles. Anything it answers (rm -f of a missing file says nothing) or an
    adb failure is one run-log line, never an exception: a relay left behind is copied over at the next Start."""
    if command not in (REMOVE_TMP_COMMAND, REMOVE_COMMAND):
        raise ValueError('not one of the fixed rm lines')
    try:
        out = adb.shell(command)
    except Exception as error:  # noqa: BLE001 - adb gone (cable out) or timed out: logged, never raised
        out = 'adb failed: %s' % type(error).__name__
    if isinstance(out, bytes):
        out = out.decode('utf-8', errors='replace')
    out = (out if isinstance(out, str) else '').strip()
    if out:
        out = ''.join(ch if ' ' <= ch <= '~' else '?' for ch in ' '.join(out.split()))
        share_switch.run_log('relay: "%s" on the goggles answered: %s' % (command, out[:120]))


class AdbLiveSource(Source):
    """The Goggles 3 liveview in this program's service mode, through the relay on the goggles (no PC network).

    ready(): goggles in service mode (find_service_goggles). open(): the relay file is checked against RELAY_SHA256,
    copied to RELAY_REMOTE only when the goggles have other bytes there (to .tmp, checked, then moved), chmod 755,
    and started with `adb exec-out`. read(): the pipe split into datagrams, reassembled by LiveProtocol with the
    session of the first datagram (the relay picks it and acknowledges the units itself; the PC sends nothing).
    close(): the local adb process ends, the relay on the goggles ends with its stdout (never a kill by PID), the
    tile goes back (below), then REMOVE_COMMAND deletes the relay and its .tmp (a failure is a log line only).
    The share tile (gui/recv/share_switch.py): open() switches it on when it is off, close() switches it back off
    only when open() did and only on the same goggles and connection; on any failure the tile stays as it is (the
    tile-off and share-paused messages remain), and a "this program may have left it on" is the `tile_warning` the
    window and the Mac app keep until the user dismisses it (T5, gl-wp3-fix1)."""

    name = 'adb'
    via = 'adb'
    #: Not in service mode any more (cable out, goggles off): the window's "no USB link" message, not the network's.
    wait_key = 'no_adapter'
    #: The picture stopped while adb still reaches the goggles: the cable is in, so the goggles paused the share.
    #: Measured 18.12.2026: DJI pauses it during full-screen playback in the goggles' Album, and the same session
    #: resumes by itself back on the grid. Not "check the cable" (a pulled cable ends adb: wait_key above).
    stopped_key = 'share_paused'
    net = None

    def __init__(self, find=None, helper=None, helper_sha256=RELAY_SHA256, clock=time.monotonic,
                 hint_s=TILE_HINT_S, switch_share=None, transport=None):
        self._find = find
        self._transport = transport
        # None: the tile is switched for the goggles this program finds itself (no `find` given); True/False: tests.
        self._switch_share = (find is None) if switch_share is None else bool(switch_share)
        self._share = None
        self._helper = helper
        self._want = helper_sha256
        self._clock = clock
        self._hint_s = hint_s
        self._adb = None
        self._proc = None
        self._chunks = None
        self._reader = None
        self._buffer = bytearray()
        self._units = deque()           # (unit, (first, last, passed) positions)
        self._protocol = None
        self.ingress = Ingress(self._still_waiting, lambda: self._protocol.unfinished() if self._protocol else ())
        self._confirmed_at = None
        self._had_video = False
        self.dropped = 0
        self.confirmed = False
        self.copied = False             # open() copied the relay to the goggles (it was missing or other bytes)
        self._placed = False            # open() reached the relay file on the goggles: close() removes it
        self._lost = False              # the relay pipe ended (the adb link was lost) since the last open()
        self.tile_warn_seq = 0
        self._tile_incidents = deque()
        self._latest_tile = (0, '')
        self._warn_lock = threading.Lock()

    def ready(self):
        find = self._find or find_service_goggles
        try:
            self._adb = find()
            if self._adb is not None:
                current = getattr(self._adb, 'transport', None)
                if self._transport and current != self._transport:
                    raise SelectionError('Service transport %s was selected, now %s. Choose again.'
                                         % (self._transport, current or 'unknown'))
                self._transport = current
        except SelectionError:
            self._adb = None
            raise
        except Exception:  # noqa: BLE001 - an adb that fails to answer: not ready, asked again
            self._adb = None
        return self._adb is not None

    def _relay_bytes_ok(self, helper):
        try:
            with open(helper, 'rb') as f:
                data = f.read()
        except OSError as error:
            raise OSError('the goggles-side relay is missing (%s); build it with tools/goggles-recv/lvrelay/build.sh'
                          % error) from None
        if hashlib.sha256(data).hexdigest() != self._want:
            raise OSError('the goggles-side relay %s is not the pinned build (SHA-256 differs); nothing was copied to '
                          'the goggles' % os.path.basename(helper))

    def open(self):
        adb = self._adb
        if adb is None:
            raise OSError('the goggles are not in service mode')
        helper = self._helper or relay_path()
        self._relay_bytes_ok(helper)
        self._placed = True             # from here on close() removes the relay from the goggles
        self._lost = False
        try:
            self._place(adb, helper)
            self._had_video = False
            if self._switch_share:
                if self._share is None or self._share._goggles is not adb:
                    old = self._share
                    if old is not None and old.switched:     # a different goggles/connection: never carry the duty
                        old.abandon()
                    self._share = ShareSwitch(adb, warn=self._tile_warn)
                self._share.switch_on()
            self.restart()
        except Exception:
            # 181 re-review (a): any failure once the copy began (adb timed out after the push, the relay did not
            # start) is closed here as at Stop: relay stopped, tile back, file off the goggles. The session closes a
            # source whose open() failed as well (gui/recv/session.py); close() runs each step once.
            self.close()
            raise

    def _place(self, adb, helper):
        """The pinned relay at RELAY_REMOTE, executable: copied (via RELAY_TMP, checked) unless it is there already."""
        try:
            if _remote_sha(adb, RELAY_REMOTE) != self._want:
                try:
                    adb.push(helper, RELAY_TMP)
                except Exception:
                    _remove_quietly(adb, REMOVE_TMP_COMMAND)    # a push that broke off can leave part of the file
                    raise
                got = _remote_sha(adb, RELAY_TMP)
                if got != self._want:
                    adb.shell(REMOVE_TMP_COMMAND)
                    raise OSError('the relay arrived damaged on the goggles (sha256 %s)' % (got or 'not readable'))
                adb.shell('mv -f %s %s' % (RELAY_TMP, RELAY_REMOTE))
                self.copied = True
            adb.shell('chmod 755 %s' % RELAY_REMOTE)
        except RuntimeError as error:       # Adb.push: adb's own reason
            raise OSError(str(error)) from None

    def _share_back(self):
        share = self._share
        if share is None:
            return
        if self._lost:
            share.abandon()             # the link was lost: no tile command (T2), the warning instead (T5)
        else:
            share.switch_back()

    def _tile_warn(self, text):
        """Number a warning once, even when several incidents have identical text."""
        with self._warn_lock:
            self.tile_warn_seq += 1
            self._latest_tile = (self.tile_warn_seq, text)
            self._tile_incidents.append(self._latest_tile)

    @property
    def tile_warning(self):
        """The first warning still waiting to be handed to the window or helper."""
        with self._warn_lock:
            return self._tile_incidents[0][1] if self._tile_incidents else ''

    def tile_status(self):
        """The latest reason and its own number, read together for repeated helper snapshots."""
        with self._warn_lock:
            return self._latest_tile

    def take_tile_warnings(self, through=None):
        """One consumer per source. Transfer each pending warning once, in order."""
        pending = []
        with self._warn_lock:
            while self._tile_incidents and (through is None or self._tile_incidents[0][0] <= through):
                pending.append(self._tile_incidents.popleft())
        return pending

    def _start(self):
        proc = self._adb.exec_out(RELAY_COMMAND)
        chunks = _Chunks()
        reader = threading.Thread(target=self._read_pipe, args=(proc.stdout, chunks), name='recv-adb-relay',
                                  daemon=True)
        self._proc, self._chunks, self._reader = proc, chunks, reader
        reader.start()

    def _read_pipe(self, pipe, chunks):
        try:
            while True:
                data = pipe.read(65536)
                if not data:
                    break
                chunks.put(data)
        except (OSError, ValueError):
            pass
        finally:
            # Stop can precede the next read of this EOF. A reader that we deliberately
            # stopped for restart or teardown has already been detached by _stop_relay.
            if self._reader is threading.current_thread():
                self._lost = True
            chunks.put(None)

    def restart(self):
        """A new relay (a new session on the goggles: a session that starts DJI's encoder gets an IDR first)."""
        self._stop_relay()
        with self.ingress.lock:
            now = self.ingress.step()       # an event of its own: what it throws away was still wanted until now
            for _unit, (first, last, _passed) in self._units:
                self.ingress.lose(Lost('queued', first, last, now, 1, 1))
            if self._protocol is not None:
                self._protocol.discard()
            self.ingress.discard(self._unread())
            self._buffer = bytearray()
            self._chunks = _Chunks()        # nothing to read, also if the new relay does not start
            self._units.clear()
            self._protocol = None
        self._confirmed_at = None
        self._start()

    def _unread(self):
        return len(self._buffer) + (self._chunks.unread if self._chunks is not None else 0)

    def _still_waiting(self):
        """For self.ingress, under its lock: what arrived and was not given out."""
        return [at[:2] for _unit, at in self._units], self._unread()

    def _accept(self, datagram):
        if self._protocol is None:
            self._protocol = LiveProtocol(session=struct.unpack_from('<H', datagram, 2)[0], ingress=self.ingress)
        before = self._protocol.dropped_units
        result = self._protocol.accept(datagram)
        self.dropped += self._protocol.dropped_units - before
        if result.confirmed and self._confirmed_at is None:
            self.confirmed, self._confirmed_at = True, self._clock()
        if result.video is not None:
            self._had_video = True
            self._units.append((result.video, self._protocol.completed))

    def _next_unit(self):
        with self.ingress.lock:
            if not self._units:
                return None
            unit, at = self._units.popleft()
            self.ingress.give(*at, size=len(unit))
            return unit

    def read(self):
        if self._proc is None:
            raise OSError('the relay is not running')
        if self._units:
            return self._next_unit()
        try:
            chunk = self._chunks.get(timeout=0.25)
        except queue.Empty:
            return None
        if chunk is None:
            self._lost = True
            raise OSError('the relay on the goggles ended (adb exec-out closed)')
        with self.ingress.lock:
            self._buffer += chunk
            self._chunks.add(-len(chunk))
            try:
                datagrams, used = split_datagrams(self._buffer)
            except ValueError as error:
                raise OSError(str(error)) from None
            del self._buffer[:used]
            for datagram in datagrams:
                self._accept(datagram)
            return self._next_unit()

    def waiting_key(self):
        """'tile_off' when the goggles confirmed this session but sent no video for TILE_HINT_S since this source
        opened (the share tile is off: it turns off at every goggles power-on), else ''."""
        at = self._confirmed_at
        if at is None or self._had_video or self._clock() - at < self._hint_s:
            return ''
        return 'tile_off'

    def _stop_relay(self):
        proc, reader, self._proc, self._reader = self._proc, self._reader, None, None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001 - already gone, or it does not end: kill below
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        if reader is not None and reader.ident is not None:
            reader.join(1.0)            # the pipe ends with the process; then it is closed here
        try:
            proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass

    def _remove_relay(self):
        """The relay and a .tmp off the goggles (REMOVE_COMMAND), once per open() that reached the goggles."""
        adb, self._placed = (self._adb if self._placed else None), False
        if adb is not None:
            _remove_quietly(adb, REMOVE_COMMAND)

    def close(self):
        self._stop_relay()              # first the relay ends (with its stdout), then the tile, then its file
        self._share_back()
        self._remove_relay()
