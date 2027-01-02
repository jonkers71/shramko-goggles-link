"""Goggles -> PC on a Mac: RNDIS spoken by the program itself over libusb, with a minimal IPv4/UDP host on top.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

DJI Goggles 3 on *OTG Wired Connection to Computer* expose a RNDIS network function on USB (VID 2CA3,
PID 0020): interface 0 is the RNDIS communication interface (class E0/01/03, one interrupt IN endpoint), interface 1
its CDC data interface (class 0A, one bulk IN and one bulk OUT endpoint). The same composite also carries mass
storage (interface 2) and vendor bulk interfaces (3-7); this module never claims those. The goggles stream H.264
over UDP from 192.168.60.2:9003 to the PC at 192.168.60.1. Windows and Linux have a RNDIS driver and the receiver
uses a normal UDP socket; macOS has none (#263), so there the program speaks RNDIS itself:

    UsbRndisLink   finds the goggles by VID/PID (pyusb, the libusb backend): at the physical USB port when one is
                   named (port= or SHRAMKO_USB_PORT, 'bus 3 port 1.4'; two devices on one VID:PID are refused,
                   never guessed, per CONTRIBUTING.md); claims the RNDIS communication and
                   data interfaces only, runs INITIALIZE, one QUERY (OID_802_3_PERMANENT_ADDRESS, kept for
                   diagnostics) and the packet-filter SET through rndis_session.RndisSession, using
                   SEND_ENCAPSULATED_COMMAND / GET_ENCAPSULATED_RESPONSE control transfers and the RESPONSE_AVAILABLE
                   notification of the interrupt endpoint; then moves Ethernet frames in REMOTE_NDIS_PACKET_MSG on
                   the bulk endpoints. A reader thread does nothing but read bulk IN and queue the transfer, so the
                   next read is already issued while the current one is handled (the IDR burst of ~45 packets).
                   A status thread answers a device KEEPALIVE. close() sends HALT and releases both interfaces.
    Ipv4Host       our MAC (locally administered, random per run) and 192.168.60.1; answers ARP requests for
                   192.168.60.1, resolves 192.168.60.2 by ARP (retry, timeout), sends UDP (with checksum) and
                   receives it: the IPv4 header checksum is verified, fragments are dropped and counted, everything
                   that is not ARP or UDP to us is ignored and counted, malformed frames are counted, never raised.
    UsbUdpSocket   the socket-like object the receive loop uses in place of a UDP socket: sendto, recvfrom (raises
                   socket.timeout after settimeout), settimeout, close, getsockname, and connect/send/recv, which
                   tools/goggles-recv/recv.py's loop calls on its connected socket.

How the session picks it (wired by the receive session, not here): on macOS only, and only when no OS network
adapter already has an address on 192.168.60.x (recv._link_address(GOGGLES_HOST, GOGGLES_PORT) is None), the session
calls ``open_usb_udp_socket(LOCAL_PORT)``, then ``connect((GOGGLES_HOST, GOGGLES_PORT))`` and ``settimeout(0.25)``, and
runs the same receive loop as with a real UDP socket. Errors come out as OSError (UsbNetError), so the loop's
existing "could not reach" / "link ended" handling applies. On Windows and Linux this module is not used.

What goes to the goggles: RNDIS control messages on interface 0 (INITIALIZE, one QUERY, SET of the packet filter,
KEEPALIVE_CMPLT answers, HALT on close) and, on the bulk OUT endpoint of interface 1, only Ethernet frames carrying
ARP for 192.168.60.1/192.168.60.2 or UDP to 192.168.60.2:9003. No vendor request, no DUML, no configuration change,
no other interface.

Not run on a Mac with real goggles: tested only against a fake pyusb device (tests/test_recv_usbnet.py).
"""
import collections
import errno
import os
import queue
import re
import socket
import struct
import threading
import time

try:
    import usb.core
    import usb.util
except ImportError:  # pyusb is needed only when a link is opened (the Mac package ships it)
    usb = None

from gui.recv import rndis, rndis_framing, rndis_session   # one copy, in the program (tools/ imports these)

DJI_VENDOR_ID = 0x2CA3
GOGGLES3_RNDIS_PRODUCT_ID = 0x0020
PC_ADDRESS = '192.168.60.1'
GOGGLES_ADDRESS = '192.168.60.2'
GOGGLES_PORT = 9003

#: Pin the goggles by physical USB port (Goggles 3 and an Integra can share the id 2CA3:0020; the program must
#: refuse to guess, CONTRIBUTING.md). Text form 'bus 3 port 1.4', like our libusb implementation shows a device.
#: The env is the launcher's one, as SHRAMKO_GOGGLES is for --goggles (gui/analog.py GOGGLES_ENV).
USB_PORT_ENV = 'SHRAMKO_USB_PORT'
_PORT_TEXT = re.compile(r'(?:bus\s+(\d+)\s+port\s+|(\d+)[:/])((?:\d+\.)*\d+)')

#: (class, subclass, protocol) of a RNDIS communication interface: wireless controller / RNDIS (the goggles), the
#: CDC ACM vendor form, and the miscellaneous-device form.
RNDIS_COMM_CLASSES = frozenset({(0xE0, 0x01, 0x03), (0x02, 0x02, 0xFF), (0xEF, 0x04, 0x01)})
CDC_DATA_CLASS = 0x0A

