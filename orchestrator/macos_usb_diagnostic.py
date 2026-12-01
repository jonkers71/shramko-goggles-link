"""Inspect Goggles 3 USB descriptors and optionally request read-only DUML identity."""

import argparse
import json
import re
import sys

import duml
from goggles_usb import DUML_MI, EP_IN, EP_OUT, Goggles, Libusb0Link, UsbGone

# The toolya branch used by upstream lists this second stock pipe.
# It is opt-in because macOS may already own the CDC interface.
IDENTITY_PIPES = {DUML_MI: (EP_OUT, EP_IN, (0xff, 0x43, 1)),
                  1: (0x01, 0x81, (0x0a, 0, 0))}

SPEEDS = {1: 'low (1.5 Mbit/s)', 2: 'full (12 Mbit/s)', 3: 'high (480 Mbit/s)',
          4: 'SuperSpeed (5 Gbit/s)', 5: 'SuperSpeedPlus (10 Gbit/s)'}



class IdentityLink(Libusb0Link):
    def __init__(self, device, interface_number, ep_out, ep_in):
        super().__init__(device, interface_number, ep_out, ep_in, 'libusb-1.0')
        self.complete_writes = 0
        self.write_error = None

    def write(self, data, timeout_ms=500):
        try:
            super().write(data, timeout_ms)
        except UsbGone as error:
            self.write_error = str(error)
            raise
        self.complete_writes += 1

def diagnose(devices, identify, usb, interface_number=DUML_MI):
    ep_out, ep_in, signature = IDENTITY_PIPES[interface_number]
    reports = []
    for device in devices:
        report = dict(speed=SPEEDS.get(device.speed, 'unknown'), interfaces=[])
        reports.append(report)
        try:
            # DJI shares this VID/PID across products. Do not log its serial-bearing string.
            report['goggles3_product'] = bool(re.match(r'^Goggles3(?:-|$)', device.product or '', re.I))
            control = []
            configuration = device.get_active_configuration()
            report['active_configuration'] = configuration.bConfigurationValue
            for interface in configuration:
                kind = (interface.bInterfaceClass, interface.bInterfaceSubClass, interface.bInterfaceProtocol)
                bulk = {ep.bEndpointAddress for ep in interface
                        if usb.util.endpoint_type(ep.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK}
                number, alt = interface.bInterfaceNumber, interface.bAlternateSetting
                report['interfaces'].append(dict(number=number, alternate=alt, signature=list(kind),
                                                 bulk_endpoints=sorted(bulk)))
                if number == interface_number and alt == 0 and kind == signature and {ep_in, ep_out} <= bulk:
                    control.append(number)
            report['control_interface'] = interface_number
            report['control_available'] = len(control) == 1
            if not identify:
                continue
            if len(devices) != 1 or not report['goggles3_product'] or not report['control_available']:
                report['error'] = 'identity requires one DJI device with a Goggles3 product name and stock control interface'
                continue
            usb.util.claim_interface(device, interface_number)
            try:
                link = IdentityLink(device, interface_number, ep_out, ep_in)
                blob = Goggles._handshake(link, duml.identity_plan())
                device_id, firmware = duml.parse_version(blob)
                report['complete_writes'] = link.complete_writes
                if link.write_error:
                    report['error'] = link.write_error
                report['response_bytes'] = len(blob)
                report['handshake_ok'] = duml.EXPECT in blob or duml.EXPECT in duml.reassemble(blob)
                report['model'] = duml.model_name(device_id)
                if firmware and re.fullmatch(r'[0-9]+(?:\.[0-9]+){2,3}', firmware):
                    report['firmware'] = firmware
            finally:
                usb.util.release_interface(device, interface_number)
                report['interface_released'] = True
        except (usb.core.USBError, UsbGone, ValueError) as error:
            report['error'] = str(error)
        finally:
            usb.util.dispose_resources(device)
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--identify', action='store_true', help='claim the stock control interface and request identity')
    parser.add_argument('--interface', type=int, choices=sorted(IDENTITY_PIPES), default=DUML_MI,
                        help='use MI04 by default, or explicitly test the upstream MI01 fallback')
    args = parser.parse_args()
    if sys.platform != 'darwin':
        parser.exit(2, 'This diagnostic requires macOS.\n')
    try:
        import usb.backend.libusb1
        import usb.core
        import usb.util
    except ImportError:
        parser.exit(2, 'Install PyUSB in the Python environment.\n')
    backend = usb.backend.libusb1.get_backend()
    if backend is None:
        parser.exit(2, 'PyUSB could not load libusb-1.0.\n')
    devices = list(usb.core.find(find_all=True, backend=backend, idVendor=duml.VID, idProduct=duml.PID))
    reports = diagnose(devices, args.identify, usb, args.interface)
    print(json.dumps(reports, indent=2))
    if args.identify:
        return int(not (len(reports) == 1 and reports[0].get('handshake_ok')
                        and reports[0].get('model') == 'DJI Goggles 3'
                        and reports[0].get('interface_released') and 'error' not in reports[0]))
    return int(not reports or any('error' in report for report in reports))


if __name__ == '__main__':
    sys.exit(main())
