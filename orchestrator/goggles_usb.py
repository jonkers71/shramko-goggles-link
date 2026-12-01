"""USB transport for the DJI Goggles 3 DUML link.

The one thing this module has to do on a stock (not yet enabled) pair of goggles is to send a
short DUML command over the bulk interface MI_04 (endpoints 0x04 OUT / 0x85 IN). On Windows
that interface can sit on several different drivers depending on what the PC has seen before,
and every one of them is supported here:

  libusb0_device   DJI Assistant 2 from August 2023 on (driver pack 5.x, libusb0_device.dll)
  libusb0_dji      older DJI Assistant 2 (driver pack 4.x, libusb0_dji.dll)
  libusb0          stock libusb-win32 (for example installed with Zadig)
  WINUSB           Microsoft's in-box WinUSB (Zadig, or bound by this program on a PC that has
                   no DJI software at all - see winpnp.bind_winusb)
  (none)           no driver yet -> NoDriver, the launcher binds WinUSB and comes back

detect()  - read-only handshake, returns model + firmware (does NOT change state)
enable()  - run the adb-enable plan (temporary root; the goggles re-enumerate)

DUML handshake/enable flow ported from grom-labs/toolya cli/src/usb.rs (AGPL-3.0). The device
structure of DJI's libusb0 fork follows Ammaar-Alam/goggles-bridge usb_transport.py (GPL-3.0).
"""
import ctypes as C
import errno
import os
import sys
import time

import duml

DRAIN_MS = 200
HS_MS = 300
SCAN_MS = 150
ENABLE_WAIT_MS = 5000
EP_OUT = 0x04
EP_IN = 0x85
DUML_MI = 4


class NotConnected(RuntimeError):
    """The goggles are not on USB at all."""


class NoDriver(RuntimeError):
    """The goggles are connected but the DUML interface has no usable driver."""

    def __init__(self, instance_id, why):
        RuntimeError.__init__(self, why)
        self.instance_id = instance_id


class UsbBusy(RuntimeError):
    """Another program (DJI Assistant 2, usually) holds the DUML interface."""


class UsbGone(RuntimeError):
    """The device went away mid-transfer - what a successful enable looks like."""


# ---------------------------------------------------------------------------------------------
# Link 1: libusb-win32 family (DJI's two forks and the stock one) through PyUSB's libusb0 backend
# ---------------------------------------------------------------------------------------------

def _system32(name):
    for root in (os.environ.get('SystemRoot'), r'C:\Windows'):
        if root:
            p = os.path.join(root, 'System32', name)
            if os.path.isfile(p):
                return p
    return None


def libusb0_dlls():
    """The libusb0-family DLLs present on this PC, newest driver family first."""
    out = []
    for name in ('libusb0_device.dll', 'libusb0_dji.dll', 'libusb0.dll'):
        p = _system32(name)
        if p:
            out.append(p)
    return out


def _libusb0_backend(dll):
    """PyUSB libusb0 backend on `dll`, tolerant of DJI's changed device structure.

    Stock libusb-win32 lays the device out as next, prev, filename[512], bus, descriptor...
    DJI's 64-bit fork inserts a 512-byte `location` after `filename`. Which one a given DLL
    uses is detected per device: the `bus` back-pointer must equal the bus we came from.
    """
    import usb.backend.libusb0 as L
    L._lib = None                       # one DLL per call: let get_backend load `dll`
    if L.get_backend(find_library=lambda _n: dll) is None:
        raise RuntimeError('cannot load %s' % dll)
    lib = L._lib

    class DjiDevice(C.Structure):
        _pack_ = 1
    DjiDevice._fields_ = [
        ('next', C.POINTER(DjiDevice)), ('prev', C.POINTER(DjiDevice)),
        ('filename', C.c_char * 512), ('location', C.c_char * 512),
        ('bus', C.POINTER(L._usb_bus)), ('descriptor', L._usb_device_descriptor),
        ('config', C.POINTER(L._usb_config_descriptor)), ('dev', C.c_void_p),
        ('devnum', C.c_uint8), ('num_children', C.c_uint8),
        ('children', C.POINTER(C.POINTER(DjiDevice))),
    ]
    lib.usb_open.argtypes = [C.c_void_p]
    layout = {'name': None}

    class Backend(L._LibUSB):
        def enumerate_devices(self):
            L._check(lib.usb_find_busses())
            L._check(lib.usb_find_devices())
            bus = lib.usb_get_busses()
            while bool(bus):
                bus_addr = C.addressof(bus[0])
                dev = bus[0].devices
                while bool(dev):
                    raw = C.addressof(dev[0])
                    if C.c_void_p.from_address(raw + 16 + 512).value == bus_addr:
                        layout['name'] = 'stock'
                        yield dev[0]
                    elif C.c_void_p.from_address(raw + 16 + 1024).value == bus_addr:
                        layout['name'] = 'dji'
                        yield C.cast(dev, C.POINTER(DjiDevice))[0]
                    else:
                        raise RuntimeError('unknown device layout in %s' % dll)
                    dev = dev[0].next
                bus = bus[0].next

        def open_device(self, dev):
            return L._check(lib.usb_open(C.cast(C.pointer(dev), C.c_void_p)))

    be = Backend()
    be.shramko_layout = layout
    return be