#: What the host can receive in one bulk transfer (INITIALIZE MaxTransferSize) and the bulk IN read size.
HOST_MAX_TRANSFER_SIZE = 16384
OID_802_3_PERMANENT_ADDRESS = 0x01010101
#: DIRECTED | ALL_MULTICAST | BROADCAST | PROMISCUOUS, as Linux rndis_host sets it. Promiscuous because our MAC is
#: random, not the address the device reports, so the device must not filter directed frames by its own idea.
PACKET_FILTER = 0x01 | 0x04 | 0x08 | 0x20

_SEND_ENCAPSULATED_COMMAND = 0x00
_GET_ENCAPSULATED_RESPONSE = 0x01
_CLASS_INTERFACE_OUT = 0x21
_CLASS_INTERFACE_IN = 0xA1
_RESPONSE_AVAILABLE = 0x00000001
_RESPONSE_BUFFER = 4096
_QUERY_COMPLETE = 0x80000004
_ENDPOINT_IN = 0x80
_INTERRUPT = 3
_BULK = 2

_ETH_ARP = 0x0806
_ETH_IPV4 = 0x0800
_ETH_MIN_FRAME = 60
_ETH_MAX_FRAME = 1514
_UDP_MAX_PAYLOAD = _ETH_MAX_FRAME - 14 - 20 - 8
_BROADCAST_MAC = b'\xff' * 6

_U32 = struct.Struct('<I')


class UsbNetError(OSError):
    """The USB network link to the goggles could not be opened, or it ended."""


class AmbiguousUsbDevices(UsbNetError):
    """Two or more devices show the goggles' USB id 2CA3:0020 and no physical port was chosen: the program
    refuses to guess which one is yours (CONTRIBUTING.md, safety rules). Keeps errno EINVAL for callers; this
    type -- never the errno or the message text -- is how callers tell a real ambiguity from any other failure
    (#437: only this reason may read as the window's `several` notice)."""


class PortChoiceError(UsbNetError):
    """The user's own choice of a physical port (port= or SHRAMKO_USB_PORT) cannot be honoured: it is not a
    port text (errno EINVAL), or no device of this id sits there any more (errno ENODEV; the cable moved, or
    the bus numbered again). Told apart from an absent device (#437): this reason is the user's own choice, so
    it is worth showing as the window message's detail."""


RndisInterfaces = collections.namedtuple(
    'RndisInterfaces', 'comm notify notify_size data data_alt bulk_in bulk_out out_packet_size')


def _endpoint(interface, direction_in, kind):
    for ep in interface.endpoints():
        if bool(ep.bEndpointAddress & _ENDPOINT_IN) == direction_in and (ep.bmAttributes & 0x03) == kind:
            return ep
    return None


def find_rndis_interfaces(configuration):
    """The RNDIS communication and data interfaces of an active configuration, or UsbNetError.

    Only descriptors are read. The data interface is the CDC data interface right after the communication interface
    (the usual union layout), else the next CDC data interface; its first alternate setting with a bulk IN and a bulk
    OUT endpoint is used. Mass storage and vendor interfaces are never chosen.
    """
    interfaces = list(configuration)
    comm = None
    for intf in interfaces:
        triple = (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol)
        if triple in RNDIS_COMM_CLASSES and intf.bAlternateSetting == 0:
            notify = _endpoint(intf, True, _INTERRUPT)
            if notify is not None:
                comm = intf
                break
    if comm is None:
        raise UsbNetError(errno.ENODEV, 'The goggles show no RNDIS interface '
                                        '(is "OTG Wired Connection to Computer" on?)')
    number = comm.bInterfaceNumber
    candidates = sorted(
        (i for i in interfaces if i.bInterfaceClass == CDC_DATA_CLASS and i.bInterfaceNumber > number),
        key=lambda i: (i.bInterfaceNumber != number + 1, i.bInterfaceNumber, i.bAlternateSetting))
    for intf in candidates:
        bulk_in, bulk_out = _endpoint(intf, True, _BULK), _endpoint(intf, False, _BULK)
        if bulk_in is not None and bulk_out is not None:
            return RndisInterfaces(
                comm=number, notify=notify.bEndpointAddress, notify_size=max(8, notify.wMaxPacketSize),
                data=intf.bInterfaceNumber, data_alt=intf.bAlternateSetting,
                bulk_in=bulk_in.bEndpointAddress, bulk_out=bulk_out.bEndpointAddress,
                out_packet_size=bulk_out.wMaxPacketSize or 512)
    raise UsbNetError(errno.ENODEV, 'The goggles show no RNDIS data interface with bulk endpoints')


def _device_port(device):
    """The physical position of a pyusb device as (bus, port_numbers), or None if this pyusb cannot report it."""
    bus = getattr(device, 'bus', None)
    ports = getattr(device, 'port_numbers', None)
    if bus is None or not ports:
        return None
    return int(bus), tuple(int(p) for p in ports)


def format_usb_port(bus, port_numbers):
    """'bus 3 port 1.4': the text form of a physical position (the same one our libusb implementation shows)."""
    return 'bus %d port %s' % (int(bus), '.'.join(str(int(p)) for p in port_numbers))


def _where(found):
    """Where these devices sit: 'bus 3 port 1.4' each, or 'position unknown' if this pyusb cannot report it."""
    places = []
    for device in found:
        port = _device_port(device)
        places.append(format_usb_port(*port) if port is not None else 'position unknown')
    return ', '.join(places)


