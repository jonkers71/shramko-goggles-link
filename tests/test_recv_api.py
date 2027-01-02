"""lane 181-recv: ReceiveApi (window namespace `receive`) and the busy checks both ways: no receive while the PC ->
goggles Session runs, no PC -> goggles start while receiving. Sources and the network are faked; no goggles."""
import sys
import time

import pytest
from settings_guard import real_settings_untouched, real_settings_watch  # noqa: F401

import gui.jsapi as js
from gui import i18n
from gui import host
from gui import stream
from gui.recv import api as api_mod
from gui.recv import session as session_mod
from gui.recv.source import Source

STATE_KEYS = {'phase', 'message', 'detail', 'vars', 'preview_url', 'recording', 'record_file', 'folder', 'stats',
              'can_start', 'net', 'source', 'sources', 'step', 'fallback', 'recordings',
              'tile_warning', 'tile_warn_seq'}   # step, fallback: G8 59c28050 F1/F2a; recordings: every ended recording's
              # result; tile_warning: gl-wp3-fix1 (T5, kept apart)
STATS_KEYS = {'width', 'height', 'fps', 'mbps', 'pictures', 'dropped', 'seconds'}


class NoLink(Source):
    """A source whose link never comes (the goggles are not plugged in)."""

    def ready(self):
        return False

    def close(self):
        pass


class PC:
    def __init__(self, busy=False):
        self.is_busy = busy

    def busy(self):
        return self.is_busy


def _no_real_network_step():
    pytest.fail('a test reached the real network step (gui/recv/netsetup.setup)')


@pytest.fixture
def make_api(tmp_path):
    made = []

    def make(pc=None, net='no_adapter', **kw):
        kw.setdefault('net_setup', _no_real_network_step)  # never the elevated PowerShell of netsetup.setup
        kw.setdefault('make_source', NoLink)
        kw.setdefault('tg_present', lambda: False)        # never a look at the real USB bus
        kw.setdefault('ffmpeg', lambda: None)
        kw.setdefault('folder', tmp_path / 'videos')
        kw.setdefault('settings_base', tmp_path)       # never the owner's settings.json (settings_guard checks it)
        api = api_mod.ReceiveApi(pc or PC(), None, net_status=lambda: net, **kw)
        api._refresh_net(block=True)
        made.append(api)
        return api
    yield make
    for api in made:
        api._close(wait=10)
    assert not session_mod.receiving()


def check_answer(out):
    assert set(out) == {'ok', 'message', 'detail'} and isinstance(out['ok'], bool) and isinstance(out['detail'], str)
    assert out['message'] in api_mod.MESSAGES, out


