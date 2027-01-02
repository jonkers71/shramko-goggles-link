"""The share tile lifecycle (gl-wp3-tile): the duty to switch the tile back off is bound to the goggles and the
connection that were switched on, is never sent after the link is lost or to a different pair, and any "switched on
but not confirmed off" is a warning that stays (T1-T6).

gl-wp3-fix1: the same rule after the ON command went out (T7): unless the tile then reads 0 or is confirmed on, the
user is warned that it may still be on — once, one log line — kept apart from the session messages, until the user
dismisses it (the window, the Mac app, the command line).

Simulated only: a fake ServiceGoggles answers the four fixed share commands; no command ever reaches a real device.
"""
import hashlib
import subprocess
import time

import pytest

from gui.recv import api as api_mod
from gui.recv import share_switch as ss
from gui.recv import source as src

MENU = ('            8 : Set parameter       \r\n'
        '            9 : Get parameter       \r\n')


def got(state):
    return MENU + 'get param succeed: valInt 0 valBool %d valDouble 0.000000 valStr x\n' % state


class FakeAdb:
    """Just enough adb for ServiceGoggles.identity(): the (serial, transport) the share-tile duty is bound to."""

    def __init__(self, serial, transport):
        self.serial = serial
        self.transport = transport


class Goggles(src.ServiceGoggles):
    """A goggles in service mode: the relay's own commands and the four share commands, nothing else."""

    def __init__(self, state=0, serial='SN1', transport='1', refuse=False, missing=False, timeout=False,
                 on_ok=True, off_ok=True, read_answers=None, set_answer=None, set_answers=None, confirm_bad=False,
                 off_loses_link=False, off_changes_identity=False):
        super().__init__(FakeAdb(serial, transport))
        self.state = state
        self.missing = missing
        self.refuse = refuse            # both ON and OFF refused (Album playback)
        self.timeout = timeout
        self.on_ok = on_ok
        self.off_ok = off_ok
        self.read_answers = list(read_answers) if read_answers else None
        self.set_answer = set_answer    # a fixed answer for any SET (ON/OFF), overriding the ok/refuse flags
        self.set_answers = (list(set_answers) if set_answers else None)     # one scripted answer per SET, in order;
        # the switch still happens behind them (the ON landed, only its answer was lost)
        self.confirm_bad = confirm_bad  # the read-back right after an ON never parses (the ON answer was lost too)
        self.off_loses_link = off_loses_link              # the link drops right after a clean OFF: the read-back fails
        self.off_changes_identity = off_changes_identity  # a clean OFF is the last word from these goggles: the next
                                                          # read-back is a different pair (the identity changes)
        self._off_just_sent = False                       # a clean OFF just went through and its read-back is next
        self._confirm_pending = False   # an ON went through and its confirming read has not been seen yet
        self.calls = []
        self.relay_sha = ''

    def shell(self, cmd, timeout=30):
        self.calls.append((cmd, timeout))
        if cmd.startswith('sha256sum %s' % src.RELAY_REMOTE):
            return '%s  %s\n' % (self.relay_sha, src.RELAY_REMOTE)
        if cmd in ('chmod 755 %s' % src.RELAY_REMOTE, src.REMOVE_COMMAND):
            return ''
        assert cmd in ss.COMMANDS, 'a command outside the fixed set reached the goggles: %r' % cmd
        if self.timeout:
            raise subprocess.TimeoutExpired(cmd, timeout)
        if self.missing:
            return '/system/bin/sh: /system/bin/test_binder: inaccessible or not found\n'
        if cmd == ss.MENU_COMMAND:
            return MENU
        if cmd == ss.READ_COMMAND:
            if self._off_just_sent and self.off_loses_link:
                self._off_just_sent = False            # the link went after the OFF answer, before the read-back
                raise subprocess.TimeoutExpired(cmd, timeout)
            if self.confirm_bad and self._confirm_pending:
                self._confirm_pending = False     # one torn read-back per ON, as when its answer is lost
                return 'valBool is not in this torn answer\n'
            return self.read_answers.pop(0) if self.read_answers else got(self.state)
        if self.set_answers:
            ok = (self.on_ok if cmd == ss.ON_COMMAND else self.off_ok) and not self.refuse
            if ok:
                self.state = 1 if cmd == ss.ON_COMMAND else 0
                self._confirm_pending = cmd == ss.ON_COMMAND
            return self.set_answers.pop(0)
        if self.set_answer is not None:
            return self.set_answer
        if self.refuse:
            return MENU + 'Liveview workmode is not started yet\ncmd excute failed\n'
        ok = self.on_ok if cmd == ss.ON_COMMAND else self.off_ok
        if ok:
            self.state = 1 if cmd == ss.ON_COMMAND else 0
            self._confirm_pending = cmd == ss.ON_COMMAND
            if cmd == ss.OFF_COMMAND:
                self._off_just_sent = True
                if self.off_changes_identity:           # the OFF landed, then these goggles were swapped out
                    self._adb.serial = (self._adb.serial or 'SN') + '-X'
            return MENU + 'cmd excute succeed\n'
        return MENU + 'cmd excute failed\n'

    def push(self, local, remote):
        raise AssertionError('the relay is already on the goggles in these tests')

    def exec_out(self, cmd):
        raise AssertionError('the relay start is faked in these tests')

    def share_calls(self):
        return [c for c, _t in self.calls if 'test_binder' in c]


