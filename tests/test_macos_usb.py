"""Exercise the USB transport without importing PyUSB or opening a device."""
import errno
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator"))
import duml
from goggles_usb import Libusb0Link, UsbGone


class USBError(OSError):
    pass


class USBTimeoutError(USBError):
    pass


class USBTransportTests(unittest.TestCase):
    def setUp(self):
        usb = ModuleType("usb")
        usb.core = ModuleType("usb.core")
        usb.core.USBError = USBError
        usb.core.USBTimeoutError = USBTimeoutError
        modules = patch.dict(sys.modules, {"usb": usb, "usb.core": usb.core})
        modules.start()
        self.addCleanup(modules.stop)
        self.device = Mock()
        self.link = Libusb0Link(self.device, 4, 0x04, 0x85, "libusb-1.0")

    def test_darwin_timeout_is_an_empty_read(self):
        for error in (USBError(errno.ETIMEDOUT, "expired"), USBTimeoutError("expired")):
            with self.subTest(error=error):
                self.device.read.side_effect = error
                self.assertEqual(self.link.read(64), b"")

    def test_disconnect_is_reported_as_transport_failure(self):
        self.device.read.side_effect = USBError(errno.ENODEV, "disconnected")
        with self.assertRaises(UsbGone):
            self.link.read(64)

    def test_complete_write_is_required(self):
        self.device.write.return_value = 2
        self.link.write(b"ab")
        self.device.write.return_value = 1
        with self.assertRaisesRegex(UsbGone, "short USB write"):
            self.link.write(b"ab")

    def test_stock_identity_plan_excludes_enable_commands(self):
        self.assertEqual(set(duml.identity_plan()), {"handshake", "init_count", "expect"})
        self.assertEqual(duml.identity_plan()["init_count"], 4)


if __name__ == "__main__":
    unittest.main()
