"""The share tile switch of the service-mode receive (gui/recv/share_switch.py, wired in AdbLiveSource).

DJI's tile "Share Liveview to Mobile Device via Wi-Fi" is off after every goggles power-on and, off, the goggles send
no video. Start switches it on through DJI's /system/bin/test_binder (menu items 9 get, 8 set), Stop switches it back
off only when Start switched it on. Measured 18.12.2026 on a Goggles 3; here a fake ServiceGoggles answers with the
lines test_binder printed then. Goggles rule: only three fixed command strings ever go to the goggles.
"""
import ast
import re
import subprocess
from pathlib import Path

import pytest

from gui.recv import share_switch as ss
from gui.recv import source as src

ROOT = Path(__file__).resolve().parents[1]
MENU = (  # the menu part of `(sleep 1; echo x) | /system/bin/test_binder` on DJI Goggles 3 firmware 01.00.1600,
    # read 18.12.2026 in the live check of the review fixes (CRLF and the padding spaces are DJI's)
    'dji_media_server connect done! context [0x0]\r\n'
    '    Cmd table:                      \r\n'
    '            x : Exit binder test    \r\n'
    '            m : Switch workmode     \r\n'
    '            h : Display help        \r\n'
    '            1 : Start background rec            \r\n'
    '            3 : Get all storage dev info        \r\n'
    '            5 : Format storage dev with index   \r\n'
    '            6 : Set mute state      \r\n'
    '            8 : Set parameter       \r\n'
    '            9 : Get parameter       \r\n'
    'Event: display latency changed 85219\r\n')
L8, L9 = '            8 : Set parameter       \r\n', '            9 : Get parameter       \r\n'
L5 = '            5 : Format storage dev with index   \r\n'
GARBAGE_STR = b'\x8f\xff\x00\x13'.decode('utf-8', errors='replace')


def got(state):
    return MENU + 'get param succeed: valInt 0 valBool %d valDouble 0.000000 valStr %s\n' % (state, GARBAGE_STR)


class FakeGoggles(src.ServiceGoggles):
    """The goggles in service mode: the relay's own commands and the three share commands, nothing else."""

    def __init__(self, state=0, missing=False, garbage=False, refuse=False, timeout=False, relay_sha=''):
        super().__init__(adb=None)
        self.state, self.missing, self.garbage, self.refuse, self.timeout = state, missing, garbage, refuse, timeout
        self.relay_sha = relay_sha
        self.menu = MENU
        self.calls = []

    def shell(self, cmd, timeout=30):
        self.calls.append((cmd, timeout))
        if cmd.startswith('sha256sum %s' % src.RELAY_REMOTE):
            return '%s  %s\n' % (self.relay_sha, src.RELAY_REMOTE)
        if cmd in ('chmod 755 %s' % src.RELAY_REMOTE, src.REMOVE_COMMAND):
            return ''
        assert cmd in ss.COMMANDS, 'a command outside the fixed set reached the goggles: %r' % cmd
        assert timeout == ss.TIMEOUT_S == 10
        if self.timeout:
            raise subprocess.TimeoutExpired(cmd, timeout)
        if self.missing:
            return '/system/bin/sh: /system/bin/test_binder: inaccessible or not found\n'
        if self.garbage:
            return b'\x00\x9c\xfe binder \xff\x01\n'.decode('utf-8', errors='replace')
        if cmd == ss.MENU_COMMAND:
            return self.menu
        if cmd == ss.READ_COMMAND:
            return got(self.state)
        if self.refuse:
            return MENU + 'Liveview workmode is not started yet\ncmd excute failed\n'
        self.state = 1 if cmd == ss.ON_COMMAND else 0
        return MENU + 'cmd excute succeed\n'

    def push(self, local, remote):
        raise AssertionError('the relay is already on the goggles in these tests')

    def exec_out(self, cmd):
        raise AssertionError('the relay start is faked in these tests')

    def identity(self):
        return 'fake', '1'

    def share_calls(self):
        return [c for c, _t in self.calls if 'test_binder' in c]


@pytest.fixture
def log(monkeypatch):
    lines = []
    monkeypatch.setattr(ss, 'run_log', lines.append)
    return lines


@pytest.fixture
def started(monkeypatch):
    """The relay start is faked: these tests look at the share tile only."""
    starts = []
    monkeypatch.setattr(src.AdbLiveSource, '_start', lambda self: starts.append(1))
    return starts


def adb_source(tmp_path, goggles, **kw):
    import hashlib
    relay = tmp_path / 'ggl_lvrelay'
    relay.write_bytes(b'relay built by build.sh')
    sha = hashlib.sha256(relay.read_bytes()).hexdigest()
    goggles.relay_sha = sha
    kw.setdefault('switch_share', True)
    return src.AdbLiveSource(find=lambda: goggles, helper=str(relay), helper_sha256=sha, **kw)