@pytest.fixture
def started(monkeypatch):
    starts = []
    monkeypatch.setattr(src.AdbLiveSource, '_start', lambda self: starts.append(1))
    return starts


def make_source(tmp_path, goggles):
    relay = tmp_path / 'ggl_lvrelay'
    relay.write_bytes(b'relay built by build.sh')
    sha = hashlib.sha256(relay.read_bytes()).hexdigest()
    goggles.relay_sha = sha
    return src.AdbLiveSource(find=lambda: goggles, helper=str(relay), helper_sha256=sha, switch_share=True)


# -- T1: switched off at Stop only if switched on (confirmed by re-reading), once --------------------------------------

def test_switch_on_confirms_by_reading_and_switch_back_is_once():
    goggles = Goggles(state=0)
    switch = ss.ShareSwitch(goggles, log=lambda _t: None)
    assert switch.switch_on() is True
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    switch.switch_back()
    switch.switch_back()
    assert goggles.share_calls().count(ss.OFF_COMMAND) == 1
    assert goggles.state == 0 and switch.warning == ''


def test_already_on_is_not_switched_back_at_stop():
    goggles = Goggles(state=1)
    switch = ss.ShareSwitch(goggles, log=lambda _t: None)
    assert switch.switch_on() is True
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert goggles.state == 1 and switch.warning == ''


# -- T2: after the connection is lost, no tile command is sent ----------------------------------------------------------

def test_a_lost_link_sends_no_tile_command_and_warns(tmp_path, started):
    goggles = Goggles(state=0)
    source = make_source(tmp_path, goggles)
    assert source.ready()
    source.open()
    assert goggles.state == 1
    source._lost = True
    source.close()
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert source.tile_warning != ''


# -- T3: the duty belongs to the goggles and the connection that were switched on ---------------------------------------

def test_a_different_goggles_is_never_sent_the_old_off(tmp_path, started):
    a = Goggles(state=0, serial='SN-A', transport='1')
    source = make_source(tmp_path, a)
    assert source.ready()
    source.open()
    assert a.state == 1 and a.share_calls().count(ss.ON_COMMAND) == 1
    b = Goggles(state=1, serial='SN-B', transport='2')
    b.relay_sha = a.relay_sha
    source._adb = b
    source.open()
    source.close()
    assert ss.OFF_COMMAND not in b.share_calls()
    assert b.state == 1 and source.tile_warning != ''


def test_switch_back_refuses_a_changed_identity():
    goggles = Goggles(state=0, serial='SN1', transport='1')
    switch = ss.ShareSwitch(goggles, log=lambda _t: None)
    assert switch.switch_on() is True
    goggles._adb.serial = 'SN2'         # a different goggles on the same (defensive) switch
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert goggles.state == 1 and switch.warning != ''


def test_a_pair_that_cannot_be_identified_is_treated_as_different():
    goggles = Goggles(state=0, serial='SN1', transport='1')
    switch = ss.ShareSwitch(goggles, log=lambda _t: None)
    assert switch.switch_on() is True
    goggles._adb.serial = None          # the goggles can no longer be identified as the same one
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert switch.warning != ''


# -- T4: any refusal or failure leaves the tile as it is, with one log line ---------------------------------------------