def parse_usb_port(text):
    """'bus 3 port 1.4' or '3:1.4' (also a (bus, port_numbers) pair) -> (3, (1, 4)); EINVAL when it is none of them."""
    if not isinstance(text, str):
        try:
            bus, ports = text
            text = format_usb_port(bus, ports)          # int()/iteration of junk stays inside the guard
        except (TypeError, ValueError):
            raise PortChoiceError(errno.EINVAL, f'Not a USB port ("bus 3 port 1.4" or "3:1.4"): {text!r}') from None
    match = _PORT_TEXT.fullmatch(text.strip())
    if match is None:
        raise PortChoiceError(errno.EINVAL, f'Not a USB port ("bus 3 port 1.4" or "3:1.4"): {text!r}')
    return int(match.group(1) or match.group(2)), tuple(int(p) for p in match.group(3).split('.'))


def find_goggles(backend=None, port=None):
    """The goggles' USB device (VID 2CA3, PID 0020), or UsbNetError. Nothing is opened or claimed.

    `port` takes the device at that physical position: 'bus 3 port 1.4' (or '3:1.4', or a (bus, port_numbers)
    pair, the numbers pyusb reports as device.bus and device.port_numbers); with no `port` given, USB_PORT_ENV
    is asked. With neither: one device on the bus id is the goggles, two are refused with their ports listed
    rather than guessed (CONTRIBUTING.md, safety rules) -- name one of them there and the choice is explicit.
    """
    return _select(backend, port)[0]


class UsbSelection:
    """One consented Start. Keep the physical position across service attempts, fallback and open."""

    def __init__(self, port=None):
        self.port = port
        self.locations = ''

    def device(self, backend=None):
        """Resolve again just before acquisition, handing the selected device directly to the link."""
        device, locations = _select(backend, self.port)
        if locations and not os.environ.get(USB_PORT_ENV, '').strip():
            raise AmbiguousUsbDevices(errno.EINVAL, f'Multiple goggles on USB ({locations}). Connect only one.')
        self.port, self.locations = _device_port(device), locations
        return device

    def check(self, backend=None):
        """Read descriptors only. Return all locations when an explicit choice resolved several candidates."""
        try:
            self.device(backend)
        except (AmbiguousUsbDevices, PortChoiceError):
            raise
        except UsbNetError as error:
            pin = self.port or os.environ.get(USB_PORT_ENV, '').strip()
            if pin:
                where = format_usb_port(*parse_usb_port(pin))
                raise PortChoiceError(errno.ENODEV, f'Cannot confirm the choice at {where}. {error.strerror}') from error
            return ''  # absent device or driver and no choice: preserve the waiting / setup diagnostic
        return self.locations


def _select(backend, port):
    if usb is None:
        raise UsbNetError(errno.ENODEV, 'pyusb is not installed, so the goggles cannot be reached over USB')
    if port is None and os.environ.get(USB_PORT_ENV, '').strip():
        port = os.environ[USB_PORT_ENV]
    if port is not None:
        port = parse_usb_port(port)
    try:
        found = list(usb.core.find(idVendor=DJI_VENDOR_ID, idProduct=GOGGLES3_RNDIS_PRODUCT_ID,
                                   find_all=True, backend=backend))
    except usb.core.NoBackendError as exc:
        raise UsbNetError(errno.ENODEV, 'libusb was not found, so the goggles cannot be reached over USB') from exc
    if not found:
        raise UsbNetError(errno.ENODEV, 'No DJI Goggles 3 network link on USB (2CA3:0020). '
                                        'Turn on "OTG Wired Connection to Computer" with the cable out, '
                                        'then "Share Liveview to Mobile Device via Wi-Fi".')
    if port is not None:
        matches = [device for device in found if _device_port(device) == port]
        if len(matches) > 1:
            raise AmbiguousUsbDevices(errno.EINVAL, 'More than one match at %s. Connect only one.' % _where(matches))
        if matches:
            return matches[0], _where(found) if len(found) > 1 else ''
        raise PortChoiceError(errno.ENODEV, f'The goggles are not on {format_usb_port(*port)} (cable moved, or the '
                                            f'bus numbered again differently since); where this id is now: '
                                            f'{_where(found)}.')
    if len(found) > 1:
        raise AmbiguousUsbDevices(errno.EINVAL,
                                  f"{len(found)} devices show the goggles' USB id 2CA3:0020 "
                                  f"({_where(found)}): the program does not guess which one is yours. "
                                  f"To choose one, set the environment variable {USB_PORT_ENV} to your "
                                  f"goggles' port before starting, e.g. {USB_PORT_ENV}=\"bus 3 port 1.4\".")
    return found[0], ''


def _message_type(message):
    return _U32.unpack_from(message)[0]


def _salvage(buffer):
    """The whole RNDIS messages in front of the first header that cannot be trusted."""
    messages, offset = [], 0
    while len(buffer) - offset >= 8:
        length = _U32.unpack_from(buffer, offset + 4)[0]
        if length < 8 or len(buffer) - offset < length:
            break
        messages.append(buffer[offset:offset + length])
        offset += length
    return messages