def wait_for(check, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not check():
        time.sleep(0.02)
    return check()


def test_the_contract_namespace_and_its_implementation():
    assert js.NAMESPACES['receive'] is js.ReceiveApi and issubclass(api_mod.ReceiveApi, js.ReceiveApi)
    assert js.public_methods(api_mod.ReceiveApi) == js.public_methods(js.ReceiveApi)
    assert 'shell.rx_msg_record_unknown' in api_mod.MESSAGES
    assert len(api_mod.MESSAGES) == 32 and all(m.startswith('shell.rx_msg_') for m in api_mod.MESSAGES)


def test_the_idle_state_has_the_contract_shape(make_api, tmp_path):
    state = make_api(net='needs_setup', platform='win32').state()
    assert set(state) == STATE_KEYS and set(state['stats']) == STATS_KEYS
    assert state['phase'] == 'idle' and state['message'] == 'shell.rx_msg_idle' and state['can_start'] is True
    assert state['net'] == 'needs_setup' and state['preview_url'] == '' and state['recording'] is False
    assert state['folder'] == str(tmp_path / 'videos')


def test_a_start_is_refused_while_the_pc_to_goggles_stream_runs(make_api):
    api = make_api(pc=PC(busy=True))
    out = api.start({'consent': True, 'record': False})
    check_answer(out)
    assert out == {'ok': False, 'message': 'shell.rx_msg_busy_pc', 'detail': ''}
    assert not session_mod.receiving()
    state = api.state()
    assert state['can_start'] is False and state['message'] == 'shell.rx_msg_busy_pc'


def test_the_pc_to_goggles_stream_is_refused_while_receiving(make_api, monkeypatch):
    import winpnp
    monkeypatch.setattr(winpnp, 'dji_assistant_processes', lambda *a, **k: [(1, 'x.exe')])   # never reached
    pc = stream.Session(core=object())
    api = make_api(pc=pc, net='several', platform='win32')
    blocked = api.start({'consent': True})
    assert not blocked['ok'] and blocked['message'] == 'shell.rx_msg_several'
    assert not session_mod.receiving()
    # Start on an unambiguous route. Ambiguity discovered while waiting still holds the PC busy.
    api._net_status = lambda: 'no_adapter'
    out = api.start({'consent': True})
    api._net_status = lambda: 'several'
    api._refresh_net(block=True)
    check_answer(out)
    assert out['ok'] and session_mod.receiving()
    assert wait_for(lambda: api.state()['phase'] == 'waiting_link')
    assert api.state()['message'] == 'shell.rx_msg_several' and api.state()['can_start'] is False
    refused = pc.run_session('picture', [])
    assert refused['ok'] is False and refused['error']['code'] == 'receiving'
    assert not pc.busy()
    check_answer(api.stop())
    assert wait_for(lambda: not session_mod.receiving())
    assert api.state()['phase'] == 'idle' and api.state()['can_start'] is True


def test_a_second_start_and_record_without_a_session(make_api):
    api = make_api()
    out = api.record(True)
    check_answer(out)
    assert out['ok'] is False
    assert api.start({'consent': True, 'record': False})['ok']
    second = api.start({'consent': True})
    check_answer(second)
    assert second['ok'] is False
    check_answer(api.stop())


@pytest.mark.parametrize('result, ok, message', [
    ({'result': 'ok', 'detail': 'added'}, True, 'shell.rx_msg_idle'),
    ({'result': 'cancelled', 'detail': ''}, False, 'shell.rx_msg_setup_cancelled'),
    ({'result': 'failed', 'detail': 'Another network uses 192.168.60.x'}, False, 'shell.rx_msg_setup_failed'),
])
def test_the_network_step_answers(make_api, result, ok, message):
    reads = []
    api = make_api(net_setup=lambda: result, platform='win32')
    api._net_status = lambda: reads.append(1) or 'ready'
    out = api.setup_network()
    check_answer(out)
    assert (out['ok'], out['message'], out['detail']) == (ok, message, result['detail'])
    assert reads and api.state()['net'] == 'ready'


class Net:
    """The goggles' adapter after a power-on: needs_setup until the network step ran with `result`."""

    def __init__(self, result, state='needs_setup'):
        self.result, self.state, self.steps = result, state, 0

    def status(self):
        return self.state

    def setup(self):
        self.steps += 1
        if self.result['result'] == 'ok':
            self.state = 'ready'
        return self.result


def test_start_runs_the_network_step_itself_after_a_goggles_power_on(make_api):
    net = Net({'result': 'ok', 'detail': 'added'})
    api = make_api(net='ready', net_setup=net.setup, platform='win32')
    api._net_status = net.status          # the cached state says ready: Start reads it fresh
    out = api.start({'consent': True, 'record': False})
    check_answer(out)
    assert out['ok'] is True and net.steps == 1 and session_mod.receiving()
    assert api.state()['net'] == 'ready'
    check_answer(api.stop())
    assert wait_for(lambda: not session_mod.receiving())
    assert api.start({'consent': True})['ok'] is True and net.steps == 1      # ready now: no second network step
    check_answer(api.stop())


@pytest.mark.parametrize('result, message', [
    ({'result': 'cancelled', 'detail': ''}, 'shell.rx_msg_setup_cancelled'),
    ({'result': 'failed', 'detail': 'Another network uses 192.168.60.x'}, 'shell.rx_msg_setup_failed'),
])
def test_start_answers_a_cancelled_or_failed_network_step_and_does_not_start(make_api, result, message):
    net = Net(result)
    # Recording prerequisites pass, so the failing network step is reached. No conversion runs.
    api = make_api(net='needs_setup', net_setup=net.setup, ffmpeg=lambda: sys.executable, platform='win32')
    api._net_status = net.status
    out = api.start({'consent': True, 'record': True})
    check_answer(out)
    assert out == {'ok': False, 'message': message, 'detail': result['detail']}
    assert net.steps == 1 and not session_mod.receiving() and api._rx is None
    state = api.state()
    assert state['phase'] == 'idle' and state['net'] == 'needs_setup' and state['can_start'] is True


def test_start_runs_no_network_step_when_it_is_not_needed_or_the_pc_stream_runs(make_api):
    for state in ('ready', 'no_adapter', 'several', 'unknown'):
        net = Net({'result': 'ok', 'detail': ''}, state)
        api = make_api(net=state, net_setup=net.setup, platform='win32')
        api._net_status = net.status
        out = api.start({'consent': True})
        assert net.steps == 0, state
        if state == 'several':
            assert out['ok'] is False and out['message'] == 'shell.rx_msg_several'
            assert not session_mod.receiving() and api._rx is None
            continue
        assert out['ok'] is True, state
        check_answer(api.stop())
        assert wait_for(lambda: not session_mod.receiving())
    net = Net({'result': 'ok', 'detail': ''})
    api = make_api(pc=PC(busy=True), net='needs_setup', net_setup=net.setup, platform='win32')
    assert api.start({'consent': True})['message'] == 'shell.rx_msg_busy_pc' and net.steps == 0


def test_start_runs_no_windows_network_step_on_macos(make_api):
    net = Net({'result': 'ok', 'detail': ''})
    api = make_api(net='needs_setup', net_setup=net.setup, platform='darwin')
    api._net_status = net.status
    assert api.start({'consent': True})['ok'] is True and net.steps == 0
    check_answer(api.stop())


def test_choose_and_open_the_folder(make_api, tmp_path):
    opened = []
    picked = [str(tmp_path / 'mine'), None]
    api = make_api(dialog=lambda start: picked.pop(0), opener=opened.append)
    out = api.choose_folder()
    check_answer(out)
    assert out['ok'] and api.state()['folder'] == str(tmp_path / 'mine')
    out = api.choose_folder()                               # the dialog was cancelled: the folder stays
    check_answer(out)
    assert not out['ok'] and api.state()['folder'] == str(tmp_path / 'mine')
    out = api.open_folder()
    check_answer(out)
    assert out['ok'] and opened == [str(tmp_path / 'mine')] and (tmp_path / 'mine').is_dir()


def test_the_chosen_folder_is_saved_and_read_back_on_the_next_start(make_api, tmp_path, monkeypatch):
    videos = str(tmp_path / 'Videos' / 'Shramko Goggles Link')
    monkeypatch.setattr(api_mod.record_mod, 'default_folder', lambda: videos)
    assert i18n._settings().update(lambda d: d.update(window={'language': 'de'}), i18n.settings_path(tmp_path))
    mine = tmp_path / 'mine'
    mine.mkdir()
    first = make_api(folder=None, dialog=lambda start: str(mine))
    assert first.state()['folder'] == videos                 # nothing saved yet: Videos
    out = first.choose_folder()
    check_answer(out)
    assert out['ok'] and out['detail'] == str(mine)
    assert i18n.read_settings(tmp_path) == {'language': 'de', api_mod.FOLDER_KEY: str(mine)}   # other keys stay
    second = make_api(folder=None)                           # the next start of the program
    assert second.state()['folder'] == str(mine)
    mine.rmdir()                                             # the saved folder is gone: back to Videos
    third = make_api(folder=None)
    assert third.state()['folder'] == videos


def test_the_window_close_stops_receiving_before_the_s1_stop(make_api):
    order = []
    api = make_api()
    api.start({'consent': True})

    class S(js.Session):
        def clean_stop(self, reason):
            order.append(('clean_stop', session_mod.receiving()))
            return js.ok(clean=True, text='')
    d = js.Desktop(js.HomeApi(), js.GogglesApi(), js.ReportApi(), S(), receive=api)
    assert d.closing() is True
    assert order == [('clean_stop', False)]


def test_host_builds_the_receive_api():
    class Bus:
        def emit(self, name, payload):
            pass
    rx = host.receive_api(PC(), Bus())
    assert isinstance(rx, api_mod.ReceiveApi)
    assert isinstance(js.Desktop(js.HomeApi(), js.GogglesApi(), js.ReportApi(), PC()).receive, js.ReceiveApi)
