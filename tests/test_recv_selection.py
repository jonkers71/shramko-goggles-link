"""Selection at consented Start and again before acquisition. All buses and service-mode calls are fakes."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gui.recv import api, source, usbnet

normal_goggles = api.normal_goggles


def device(bus, port):
    return SimpleNamespace(bus=bus, port_numbers=port)


A, B = device(2, (1,)), device(3, (2, 4))


@pytest.fixture
def bus(monkeypatch):
    monkeypatch.delenv('SHRAMKO_USB_PORT', raising=False)
    monkeypatch.delenv('SHRAMKO_GOGGLES', raising=False)
    find = Mock(return_value=[A, B])
    core = SimpleNamespace(find=find, NoBackendError=OSError, USBError=OSError)
    monkeypatch.setattr(usbnet, 'usb', SimpleNamespace(core=core, util=SimpleNamespace(dispose_resources=Mock())))
    monkeypatch.setattr(source, 'link_address', lambda *_: None)
    monkeypatch.setattr(source, 'open_socket', lambda *_: pytest.fail('opened a network socket'))
    return find


@pytest.fixture
def helper(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'mac-app/backend'))
    import gl_receive
    return gl_receive


def window(tmp_path, **kwargs):
    return api.ReceiveApi(folder=tmp_path, settings_base=tmp_path, ffmpeg=lambda: None,
                          tg_present=lambda: False, **kwargs)


@pytest.mark.parametrize('found,pin,ok', [
    ([], '', True), ([A], '', True), ([A, B], '', False), ([A, B], '3:2.4', True),
    ([A], '3:2.4', False), ([A, A], '2:1', False),
])
def test_mac_window_resolves_choice_after_consent(tmp_path, monkeypatch, bus, found, pin, ok):
    bus.return_value = found
    monkeypatch.setenv('SHRAMKO_USB_PORT', pin)
    win = window(tmp_path, platform='darwin', service_goggles=lambda: None)
    begin = Mock(return_value={'ok': True})
    monkeypatch.setattr(win, '_begin', begin)
    assert not win.start({})['ok']
    bus.assert_not_called()
    reply = win.start({'consent': True})
    print(f'window count={len(found)} choice={pin!r} begin={begin.called} reply={reply}')
    assert reply['ok'] == ok and begin.called == ok
    assert bus.called
    if not ok:
        assert 'bus 2 port 1' in reply['detail']
        if B in found:
            assert 'bus 3 port 2.4' in reply['detail']


@pytest.mark.parametrize('pin', [None, '3:2.4'])
def test_mac_helper_fallback_refuses_ambiguity_or_stale_position_before_open(helper, monkeypatch, bus, pin):
    if pin:
        monkeypatch.setenv('SHRAMKO_USB_PORT', pin)
        bus.return_value = [A]
    with pytest.raises((OSError, RuntimeError), match='bus 2 port 1'):
        helper.choose_source(Mock(), helper.Controls(), relay='missing-in-fixture')


def test_recheck_the_remembered_choice_before_claim(helper, monkeypatch, bus):
    monkeypatch.setenv('SHRAMKO_USB_PORT', '3:2.4')
    monkeypatch.setattr(source.sys, 'platform', 'darwin')
    acquire = Mock(side_effect=pytest.fail)
    monkeypatch.setattr(usbnet.UsbRndisLink, '_claim', acquire)
    src = helper.choose_source(Mock(), helper.Controls(), relay='missing-in-fixture')
    assert bus.called
    assert usbnet.find_goggles() is B
    bus.return_value = [A]
    assert not src.ready()
    assert 'bus 3 port 2.4' in src.usb_notice and 'bus 2 port 1' in src.usb_notice
    acquire.assert_not_called()


def test_duplicate_explicit_port_cannot_pick_the_first(bus):
    bus.return_value = [A, A]
    with pytest.raises(usbnet.AmbiguousUsbDevices, match='bus 2 port 1'):
        usbnet.find_goggles(port='2:1')
    bus.return_value = [A, B]
    assert usbnet.find_goggles(port='3:2.4') is B


def test_two_service_candidates_do_not_fall_through_to_another_device(helper, tmp_path, monkeypatch, bus):
    import hashlib
    relay = tmp_path / 'relay'
    relay.write_bytes(b'test')
    adb = SimpleNamespace(devices=lambda: [('private', 'device', 'transport_id:12'),
                                          ('private', 'device', 'transport_id:23')])
    deps = SimpleNamespace(deploy=SimpleNamespace(Adb=lambda _: adb, find_adb=lambda **kw: 'fake'),
                           goggles_usb=SimpleNamespace())
    bus.return_value = []
    monkeypatch.setattr(helper, 'dataclasses', SimpleNamespace(replace=lambda deps, **kw: deps))
    monkeypatch.setattr(helper.gl_session, 'reach_service_mode',
                        Mock(side_effect=helper.gl_session.Fatal('two_goggles', 'two private serials')))
    with pytest.raises(RuntimeError) as caught:
        helper.choose_source(Mock(), helper.Controls(), load=lambda: deps, relay=relay,
                             want=hashlib.sha256(relay.read_bytes()).hexdigest(), udp=lambda: pytest.fail('fallback'))
    assert '12' in str(caught.value) and '23' in str(caught.value) and 'private' not in str(caught.value)


def test_windows_normal_mode_ambiguity_lists_ports_without_starting(monkeypatch, tmp_path):
    import winpnp
    nodes = [dict(id='fake%d' % n, vid=0x2CA3, bus_name='Goggles3-FAKE%d' % n, location='Port-%d' % n)
             for n in (1, 2)]
    monkeypatch.setattr(winpnp, 'usb_nodes', lambda: nodes)
    win = window(tmp_path, platform='win32', net_status=lambda: 'ready', normal_goggles=normal_goggles,
                 service_goggles=lambda: None)
    begin = Mock(return_value={'ok': True})
    monkeypatch.setattr(win, '_begin', begin)
    reply = win.start({'consent': True})
    assert not reply['ok'] and not begin.called
    assert 'Port-1' in reply['detail'] and 'Port-2' in reply['detail']


def test_windows_network_ambiguity_refuses_setup_or_start(monkeypatch, tmp_path):
    win = window(tmp_path, platform='win32', net_status=lambda: 'several',
                 normal_goggles=lambda: None, service_goggles=lambda: None)
    begin = Mock(return_value={'ok': True})
    monkeypatch.setattr(win, '_begin', begin)
    reply = win.start({'consent': True})
    assert not reply['ok'] and not begin.called and reply['message'] == 'shell.rx_msg_several'


def test_a_network_route_cannot_bypass_a_physical_choice(monkeypatch, bus):
    monkeypatch.setenv('SHRAMKO_USB_PORT', '3:2.4')
    bus.return_value = [A]
    monkeypatch.setattr(source, 'link_address', lambda *_: '192.168.60.1')
    src = source.UdpLiveSource(platform='darwin')
    assert not src.ready() and 'bus 2 port 1' in src.usb_notice


def test_a_pin_with_no_matches_does_not_fall_through_to_service(monkeypatch, tmp_path, bus):
    monkeypatch.setenv('SHRAMKO_USB_PORT', '3:2.4')
    bus.return_value = []
    win = window(tmp_path, platform='darwin', service_goggles=lambda: pytest.fail('guessed an adb device'))
    reply = win.start({'consent': True})
    assert not reply['ok'] and 'bus 3 port 2.4' in reply['detail']


def test_mac_service_cannot_open_after_the_device_has_changed(helper, bus):
    opened = Mock()
    module = SimpleNamespace(Goggles=SimpleNamespace(open=opened), libusb1_backend=lambda: 'fixture')
    bus.return_value = [A]
    usb = helper.TrackedUsb(module)
    usb.Goggles.open()
    opened.assert_called_once_with(port='2-1')
    bus.return_value = [B]
    with pytest.raises(usbnet.PortChoiceError, match='bus 3 port 2.4'):
        usb.Goggles.open()
    assert opened.call_count == 1


def test_mac_service_refuses_two_links_before_adb(helper, tmp_path, bus):
    import hashlib
    relay = tmp_path / 'relay'
    relay.write_bytes(b'test')
    deps = SimpleNamespace(goggles_usb=SimpleNamespace(libusb1_backend=lambda: 'fixture'),
                           deploy=SimpleNamespace(Adb=Mock(), find_adb=lambda **kw: pytest.fail('service attempted')))
    with pytest.raises(usbnet.AmbiguousUsbDevices, match='bus 2 port 1.*bus 3 port 2.4'):
        helper.choose_source(Mock(), helper.Controls(), load=lambda: deps, relay=relay,
                             want=hashlib.sha256(relay.read_bytes()).hexdigest())


def test_named_windows_choice_must_still_exist(monkeypatch, tmp_path):
    import winpnp
    nodes = [dict(id='fake1', vid=0x2CA3, bus_name='Goggles3-FAKE1', location='Port-1')]
    monkeypatch.setattr(winpnp, 'usb_nodes', lambda: nodes)
    monkeypatch.setattr(winpnp, 'dji_assistant_processes', lambda: [])
    monkeypatch.setenv('SHRAMKO_GOGGLES', 'Goggles3-FAKE1')
    assert normal_goggles()['bus'] == 'Goggles3-FAKE1'
    monkeypatch.setenv('SHRAMKO_GOGGLES', 'Goggles3-FAKE2')
    with pytest.raises(source.SelectionError, match='Port-1'):
        normal_goggles()


def test_multiple_windows_adapters_cannot_be_hidden_by_a_ready_route(monkeypatch, tmp_path):
    adapters = [dict(guid='fake%d' % n, ips=[dict(ip='192.168.60.1', prefix=24)]) for n in (1, 2)]
    monkeypatch.setattr(api.netsetup, 'adapters', lambda: adapters)
    monkeypatch.setattr(api.netsetup, 'os', SimpleNamespace(name='nt'))
    win = window(tmp_path, platform='win32', normal_goggles=lambda: None, service_goggles=lambda: None)
    begin = Mock(return_value={'ok': True})
    monkeypatch.setattr(win, '_begin', begin)
    reply = win.start({'consent': True})
    assert not reply['ok'] and not begin.called
    assert 'fake1' in reply['detail'] and 'fake2' in reply['detail']


def test_desktop_service_rechecks_before_placing_the_relay(monkeypatch, tmp_path):
    selected = source.ServiceGoggles(SimpleNamespace(transport='12'))
    replacement = source.ServiceGoggles(SimpleNamespace(transport='23'))
    win = window(tmp_path, platform='win32', service_goggles=lambda: selected)
    monkeypatch.setattr(source, 'find_service_goggles', lambda: replacement)
    monkeypatch.setattr(api.ReceiveSession, 'start', lambda self: None)
    monkeypatch.setattr(api.ReceiveSession, 'claim', lambda self: None)
    assert win.start({'consent': True})['ok']
    with pytest.raises(RuntimeError, match='12.*23'):
        win._rx.source.ready()


def test_service_refuses_ambiguity_on_recheck_with_locations(helper):
    import device_profiles
    adb = SimpleNamespace(find_goggles=Mock(side_effect=device_profiles.TwoGoggles(['first', 'second'])),
                          devices=lambda: [('private', 'device', 'usb:1-2'), ('private', 'device', 'usb:1-3')])
    find = helper.service_finder(None, adb, wrap=lambda _: None, ambiguous=device_profiles.TwoGoggles)
    with pytest.raises(source.SelectionError, match='usb:1-2.*usb:1-3'):
        source.AdbLiveSource(find=find).ready()


def test_os_network_cannot_open_after_a_second_device_appears(monkeypatch, bus):
    monkeypatch.setattr(source, 'link_address', lambda *_: '192.168.60.1')
    bus.return_value = [A]
    src = source.UdpLiveSource(platform='darwin')
    assert src.ready()
    bus.return_value = [A, B]
    with pytest.raises(usbnet.AmbiguousUsbDevices, match='bus 2 port 1.*bus 3 port 2.4'):
        src.open()


@pytest.mark.parametrize('found,pin,ok', [
    ([], '', True), ([A], '', True), ([A, B], '', False), ([A, B], 'bus 3 port 2.4', True),
    ([A], '3:2.4', False), ([A, A], '2:1', False),
])
def test_helper_consent_and_effective_start(helper, monkeypatch, tmp_path, bus, found, pin, ok):
    bus.return_value = found
    monkeypatch.setenv('SHRAMKO_USB_PORT', pin)
    monkeypatch.setitem(helper.sys.modules, 'instance_guard', SimpleNamespace())
    monkeypatch.setattr(helper.gl_backend, 'add_pydeps_to_path', Mock())
    monkeypatch.setattr(helper.gl_backend, 'prime_libusb', Mock())
    monkeypatch.setattr(helper, 'add_core_to_path', Mock())
    monkeypatch.setattr(helper, 'take_guard', Mock(return_value=Mock()))
    monkeypatch.setattr(helper, 'signal', Mock())  # Windows has no SIGUSR1 or SIGUSR2
    monkeypatch.setattr(helper, 'relay_problem', lambda *_: 'simulate stock link')
    monkeypatch.setattr(helper, 'find_ffmpeg', lambda: None)
    run = Mock(return_value=0)
    monkeypatch.setattr(helper, 'run', run)
    events = Mock()
    args = ['--folder', str(tmp_path)]
    assert helper.main(args, events) == 1
    bus.assert_not_called()
    args.append(helper.CONSENT_FLAG)
    code = helper.main(args, events)
    assert code == (0 if ok else 1) and run.called == ok
    assert bus.called
    if not ok:
        details = [call.kwargs['detail'] for call in events.emit.call_args_list if call.kwargs.get('phase') == 'error']
        assert 'bus 2 port 1' in details[-1]
        if B in found:
            assert 'bus 3 port 2.4' in details[-1]
    print(f'helper count={len(found)} choice={pin!r} code={code} run={run.called} reason={details[-1] if not ok else ""}')


@pytest.mark.parametrize('surface', ['window', 'helper'])
@pytest.mark.parametrize('new_bus', [[B], [A, B]])
def test_replacement_after_single_device_start_cannot_be_claimed(surface, new_bus, helper, monkeypatch, tmp_path, bus):
    bus.return_value = [A]
    monkeypatch.setattr(source.sys, 'platform', 'darwin')
    if surface == 'window':
        win = window(tmp_path, platform='darwin', service_goggles=lambda: None)
        monkeypatch.setattr(api.ReceiveSession, 'start', lambda self: None)
        monkeypatch.setattr(api.ReceiveSession, 'claim', lambda self: None)
        assert win.start({'consent': True})['ok']
        src = win._rx.source
    else:
        src = helper.choose_source(Mock(), helper.Controls(), relay='missing-in-fixture')
    bus.return_value = new_bus
    for dev in new_bus:
        monkeypatch.setattr(dev, 'get_active_configuration', lambda: pytest.fail('opened a device'), raising=False)
    assert not src.ready()
    assert 'bus 2 port 1' in src.usb_notice and 'bus 3 port 2.4' in src.usb_notice