class Libusb0Link:
    kind = 'libusb0'

    def __init__(self, dev, iface, ep_out, ep_in, dll):
        self.dev, self.iface, self.ep_out, self.ep_in, self.dll = dev, iface, ep_out, ep_in, dll
        self.label = '%s iface %d' % (os.path.basename(dll), iface)

    def open(self):
        import usb.core
        import usb.util
        try:
            usb.util.claim_interface(self.dev, self.iface)
        except usb.core.USBError as e:
            s = str(e).lower()
            if 'in use' in s or 'busy' in s or 'denied' in s:
                raise UsbBusy(str(e).strip())
            raise

    def close(self):
        import usb.core
        import usb.util
        try:
            usb.util.release_interface(self.dev, self.iface)
        except (usb.core.USBError, OSError):
            pass

    def write(self, data, timeout_ms=500):
        import usb.core
        try:
            written = self.dev.write(self.ep_out, data, timeout=timeout_ms)
            if written != len(data):
                raise UsbGone('short USB write: %d/%d bytes' % (written, len(data)))
        except usb.core.USBError as e:
            raise UsbGone(str(e).strip())

    def read(self, length=65536, timeout_ms=HS_MS):
        import usb.core
        try:
            return bytes(self.dev.read(self.ep_in, length, timeout=timeout_ms))
        except usb.core.USBError as e:
            if (isinstance(e, usb.core.USBTimeoutError) or e.errno in (errno.ETIMEDOUT, 110)
                    or 'timeout' in str(e).lower() or getattr(e, 'backend_error_code', None) == -116):
                return b''
            raise UsbGone(str(e).strip())


def _libusb0_links(dll, wanted):
    """Links for every (ep_out, ep_in) pair in `wanted` found through `dll`. Also the summary."""
    import usb.core
    be = _libusb0_backend(dll)
    devices = list(usb.core.find(find_all=True, idVendor=duml.VID, idProduct=duml.PID, backend=be) or [])
    links, summary, adb = [], [], False
    # On Windows each bulk interface is its own libusb device node with a single interface.
    for dev in devices:
        try:
            cfg = dev.get_active_configuration()
        except usb.core.USBError:
            continue
        for intf in cfg:
            addrs = {ep.bEndpointAddress for ep in intf}
            sig = '%d %02x/%02x/%02x eps=%s' % (
                intf.bInterfaceNumber, intf.bInterfaceClass, intf.bInterfaceSubClass,
                intf.bInterfaceProtocol, sorted('%#04x' % e for e in addrs))
            if sig not in summary:
                summary.append(sig)
            if (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol) == (0xFF, 0x42, 0x01):
                adb = True
            for ep_out, ep_in in wanted:
                if ep_out in addrs and ep_in in addrs:
                    links.append(Libusb0Link(dev, intf.bInterfaceNumber, ep_out, ep_in, dll))
    return links, summary, adb, len(devices), be.shramko_layout['name']


# ---------------------------------------------------------------------------------------------
# Link 2: Microsoft WinUSB through winusb.dll
# ---------------------------------------------------------------------------------------------