def run(source):
    assert source.ready()
    source.open()


# -- the commands -----------------------------------------------------------------------------------------------------

def test_the_three_commands_are_exactly_these_strings():
    assert ss.READ_COMMAND == ('(echo 9; echo "liveview_wifi_share_enable_state 1"; sleep 1; echo x) '
                               '| /system/bin/test_binder')
    assert ss.ON_COMMAND == ('(echo 8; echo "liveview_wifi_share_enable_state 1 1"; sleep 2; echo x) '
                             '| /system/bin/test_binder')
    assert ss.OFF_COMMAND == ('(echo 8; echo "liveview_wifi_share_enable_state 1 0"; sleep 2; echo x) '
                              '| /system/bin/test_binder')
    assert ss.MENU_COMMAND == '(sleep 1; echo x) | /system/bin/test_binder'
    assert ss.COMMANDS == (ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.OFF_COMMAND)
    assert ss.TIMEOUT_S == 10


def test_only_menu_items_8_and_9_and_no_other_write_in_the_module():
    text = (ROOT / 'gui' / 'recv' / 'share_switch.py').read_text(encoding='utf-8')
    code = text[text.index('\nimport re'):]
    assert sorted(set(re.findall(r'echo (\w+);', code))) == ['8', '9']     # item 5 formats the storage: never
    for word in ('setprop', 'kill', 'mount', 'rm ', ' > ', '>>', 'dd ', 'reboot', 'format', '%s', '.format(', 'f"'):
        assert word not in ''.join(ss.COMMANDS), word
    for word in ('setprop', 'kill', 'mount', 'rm -', 'reboot'):
        assert word not in code, word
    # every string of the module that pipes into a shell is one of the three whole literals: nothing is assembled
    piped = {n.value for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and 'echo' in n.value}
    assert piped == set(ss.COMMANDS)


def test_any_other_command_is_refused_before_it_reaches_the_goggles():
    goggles = FakeGoggles()
    switch = ss.ShareSwitch(goggles, log=lambda _t: None)
    for cmd in ('(echo 5; echo x) | /system/bin/test_binder', ss.ON_COMMAND + '; reboot', ''):
        with pytest.raises(ValueError):
            switch._send(cmd)
    assert goggles.calls == []


def test_service_goggles_passes_the_timeout_to_adb():
    seen = []

    class Adb:
        def shell(self, cmd, timeout=60):
            seen.append((cmd, timeout))
            return 'ok'

    goggles = src.ServiceGoggles(Adb())
    assert goggles.shell(ss.READ_COMMAND, timeout=ss.TIMEOUT_S) == 'ok'
    assert goggles.shell('chmod 755 x') == 'ok'
    assert seen == [(ss.READ_COMMAND, 10), ('chmod 755 x', 30)]


# -- the source -------------------------------------------------------------------------------------------------------

def test_off_is_switched_on_at_start_and_back_off_at_stop(tmp_path, log, started):
    goggles = FakeGoggles(state=0)
    source = adb_source(tmp_path, goggles)
    run(source)
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert goggles.state == 1 and started == [1]
    source.close()
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND,
                                     ss.MENU_COMMAND, ss.OFF_COMMAND, ss.READ_COMMAND]
    assert goggles.state == 0
    source.close()                                  # a second close sends nothing more
    assert len(goggles.share_calls()) == 7
    assert log == ['share tile: switched on by this program (it was off)', 'share tile: switched back off']


def test_already_on_is_left_untouched_at_stop(tmp_path, log, started):
    goggles = FakeGoggles(state=1)
    source = adb_source(tmp_path, goggles)
    run(source)
    source.close()
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND]
    assert goggles.state == 1 and log == []


def test_no_test_binder_leaves_everything_and_logs_one_line(tmp_path, log, started):
    goggles = FakeGoggles(missing=True)
    source = adb_source(tmp_path, goggles)
    run(source)
    source.close()
    assert goggles.share_calls() == [ss.MENU_COMMAND] and started == [1]
    assert len(log) == 1 and 'not found' in log[0] and 'left as it is' in log[0]


def test_garbage_answer_is_not_a_state(tmp_path, log, started):
    goggles = FakeGoggles(garbage=True)
    source = adb_source(tmp_path, goggles)
    run(source)
    source.close()
    assert goggles.share_calls() == [ss.MENU_COMMAND]
    assert len(log) == 1 and 'does not parse' in log[0]
    assert all(' ' <= ch <= '~' for ch in log[0])


