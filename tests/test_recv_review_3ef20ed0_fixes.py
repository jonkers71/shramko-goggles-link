"""The adversary's FIX list on 3ef20ed0 (lane 181-recv), as lead 39 ordered it.

1. The OTG source (UdpLiveSource) had no time limit: goggles that never answer left "Connected. Waiting for the picture"
   on screen for ever, with no reason and no run-log line. Now OTG_ANSWER_S (measured, see its comment) without any
   datagram gives rx_msg_goggles_silent with the reason under it and one run-log line, and the request still goes every
   second; confirmed with no video gives tile_off, as in service mode.
2. Stop during Start's service-mode step: the Windows permission prompt of setup_winusb (ShellExecuteEx waits for it,
   about 2 minutes, then up to 120 s for the step) and detect() were not checked. Now the prompt's wait ends on Stop
   (winpnp.run_elevated `cancel`; the prompt and a Yes in it stay Windows', PC side only), reach_stopped() runs right
   after detect(), and find_adb is followed by a check; rx_msg_service_stopping says what is left truthfully.
3. rx_msg_fallback said OTG gives "only the drone's live view"; the 18.12 measurement says OTG gives the goggles' own
   screen (gui/recv/source.py, the comment above relay_path).
4. public-surface-security pt 8: serials the scrubber missed (lower case next to an adb state, `adb devices -l` padded
   with spaces, after a serial-number key, after adb -s).
Every fix has a NEG next to it. Fakes only: no goggles, no USB, no adb, no prompt, no network step."""
import json
import re
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import shramko_goggles_link as sl
import winpnp
from gui.recv import api as api_mod
from gui.recv import source as source_mod
from gui.recv.session import ReceiveSession
from test_recv_g8_59c2805_fixes import _alone
from test_recv_session import sessions, wait_for  # noqa: F401 - sessions is a fixture

ROOT = Path(__file__).resolve().parents[1]
I18N = ROOT / 'gui' / 'ui' / 'i18n'
EN = json.loads((I18N / 'en.json').read_text(encoding='utf-8'))
REAL_REACH = api_mod.reach_service      # conftest replaces it in every test; these two tests drive the real one


# ---- 1. the OTG source: a time limit, a reason, a run-log line ----------------------------------------------------

class FakeProtocol:
    """LiveProtocol as UdpLiveSource uses it: b'C' is the goggles' confirmation, b'V' a video unit, else status."""
    dropped_units = 0
    completed = (1, 1, None)

    def __init__(self, session=None, ingress=None):
        pass

    def discard(self):
        pass

    def unfinished(self):
        return []

    def create_handshake(self):
        return b'H'

    def accept(self, data):
        return types.SimpleNamespace(confirmed=data == b'C', acknowledgement=None,
                                     video=b'\x00\x00\x00\x01e' if data == b'V' else None)


class FakeSock:
    def __init__(self, replies=()):
        self.replies, self.sent = list(replies), []

    def send(self, data):
        self.sent.append(data)

    def recv(self, size):
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply
        raise socket.timeout()

    def getsockname(self):
        return ('192.168.60.1', 50123)

    def close(self):
        pass


def _otg(monkeypatch, replies=()):
    clock, logs = [100.0], []
    sock = FakeSock(replies)
    monkeypatch.setattr(source_mod, 'LiveProtocol', FakeProtocol)
    monkeypatch.setattr(source_mod, 'link_address', lambda host, port: '192.168.60.1')
    monkeypatch.setattr(source_mod, 'open_socket', lambda *a: sock)
    src = source_mod.UdpLiveSource(platform='win32', clock=lambda: clock[0], log=logs.append)
    src.open()
    return src, sock, clock, logs


def _read_for(src, clock, seconds, step=0.25):
    end = clock[0] + seconds
    while clock[0] < end:
        src.read()
        clock[0] += step