class WinUsbLink:
    kind = 'winusb'
    _GONE = (22, 31, 433, 995, 1167, 6, 55)   # bad command, gen failure, no device, aborted, not connected...

    def __init__(self, path, ep_out=EP_OUT, ep_in=EP_IN):
        self.path, self.ep_out, self.ep_in = path, ep_out, ep_in
        self.iface = DUML_MI
        self.label = 'WinUSB iface %d' % DUML_MI
        self.h = None
        self.wh = C.c_void_p()
        self._timeouts = {}
        k32 = C.WinDLL('kernel32', use_last_error=True)
        k32.CreateFileW.restype = C.c_void_p
        k32.CreateFileW.argtypes = [C.c_wchar_p, C.c_uint32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_uint32,
                                    C.c_void_p]
        k32.CloseHandle.argtypes = [C.c_void_p]
        self.k32 = k32
        w = C.WinDLL('winusb', use_last_error=True)
        w.WinUsb_Initialize.argtypes = [C.c_void_p, C.POINTER(C.c_void_p)]
        w.WinUsb_Free.argtypes = [C.c_void_p]
        w.WinUsb_SetPipePolicy.argtypes = [C.c_void_p, C.c_ubyte, C.c_uint32, C.c_uint32, C.c_void_p]
        w.WinUsb_WritePipe.argtypes = [C.c_void_p, C.c_ubyte, C.c_char_p, C.c_uint32, C.POINTER(C.c_uint32),
                                       C.c_void_p]
        w.WinUsb_ReadPipe.argtypes = [C.c_void_p, C.c_ubyte, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32),
                                      C.c_void_p]
        self.w = w

    def open(self):
        h = self.k32.CreateFileW(self.path, 0xC0000000, 0x3, None, 3, 0x40000080, None)
        if not h or h == C.c_void_p(-1).value:
            err = C.get_last_error()
            if err in (5, 32):
                raise UsbBusy('the goggles USB link is open in another program (Windows error %d)' % err)
            raise OSError('cannot open the goggles USB link: Windows error %d' % err)
        self.h = h
        if not self.w.WinUsb_Initialize(h, C.byref(self.wh)):
            err = C.get_last_error()
            self.close()
            if err in (5, 32):
                raise UsbBusy('the goggles USB link is open in another program (Windows error %d)' % err)
            raise OSError('WinUsb_Initialize failed: Windows error %d' % err)

    def close(self):
        if self.wh:
            self.w.WinUsb_Free(self.wh)
            self.wh = C.c_void_p()
        if self.h:
            self.k32.CloseHandle(self.h)
            self.h = None
        self._timeouts = {}

    def _timeout(self, ep, ms):
        if self._timeouts.get(ep) != ms:
            v = C.c_uint32(int(ms))
            self.w.WinUsb_SetPipePolicy(self.wh, ep, 0x03, 4, C.byref(v))   # PIPE_TRANSFER_TIMEOUT
            self._timeouts[ep] = ms

    def write(self, data, timeout_ms=500):
        self._timeout(self.ep_out, timeout_ms)
        n = C.c_uint32(0)
        if not self.w.WinUsb_WritePipe(self.wh, self.ep_out, bytes(data), len(data), C.byref(n), None):
            raise UsbGone('write failed: Windows error %d' % C.get_last_error())

    def read(self, length=65536, timeout_ms=HS_MS):
        self._timeout(self.ep_in, timeout_ms)
        buf = C.create_string_buffer(length)
        n = C.c_uint32(0)
        if self.w.WinUsb_ReadPipe(self.wh, self.ep_in, buf, length, C.byref(n), None):
            return buf.raw[:n.value]
        err = C.get_last_error()
        if err == 121:            # ERROR_SEM_TIMEOUT
            return buf.raw[:n.value]
        raise UsbGone('read failed: Windows error %d' % err)


# ---------------------------------------------------------------------------------------------