def test_switch_back_refusal_leaves_the_tile_and_logs_one_line():
    goggles = Goggles(state=0, off_ok=False)
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is True
    switch.switch_back()
    assert goggles.state == 1                           # the refused OFF left the tile on
    assert len(lines) == 2                              # "switched on" + one line for the refusal
    assert 'switching it back off failed' in lines[1]
    assert switch.warning == lines[1]


# -- gl-wp3-fix2: a clean OFF reply is only the command's acknowledgement, not the state -------------------------------
# The tile is read back once after the OFF (the existing bounded command) while the same goggles and connection are
# still established; only an unambiguous 0 is "switched back off". Anything else warns once and never sends OFF twice.

def test_an_off_answer_that_reads_on_warns_once_and_never_offs_again():
    goggles = Goggles(state=0, read_answers=[got(0), got(1), got(1)])   # the OFF answered, the tile reads on again
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is True
    switch.switch_back()
    assert goggles.share_calls().count(ss.OFF_COMMAND) == 1      # never a second OFF
    assert 'switched back off' not in lines
    assert len(lines) == 2 and 'reads on again' in lines[1]
    assert switch.warning == lines[1]


def test_an_off_answer_whose_read_back_is_unreadable_warns():
    goggles = Goggles(state=0, read_answers=[got(0), got(1), 'valBool is not in this torn answer\n'])
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is True
    switch.switch_back()
    assert goggles.share_calls().count(ss.OFF_COMMAND) == 1
    assert 'switched back off' not in lines
    assert len(lines) == 2 and 'could not be read back' in lines[1]
    assert switch.warning == lines[1]


def test_a_link_lost_between_off_and_read_warns():
    goggles = Goggles(state=0, off_loses_link=True)        # the link went after the OFF answer, before the read-back
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is True
    switch.switch_back()
    assert goggles.share_calls().count(ss.OFF_COMMAND) == 1
    assert 'switched back off' not in lines
    assert len(lines) == 2 and 'could not be read back' in lines[1] and 'adb failed' in lines[1]
    assert switch.warning == lines[1]


def test_a_changed_identity_between_off_and_read_warns_without_a_read():
    goggles = Goggles(state=0, off_changes_identity=True)   # the OFF landed, then a different goggles took the place
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is True
    switch.switch_back()
    assert goggles.share_calls().count(ss.OFF_COMMAND) == 1
    assert goggles.share_calls().count(ss.READ_COMMAND) == 2  # only the two switch-on reads: no read after the swap
    assert 'switched back off' not in lines
    assert len(lines) == 2 and 'changed before' in lines[1]
    assert switch.warning == lines[1]


# -- T5: never silent — the warning is exposed and stays ----------------------------------------------------------------

def test_the_warning_is_exposed_on_the_source_and_stays(tmp_path, started):
    goggles = Goggles(state=0, off_ok=False)
    source = make_source(tmp_path, goggles)
    assert source.ready()
    source.open()
    source.close()
    assert source.tile_warning != ''
    assert 'switching it back off failed' in source.tile_warning
    warning = source.tile_warning
    source.close()                                      # a later close neither clears nor replaces it
    assert source.tile_warning == warning


# -- T6: a split, several-result or unreadable answer is never a success ------------------------------------------------

def test_several_state_results_is_not_a_state():
    goggles = Goggles(state=0, read_answers=[MENU + 'get param succeed: valInt 0 valBool 1 valDouble 0 valStr x\n'
                                                    'get param succeed: valInt 0 valBool 0 valDouble 0 valStr x\n'])
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False
    assert 'several state results' in lines[0]


def test_a_set_answer_with_several_results_is_not_a_success():
    goggles = Goggles(state=0, set_answer=MENU + 'cmd excute succeed\ncmd excute failed\n')
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False
    assert 'refused' in lines[0]


def test_a_split_or_incomplete_answer_is_not_a_success():
    goggles = Goggles(state=0, set_answer=MENU + 'cmd excute\n')   # truncated: no "succeed"
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False
    assert 'does not parse' in lines[0]


# -- T7 (gl-wp3-fix1): after any ON that was sent, unless the tile then reads 0 or is confirmed on, the user is ----
# warned that it may still be on (once, one log line); an OFF is never sent for a switch-on that was not confirmed.