def test_goggles_that_never_answer_get_a_reason_and_one_log_line_after_the_measured_limit(monkeypatch):
    src, sock, clock, logs = _otg(monkeypatch)
    _read_for(src, clock, source_mod.OTG_ANSWER_S - 1)
    assert src.waiting_key() == '' and src.waiting_detail() == '' and logs == []      # NEG: not before the limit
    _read_for(src, clock, 1.5)
    assert src.waiting_key() == 'goggles_silent'
    detail = src.waiting_detail()
    assert '192.168.60.2:9003' in detail and 'asked from 192.168.60.1:50123' in detail and 'no reply at all' in detail
    assert src.waiting_key() == 'goggles_silent' and len(logs) == 1 and detail.split(' in ')[0] in logs[0]
    assert len(sock.sent) >= source_mod.OTG_ANSWER_S - 1     # it keeps asking every second: a late answer still counts
    sock.replies[:] = [b'V']
    src.read()
    assert src.waiting_key() == '' and src.waiting_detail() == ''                       # the picture came: no hint


def test_a_refused_port_is_named_in_the_reason(monkeypatch):
    src, sock, clock, logs = _otg(monkeypatch, replies=[ConnectionResetError()] * 3)
    _read_for(src, clock, source_mod.OTG_ANSWER_S + 0.5)
    assert src.waiting_key() == 'goggles_silent'
    assert 'nothing listens on that port (3 times)' in src.waiting_detail(), src.waiting_detail()


def test_neg_any_datagram_from_the_goggles_is_an_answer(monkeypatch):
    src, sock, clock, logs = _otg(monkeypatch, replies=[b'status'])
    _read_for(src, clock, source_mod.OTG_ANSWER_S * 3)
    assert src.waiting_key() == '' and logs == []


def test_confirmed_without_video_is_the_share_tile_as_in_service_mode(monkeypatch):
    src, sock, clock, logs = _otg(monkeypatch, replies=[b'C'])
    src.read()
    assert src.waiting_key() == ''                           # NEG: not before TILE_HINT_S
    _read_for(src, clock, source_mod.TILE_HINT_S + 0.5)
    assert src.waiting_key() == 'tile_off' and src.waiting_detail() == '' and logs == []


def test_a_new_open_starts_the_limit_again(monkeypatch):
    src, sock, clock, logs = _otg(monkeypatch)
    _read_for(src, clock, source_mod.OTG_ANSWER_S + 1)
    assert src.waiting_key() == 'goggles_silent'
    src.open()
    assert src.waiting_key() == '' and src.waiting_detail() == ''


def test_the_limit_is_the_measured_one_with_its_source_next_to_it():
    text = (ROOT / 'gui' / 'recv' / 'source.py').read_text(encoding='utf-8')
    comment = text[text.index('#: OTG (UdpLiveSource)'):text.index('OTG_ANSWER_S = ')]
    assert '4.31 s' in comment and 'otg-limit-source.txt' in comment and '18.12.2026' in comment
    assert source_mod.OTG_ANSWER_S >= 3 * 4.31                # well above the worst measured request-to-first-unit


def test_the_session_shows_the_reason_in_the_status_line(sessions, tmp_path):  # noqa: F811
    silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    silent.bind(('127.0.0.1', 0))                            # hears the requests, never answers
    logs = []
    try:
        port = silent.getsockname()[1]
        src = source_mod.UdpLiveSource(host='127.0.0.1', port=port, local_port=0, log=logs.append, answer_s=0.6)
        rx = ReceiveSession(src, folder=tmp_path, ffmpeg=None)
        sessions.append(rx)
        rx.start()
        snap = wait_for(lambda: (lambda s: s if s['message'] == 'shell.rx_msg_goggles_silent' else None)(rx.snapshot()),
                        timeout=5)
        assert snap and snap['phase'] == 'waiting_picture', rx.snapshot()
        assert ('127.0.0.1:%d' % port) in snap['detail'] and 'no reply at all' in snap['detail'], snap
        assert wait_for(lambda: logs, timeout=2)  # asynchronous status log
        assert len(logs) == 1 and 'Goggles -> PC (USB network): no answer from 127.0.0.1:%d' % port in logs[0]
    finally:
        silent.close()


def test_the_new_message_is_a_backend_message_in_all_14_languages():
    assert 'shell.rx_msg_goggles_silent' in api_mod.MESSAGES
    langs = sorted(I18N.glob('*.json'))
    assert len(langs) == 15
    for lang in langs:
        t = json.loads(lang.read_text(encoding='utf-8'))
        assert t['shell.rx_msg_goggles_silent'].strip(), lang.name
        if lang.stem != 'en':
            assert t['shell.rx_msg_goggles_silent'] != EN['shell.rx_msg_goggles_silent'], lang.name
    silent = EN['shell.rx_msg_goggles_silent']
    assert 'Windows Firewall' in silent and 'every second' in silent


