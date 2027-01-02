"""DJI's tile "Share Liveview to Mobile Device via Wi-Fi", switched by this program in service mode.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

With the tile off the goggles send no video to the relay (gui/recv/source.py AdbLiveSource), and DJI switches it
off at every goggles power-on. Measured 18.12.2026 on a Goggles 3 in service mode (adb shell is root): DJI's own
menu tool /system/bin/test_binder reads and sets the parameter behind the tile, exactly as DJI's
/system/bin/test_wifi_share_switch.sh does and as the tile itself does (media_binder_set_bool
liveview_wifi_share_enable_state). Off: 0 video units in 7 s; after the set: about 55 units a second from 0.1 s,
starting with an IDR. During full-screen Album playback DJI refuses the set ("Liveview workmode is not started yet").

Safety (public-surface-security.md item 9, goggles): only the four fixed command strings below are ever sent, all
literals, none built from any input. Menu items 9 (get) and 8 (set) only; never any other item of test_binder (item
5 formats the storage). Before any 9 or 8 the menu itself is read (MENU_COMMAND sends no item number) and must list
exactly "8 : Set parameter" and "9 : Get parameter" (each once; spaces collapsed): another firmware could
number its items differently. No write to /system,
no property set, no process signalled. Any failure (no test_binder, another menu, output that does not parse, a
refusal, a timeout) leaves the tile as it is and writes one line to the run log. When the ON went out but no read
confirms the tile off again, the tile may be on: that is never silent — the warning (T5, gl-wp3-fix1) is raised
once, in the window, the Mac app and the run log.
"""
import re

TEST_BINDER = '/system/bin/test_binder'
#: The menu only: test_binder prints it, then gets "x" (exit) and no item number.
MENU_COMMAND = '(sleep 1; echo x) | /system/bin/test_binder'
#: What the menu must list before item 9 or 8 is sent: item, colon, text, runs of spaces collapsed (DJI pads its
#: table with spaces and ends lines with CRLF). Read from DJI Goggles 3 firmware 01.00.1600 on 18.12.2026 (live check
#: of the review fixes): '            8 : Set parameter       ' and '            9 : Get parameter       '.
MENU_ITEMS = {'8': 'Set parameter', '9': 'Get parameter'}
_MENU_LINE = re.compile(r'^(\w)\s*:\s*(.*)$')
#: Read: menu item 9 (get param), parameter type 1 (bool); the answer line carries valBool.
READ_COMMAND = '(echo 9; echo "liveview_wifi_share_enable_state 1"; sleep 1; echo x) | /system/bin/test_binder'
#: Set on / off: menu item 8 (set param), type 1 (bool), value 1 / 0; the answer is "cmd excute succeed" (DJI's sic).
ON_COMMAND = '(echo 8; echo "liveview_wifi_share_enable_state 1 1"; sleep 2; echo x) | /system/bin/test_binder'
OFF_COMMAND = '(echo 8; echo "liveview_wifi_share_enable_state 1 0"; sleep 2; echo x) | /system/bin/test_binder'
#: Everything this module may send to the goggles.
COMMANDS = (MENU_COMMAND, READ_COMMAND, ON_COMMAND, OFF_COMMAND)
TIMEOUT_S = 10

_STATE = re.compile(r'get param succeed: valInt -?\d+ valBool ([01])(?=\s|$)')
_SET_OK = 'cmd excute succeed'
# Adb.shell returns stdout plus stderr even on a nonzero exit (or a timeout).
_LOST = re.compile(r'^(?:adb failed:|adb timed out|(?:adb: )?error:)', re.MULTILINE | re.IGNORECASE)
_REASON = re.compile(r'(fail|error|not started|not found|denied|timed out|refus)', re.IGNORECASE)


def run_log(text):
    """One line to the program's run log: a PC -> goggles session's open log, else this tab's own (gui/recv/runlog.py,
    G8 59c28050 F2a). Nothing when the launcher module is not there, as in a bare test."""
    try:
        from gui.recv import runlog
        runlog.line(text)
    except Exception:  # noqa: BLE001 - a log line never ends the receive session
        pass


def _text(out):
    if isinstance(out, bytes):
        return out.decode('utf-8', errors='replace')
    return out if isinstance(out, str) else ''