def test_the_confirming_read_failing_warns_once_and_no_off_is_sent():
    goggles = Goggles(state=0, read_answers=[got(0), 'valBool is not in this torn answer\n'])
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False
    assert goggles.state == 1                           # the ON landed; it is its confirmation that failed
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert len(lines) == 1 and 'may still be on' in lines[0]          # one log line: the command line prints it
    assert switch.warning == lines[0]
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()                # not confirmed on: never an OFF (the rule)


def test_an_on_answer_lost_and_the_state_unreadable_warns():
    goggles = Goggles(state=0, set_answer='', read_answers=[got(0), ''])    # the ON's answer never came back
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert len(lines) == 1 and 'may still be on' in lines[0] and switch.warning == lines[0]
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()


def test_an_answered_on_that_reads_off_again_needs_no_warning():
    goggles = Goggles(state=0, set_answer=MENU + 'cmd excute succeed\n')   # answered clean, but the ON did not take
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False and goggles.state == 0
    assert len(lines) == 1 and 'off' in lines[0] and 'may still be on' not in lines[0]
    assert switch.warning == ''


def test_a_refused_on_that_reads_off_afterwards_warns_not():
    goggles = Goggles(state=0, refuse=True)
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False and goggles.state == 0
    # the added confirming read of gl-wp3-fix1 after the refusal sees the tile off: no warning is owed
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert len(lines) == 1 and 'refused' in lines[0] and 'workmode is not started' in lines[0]
    assert switch.warning == ''
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()


def test_lost_ack_then_on_must_warn_instead_of_inheriting_authority():
    goggles = Goggles(state=0, set_answers=[''], read_answers=[got(0), got(1)])
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on() is False   # state alone cannot attribute the change to this program
    assert len(lines) == 1 and 'may still be on' in lines[0] and switch.warning == lines[0]
    switch.switch_back()
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert goggles.state == 1


def test_a_refused_on_warns_not_through_the_source(tmp_path, started):
    goggles = Goggles(state=0, refuse=True)
    source = make_source(tmp_path, goggles)
    assert source.ready()
    source.open()
    source.close()
    assert goggles.state == 0 and source.tile_warning == ''


# -- T8 (gl-wp3-fix1): reconnecting - the same pair on a new connection, a different pair; the exact commands each --
# side saw. (The unidentifiable pair is test_a_pair_that_cannot_be_identified_is_treated_as_different above.)

def test_the_same_pair_on_a_new_connection_inherits_nothing(tmp_path, started):
    a1 = Goggles(state=0, serial='SN-A', transport='1')             # the first connection to SN-A
    source = make_source(tmp_path, a1)
    assert source.ready()
    source.open()
    assert a1.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    source._lost = True                                             # the link is lost before Stop
    source.close()
    assert a1.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]   # nothing more
    first = source.tile_warning
    assert 'link was lost' in first
    a2 = Goggles(state=1, serial='SN-A', transport='2')             # the same goggles, a new connection
    a2.relay_sha = a1.relay_sha
    source._adb = a2
    source.open()
    source.close()
    # the tile was still on from the lost duty: the new connection reads it on, switches nothing, and close() sends
    # nothing -- the abandoned duty is the warning, never a tile command
    assert a2.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND] and a2.state == 1
    assert source.tile_warning == first                             # a new Start never clears the warning


def test_the_different_pair_sees_these_commands_and_never_the_old_off(tmp_path, started):
    a = Goggles(state=0, serial='SN-A', transport='1')
    source = make_source(tmp_path, a)
    assert source.ready()
    source.open()
    b = Goggles(state=1, serial='SN-B', transport='2')              # another goggles takes the place of A
    b.relay_sha = a.relay_sha
    source._adb = b
    source.open()
    source.close()
    assert a.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert b.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND]    # only the new one's own switch-on look
    assert source.tile_warning != ''


# -- T5 in the window (gl-wp3-fix1): the pending warning lives in the tab, kept apart from the session messages ----