def test_set_refused_in_album_playback_is_logged_and_not_undone(tmp_path, log, started):
    goggles = FakeGoggles(state=0, refuse=True)
    source = adb_source(tmp_path, goggles)
    run(source)
    source.close()
    # gl-wp3-fix1: the re-read after a refused ON - it is what lets a refusal that reads off stay without a warning
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert goggles.state == 0
    assert len(log) == 1 and 'refused' in log[0] and 'workmode is not started' in log[0]


def test_adb_timeout_leaves_the_tile(tmp_path, log, started):
    goggles = FakeGoggles(timeout=True)
    source = adb_source(tmp_path, goggles)
    run(source)
    source.close()
    assert goggles.share_calls() == [ss.MENU_COMMAND]
    assert len(log) == 1 and 'TimeoutExpired' in log[0]


def test_a_failed_relay_start_switches_the_tile_back(tmp_path, log, monkeypatch):
    def broken(_self):
        raise OSError('adb exec-out did not start')

    monkeypatch.setattr(src.AdbLiveSource, '_start', broken)
    goggles = FakeGoggles(state=0)
    source = adb_source(tmp_path, goggles)
    assert source.ready()
    with pytest.raises(OSError):
        source.open()
    assert goggles.share_calls()[-2:] == [ss.OFF_COMMAND, ss.READ_COMMAND] and goggles.state == 0


def test_only_the_program_own_goggles_lookup_switches_by_default(tmp_path, started):
    """AdbLiveSource() (the window's Start, find_service_goggles) switches; a test's own `find` does not unless
    asked, so the relay tests' fakes see no share command."""
    assert src.AdbLiveSource()._switch_share is True
    goggles = FakeGoggles(state=0)
    source = adb_source(tmp_path, goggles, switch_share=None)
    run(source)
    source.close()
    assert goggles.share_calls() == []


# -- the menu is read before any 9 or 8 (review 18.12: they went blind; item 5 of that menu formats the storage) ------

OTHER_MENUS = {
    'no-8': MENU.replace(L8, ''),
    'no-9': MENU.replace(L9, ''),
    '8-is-format': MENU.replace(L8, L5.replace('5 :', '8 :')),
    '5-and-8-swapped': MENU.replace(L5, L8.replace('8 :', '5 :')).replace(L8, L5.replace('5 :', '8 :')),
    'two-8s': MENU.replace(L8, L8 + L5.replace('5 :', '8 :')),
    'other-wording': MENU.replace('Set parameter', 'set param').replace('Get parameter', 'get param'),
    'empty': '',
}


def test_the_real_menu_lets_items_9_and_8_through(log):
    goggles = FakeGoggles(state=0)
    switch = ss.ShareSwitch(goggles)
    assert switch.switch_on() is True and goggles.state == 1
    switch.switch_back()
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND,
                                     ss.MENU_COMMAND, ss.OFF_COMMAND, ss.READ_COMMAND]
    assert goggles.state == 0


@pytest.mark.parametrize('menu', list(OTHER_MENUS.values()), ids=list(OTHER_MENUS))
def test_another_menu_sends_nothing_but_the_menu_read(menu, log):
    goggles = FakeGoggles(state=0)
    goggles.menu = menu
    switch = ss.ShareSwitch(goggles)
    assert switch.switch_on() is False              # what a tile that cannot be switched gives: the tile-off text
    switch.switch_back()
    assert goggles.share_calls() == [ss.MENU_COMMAND] and goggles.state == 0
    assert len(log) == 1 and 'menu' in log[0] and 'left as it is' in log[0]


@pytest.mark.parametrize('trouble', ['timeout', 'missing', 'garbage'])
def test_a_failed_menu_read_sends_nothing_more(trouble, log):
    goggles = FakeGoggles(state=0, **{trouble: True})
    assert ss.ShareSwitch(goggles).switch_on() is False
    assert goggles.share_calls() == [ss.MENU_COMMAND] and len(log) == 1


def test_another_menu_through_the_source_still_starts_the_relay(tmp_path, log, started):
    goggles = FakeGoggles(state=0)
    goggles.menu = OTHER_MENUS['8-is-format']
    source = adb_source(tmp_path, goggles)
    run(source)
    source.close()
    assert goggles.share_calls() == [ss.MENU_COMMAND] and started == [1] and goggles.state == 0
    assert len(log) == 1


def test_the_relay_file_is_removed_after_the_tile_went_back(tmp_path, log, started):
    goggles = FakeGoggles(state=0)
    source = adb_source(tmp_path, goggles)
    run(source)
    source.close()
    assert [c for c, _t in goggles.calls][-3:] == [
        ss.OFF_COMMAND, ss.READ_COMMAND, 'rm -f /data/local/tmp/ggl_lvrelay /data/local/tmp/ggl_lvrelay.tmp']