# ---- 2. Stop during the permission prompt, after detect(), after find_adb -----------------------------------------

def test_the_elevation_wait_ends_on_stop_and_leaves_the_prompt_to_windows():
    started, release = threading.Event(), threading.Event()

    def prompt():                                            # stands for ShellExecuteEx waiting for the person
        started.set()
        release.wait(10)
        return 0
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    t0 = time.monotonic()
    try:
        assert winpnp._cancellable(prompt, cancel) == winpnp.ELEVATION_CANCELLED
        assert time.monotonic() - t0 < 2 and started.is_set()
    finally:
        release.set()


def test_neg_without_stop_the_elevation_result_comes_back_and_a_set_stop_shows_no_prompt():
    assert winpnp._cancellable(lambda: 7, threading.Event()) == 7
    assert winpnp._cancellable(lambda: 1 / 0, threading.Event()) == winpnp.ELEVATION_FAILED
    done = threading.Event()
    done.set()
    assert winpnp._cancellable(lambda: pytest.fail('a prompt after Stop'), done) == winpnp.ELEVATION_CANCELLED


def test_run_elevated_hands_the_cancel_to_the_wait_and_keeps_the_old_call_without_it(monkeypatch):
    release, seen = threading.Event(), []

    def exe(exe_path, params, wait_s):                       # the old signature: no cancel reaches it
        seen.append(wait_s)
        release.wait(10)
        return 0
    monkeypatch.setattr(winpnp, 'run_elevated_exe', exe)
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    try:
        assert winpnp.run_elevated(['--x'], wait_s=9, cancel=cancel) == winpnp.ELEVATION_CANCELLED
    finally:
        release.set()
    assert winpnp.run_elevated(['--x'], wait_s=9) == 0 and seen == [9, 9]


def _setup_winusb(monkeypatch, code):
    calls = []
    fake = types.SimpleNamespace(is_admin=lambda: False, ELEVATION_CANCELLED=winpnp.ELEVATION_CANCELLED,
                                 run_elevated=lambda args, cancel=None: calls.append(cancel) or code)
    monkeypatch.setitem(sys.modules, 'winpnp', fake)
    monkeypatch.setattr(sl, 'say', lambda text='', mark=True: None)
    monkeypatch.setattr(sl, 'log_only', lambda text, mark=True: None)
    monkeypatch.setattr(sl, 'elevation_message', lambda code, what: what)
    return calls


def test_stop_during_the_driver_prompt_ends_the_step(monkeypatch):
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setitem(sl.REACH_DEADLINE, 'cancel', cancel)
    calls = _setup_winusb(monkeypatch, winpnp.ELEVATION_CANCELLED)
    with pytest.raises(sl.ServiceModeCancelled):
        sl.setup_winusb('USB\\VID_2CA3&PID_0020&MI_04\\x', 'WinUsb Device', 'test')
    assert calls == [cancel]


def test_neg_other_callers_of_the_driver_setup_wait_as_before(monkeypatch):
    calls = _setup_winusb(monkeypatch, winpnp.ELEVATION_NO_ANSWER)
    assert sl.setup_winusb('USB\\VID_2CA3&PID_0020&MI_04\\x', 'WinUsb Device', 'test') is False
    assert calls == [None]


@pytest.mark.parametrize('goggles', ['home', 'silent'])
def test_stop_during_detect_ends_the_round_right_after_it(monkeypatch, goggles):
    cancel = threading.Event()
    usb = _alone(monkeypatch, detect_hook=cancel.set)
    after = []
    usb.state = lambda: goggles
    monkeypatch.setattr(sl, 'refuse_service_mode', lambda info, bridge_run=False: after.append('refusal check'))
    monkeypatch.setattr(sl, 'say', lambda text='', mark=True: after.append(text) if cancel.is_set() else None)
    with pytest.raises(sl.ServiceModeCancelled):
        sl.reach_within(usb, 1, {'close_assistant': False}, 90.0, total_s=90.0, cancel=cancel)
    assert after == [] and usb.sends == []                   # nothing more of that round: no check, no line, no 0x64