def wait_for(check, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not check():
        time.sleep(0.02)
    return check()


def _quiet_read(self):
    time.sleep(0.05)
    return None


@pytest.fixture
def command_line(monkeypatch):
    """The command line (the run log): every warning line ShareSwitch writes."""
    lines = []
    monkeypatch.setattr(ss, 'run_log', lines.append)
    return lines


def api_source(tmp_path, box):
    """A real AdbLiveSource over the fake goggles that `box` names, one source per call (the api makes one per
    Start). The tile switching is real; the relay start and the reading are faked (make_api)."""
    relay = tmp_path / 'ggl_lvrelay'
    relay.write_bytes(b'relay built by build.sh')
    sha = hashlib.sha256(relay.read_bytes()).hexdigest()

    def make():
        box['goggles'].relay_sha = sha            # the goggles this Start finds already has the relay's bytes
        return src.AdbLiveSource(find=lambda: box['goggles'], helper=str(relay), helper_sha256=sha,
                                 switch_share=True)
    return make


def make_api(tmp_path, monkeypatch, factory):
    monkeypatch.setattr(src.AdbLiveSource, '_start', lambda self: None)     # the relay start is faked here
    monkeypatch.setattr(src.AdbLiveSource, 'read', _quiet_read)             # no units in these tests
    return api_mod.ReceiveApi(None, None, net_status=lambda: 'ready',
                              net_setup=lambda: pytest.fail('the network step never runs in service mode'),
                              make_adb_source=factory, service_goggles=lambda: object(),
                              ffmpeg=lambda: None, folder=str(tmp_path / 'videos'), settings_base=tmp_path,
                              tg_present=lambda: False)


def api_run(api):
    assert api.start({'consent': True})['ok']
    assert wait_for(lambda: api._running())


def api_stop(api):
    api.stop()
    assert wait_for(lambda: not api._running())


def test_the_warning_stays_across_a_new_start_and_a_competing_message(tmp_path, monkeypatch, command_line):
    box = {'goggles': Goggles(state=0, confirm_bad=True)}       # the ON lands; its confirming read never parses
    api = make_api(tmp_path, monkeypatch, api_source(tmp_path, box))
    assert api.state()['tile_warning'] == ''
    api_run(api)
    assert wait_for(lambda: api.state()['tile_warning'] != '')
    first = api.state()['tile_warning']
    assert first.startswith('share tile:') and 'may still be on' in first
    assert api._rx.snapshot()['tile_warn_seq'] == 1   # the incident counter the Mac helper reports once per
    api_stop(api)
    assert api.state()['tile_warning'] == first                 # Stop keeps it (the duty could not be met)
    # a new Start: a new session and a new source. The tile still reads on from the incident, so nothing is sent;
    # the running session's (competing) message goes on -- the warning stays beside it, unchanged
    api_run(api)
    assert wait_for(lambda: api.state()['phase'] == 'waiting_picture')
    shown = api.state()
    assert shown['tile_warning'] == first and shown['message'] == 'shell.rx_msg_waiting_picture'
    api_stop(api)
    assert api.state()['tile_warning'] == first                 # a later success never clears it either
    # one incident: one line on the command line (the api's own "Stop pressed" lines are beside it)
    assert [ln for ln in command_line if ln.startswith('share tile:')] == [first]
    api.dismiss_tile_warning()                                  # cleanup for the window's sake


def test_a_second_warning_never_replaces_the_pending_one(tmp_path, monkeypatch, command_line):
    box = {'goggles': Goggles(state=0, confirm_bad=True)}
    api = make_api(tmp_path, monkeypatch, api_source(tmp_path, box))
    api_run(api)
    assert wait_for(lambda: api.state()['tile_warning'] != '')
    first = api.state()['tile_warning']
    api_stop(api)
    box['goggles'] = Goggles(state=0, off_ok=False)             # a new incident: the switch-back is refused
    api_run(api)
    # A live worker may still be preparing. Stop must exercise the actual switch-back duty.
    assert wait_for(lambda: api.state()['phase'] == 'waiting_picture')
    assert [cmd for cmd, _ in box['goggles'].calls].count(ss.ON_COMMAND) == 1
    assert api.state()['tile_warning'] == first                 # still the first, while the second runs
    api_stop(api)
    warnings = [ln for ln in command_line if 'may still be on' in ln]
    assert len(warnings) == 2 and warnings[0] == first          # each incident: one line on the command line
    assert 'switching it back off failed' in warnings[1]
    assert api.state()['tile_warning'] == first                 # never overwritten by the second
    assert box['goggles'].state == 1                            # the refused OFF left the tile on
    api.dismiss_tile_warning()


def test_dismissal_clears_the_warning_and_a_new_incident_warns_again(tmp_path, monkeypatch, command_line):
    box = {'goggles': Goggles(state=0, confirm_bad=True)}
    api = make_api(tmp_path, monkeypatch, api_source(tmp_path, box))
    assert api.dismiss_tile_warning()['ok']                     # before any session: a no-op answer
    api_run(api)
    assert wait_for(lambda: api.state()['tile_warning'] != '')
    first = api.state()['tile_warning']
    api_stop(api)
    out = api.dismiss_tile_warning()
    assert set(out) == {'ok', 'message', 'detail'} and out['ok'] and out['message'] == 'shell.rx_msg_idle'
    assert api.state()['tile_warning'] == ''                    # dismissed: gone, and it does not come back
    assert api.state()['tile_warning'] == ''                    # (the ended session's source was cleared too)
    box['goggles'] = Goggles(state=0, off_ok=False)             # a new incident: the switch-back is refused
    api_run(api)
    # A live worker may still be preparing. Stop must exercise the actual switch-back duty.
    assert wait_for(lambda: api.state()['phase'] == 'waiting_picture')
    assert [cmd for cmd, _ in box['goggles'].calls].count(ss.ON_COMMAND) == 1
    assert api.state()['tile_warning'] == ''                    # a running session's message never re-shows it
    api_stop(api)
    later = api.state()['tile_warning']
    assert 'switching it back off failed' in later and later != first
    api.dismiss_tile_warning()


@pytest.mark.parametrize('when', ['before', 'during', 'after'])
def test_dismiss_only_the_visible_incident(tmp_path, monkeypatch, when):
    api = make_api(tmp_path, monkeypatch, None)
    source = src.AdbLiveSource(find=lambda: None, switch_share=False)
    api._rx = api_mod.ReceiveSession(source, folder=str(tmp_path))
    source._tile_warn('first')
    first = api.state()
    assert first['tile_warning'] == 'first'
    if when == 'during':
        # A delayed snapshot returns after dismissal. The old text must not reappear.
        snap = api._rx.snapshot

        def race():
            seen = snap()
            source._tile_warn('second')
            api.dismiss_tile_warning(first['tile_warn_seq'])
            return seen

        monkeypatch.setattr(api._rx, 'snapshot', race)
        api.state()
        monkeypatch.setattr(api._rx, 'snapshot', snap)
    if when == 'before':
        source._tile_warn('second')
    if when != 'during':
        api.dismiss_tile_warning()
    if when == 'after':
        source._tile_warn('second')
    second = api.state()
    assert second['tile_warning'] == 'second'
    assert second['tile_warn_seq'] != first['tile_warn_seq']
    api.dismiss_tile_warning(first['tile_warn_seq'])   # delayed duplicate click
    assert api.state()['tile_warning'] == 'second'
    api.dismiss_tile_warning(second['tile_warn_seq'])
    assert api.state()['tile_warning'] == ''


def test_unpolled_warning_survives_restart(tmp_path, monkeypatch):
    box = {'goggles': Goggles(off_ok=False)}
    api = make_api(tmp_path, monkeypatch, api_source(tmp_path, box))
    api_run(api)
    assert wait_for(lambda: api._rx.phase == 'waiting_picture')
    api_stop(api)
    box['goggles'] = Goggles(confirm_bad=True)
    api_run(api)
    try:
        assert wait_for(lambda: api._rx.phase == 'waiting_picture')
        assert 'switching it back off failed' in api.state()['tile_warning']
        api.dismiss_tile_warning()
        assert 'could not be read back' in api.state()['tile_warning']
    finally:
        api_stop(api)


def test_blocked_log_cannot_delay_warning_or_hold_close():
    import threading
    entered, release = threading.Event(), threading.Event()
    words = []

    def log(text):
        if 'switching it back off failed' in text:
            entered.set()
            release.wait(4)
    switch = ss.ShareSwitch(Goggles(off_ok=False), log=log, warn=words.append)
    assert switch.switch_on()
    closer = threading.Thread(target=switch.switch_back)
    closer.start()
    try:
        assert entered.wait(2)
        assert len(words) == 1 and 'check that the tile is off' in words[0]
        closer.join(1)
        assert not closer.is_alive()
    finally:
        release.set()
        closer.join(2)


@pytest.mark.parametrize('change', ['before', 'on', 'confirm', 'menu', 'off-read'])
def test_no_duty_transfers_on_identity_change(change):
    class Changed(Goggles):
        def shell(self, cmd, timeout=30):
            out = super().shell(cmd, timeout)
            n = self.share_calls().count(cmd)
            if ((change == 'on' and cmd == ss.ON_COMMAND)
                    or (change == 'confirm' and cmd == ss.READ_COMMAND and n == 2)
                    or (change == 'menu' and cmd == ss.MENU_COMMAND and n == 2)
                    or (change == 'off-read' and cmd == ss.READ_COMMAND and n == 3)):
                self._adb.transport = '2'
            return out
    goggles = Changed(transport=None if change == 'before' else '1')
    switch = ss.ShareSwitch(goggles, log=lambda _text: None)
    switch.switch_on()
    switch.switch_back()
    assert goggles.share_calls().count(ss.OFF_COMMAND) == int(change == 'off-read')
    if change == 'before':
        assert ss.ON_COMMAND not in goggles.share_calls()
    else:
        assert switch.warning


def test_eof_before_the_next_queue_read_forbids_off(tmp_path):
    from test_recv_adb_relay import Pipe, Proc

    class Offline(Goggles):
        def exec_out(self, cmd):
            pipe = Pipe()
            pipe.end()
            return Proc(pipe)

    goggles = Offline()
    source = make_source(tmp_path, goggles)
    assert source.ready()
    source.open()
    try:
        source._reader.join(2)
        assert not source._reader.is_alive()
    finally:
        source.close()  # Stop before read() could consume the queued EOF
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert 'lost' in source.tile_warning


@pytest.mark.parametrize('suffix', ['cmd excute failed\n', 'get param succeed: valInt 0 valBool 2\n'])
def test_ambiguous_confirmation_does_not_confer_authority(suffix):
    goggles = Goggles(read_answers=[got(0), got(1) + suffix])
    switch = ss.ShareSwitch(goggles, log=lambda _text: None)
    switch.switch_on()
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert 'may still be on' in switch.warning


@pytest.mark.parametrize('answer', ['cmd excute failed\n', 'cmd excute succeed\ncmd excute failed\n',
                                    'cmd excute succeed\ncmd excute succeed\n', 'cmd excute succeeded\n'])
def test_a_refusal_or_conflicting_answer_then_on_does_not_authorise_off(answer):
    goggles = Goggles(read_answers=[got(0), got(1)], set_answer=answer)
    switch = ss.ShareSwitch(goggles, log=lambda _text: None)
    switch.switch_on()
    switch.switch_back()
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND, ss.READ_COMMAND]
    assert 'may still be on' in switch.warning