class UsbRndisLink:
    """One RNDIS session with the goggles over libusb: control plane, then Ethernet frames on the bulk endpoints.

    `device` is a pyusb device (tests pass a fake); None finds the goggles by VID/PID, at `port` when one is named
    ('bus 3 port 1.4', see find_goggles). Not thread-safe for several consumers: one thread calls recv_frames();
    send_frame() may be called from another.
    """

    READ_TIMEOUT_MS = 250       # bulk IN read slice; a timeout only re-issues the read
    STATUS_TIMEOUT_MS = 250     # interrupt IN read slice of the status thread
    WRITE_TIMEOUT_MS = 1000
    NOTIFY_WAIT = 0.5           # how long a control exchange waits for RESPONSE_AVAILABLE before polling

    def __init__(self, device=None, *, backend=None, port=None,
                 control_timeout=rndis_session.USB_CONTROL_TIMEOUT_SECONDS,
                 host_max_transfer_size=HOST_MAX_TRANSFER_SIZE, rx_queue_limit=4096):
        self._device = device
        self._backend = backend
        self._port = port
        self._control_timeout = float(control_timeout)
        self._dev = None
        self._ifs = None
        self._claimed = []
        self._detached = []
        self.released = []
        self._session = rndis_session.RndisSession(host_max_transfer_size=host_max_transfer_size)
        self._next_query_id = 0x40000001
        self._rx = queue.Queue(maxsize=rx_queue_limit)
        self._pending = b''
        self._stop = threading.Event()
        self._threads = []
        self._error = None
        self._closed = False
        self._write_lock = threading.Lock()
        self._control_lock = threading.Lock()
        self.device_mac = None
        self.media_connected = None
        self.stats = collections.Counter()

    # -- read-only view ---------------------------------------------------------------------------------------

    @property
    def session(self):
        return self._session

    @property
    def interfaces(self):
        return self._ifs

    @property
    def claimed(self):
        return tuple(self._claimed)

    @property
    def threads(self):
        return tuple(self._threads)

    # -- open and close ---------------------------------------------------------------------------------------

    def open(self):
        """Find and claim the RNDIS interfaces, run the control handshake, start the reader. Returns self."""
        if self._dev is not None or self._closed:
            raise UsbNetError(errno.EBADF, 'This USB link was already opened')
        if usb is None:
            raise UsbNetError(errno.ENODEV, 'pyusb is not installed, so the goggles cannot be reached over USB')
        self._dev = self._device if self._device is not None else find_goggles(self._backend, self._port)
        try:
            try:
                configuration = self._dev.get_active_configuration()
            except usb.core.USBError as exc:
                raise UsbNetError(errno.EIO, f'Cannot read the goggles\' USB configuration: {exc}') from exc
            self._ifs = find_rndis_interfaces(configuration)
            self._claim()
            self._initialize()
        except BaseException:
            self.close()
            raise
        self._threads = [threading.Thread(target=self._read_loop, name='usbnet-bulk-in', daemon=True),
                         threading.Thread(target=self._status_loop, name='usbnet-status', daemon=True)]
        for thread in self._threads:
            thread.start()
        return self

    def _claim(self):
        for number in (self._ifs.comm, self._ifs.data):
            try:
                if self._dev.is_kernel_driver_active(number):
                    self._dev.detach_kernel_driver(number)
                    self._detached.append(number)
            except (NotImplementedError, usb.core.USBError):
                pass
            try:
                usb.util.claim_interface(self._dev, number)
            except usb.core.USBError as exc:
                raise UsbNetError(errno.EBUSY, f'Cannot claim the goggles\' USB interface {number} '
                                               f'(another program may hold it): {exc}') from exc
            self._claimed.append(number)
        if self._ifs.data_alt:
            self._dev.set_interface_altsetting(interface=self._ifs.data, alternate_setting=self._ifs.data_alt)

    def close(self):
        """Stop the threads, send HALT when the session is up, release the two interfaces. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=2.0)
        if self._error is None:
            self._error = UsbNetError(errno.EBADF, 'The USB link to the goggles is closed')
        try:
            self._rx.put_nowait(None)
        except queue.Full:
            pass
        if self._dev is None:
            return
        if self._session.state in (rndis_session.SessionState.INITIALIZED, rndis_session.SessionState.CONFIGURING,
                                   rndis_session.SessionState.READY, rndis_session.SessionState.RESETTING):
            try:
                self._send_control(self._session.halt())
            except (OSError, ValueError):
                pass
        for number in reversed(self._claimed):
            try:
                usb.util.release_interface(self._dev, number)
                self.released.append(number)
            except usb.core.USBError:
                pass
        for number in self._detached:
            try:
                self._dev.attach_kernel_driver(number)
            except (NotImplementedError, usb.core.USBError):
                pass
        try:
            usb.util.dispose_resources(self._dev)
        except usb.core.USBError:
            pass

    # -- control plane ----------------------------------------------------------------------------------------

    def _initialize(self):
        session = self._session
        self._exchange(session.initialize(), lambda: session.state is not rndis_session.SessionState.INITIALIZING,
                       'INITIALIZE')
        information = self._query(OID_802_3_PERMANENT_ADDRESS)
        if information is not None and len(information) == 6:
            self.device_mac = information
        self._exchange(session.configure_packet_filter(PACKET_FILTER),
                       lambda: session.state is not rndis_session.SessionState.CONFIGURING, 'SET packet filter')
        if session.state is not rndis_session.SessionState.READY:
            raise UsbNetError(errno.EPROTO, f'The RNDIS session is {session.state.value}, not ready')

    def _query(self, oid):
        request_id = self._next_query_id
        self._next_query_id += 1
        result = []

        def on_query(reply):
            try:
                complete = rndis.unpack_query_complete(reply)
            except ValueError as exc:
                raise UsbNetError(errno.EPROTO, f'Invalid RNDIS QUERY_CMPLT: {exc}') from exc
            if complete.request_id != request_id:
                raise UsbNetError(errno.EPROTO, 'RNDIS QUERY_CMPLT for another request')
            result.append(complete)

        self._exchange(rndis.pack_query(request_id, oid), lambda: bool(result), 'QUERY', on_query=on_query)
        if result[0].status != rndis_session.RNDIS_STATUS_SUCCESS:
            self.stats['query_failed'] += 1
            return None
        return result[0].information

    def _exchange(self, message, done, what, *, on_query=None):
        """Send one control message and handle device messages until done() or the control timeout."""
        with self._control_lock:
            self._send_control(message)
            deadline = time.monotonic() + self._control_timeout
            while True:
                self._wait_notification(min(self.NOTIFY_WAIT, max(0.0, deadline - time.monotonic())))
                while True:
                    reply = self._get_response()
                    if reply is None:
                        break
                    if on_query is not None and _message_type(reply) == _QUERY_COMPLETE:
                        on_query(reply)
                    else:
                        self._device_message(reply)
                    if done():
                        return
                if time.monotonic() >= deadline:
                    if self._session.outstanding_operation is not None:
                        self._session.timeout()
                    raise UsbNetError(errno.ETIMEDOUT, f'The goggles did not answer RNDIS {what} '
                                                       f'in {self._control_timeout:.0f} s')

    def _device_message(self, reply):
        try:
            event = self._session.handle_message(reply)
        except rndis_session.SessionError as exc:
            raise UsbNetError(errno.EPROTO, f'RNDIS: {exc}') from exc
        kind = event.kind
        if event.reply:
            self._send_control(event.reply)
            self.stats['device_keepalives'] += 1
        if kind is rndis_session.SessionEventKind.INDICATE_STATUS:
            self.stats['status_indications'] += 1
            if event.status == rndis_session.RNDIS_STATUS_MEDIA_CONNECT:
                self.media_connected = True
            elif event.status == rndis_session.RNDIS_STATUS_MEDIA_DISCONNECT:
                self.media_connected = False
        elif kind is rndis_session.SessionEventKind.HALTED:
            raise UsbNetError(errno.ENETDOWN, 'The goggles ended the RNDIS session (HALT)')
        return event

    def _send_control(self, message):
        try:
            self._dev.ctrl_transfer(_CLASS_INTERFACE_OUT, _SEND_ENCAPSULATED_COMMAND, 0, self._ifs.comm, message,
                                    timeout=int(self._control_timeout * 1000))
        except usb.core.USBError as exc:
            raise UsbNetError(errno.EIO, f'RNDIS control transfer failed: {exc}') from exc

    def _get_response(self):
        """One device control message, or None when the device has none queued (one zero byte, a stall)."""
        try:
            data = bytes(self._dev.ctrl_transfer(_CLASS_INTERFACE_IN, _GET_ENCAPSULATED_RESPONSE, 0, self._ifs.comm,
                                                 _RESPONSE_BUFFER, timeout=int(self._control_timeout * 1000)))
        except usb.core.USBError:
            return None
        if len(data) < 8:
            return None
        length = _U32.unpack_from(data, 4)[0]
        return data[:length] if 8 <= length <= len(data) else data

    def _wait_notification(self, seconds):
        if seconds <= 0:
            return
        try:
            self._dev.read(self._ifs.notify, self._ifs.notify_size, timeout=max(1, int(seconds * 1000)))
        except usb.core.USBError:
            pass    # no notification: poll GET_ENCAPSULATED_RESPONSE anyway, as Linux rndis_host does

    def _status_loop(self):
        """Answer device control messages (KEEPALIVE, INDICATE_STATUS, HALT) announced on the interrupt endpoint."""
        while not self._stop.is_set():
            try:
                note = bytes(self._dev.read(self._ifs.notify, self._ifs.notify_size, timeout=self.STATUS_TIMEOUT_MS))
            except usb.core.USBTimeoutError:
                continue
            except usb.core.USBError:
                if not self._stop.is_set():
                    self.stats['status_errors'] += 1
                return
            if len(note) < 4 or _U32.unpack_from(note)[0] != _RESPONSE_AVAILABLE:
                continue
            try:
                with self._control_lock:
                    while not self._stop.is_set():
                        reply = self._get_response()
                        if reply is None:
                            break
                        self._device_message(reply)
            except UsbNetError as exc:
                self._fail(str(exc))
                return

    # -- data plane -------------------------------------------------------------------------------------------

    def _fail(self, detail):
        if self._error is None:
            self._error = UsbNetError(errno.ENETDOWN, f'The USB link to the goggles ended: {detail}')
        self._stop.set()
        try:
            self._rx.put_nowait(None)
        except queue.Full:
            pass

    def _read_loop(self):
        """Read bulk IN and queue each transfer as it is; the next read is issued before anyone handles it."""
        size = self._session.receive_transfer_limit
        while not self._stop.is_set():
            try:
                data = self._dev.read(self._ifs.bulk_in, size, timeout=self.READ_TIMEOUT_MS)
            except usb.core.USBTimeoutError:
                continue
            except usb.core.USBError as exc:
                if not self._stop.is_set():
                    self._fail(f'USB read failed: {exc}')
                return
            try:
                self._rx.put_nowait(bytes(data))
            except queue.Full:
                self.stats['rx_queue_overflow'] += 1

    def recv_frames(self, timeout):
        """The Ethernet frames of the next queued bulk transfer; [] when none came within `timeout` seconds.

        Raises UsbNetError when the link has ended (after the transfers read before the end were handed out).
        """
        try:
            data = self._rx.get(timeout=timeout) if timeout and timeout > 0 else self._rx.get_nowait()
        except queue.Empty:
            if self._error is not None:
                raise self._error from None
            return []
        if data is None:
            raise self._error or UsbNetError(errno.EBADF, 'The USB link to the goggles is closed')
        return self.frames_of(data)

    def frames_of(self, data):
        """Split one bulk transfer into Ethernet frames; bad messages are counted in stats, never raised.

        A transfer that filled the whole read buffer may continue in the next one, so its incomplete tail is kept;
        any other transfer holds whole messages only (the device honours our MaxTransferSize), so a tail of fewer
        than 8 zero bytes is the short-packet pad and anything else is a truncated message.
        """
        self.stats['rx_transfers'] += 1
        full = len(data) == self._session.receive_transfer_limit
        try:
            framed = rndis_framing.split_messages(data, self._pending,
                                                  max_message_bytes=self._session.receive_transfer_limit)
            messages, tail = framed.messages, framed.pending
        except rndis_framing.FramingError:
            self.stats['rx_malformed'] += 1
            messages, tail = _salvage(self._pending + data), b''
        self._pending = b''
        if tail:
            if full:
                self._pending = tail
            elif len(tail) < 8 and not any(tail):
                self.stats['rx_padding'] += 1
            else:
                self.stats['rx_malformed'] += 1
        frames = []
        for message in messages:
            if _message_type(message) != rndis_session.PACKET_MESSAGE_TYPE:
                self.stats['rx_non_packet'] += 1
                continue
            try:
                frames.append(rndis.unpack_packet(message))
            except ValueError:
                self.stats['rx_malformed'] += 1
        self.stats['rx_frames'] += len(frames)
        return frames

    def send_frame(self, frame):
        """Send one Ethernet frame (padded to 60 bytes) in a REMOTE_NDIS_PACKET_MSG on the bulk OUT endpoint."""
        if self._error is not None:
            raise self._error
        if self._dev is None or self._ifs is None:
            raise UsbNetError(errno.EBADF, 'The USB link to the goggles is not open')
        if len(frame) > _ETH_MAX_FRAME:
            raise UsbNetError(errno.EMSGSIZE, 'Ethernet frame too long')
        if len(frame) < _ETH_MIN_FRAME:
            frame = frame + bytes(_ETH_MIN_FRAME - len(frame))
        message = rndis.pack_packet(frame)
        limit = self._session.send_transfer_limit
        if limit is not None and len(message) > limit:
            raise UsbNetError(errno.EMSGSIZE, f'RNDIS message of {len(message)} bytes exceeds the device limit {limit}')
        if len(message) % self._ifs.out_packet_size == 0:
            message += b'\x00'      # end the transfer with a short packet, as Linux rndis_host does
        with self._write_lock:
            try:
                self._dev.write(self._ifs.bulk_out, message, timeout=self.WRITE_TIMEOUT_MS)
            except usb.core.USBError as exc:
                raise UsbNetError(errno.EIO, f'USB write to the goggles failed: {exc}') from exc
        self.stats['tx_frames'] += 1


def internet_checksum(data):
    """RFC 1071 one's-complement checksum; 0 when computed over data that already carries a valid checksum."""
    if len(data) % 2:
        data = bytes(data) + b'\x00'
    total = sum(struct.unpack('!%dH' % (len(data) // 2), data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def random_local_mac():
    """A random unicast, locally administered MAC address (new every run)."""
    mac = bytearray(os.urandom(6))
    mac[0] = (mac[0] & 0xFC) | 0x02
    return bytes(mac)


class _Resolving:
    __slots__ = ('deadline', 'last_sent', 'packets')

    def __init__(self, deadline):
        self.deadline = deadline
        self.last_sent = 0.0
        self.packets = []


class Ipv4Host:
    """A minimal IPv4 host on one Ethernet link: ARP both ways and UDP, nothing else.

    `peers` are the only addresses it will ARP for or send UDP to (192.168.60.2 by default).
    """

    PENDING_PER_PEER = 3

    def __init__(self, link, *, address=PC_ADDRESS, mac=None, peers=(GOGGLES_ADDRESS,), arp_timeout=3.0,
                 arp_interval=0.5):
        self.link = link
        self.address = address
        self.mac = mac if mac is not None else random_local_mac()
        self._ip = socket.inet_aton(address)
        self._peers = frozenset(socket.inet_aton(p) for p in peers)
        self._arp_timeout = float(arp_timeout)
        self._arp_interval = float(arp_interval)
        self._arp = {}
        self._resolving = {}
        self._sockets = {}
        self._ident = int.from_bytes(os.urandom(2), 'big')
        self._lock = threading.RLock()
        self.stats = collections.Counter()

    # -- sockets ----------------------------------------------------------------------------------------------

    def bind(self, port, sock):
        with self._lock:
            if port in self._sockets:
                raise OSError(errno.EADDRINUSE, 'Address already in use')
            self._sockets[port] = sock

    def unbind(self, port):
        with self._lock:
            self._sockets.pop(port, None)

    def close(self):
        self.link.close()

    def check_peer(self, address):
        """The 4-byte address, or PermissionError when this host must not talk to it."""
        try:
            ip = socket.inet_aton(address)
        except (OSError, TypeError) as exc:
            raise OSError(errno.EINVAL, f'Not an IPv4 address: {address!r}') from exc
        if ip not in self._peers:
            raise PermissionError(errno.EACCES, f'Only the goggles ({", ".join(sorted(map(socket.inet_ntoa, self._peers)))}) '
                                                f'are reachable over this USB link, not {address}')
        return ip

    # -- receive ----------------------------------------------------------------------------------------------

    def poll(self, timeout):
        """Handle the next bulk transfer (waiting up to `timeout` s) and run the ARP retry timer."""
        with self._lock:
            for frame in self.link.recv_frames(timeout):
                self.handle_frame(frame)
            self._arp_tick(time.monotonic())

    def handle_frame(self, frame):
        if len(frame) < 14:
            self.stats['malformed'] += 1
            return
        ethertype = struct.unpack_from('!H', frame, 12)[0]
        if ethertype == _ETH_ARP:
            self._handle_arp(frame[14:])
        elif ethertype == _ETH_IPV4:
            self._handle_ipv4(frame[14:])
        else:
            self.stats['ignored'] += 1

    def _handle_arp(self, p):
        if len(p) < 28:
            self.stats['malformed'] += 1
            return
        htype, ptype, hlen, plen, oper = struct.unpack_from('!HHBBH', p)
        if (htype, ptype, hlen, plen) != (1, _ETH_IPV4, 6, 4):
            self.stats['ignored'] += 1
            return
        sha, spa, tpa = p[8:14], p[14:18], p[24:28]
        unicast = not (sha[0] & 1) and any(sha)
        if unicast and (spa in self._arp or spa in self._resolving):
            self._learn(spa, sha)
        if tpa != self._ip:
            self.stats['ignored'] += 1
            return
        if unicast and spa in self._peers:
            self._learn(spa, sha)
        if oper == 1 and unicast:
            reply = struct.pack('!HHBBH6s4s6s4s', 1, _ETH_IPV4, 6, 4, 2, self.mac, self._ip, sha, spa)
            self.link.send_frame(sha + self.mac + struct.pack('!H', _ETH_ARP) + reply)
            self.stats['arp_replies'] += 1

    def _learn(self, ip, mac):
        self._arp[ip] = bytes(mac)
        pending = self._resolving.pop(ip, None)
        if pending is not None:
            self.stats['arp_resolved'] += 1
            for packet in pending.packets:
                self._send_ipv4(mac, packet)

    def _handle_ipv4(self, p):
        if len(p) < 20:
            self.stats['malformed'] += 1
            return
        version, ihl = p[0] >> 4, (p[0] & 0x0F) * 4
        total = struct.unpack_from('!H', p, 2)[0]
        if version != 4 or ihl < 20 or total < ihl or total > len(p):
            self.stats['malformed'] += 1
            return
        if internet_checksum(p[:ihl]) != 0:
            self.stats['bad_ip_checksum'] += 1
            return
        if struct.unpack_from('!H', p, 6)[0] & 0x3FFF:     # More Fragments, or a fragment offset
            self.stats['fragments_dropped'] += 1
            return
        if p[9] != 17 or p[16:20] != self._ip:
            self.stats['ignored'] += 1
            return
        udp = p[ihl:total]
        if len(udp) < 8:
            self.stats['malformed'] += 1
            return
        src_port, dst_port, length = struct.unpack_from('!HHH', udp)
        if length < 8 or length > len(udp):
            self.stats['malformed'] += 1
            return
        sock = self._sockets.get(dst_port)
        if sock is None:
            self.stats['udp_no_socket'] += 1
            return
        self.stats['udp_received'] += 1
        sock.deliver(bytes(udp[8:length]), (socket.inet_ntoa(p[12:16]), src_port))

    # -- ARP --------------------------------------------------------------------------------------------------

    def _send_arp_request(self, ip, entry, now):
        request = struct.pack('!HHBBH6s4s6s4s', 1, _ETH_IPV4, 6, 4, 1, self.mac, self._ip, bytes(6), ip)
        self.link.send_frame(_BROADCAST_MAC + self.mac + struct.pack('!H', _ETH_ARP) + request)
        entry.last_sent = now
        self.stats['arp_requests'] += 1

    def _start_resolving(self, ip, timeout):
        now = time.monotonic()
        entry = self._resolving.get(ip)
        if entry is None:
            entry = self._resolving[ip] = _Resolving(now + timeout)
            self._send_arp_request(ip, entry, now)
        else:
            entry.deadline = max(entry.deadline, now + timeout)
        return entry

    def _arp_tick(self, now):
        for ip, entry in list(self._resolving.items()):
            if now >= entry.deadline:
                del self._resolving[ip]
                self.stats['arp_failures'] += 1
                self.stats['tx_dropped_unresolved'] += len(entry.packets)
            elif now - entry.last_sent >= self._arp_interval:
                self._send_arp_request(ip, entry, now)

    def resolve(self, address, timeout=None):
        """The MAC of `address` (one of the peers), asking by ARP every arp_interval; socket.timeout when silent."""
        ip = self.check_peer(address)
        timeout = self._arp_timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + timeout
        with self._lock:
            if ip in self._arp:
                return self._arp[ip]
            self._start_resolving(ip, timeout)
        while True:
            with self._lock:
                if ip in self._arp:
                    return self._arp[ip]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    if self._resolving.pop(ip, None) is not None:
                        self.stats['arp_failures'] += 1
                raise socket.timeout(f'No ARP answer from {address} in {timeout:g} s')
            self.poll(min(remaining, 0.05))

    # -- send -------------------------------------------------------------------------------------------------

    def send_udp(self, src_port, address, dst_port, payload):
        """Send one UDP datagram; while the peer's MAC is unknown it waits (at most 3) for the ARP answer."""
        ip = self.check_peer(address)
        if len(payload) > _UDP_MAX_PAYLOAD:
            raise OSError(errno.EMSGSIZE, 'Message too long')
        with self._lock:
            packet = self._ipv4_udp(src_port, ip, dst_port, payload)
            mac = self._arp.get(ip)
            if mac is not None:
                self._send_ipv4(mac, packet)
                return len(payload)
            entry = self._start_resolving(ip, self._arp_timeout)
            if len(entry.packets) < self.PENDING_PER_PEER:
                entry.packets.append(packet)
            else:
                self.stats['tx_dropped_unresolved'] += 1
        return len(payload)

    def _ipv4_udp(self, src_port, dst_ip, dst_port, payload):
        length = 8 + len(payload)
        udp = struct.pack('!HHHH', src_port, dst_port, length, 0) + payload
        pseudo = self._ip + dst_ip + struct.pack('!BBH', 0, 17, length)
        checksum = internet_checksum(pseudo + udp) or 0xFFFF
        udp = udp[:6] + struct.pack('!H', checksum) + udp[8:]
        self._ident = (self._ident + 1) & 0xFFFF
        header = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + length, self._ident, 0x4000, 64, 17, 0,
                             self._ip, dst_ip)
        header = header[:10] + struct.pack('!H', internet_checksum(header)) + header[12:]
        return header + udp

    def _send_ipv4(self, mac, packet):
        self.link.send_frame(mac + self.mac + struct.pack('!H', _ETH_IPV4) + packet)
        self.stats['udp_sent'] += 1


class UsbUdpSocket:
    """A UDP socket bound to (192.168.60.1, local_port) on the USB link: what the receive loop needs of a socket.

    sendto/send never block on ARP: until the goggles answer, a few datagrams wait and go out with the answer.
    recvfrom/recv raise socket.timeout after settimeout(s) (BlockingIOError for 0) and UsbNetError (an OSError)
    when the USB link ended. A connected socket hears only its peer, like a connected UDP socket.
    """

    family = socket.AF_INET
    type = socket.SOCK_DGRAM

    def __init__(self, host, local_port, *, owns_host=True, queue_limit=8192):
        self._host = host
        self._port = int(local_port)
        self._owns_host = owns_host
        self._queue = collections.deque()
        self._queue_limit = queue_limit
        self._timeout = None
        self._peer = None
        self._closed = False
        self.dropped = 0
        host.bind(self._port, self)

    @property
    def host(self):
        return self._host

    @property
    def stats(self):
        """Counters of the link, the IPv4 host and this socket in one dict."""
        merged = collections.Counter(self._host.link.stats)
        merged.update(self._host.stats)
        merged['socket_dropped'] = self.dropped
        return dict(merged)

    def _check_open(self):
        if self._closed:
            raise OSError(errno.EBADF, 'Bad file descriptor')

    def settimeout(self, value):
        if value is not None and value < 0:
            raise ValueError('Timeout value out of range')
        self._timeout = None if value is None else float(value)

    def gettimeout(self):
        return self._timeout

    def setblocking(self, flag):
        self.settimeout(None if flag else 0.0)

    def getsockname(self):
        return (self._host.address, self._port)

    def getpeername(self):
        if self._peer is None:
            raise OSError(errno.ENOTCONN, 'Socket is not connected')
        return self._peer

    def connect(self, address):
        self._check_open()
        host, port = address
        self._peer = (socket.inet_ntoa(self._host.check_peer(host)), int(port))

    def sendto(self, data, address):
        self._check_open()
        return self._host.send_udp(self._port, address[0], int(address[1]), bytes(data))

    def send(self, data):
        if self._peer is None:
            self._check_open()
            raise OSError(errno.EDESTADDRREQ, 'Destination address required')
        return self.sendto(data, self._peer)

    def deliver(self, data, address):
        """Called by the host for each datagram to our port."""
        if self._peer is not None and address != self._peer:
            self._host.stats['udp_not_peer'] += 1
            return
        if len(self._queue) >= self._queue_limit:
            self.dropped += 1
            return
        self._queue.append((data, address))

    def recvfrom(self, bufsize):
        self._check_open()
        if self._timeout == 0:
            if not self._queue:
                self._host.poll(0)
            if not self._queue:
                raise BlockingIOError(errno.EAGAIN, 'Resource temporarily unavailable')
        deadline = None if self._timeout is None else time.monotonic() + self._timeout
        while not self._queue:
            wait = 0.05
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout('timed out')
                wait = min(remaining, wait)
            self._host.poll(wait)
            self._check_open()
        data, address = self._queue.popleft()
        return data[:bufsize], address

    def recv(self, bufsize):
        return self.recvfrom(bufsize)[0]

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._host.unbind(self._port)
        self._queue.clear()
        if self._owns_host:
            self._host.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_usb_udp_socket(local_port, *, device=None, backend=None, port=None, mac=None,
                        control_timeout=rndis_session.USB_CONTROL_TIMEOUT_SECONDS):
    """Open the goggles' RNDIS link over libusb and return a UsbUdpSocket bound to (192.168.60.1, local_port).

    `port` (see find_goggles) takes the goggles at that physical USB position; without it, USB_PORT_ENV is asked.
    Raises UsbNetError (an OSError) when the goggles are not on USB, pyusb/libusb is missing, an interface is held by
    another program, or the RNDIS handshake fails. Closing the socket closes the link.
    """
    link = UsbRndisLink(device, backend=backend, port=port, control_timeout=control_timeout).open()
    try:
        return UsbUdpSocket(Ipv4Host(link, mac=mac), local_port)
    except BaseException:
        link.close()
        raise