def test_neg_without_stop_detect_goes_on_to_the_round(monkeypatch):
    usb = _alone(monkeypatch)
    after = []
    monkeypatch.setattr(sl, 'refuse_service_mode', lambda info, bridge_run=False: after.append('refusal check'))
    sl.reach_within(usb, 1, {'close_assistant': False}, 90.0, total_s=90.0, cancel=threading.Event())
    assert after == ['refusal check'] and len(usb.sends) == 1


def test_stop_while_adb_is_looked_up_ends_the_step_before_the_reach(monkeypatch):
    import deploy_goggles3
    cancel = threading.Event()
    monkeypatch.setattr(deploy_goggles3, 'find_adb', lambda log=None: cancel.set() or 'adb')
    monkeypatch.setattr(deploy_goggles3, 'Adb', lambda path: object())
    monkeypatch.setattr(sl, 'reach_within', lambda *a, **k: pytest.fail('a reach after Stop'))
    with pytest.raises(sl.ServiceModeCancelled):
        REAL_REACH('bus', 90.0, cancel=cancel)


def test_neg_without_stop_the_reach_follows_find_adb(monkeypatch):
    import deploy_goggles3
    from gui import analog
    seen = []
    monkeypatch.setattr(deploy_goggles3, 'find_adb', lambda log=None: 'adb')
    monkeypatch.setattr(deploy_goggles3, 'Adb', lambda path: 'adb-object')
    monkeypatch.setattr(analog, 'pinned', lambda bus: _Null())
    monkeypatch.setattr(sl, 'reach_within', lambda adb, *a, **k: seen.append(adb))
    REAL_REACH('bus', 90.0, cancel=threading.Event())
    assert seen == ['adb-object']


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_the_stopping_text_says_what_stop_still_waits_for():
    text = EN['shell.rx_msg_service_stopping']
    assert 'a few seconds' not in text and '20 seconds' in text and '2 minutes' in text and 'permission' in text
    # 20 s: detect() of silent goggles took 16.7 and 16.8 s (19.12 probes, g8-59c2805.md); the prompt of the USB
    # network step (gui/recv/netsetup.py) is not cancelled, and Windows closes it after about 2 minutes
    for lang in sorted(I18N.glob('*.json')):
        t = json.loads(lang.read_text(encoding='utf-8'))
        assert '20' in t['shell.rx_msg_service_stopping'] and '2' in t['shell.rx_msg_service_stopping'], lang.name


# ---- 3. the fallback text says what OTG shows ---------------------------------------------------------------------

def test_the_fallback_text_says_the_goggles_screen_comes_over_otg():
    text = EN['shell.rx_msg_fallback']
    assert "drone's live view" not in text and "goggles' screen" in text and '(OTG)' in text and '{why}' in text
    for lang in sorted(I18N.glob('*.json')):
        t = json.loads(lang.read_text(encoding='utf-8'))['shell.rx_msg_fallback']
        assert 'OTG' in t and '{why}' in t, lang.name


# ---- 4. serials the scrubber missed (public-surface-security pt 8) ------------------------------------------------

@pytest.fixture
def ids():
    import feedback
    ctx = feedback.Ctx(users=(), hosts=(), homes=())
    return lambda text: feedback._ids(text, ctx)


@pytest.mark.parametrize('text, secret', [
    ('0123456789abcdef connected', '0123456789abcdef'),
    ('adb sees 0123456789abcdef offline', '0123456789abcdef'),    # mid-line: only the lower-case rule has it
    ('0123456789abcdef\tdevice', '0123456789abcdef'),
    ('0123456789abcdef       device usb:1-1 product:e3t_zv902 model:x transport_id:3', '0123456789abcdef'),
    ('  emulator-5554          offline', 'emulator-5554'),
    ('ro.serialno=abcd1234ef567890', 'abcd1234ef567890'),
    ('[ro.boot.serialno]: [abcd1234ef567890]', 'abcd1234ef567890'),
    ('serial number: 9f8e7d6c5b4a', '9f8e7d6c5b4a'),
    ('"C:/tools/adb.exe" -s 0123456789abcdef shell getprop', '0123456789abcdef'),
    ('1ZNBJ9E00C0XYZ\tdevice', '1ZNBJ9E00C0XYZ'),
])
def test_every_serial_form_is_masked(ids, text, secret):
    out = ids(text)
    assert secret not in out and re.search(r'h:[0-9a-f]{8}', out), out