@pytest.mark.parametrize('value', ['1.5', '1 valBool 0'])
def test_a_malformed_state_is_not_confirmation(value):
    goggles = Goggles(read_answers=[got(0), 'get param succeed: valInt 0 valBool ' + value + '\n'])
    switch = ss.ShareSwitch(goggles, log=lambda _text: None)
    switch.switch_on()
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert 'may still be on' in switch.warning


@pytest.mark.parametrize('reply', [None, 'adb: error: device offline', 'adb timed out after 10 s',
                                   'error: no device with transport id 2', 'cmd excute succeed\nadb: error: closed'])
def test_lost_link_on_switch_on_never_receives_another_tile_command(reply):
    class Lost(Goggles):
        def shell(self, cmd, timeout=30):
            answer = super().shell(cmd, timeout)
            if cmd == ss.ON_COMMAND:
                if reply is not None:
                    return reply
                raise OSError('link lost')
            return answer

    goggles = Lost()
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    switch.switch_on()
    switch.switch_back()
    assert goggles.share_calls() == [ss.MENU_COMMAND, ss.READ_COMMAND, ss.ON_COMMAND]
    assert len(lines) == 1 and 'may still be on' in lines[0] and switch.warning == lines[0]


def test_unreadable_menu_at_stop_is_one_warning():
    goggles = Goggles()
    lines = []
    switch = ss.ShareSwitch(goggles, log=lines.append)
    assert switch.switch_on()
    goggles.missing = True
    switch.switch_back()
    assert ss.OFF_COMMAND not in goggles.share_calls()
    assert len(lines) == 2 and 'may still be on' in lines[-1] and switch.warning == lines[-1]