def _reason(text):
    """A short printable reason from test_binder's or adb's answer (the line naming the failure), for the log."""
    if len(_STATE.findall(text)) > 1:
        return 'several state results in one answer'
    for line in text.splitlines():
        if _REASON.search(line):
            line = ''.join(ch if ' ' <= ch <= '~' else '?' for ch in line.strip())
            return line[:120]
    return 'no answer of test_binder' if not text.strip() else 'an answer that does not parse'


class ShareSwitch:
    """switch_on() at the source's open(), switch_back() at its close(): the tile goes back off only when
    switch_on() was the one that switched it on (confirmed by a second read), and only on the same goggles and
    connection. A different pair later, or a link lost before Stop, is never sent a tile command on the strength of
    it (T2, T3); instead the warning (T5) is raised once, through `warn`, and kept in `.warning`."""

    def __init__(self, goggles, log=None, warn=None):
        self._goggles = goggles
        self._sink = log or run_log
        self._warn = warn or (lambda _text: None)
        self.switched = False           # this program switched the tile on and has not switched it back yet
        self._on = None                 # the (serial, transport) of the goggles+connection switched on, else None
        self.warning = ''               # T5: set once when switched on but could not be confirmed off again

    def _identity(self):
        ident = getattr(self._goggles, 'identity', None)
        try:
            pair = ident() if callable(ident) else None
        except Exception:  # noqa: BLE001 - no identity means no authority
            return None
        return pair if isinstance(pair, tuple) and len(pair) == 2 and all(pair) else None

    def _log(self, text):
        """A slow run log must not hold up switch-back, warning delivery or cleanup."""
        try:
            from gui.recv import runlog
            runlog.post(self._sink, text, wait=0.1)
        except Exception:  # noqa: BLE001 - the card and tile duty do not depend on log availability
            pass

    def _warn_text(self, text):
        text += '. Switch the goggles off and on, then check that the tile is off.'
        if not self.warning:
            self.warning = text
        self._warn(text)
        self._log(text)

    def _send(self, cmd):
        if cmd not in COMMANDS:
            raise ValueError('not one of the fixed share commands')
        try:
            return _text(self._goggles.shell(cmd, timeout=TIMEOUT_S))
        except Exception as error:  # noqa: BLE001 - adb gone or timed out: the caller logs and leaves the tile
            return 'adb failed: %s' % type(error).__name__

    def _menu_ok(self, *, closing=False):
        """True when test_binder's menu has item 8 exactly as MENU_ITEMS['8'] and 9 as MENU_ITEMS['9'] (one line
        each, nothing else numbered 8 or 9); else one run-log line and False, and nothing more is sent."""
        text = self._send(MENU_COMMAND)
        found = {n: [] for n in MENU_ITEMS}
        for line in text.splitlines():
            item = _MENU_LINE.match(line.strip())
            if item and item.group(1) in found:
                found[item.group(1)].append(' '.join(item.group(2).split()))
        if not _LOST.search(text) and found == {n: [text_] for n, text_ in MENU_ITEMS.items()}:
            return True
        if not closing:  # switch_back posts its own warning and remedy in one line
            self._log('share tile: the test_binder menu does not list "8 : Set parameter" and "9 : Get parameter" '
                      '(%s); left as it is' % _reason(text))
        return False

    def _read(self):
        """(state, answer): 1 on, 0 off, None not known. An answer with several state results is never a state (T6)."""
        text = self._send(READ_COMMAND)
        found = _STATE.findall(text)
        valid = (len(found) == 1 and text.count('get param succeed') == 1
                 and text.count('valBool') == 1 and not _REASON.search(text))
        return (int(found[0]) if valid else None), text

    def _set(self, cmd):
        """True only for one clean success (T6): exactly one `cmd excute succeed` and no failure line, never a partial
        or several-result answer."""
        text = self._send(cmd)
        ok = text.count('cmd excute') == 1 and any(line.strip() == _SET_OK for line in text.splitlines())
        return ok and not _REASON.search(text), text

    def switch_on(self):
        """Switch the tile on when it is off. True when it is on now (it was, or this call switched it).

        Only an acknowledged ON and a confirming read of 1 on that connection confer authority to turn
        the tile off. State alone cannot tell who changed it. Warn when it might have stayed on."""
        pair = self._identity()
        if pair is None:
            self._log('share tile: goggles or connection unidentified; left as it is')
            return False
        if not self._menu_ok():
            return False
        if self._identity() != pair:
            self._log('share tile: goggles or connection changed; left as it is')
            return False
        state, text = self._read()
        if self._identity() != pair:
            self._log('share tile: goggles or connection changed; left as it is')
            return False
        if state is None:
            self._log('share tile: state not read (%s); left as it is' % _reason(text))
            return False
        if state == 1:
            return True
        ok, text = self._set(ON_COMMAND)
        if _LOST.search(text):
            self._warn_text('share tile: the connection failed during switch-on; the tile may still be on')
            return False
        if self._identity() != pair:
            self._warn_text('share tile: the connection changed after switch-on; it may still be on')
            return False
        state, rtext = self._read()
        if self._identity() != pair:
            self._warn_text('share tile: the connection changed during confirmation; it may still be on')
            return False
        if state == 1 and not ok:
            self._warn_text('share tile: the tile reads on but the switch-on was not confirmed (%s); '
                            'it may still be on' % _reason(text))
            return False
        if state == 1:
            self.switched = True
            self._on = pair
            self._log('share tile: switched on by this program (it was off)')
            return True
        if state == 0:                      # confirmed off: the ON did not take, and the tile is off for sure
            if not ok:
                self._log('share tile: switching on refused (%s); left off' % _reason(text))
            else:
                self._log('share tile: the switch-on was answered, but the tile reads off again; left off')
            return False
        self._warn_text('share tile: this program sent the switch-on but the tile could not be read back (%s); '
                        'it may still be on' % _reason(rtext))
        return False

    def switch_back(self):
        """Switch the tile off again, only when switch_on() switched it on, once, and only on the same goggles and
        connection it switched on (T1, T3). Any refusal or failure leaves the tile as it is with one log line (T4)
        and, because it cannot be confirmed off, the warning (T5).

        gl-wp3-fix2: a clean OFF reply is only the command's acknowledgement, not the state. After it the tile is
        read back once (the existing bounded READ_COMMAND) while the same goggles and connection are still
        established; only an unambiguous 0 is "switched back off". A tile that reads on, that cannot be read back,
        or that cannot safely be read (the link or identity changed), raises the warning (T5) once with one log
        line, and an OFF is never sent a second time."""
        if not self.switched:
            return
        self.switched = False
        if self._identity() != self._on:
            self._warn_text('share tile: this program switched it on, but this is no longer the same goggles and '
                            'connection; it was left as it is')
            return
        if not self._menu_ok(closing=True):
            self._warn_text('share tile: this program switched it on but could not read the tile menu to switch it '
                            'back off; it may still be on')
            return
        if self._identity() != self._on:
            self._warn_text('share tile: the connection changed before switch-off; it may still be on')
            return
        ok, text = self._set(OFF_COMMAND)
        if not ok:
            self._warn_text('share tile: this program switched it on but switching it back off failed (%s); it may '
                            'still be on' % _reason(text))
            return
        # the read-back of gl-wp3-fix2: only while the same goggles and connection are still established
        if self._identity() != self._on:
            self._warn_text('share tile: this program switched it off but the goggles and connection changed before '
                            'it could be read back; it may still be on')
            return
        state, rtext = self._read()
        if self._identity() != self._on:
            self._warn_text('share tile: the connection changed during confirmation; it may still be on')
            return
        if state == 0:
            self._log('share tile: switched back off')
            return
        if state == 1:
            self._warn_text('share tile: this program switched it off but the tile reads on again; it may still be on')
            return
        self._warn_text('share tile: this program switched it off but the tile could not be read back (%s); it may '
                        'still be on' % _reason(rtext))

    def abandon(self):
        """The goggles link was lost (or replaced) while the tile was still switched on by this program: the duty
        cannot be met. The warning (T5) is raised once and no tile command is sent (T2)."""
        if not self.switched:
            return
        self.switched = False
        self._warn_text('share tile: this program switched it on but the goggles link was lost before Stop, so it '
                        'could not be switched back off; the goggles may still share their liveview')