@pytest.mark.parametrize('text', [
    'lane head 3ef20ed04d6d',                     # a commit hash alone is not a serial
    'Android device found',                       # a word before an adb state word is not a serial
    'ffmpeg -s 1920x1080 -i x',                   # -s of another program
    '(no serial number)',
    'relay 2a3f7c1bbb192fd6bef8479ae4d759b70fc3106d9049eaaf9a4694e2e35dfa7e',
])
def test_neg_the_new_rules_mask_nothing_else(ids, text):
    assert ids(text) == text


# ---- lead 39, 19.12 (B1): silent goggles are named as switched off, only charging --------------------------------

def _silent_reach(monkeypatch):
    usb = _alone(monkeypatch)
    usb.state = lambda: 'silent'                 # on USB, no answer to detect(): the reach loop's silent branch
    return usb


def test_the_tabs_reason_for_silent_goggles_is_the_reach_loops_own_switched_off_charging(monkeypatch):
    usb = _silent_reach(monkeypatch)
    with pytest.raises(sl.ServiceModeTimeout) as end:
        sl.reach_within(usb, 1, {'close_assistant': False}, 90.0, total_s=90.0, cancel=threading.Event())
    why = api_mod._first_line(end.value)
    assert 'switched off, only charging' in why and 'switch them on' in why and 'on USB but silent for' in why, why
    assert usb.sends == []                       # nothing was sent to silent goggles
    seconds = int(re.search(r'silent for (\d+) s', why).group(1))
    assert 80 <= seconds <= 95, why              # from the first silent answer, not from Start


def test_neg_goggles_that_answer_keep_the_old_time_limit_reason(monkeypatch):
    usb = _alone(monkeypatch)
    usb.state = lambda: 'home'                   # they keep answering on USB and take the command,
    usb.find_goggles = lambda: None              # but adb never finds them
    with pytest.raises(sl.ServiceModeTimeout) as end:
        sl.reach_within(usb, 1, {'close_assistant': False}, 90.0, total_s=90.0, cancel=threading.Event())
    assert 'charging' not in str(end.value) and usb.sends


def test_the_tab_shows_that_reason_in_the_fallback_line(monkeypatch):
    usb = _silent_reach(monkeypatch)

    def reach(bus, total_s, cancel=None, silent=None):
        sl.reach_within(usb, 1, {'close_assistant': False}, 90.0, total_s=total_s, cancel=cancel)
    api = api_mod.ReceiveApi(reach_service=reach, log=lambda line: None)
    seen = []
    monkeypatch.setattr(api, '_network_first', lambda: seen.append(api._fallback) or api_mod._answer(False, 'x'))
    monkeypatch.setattr(api, '_in_service_mode', lambda: False)
    api._reach_run('bus', False, types.SimpleNamespace(release=lambda: None))
    assert seen and 'switched off, only charging; switch them on' in seen[0], seen


def test_the_otg_silence_text_names_switched_off_goggles_in_all_14_languages():
    assert 'switched off and only charging still look connected: switch them on' in EN['shell.rx_msg_goggles_silent']
    words = {'cs': 'nabíjejí', 'de': 'laden', 'fr': 'charger', 'hu': 'töltődő', 'id': 'mengisi daya', 'it': 'caricando',
             'nl': 'laden', 'pl': 'ładują', 'pt-BR': 'carregando', 'ru': 'заряжаются', 'tr': 'şarj', 'uk': 'заряджаються',
             'zh-Hans': '充电'}
    for lang, word in words.items():
        t = json.loads((I18N / ('%s.json' % lang)).read_text(encoding='utf-8'))['shell.rx_msg_goggles_silent']
        assert word in t, lang


def test_the_otg_silence_reason_names_switched_off_goggles(monkeypatch):
    src, sock, clock, logs = _otg(monkeypatch)
    _read_for(src, clock, source_mod.OTG_ANSWER_S + 0.5)
    assert 'switched off and only charging' in src.waiting_detail() and 'Firewall' in src.waiting_detail()