class Goggles:
    def __init__(self, links, iface_summary=(), adb_mode=False, driver='', n_devices=0):
        self.links = links
        self.pipes = links                  # old name, kept for callers
        self.iface_summary = list(iface_summary)
        self.adb_mode = adb_mode
        self.driver = driver                # human-readable: which driver/DLL carries the link
        self.devices = [None] * n_devices

    @classmethod
    def open(cls):
        """Find the DUML link whatever driver it is on. Raises NotConnected / NoDriver."""
        plan_ports = duml.enable_plan()['ports']
        wanted = {(p.ep_out, p.ep_in | 0x80) for p in plan_ports}
        if sys.platform != 'win32':
            return cls._open_libusb1(wanted)
        import winpnp
        nodes = winpnp.list_goggles()
        if not nodes:
            raise NotConnected('goggles not found (VID 0x2CA3 PID 0x0020) - plugged in?')
        if winpnp.mode(nodes) == 'adb':
            return cls([], adb_mode=True, driver='adb', n_devices=1)
        node = next((n for n in nodes if n['mi'] == DUML_MI), None)
        if node is None:
            raise NoDriver(None, 'the goggles are on USB but their control interface (MI_04) is missing')
        service = (node['service'] or '').lower()
        if service == 'winusb':
            guids = winpnp.interface_guids(node['id'])
            for g in guids:
                path = winpnp.interface_path(g, node['id'])
                if path:
                    return cls([WinUsbLink(path)], ['4 via WinUSB %s' % g], driver='WinUSB', n_devices=1)
            raise NoDriver(node['id'], 'WinUSB is on the control interface but publishes no usable interface GUID')
        if service.startswith('libusb0'):
            # The DLL carries the same name as the driver service (libusb0_device / libusb0_dji / libusb0).
            dlls = [d for d in [_system32(service + '.dll')] if d] + \
                   [d for d in libusb0_dlls() if os.path.basename(d).lower() != service + '.dll']
            errors = []
            for dll in dlls:
                try:
                    links, summary, adb, n, layout = _libusb0_links(dll, wanted)
                except Exception as e:  # noqa: BLE001 - try the next DLL
                    errors.append('%s: %s' % (os.path.basename(dll), e))
                    continue
                if links or adb:
                    return cls(links, summary, adb_mode=adb,
                               driver='%s (%s layout)' % (os.path.basename(dll), layout), n_devices=n)
                errors.append('%s: no goggles interface found (%d device node(s))' % (os.path.basename(dll), n))
            raise NoDriver(node['id'], 'driver %s is installed but its library does not reach the goggles: %s'
                           % (service, '; '.join(errors) or 'no %s.dll in System32' % service))
        if not service or node['problem']:
            raise NoDriver(node['id'], 'no USB driver on the control interface yet (problem %d)' % node['problem'])
        raise NoDriver(node['id'], 'unsupported driver "%s" on the control interface' % node['service'])

    @classmethod
    def _open_libusb1(cls, wanted):
        """Linux / macOS: PyUSB's default libusb-1.0 backend, one device with all interfaces."""
        import usb.core
        import usb.util
        devices = list(usb.core.find(find_all=True, idVendor=duml.VID, idProduct=duml.PID) or [])
        if not devices:
            raise NotConnected('goggles not found (VID 0x2CA3 PID 0x0020) - plugged in?')

        class Link1(Libusb0Link):
            kind = 'libusb1'

        links, summary, adb = [], [], False
        for dev in devices:
            for intf in dev.get_active_configuration():
                addrs = {ep.bEndpointAddress for ep in intf}
                summary.append('%d %02x/%02x/%02x' % (intf.bInterfaceNumber, intf.bInterfaceClass,
                                                       intf.bInterfaceSubClass, intf.bInterfaceProtocol))
                if (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol) == (0xFF, 0x42, 0x01):
                    adb = True
                for ep_out, ep_in in wanted:
                    if ep_out in addrs and ep_in in addrs:
                        links.append(Link1(dev, intf.bInterfaceNumber, ep_out, ep_in, 'libusb-1.0'))
        return cls(links, summary, adb_mode=adb, driver='libusb-1.0', n_devices=len(devices))

    # ---- low level -------------------------------------------------------
    def _drain(self, link):
        for _ in range(15):
            if not link.read(65536, DRAIN_MS):
                break

    @staticmethod
    def _handshake(link, plan):
        blob = bytearray()
        for i, pkt in enumerate(plan['handshake']):
            try:
                link.write(pkt)
            except UsbGone:
                break
            time.sleep(0.05 if i < plan['init_count'] else 0.06)
            data = link.read(65536, HS_MS)
            if data:
                blob.extend(data)
                if plan['expect'] in blob:
                    return bytes(blob)
        for _ in range(20):
            data = link.read(65536, HS_MS)
            if data:
                blob.extend(data)
                if plan['expect'] in blob:
                    return bytes(blob)
        return bytes(blob)

    def _each_open_link(self):
        """Yield every link that could be opened. Raises UsbBusy when all of them are held elsewhere."""
        busy, opened = None, 0
        for link in self.links:
            try:
                link.open()
            except UsbBusy as e:
                busy = e
                continue
            except Exception:  # noqa: BLE001
                continue
            opened += 1
            try:
                yield link
            finally:
                link.close()
        if not opened and busy is not None:
            raise busy

    # ---- public ----------------------------------------------------------
    def detect(self):
        """Read-only: handshake each link, return dict(model, device_id, firmware)."""
        plan = duml.identity_plan()
        if self.adb_mode:
            return dict(model=None, device_id=None, firmware=None, adb=True,
                        note='ADB already enabled (Android interface present)')
        last = dict(model=None, device_id=None, firmware=None, adb=False, note=None)
        for link in self._each_open_link():
            try:
                self._drain(link)
                blob = self._handshake(link, plan)
            except UsbGone:
                continue
            dev_id, fw = duml.parse_version(blob)
            if dev_id or fw:
                last = dict(model=duml.model_name(dev_id), device_id=dev_id, firmware=fw,
                            adb=False, iface=link.iface, ep=hex(link.ep_out),
                            handshake_ok=plan['expect'] in blob, raw_len=len(blob))
                if plan['expect'] in blob:
                    return last
        return last

    def enable(self, log=print):
        """Run the adb-enable plan on the live DUML link. Returns True on success."""
        plan = duml.enable_plan()
        for link in self._each_open_link():
            try:
                self._drain(link)
                blob = self._handshake(link, plan)
            except UsbGone:
                continue
            if plan['expect'] not in blob:
                log('%s: no answer to the handshake' % link.label)
                continue
            dev_id, fw = duml.parse_version(blob)
            log('handshake ok (%s) device %s fw %s' % (link.label, dev_id, fw))
            return self._run_enable(link, plan, log)
        raise RuntimeError('the goggles did not answer on USB (%s)' % ('; '.join(self.iface_summary) or self.driver))

    def _run_enable(self, link, plan, log):
        time.sleep(0.2)
        try:
            self._drain(link)
        except UsbGone:
            return True
        log('enabling service mode (cmd_id 0x64)...')
        if self._send_and_wait(link, plan['enable'], ENABLE_WAIT_MS, log):
            return True
        log('cmd_id 0x64 did not switch - scanning 0x60-0x6F...')
        for pkt in plan['candidates']:
            cid = pkt[10]
            try:
                link.write(pkt)
            except UsbGone:
                log('service mode enabled by cmd_id 0x%02x' % cid)
                return True
            for _ in range(8):
                try:
                    r = link.read(1024, SCAN_MS)
                except UsbGone:
                    log('service mode enabled by cmd_id 0x%02x' % cid)
                    return True
                if r and len(r) >= 11 and r[8] == 0xC0 and r[10] == cid:
                    break
                if not r:
                    break
            time.sleep(0.2)
        return False

    def _send_and_wait(self, link, pkt, wait_ms, log):
        try:
            link.write(pkt)
        except UsbGone:
            log('service mode enabled by cmd_id 0x%02x' % pkt[10])
            return True
        deadline = time.monotonic() + wait_ms / 1000.0
        while time.monotonic() < deadline:
            try:
                link.read(1024, SCAN_MS)
            except UsbGone:
                log('service mode enabled by cmd_id 0x%02x' % pkt[10])
                return True
        return False


def _find_dji_dll():
    """Kept for the self-check: the first libusb0-family DLL on this PC."""
    dlls = libusb0_dlls()
    if not dlls:
        raise RuntimeError('no DJI USB library in System32 (libusb0_device.dll / libusb0_dji.dll)')
    return dlls[0]


if __name__ == '__main__':
    if sys.platform == 'win32':
        import winpnp
        nodes = winpnp.list_goggles()
        print('PnP mode:', winpnp.mode(nodes))
        print(winpnp.describe(nodes))
    g = Goggles.open()
    print('driver:', g.driver)
    print('interfaces seen:')
    for s in g.iface_summary:
        print('  iface', s)
    print('duml links:', [lk.label for lk in g.links])
    print('detect:', g.detect())
