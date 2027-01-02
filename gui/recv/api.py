"""ReceiveApi: the window's `receive` namespace (contract: gui/jsapi.py ReceiveApi), lane 181-recv.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

One ReceiveSession at a time. A start is refused while the PC -> goggles Session is busy, and gui/stream.py refuses
a PC -> goggles start while this receives (gui/recv/session.receiving). The network state is read in a thread of
its own every few seconds while nothing is received (one PowerShell call), so state() never waits for it. On Windows
Start reads it once more and, on needs_setup (again after every goggles power-on), runs the network step itself.

Two sources: 'live' (DJI's Live View over the OTG network, gui/recv/source.py) and 'screencast' (tinkerglass' Screen
Cast mod over tinkerglass' USB mode, gui/recv/screencast.py: the whole goggles screen). state()['sources'] lists
'screencast' only while goggles in tinkerglass' USB mode are found (read in a thread of its own, like the network);
start({'source': 'screencast'}) uses it and skips the network step.

The 'live' source has two paths. Goggles in this program's service mode (an adb Goggles 3, gui/recv/source.py
find_service_goggles): AdbLiveSource, the relay on the goggles reads DJI's service on 127.0.0.1:9003, so no network
step, no administrator permission, no reboot. Else: UdpLiveSource over the OTG network, as before. Start decides.
In service mode a PlaybackWatcher (gui/recv/playback.py) follows the goggles' Album player through their log and
shows the same file from a local copy while DJI's share is stopped; state()['vars'] fills the message's {name}/{pct}.

Service mode on Start (Windows): service mode is gone at every goggles power-on, so right after it Start would take the
OTG path, where DJI's share tile has to be switched on by hand. When one DJI Goggles 3 is on USB in normal mode
(normal_goggles: the PnP and process lists only), Start brings it into service mode the way the Analog FPV panel does
(reach_service: the launcher's reach_service_mode, close_assistant=False, so DJI Assistant 2 is never closed), bounded
by REACH_TOTAL_S, in a thread of its own: Start answers at once with rx_msg_service_mode, state() shows it and
can_start is false until the adb session starts. Two goggles, tinkerglass' USB mode, DJI Assistant 2 open, the time
limit or any failure: one run-log line and the OTG path, as before. No goggles in normal mode: as before.

Consent (review 18.12, item 2): Start may put the goggles into service mode (root adb until they are switched off), copy
the relay to them and switch DJI's share tile, so start() begins only with opts['consent'] is True (the page's confirm
dialog); else it answers rx_msg_consent_needed and changes nothing.

Stop during the service-mode step (review 18.12, item 1): stop() and _close() set a cancel flag while the step runs; the
step's thread checks it after reach_service returns, before the network step and (under the lock) in the session's own
start, so a cancelled step begins nothing (no source, no relay copy, no tile, no network step) and state() shows idle.
reach_service has no cancel hook (a launcher step of up to REACH_TOTAL_S): Start stays refused until it has ended.

Goggles switched off, only charging (review aba57bae #1): they show their USB interfaces and answer nothing. The
launcher's own silent detection (on USB, no answer to detect() for its SILENT_HINT_S, the moment its console says "most
likely switched off and only charging") sets the step's `silent` flag; from then on state() shows rx_msg_goggles_off.
When the step ends with the flag set, Start takes no USB network path (no administrator prompt, no OTG wait: neither
can help goggles that are off) and the tab keeps that message until the next Start.
"""
import os
import sys
import threading
import time
from collections import deque
from functools import partial

from gui import i18n
from gui import jsapi as js
from gui.recv import netsetup, preflight, rawwriter
from gui.recv import playback
from gui.recv import screencast
from gui.recv import share_switch
from gui.recv import record as record_mod
from gui.recv import source as source_mod
from gui.recv.preview import find_ffmpeg
from gui.recv.session import ReceiveSession
from gui.recv import runlog
from gui.recv.source import AdbLiveSource, UdpLiveSource

#: The only message keys the window gets (gui/ui/i18n has their texts).
MESSAGES = tuple('shell.rx_msg_' + k for k in (
    'idle', 'busy_pc', 'no_adapter', 'several', 'needs_setup', 'setup_cancelled', 'setup_failed', 'waiting_picture',
    'live', 'picture_stopped', 'no_ffmpeg', 'saved', 'record_failed', 'record_refused', 'record_incomplete', 'record_unknown', 'error',
    'tg_no_goggles', 'tg_not_installed', 'tg_busy', 'tg_no_frames', 'tg_ended', 'tile_off', 'share_paused',
    'playback', 'playback_copy', 'service_mode', 'consent_needed', 'service_stopping', 'fallback', 'goggles_silent',
    'goggles_off'))
#: The sources start() takes: DJI's Live View (OTG network) and tinkerglass' Screen Cast (tinkerglass USB mode).
SOURCES = ('live', 'screencast')

NET_STATES = netsetup.STATES

#: How often the network state is read again while nothing is received.
NET_EVERY_S = 3.0

#: The recordings folder the person chose: a key of the window block of the program's settings.json.
FOLDER_KEY = 'recv_folder'

#: Start's service-mode step (Windows) ends after this many seconds and Start takes the OTG path. 90 s is the limit the
#: PC -> goggles reconnect already gives the same reach (deploy_goggles3.REACH_AGAIN_S); it covers the minute the
#: launcher says Windows may take to attach the service-mode interface the first time. Without a limit goggles that are
#: switched off but charging (on USB, silent) or switched off during the step keep the tab waiting for ever.
REACH_TOTAL_S = 90.0

#: provisional: a run-log line's write may hold its caller at most this long. Log lines are
#: written on one helper thread in order; when the disk holding the log hangs, a caller (a start, a Stop, a
#: status answer) waits at most this, then goes on without the line landed (it still lands when the disk
#: answers).
LOG_WAIT_S = 1.0


class _Hold:
    """Counts as receiving while Start's service-mode step runs: gui/stream.py refuses a PC -> goggles start, so no
    second reach of the goggles runs next to this one."""
    claim = ReceiveSession.claim
    release = ReceiveSession.release


def _first_line(error):
    text = str(error).strip().splitlines()
    return (text[0] if text else '') or type(error).__name__


def normal_goggles():
    """Windows, at Start: the one DJI Goggles 3 on USB in normal mode, for the service-mode step. Reads the PnP list and
    the process list only; nothing is sent to any device.

    None: no Goggles 3 in normal mode on USB (none, already in service mode, only another DJI device): Start does what
    it did before. A stale or ambiguous choice raises SelectionError. {'bus': bus name, 'why': ''}: the step may run.
    {'bus': '', 'why': reason}: it must not (tinkerglass' USB mode, a Goggles 3 candidate whose model is not read, another DJI device in service mode, DJI
    Assistant 2 open, a list that cannot be read)."""
    def no(why):
        return {'bus': '', 'why': why}
    try:
        import shramko_goggles_link  # noqa: F401 - puts orchestrator/ on sys.path, as gui/stream.py does
        import winpnp
        from gui import analog
        nodes = list(winpnp.usb_nodes())
        census = analog.usb_census(nodes)
        chosen = os.environ.get('SHRAMKO_GOGGLES', '').strip()
        if chosen:
            matches = [d['bus_name'] for d in census if d['bus_name'] and chosen.lower()
                       in (d['bus_name'].lower(), d['bus_name'].lower().split('-')[0])]
            if len(matches) == 1:
                chosen = matches[0]
        facts = analog.usb_facts(census, chosen=chosen)
    except Exception as error:  # noqa: BLE001
        return no('the USB list could not be read: %s' % _first_line(error))
    usb = facts.get('usb')
    if usb in ('two', 'chosen_gone', 'chosen_not_g3'):
        candidates = {d['key'] for d in census}
        ports = [n.get('location') or 'position unknown' for n in nodes if n['id'].upper() in candidates]
        why = ('Multiple DJI Goggles 3 on USB' if usb == 'two' else 'The selected Goggles 3 are unavailable')
        raise source_mod.SelectionError('%s (%s). Connect only the chosen goggles.' % (why, ', '.join(ports) or 'none'))
    if usb == 'adb_other':
        return no('another DJI device is in service mode')
    if usb != 'goggles3' or facts.get('adb'):
        return None
    if facts.get('guard'):
        return no("the goggles are in tinkerglass' USB mode")
    if facts.get('asks') or not facts.get('bus'):
        return no('the goggles are not known as a DJI Goggles 3 by their USB name')
    try:
        assistant = list(winpnp.dji_assistant_processes())
    except Exception as error:  # noqa: BLE001 - not read: handled as if it ran
        return no('the process list could not be read: %s' % _first_line(error))
    if assistant:
        return no('DJI Assistant 2 is open (this program never closes it)')
    return {'bus': facts['bus'], 'why': ''}


def reach_service(bus, total_s, cancel=None, silent=None):
    """Service mode on the goggles named `bus` (Windows bus name), as the Analog FPV panel raises it (gui/analog.py
    _default_reach): the launcher's own reach_service_mode with close_assistant=False, the bus name pinned (only that
    device is opened, adb is tied to it), the whole step bounded by `total_s` (reach_within). `cancel` (the tab's Stop
    and the window close, G8 59c28050 F1): once set, the step ends at its next check (the top of a round, or just
    before the service-mode command) with ServiceModeCancelled. `silent` (a threading.Event, review aba57bae #1): set
    while the launcher's own silent detection is sure (sl.reach_silent: on USB, no answer for SILENT_HINT_S), cleared
    when the goggles answer or leave USB. Its lines go to this tab's run log (runlog.capture, F2a). Raises on any
    failure."""
    import shramko_goggles_link as sl
    import deploy_goggles3
    from gui import analog
    with runlog.capture(sl):
        adb = deploy_goggles3.Adb(deploy_goggles3.find_adb(log=lambda *_a, **_k: None))
        if cancel is not None and cancel.is_set():      # review 3ef20ed0 #2: Stop came while adb was looked up
            raise sl.ServiceModeCancelled(sl.REACH_STOPPED_TEXT)
        with analog.pinned(bus):
            import device_profiles
            try:
                sl.reach_within(adb, 1, {'close_assistant': False}, total_s, total_s=total_s, cancel=cancel, silent=silent)
            except (device_profiles.TwoGoggles, sl.Fatal) as error:
                # The launcher also wraps TwoGoggles in Fatal during a late re-enumeration.
                if not isinstance(error, device_profiles.TwoGoggles) and not isinstance(
                        error.__context__, device_profiles.TwoGoggles):
                    raise
                normal_goggles()  # give the PnP positions when that list is ambiguous
                raise source_mod.service_ambiguity(adb) from None


def saved_folder(base=None):
    """The recordings folder saved by choose_folder, or '' when none is saved or it no longer exists."""
    value = i18n.read_settings(base).get(FOLDER_KEY)
    return value if isinstance(value, str) and value and os.path.isdir(value) else ''


def save_folder(folder, base=None):
    """Keep `folder` in the window block (its other keys stay). True when the file was written."""
    def change(data):
        data['window'] = dict(data.get('window') or {}, **{FOLDER_KEY: str(folder)})
    try:
        return bool(i18n._settings().update(change, i18n.settings_path(base)))
    except Exception:  # noqa: BLE001 - an unwritable settings file keeps the folder for this run only
        return False


def _answer(ok, message, detail=''):
    return {'ok': bool(ok), 'message': message, 'detail': str(detail or '')}


def folder_dialog(start):
    """pywebview's folder dialog over the program window; the chosen folder or None."""
    import webview
    windows = getattr(webview, 'windows', None) or []
    if not windows:
        return None
    kind = getattr(getattr(webview, 'FileDialog', None), 'FOLDER', None)
    if kind is None:
        kind = getattr(webview, 'FOLDER_DIALOG')
    out = windows[0].create_file_dialog(kind, directory=start or '')
    if not out:
        return None
    return out[0] if isinstance(out, (list, tuple)) else out


def open_in_explorer(folder):
    os.startfile(folder)  # noqa: S606 - a folder of ours, opened in Explorer


class ReceiveApi(js.ReceiveApi):
    def __init__(self, session=None, emit=None, net_status=None, net_setup=None, make_source=None, ffmpeg=None,
                 folder=None, dialog=None, opener=None, net_every_s=NET_EVERY_S, clock=time.monotonic,
                 session_options=None, platform=None, settings_base=None, make_screencast=None, tg_present=None,
                 service_goggles=None, make_adb_source=None, make_playback=None, normal_goggles=None,
                 reach_service=None, log=None, reach_total_s=REACH_TOTAL_S):
        self._pc = session
        self._normal_goggles = normal_goggles   # None: this module's normal_goggles, looked up at each Start
        self._reach_service = reach_service     # None: this module's reach_service
        self._log = log                         # None: the program's run log (gui/recv/share_switch.run_log)
        self._reach_total_s = reach_total_s
        self._reaching = False                  # Start's service-mode step runs (a thread of its own)
        self._reach_thread = None
        self._cancel = threading.Event()        # Stop / the window close during the service-mode step: begin nothing
        self._silent = threading.Event()        # review aba57bae #1: the launcher is sure the goggles are silent
        self._late = None                      # the answer of a Start whose service-mode step ended without a session
        self._fallback = None                   # why service mode was not used and the OTG path runs (shown, F2a)
        self._fallback_rx = None                # the session that path made: the reason shows while it runs
        self._make_playback = make_playback or playback.for_source   # service mode only: Album playback on the PC
        self._service_goggles = service_goggles     # None: source_mod.find_service_goggles, looked up at each Start
        self._make_adb_source = make_adb_source or AdbLiveSource
        self._settings_base = settings_base     # None: the program's settings.json; tests pass a folder
        self._platform = sys.platform if platform is None else platform
        self._mac_net = 'no_adapter'    # macOS: what the last source learned (RNDIS over libusb, gui/recv/usbnet)
        self._emit = emit
        self._net_status = net_status or netsetup.status
        self._net_setup = net_setup or netsetup.setup
        self._make_source = make_source or UdpLiveSource
        self._make_screencast = make_screencast or screencast.ScreencastSource
        self._tg_present = tg_present or screencast.available
        self._tg = False                # goggles in tinkerglass' USB mode were found at the last read
        self._tg_at = None
        self._tg_thread = None
        self._source = 'live'           # the source of the last start
        self._find_ffmpeg = ffmpeg or find_ffmpeg
        self._folder = str(folder) if folder else ''
        self._dialog = dialog or folder_dialog
        self._opener = opener or open_in_explorer
        self._net_every_s = net_every_s
        self._clock = clock
        self._session_options = dict(session_options or {})
        self._tile_warnings = deque()
        self._tile_seq = 0
        self._lock = threading.Lock()
        self._rx = None
        self._starting = None
        self._net = 'unknown'
        self._net_at = None
        self._net_thread = None
        self._setting_up = False
        self._checking_output = False

    # -- helpers ------------------------------------------------------------------------------------------
    @property
    def folder(self):
        if not self._folder:        # first use: the folder saved by an earlier run, else Videos/Shramko Goggles Link
            self._folder = saved_folder(self._settings_base) or record_mod.default_folder()
        return self._folder

    def _pc_busy(self):
        try:
            return bool(self._pc is not None and self._pc.busy())
        except Exception:  # noqa: BLE001 - an unreadable Session counts as busy
            return True

    def _read_net(self):
        try:
            value = self._net_status()
        except Exception:  # noqa: BLE001
            value = 'unknown'
        self._net = value if value in NET_STATES else 'unknown'
        self._net_at = self._clock()

    def _refresh_net(self, block=False):
        if block:
            self._read_net()
            return
        due = self._net_at is None or self._clock() - self._net_at >= self._net_every_s
        if due and (self._net_thread is None or not self._net_thread.is_alive()):
            self._net_thread = threading.Thread(target=self._read_net, name='recv-net', daemon=True)
            self._net_thread.start()

    def _read_tg(self):
        try:
            value = bool(self._tg_present())
        except Exception:  # noqa: BLE001
            value = False
        self._tg, self._tg_at = value, self._clock()

    def _refresh_tg(self):
        due = self._tg_at is None or self._clock() - self._tg_at >= self._net_every_s
        if due and (self._tg_thread is None or not self._tg_thread.is_alive()):
            self._tg_thread = threading.Thread(target=self._read_tg, name='recv-tg', daemon=True)
            self._tg_thread.start()

    def _current_net(self):
        """The network state: Windows from netsetup (read in the background), macOS from the source itself."""
        if self._platform != 'darwin':
            return self._net
        rx = self._rx
        learned = getattr(rx.source, 'net', None) if rx is not None else None
        if learned in NET_STATES:
            self._mac_net = learned
        return self._mac_net

    def _running(self):
        return self._rx is not None and self._rx.running()

    # -- the contract -------------------------------------------------------------------------------------
    def state(self):
        rx = self._rx
        if rx is None:
            out = {'phase': 'idle', 'message': 'shell.rx_msg_idle', 'detail': '', 'vars': {}, 'preview_url': '',
                   'recording': False, 'record_file': '', 'folder': self.folder, 'recordings': [],
                   'tile_warning': '',
                   'stats': {'width': None, 'height': None, 'fps': None, 'mbps': None, 'pictures': None,
                             'dropped': None, 'seconds': None}}
        else:
            out = rx.snapshot()
            if not rx.running():
                out['folder'] = self.folder
        if out['phase'] == 'live':
            self._net, self._net_at = 'ready', self._clock()
        elif self._platform != 'darwin':
            self._refresh_net()
        out['net'] = 'ready' if out['phase'] == 'live' else self._current_net()
        if rx is not None and self._running() and getattr(rx.source, 'name', '') == 'adb':
            out['net'] = 'ready'        # service mode: adb is the link, the OTG network is not used
        if not self._running():
            self._refresh_tg()
        out['source'] = self._source
        out['sources'] = ['live', 'screencast'] if (self._tg or self._source == 'screencast') else ['live']
        pc_busy = self._pc_busy()
        running = self._running()
        out['can_start'] = (self._starting is None and not running and not self._checking_output
                            and not self._setting_up and not self._reaching and not pc_busy)
        late, fallback = self._late, self._fallback
        stepping = self._reaching and not running
        # G8 59c28050 F1: the whole service-mode step counts as running for the page (phase preparing: an enabled Stop);
        # after Stop it is stopping until the step's thread has ended (its next check, then nothing more is sent)
        if stepping and self._cancel.is_set():
            out['phase'], out['message'], out['detail'], out['vars'] = 'stopping', 'shell.rx_msg_service_stopping', '', {}
        elif stepping and self._silent.is_set():    # review aba57bae #1: the launcher's own silent detection is sure
            out['phase'], out['message'], out['detail'], out['vars'] = 'preparing', 'shell.rx_msg_goggles_off', '', {}
        elif stepping and fallback is not None:     # failed: the reason shows before the OTG path starts (F2a)
            out['phase'], out['message'], out['detail'], out['vars'] = ('preparing', 'shell.rx_msg_fallback', '',
                                                                        {'why': fallback})
        elif stepping:
            out['phase'], out['message'], out['detail'], out['vars'] = 'preparing', 'shell.rx_msg_service_mode', '', {}
        elif late is not None and not running and out['phase'] in ('idle', 'error'):
            out['message'], out['detail'] = late['message'], late['detail']
        if pc_busy and out['phase'] in ('idle', 'error'):
            out['message'], out['detail'] = 'shell.rx_msg_busy_pc', ''
        out['step'] = 'service_mode' if stepping else ''
        # F2a: the OTG path that runs because service mode was not used says why, as long as it runs
        out['fallback'] = fallback if (fallback is not None and running and rx is not None
                                       and rx is self._fallback_rx) else ''
        # Dismissal and collection use one lock. A stale session snapshot cannot re-post an old warning.
        with self._lock:
            self._collect_tile_warnings()
            out['tile_warn_seq'], out['tile_warning'] = self._tile_warnings[0] if self._tile_warnings else (0, '')
        return out

    def _refused(self, own=False):
        """The answer when a start cannot begin now (receiving, the service-mode step or the network step runs), else
        None. `own`: the service-mode step's own start of the session."""
        if self._checking_output or self._starting is not None:
            return _answer(False, 'shell.rx_msg_waiting_picture', 'the receiver is starting')
        if self._running():
            snap = self._rx.snapshot()
            return _answer(False, snap['message'], snap['detail'])
        if self._reaching and not own:
            return _answer(False, 'shell.rx_msg_service_mode', 'the service-mode step is running')
        if self._setting_up:
            return _answer(False, 'shell.rx_msg_needs_setup', 'the network step is running')
        return None

    def _network_first(self):
        """Windows: Start does the network step itself when it is needed, else None.

        Measured 18.12 (Goggles 3, firmware 01.00.16.00): every goggles power-on gives their RNDIS adapter a new MAC,
        Windows makes a new interface and 192.168.60.1 is gone, so the state is needs_setup again after each power-on.
        The state is read fresh here (the goggles may have been switched on a moment ago); on needs_setup the same step
        as the Set up USB network button runs, and its cancelled / failed answer is the answer of this start.
        """
        if self._platform == 'darwin' or self._pc_busy():
            return None
        if self._net_status is netsetup.status and netsetup.os.name == 'nt':
            adapters = netsetup.adapters()
            if adapters and len(adapters) > 1:
                locations = ', '.join(a.get('guid') or 'unknown' for a in adapters)
                return _answer(False, 'shell.rx_msg_several',
                               'Multiple USB network adapters (%s). Connect only one.' % locations)
            self._net, self._net_at = netsetup.classify(adapters), self._clock()
        else:
            self._refresh_net(block=True)
        if self._net == 'several':
            return _answer(False, 'shell.rx_msg_several', 'Multiple USB network adapters. Connect only one.')
        if self._net != 'needs_setup':
            return None
        out = self.setup_network()
        return None if out['ok'] else out

    def _in_service_mode(self):
        """The selected service device (runs adb at Start only), so its transport can be rechecked at open."""
        if self._pc_busy():
            return False                # the start is refused below anyway; adb stays the Session's
        find = self._service_goggles or source_mod.find_service_goggles
        try:
            return find()
        except source_mod.SelectionError:
            raise
        except Exception:  # noqa: BLE001 - not known: the OTG path, as before
            return False

    def _run_log(self, text):
        """One run-log line, never a wait for the disk on the caller's thread beyond LOG_WAIT_S (a hung
        run-log append may not hold a Stop or a status answer hostage; the write still runs on the worker)."""
        try:
            runlog.post(self._log or share_switch.run_log, text, LOG_WAIT_S)
        except Exception:  # noqa: BLE001 - a log line never stops a start, as before
            pass

    def _may_reach(self):
        """Windows, not busy, not in service mode: the goggles for Start's service-mode step as normal_goggles answers
        ({'bus', 'why'}), or None when there are none in normal mode (then Start does what it did before)."""
        if not self._platform.startswith('win') or self._pc_busy():
            return None
        look = self._normal_goggles or normal_goggles
        try:
            found = look()
        except source_mod.SelectionError:
            raise
        except Exception as error:  # noqa: BLE001
            found = {'bus': '', 'why': 'the USB list could not be read: %s' % _first_line(error)}
        if found is not None and found.get('why'):
            self._run_log('Goggles -> PC: service mode not tried (%s); the USB network path is used' % found['why'])
            self._fallback = found['why']      # F2a: the window shows it while that path runs
            return None
        return found

    def start(self, opts):
        opts = opts if isinstance(opts, dict) else {}
        if opts.get('consent') is not True:     # the page's confirm dialog was not accepted: nothing changes
            return _answer(False, 'shell.rx_msg_consent_needed', 'Start needs the consent of the confirm dialog')
        source = opts.get('source') if opts.get('source') in SOURCES else 'live'
        with self._lock:
            refused = self._refused()
            if refused is None:         # no service-mode step runs (a cancelled one counts until it has ended)
                self._late = self._fallback = self._fallback_rx = None
                self._cancel.clear()
                self._silent.clear()
                self._checking_output = bool(opts.get('record'))
        output = None
        if refused is None:             # F2a: one run log per Start of this tab (runlog.py)
            try:
                runlog.begin('Start, source %s, record %s' % (source, bool(opts.get('record'))))
                if self._checking_output:
                    # A worker that outlives the deadline may read, never update the saved folder.
                    folder = self._folder
                    output = preflight.movie(
                        lambda: folder or saved_folder(self._settings_base) or record_mod.default_folder(),
                        self._find_ffmpeg)
            except Exception as error:
                return _answer(False, 'shell.rx_msg_record_failed', rawwriter.describe(error))
            finally:
                with self._lock:
                    self._checking_output = False
            if self._cancel.is_set():
                return _answer(False, 'shell.rx_msg_idle', 'Start cancelled')
        adb_mode = False
        usb_port = None
        if refused is None and source == 'live':
            from gui.recv import usbnet
            try:
                # With several links a unique RNDIS port cannot identify an adb transport.
                multiple = False
                if self._platform == 'darwin' and self._make_source is UdpLiveSource and not self._pc_busy():
                    selection = usbnet.UsbSelection()
                    multiple = selection.check()
                    usb_port = selection.port
                adb_mode = not multiple and self._in_service_mode()
                found = None if adb_mode else self._may_reach()
            except source_mod.SelectionError as error:
                return _answer(False, 'shell.rx_msg_error', str(error))
            except usbnet.AmbiguousUsbDevices as error:
                return _answer(False, 'shell.rx_msg_several', error.strerror)
            except usbnet.PortChoiceError as error:
                return _answer(False, 'shell.rx_msg_no_adapter', error.strerror)
            except OSError as error:
                return _answer(False, 'shell.rx_msg_error', _first_line(error))
            if found is not None:       # service mode first, in a thread of its own; Start answers at once
                return self._reach_then_start(found['bus'], bool(opts.get('record')), output)
            if not adb_mode:            # service mode needs no network step (no administrator permission)
                refused = self._network_first()
        if refused is not None:
            return refused
        return self._begin(source, adb_mode, bool(opts.get('record')), output=output, usb_port=usb_port)

    def _reach_then_start(self, bus, record, output=None):
        with self._lock:
            refused = self._refused()
            if refused is not None:
                return refused
            hold = _Hold()
            hold.claim()                # before the busy check, as a session's claim
            if self._pc_busy():
                hold.release()
                return _answer(False, 'shell.rx_msg_busy_pc')
            self._reaching, self._late = True, None
            self._source = 'live'
            self._reach_thread = None
        try:
            rawwriter.launch('recv-service-mode', self._reach_run, bus, record, hold, output,
                             publish=lambda t: setattr(self, '_reach_thread', t))
        except BaseException as error:
            with self._lock:
                self._reaching = False
                hold.release()
            if not isinstance(error, Exception):
                raise
            return _answer(False, 'shell.rx_msg_error', rawwriter.describe(error))
        return _answer(True, 'shell.rx_msg_service_mode')

    def _reach_run(self, bus, record, hold, output=None):
        """The service-mode step, then the session: adb when the goggles came into service mode, else the OTG path
        (its network step included) after one run-log line why. The answer of a start that did not begin is kept
        for state() until the next Start."""
        answer = None
        try:
            if self._cancel.is_set():
                return
            try:
                (self._reach_service or reach_service)(bus, self._reach_total_s, cancel=self._cancel,
                                                       silent=self._silent)
                why = ''
            except source_mod.SelectionError:
                raise
            except (Exception, SystemExit) as error:  # noqa: BLE001 - sl.Fatal, the time limit, no adb: the OTG path
                why = _first_line(error)
            if self._cancelled(why):
                return
            if why and self._silent.is_set():   # review aba57bae #1: switched off, only charging: no OTG path, no prompt
                self._run_log('Goggles -> PC: the goggles are on USB but silent (%s); no USB network path and no '
                              'prompt: they answer nothing until they are switched on' % why)
                answer = _answer(False, 'shell.rx_msg_goggles_off', why)
                return
            adb_mode = not why and self._in_service_mode()
            if not adb_mode:
                if self._cancelled(why):
                    return
                why = why or 'adb does not see the goggles'
                self._run_log('Goggles -> PC: service mode was not reached (%s); the USB network path is used' % why)
                self._fallback = why            # F1/F2a: shown from here on (state()), never after a Stop
                answer = self._network_first()
                if self._cancelled(why):        # Stop during the network step: its answer is not kept either
                    answer = None
                    return
            if answer is None:
                answer = self._begin('live', adb_mode, record, own=True, output=output)
                if answer is None:              # Stop came just before the session's start (checked under the lock)
                    self._cancelled(why)
        except Exception as error:  # noqa: BLE001 - never a thread that dies with the tab waiting
            answer = _answer(False, 'shell.rx_msg_error', _first_line(error))
        finally:
            hold.release()
            with self._lock:
                self._late = None if answer is None or answer['ok'] else answer
                self._reaching = False

    def _cancelled(self, why):
        """The service-mode step's thread: True (one run-log line) when Stop or the window close came meanwhile."""
        if not self._cancel.is_set():
            return False
        self._run_log('Goggles -> PC: Stop came during the service-mode step (%s); nothing is started'
                      % (why or 'service mode reached'))
        return True

    def _begin(self, source, adb_mode, record, own=False, output=None, usb_port=None):
        """The session of a start: made, claimed, checked against the PC -> goggles Session, started. `own` (the
        service-mode step's thread): None when Stop came meanwhile; checked under the lock stop() sets it under, so
        either the session is made and stop() stops it, or nothing is made."""
        with self._lock:
            if own and self._cancel.is_set():
                return None
            refused = self._refused(own)
            if refused is not None:
                return refused
            if source == 'screencast':
                make = self._make_screencast
            elif usb_port and not adb_mode:
                make = partial(UdpLiveSource, usb_port=usb_port)
            elif adb_mode and self._make_adb_source is AdbLiveSource:
                make = partial(AdbLiveSource, transport=getattr(adb_mode, 'transport', None))
            else:
                make = self._make_adb_source if adb_mode else self._make_source
            extra = dict(self._session_options)
            if adb_mode and source == 'live':   # the goggles' log names the file their Album plays (playback.py)
                extra.setdefault('make_playback', self._make_playback)
            folder, ffmpeg = output or (self.folder, self._find_ffmpeg())
            rx = ReceiveSession(make(), ffmpeg=ffmpeg, require_mp4=True, folder=folder,
                                record=record, net=self._current_net, **extra)
            rx.claim()                      # before the busy check: gui/stream.py sees it from here on
            if self._pc_busy():
                rx.release()
                return _answer(False, 'shell.rx_msg_busy_pc')
            self._starting = rx
        try:
            rx.start()
        except BaseException as error:
            with self._lock:
                self._starting = None
            if not isinstance(error, Exception):
                raise
            return _answer(False, 'shell.rx_msg_error', rawwriter.describe(error))
        with self._lock:
            self._starting = None
            self._collect_tile_warnings()  # the previous run may have ended between page polls
            self._rx = rx
            self._source = source
            if self._fallback is not None and not adb_mode and source == 'live':
                self._fallback_rx = rx          # F2a: this session is the OTG path service mode was not used for
        snap = rx.snapshot()
        return _answer(True, snap['message'], snap['detail'])

    def _cancel_reach(self):
        """Stop / the window close: a running service-mode step begins nothing (under the lock _begin checks it
        under). -> the session to stop, if any."""
        with self._lock:
            if self._checking_output or self._reaching:
                self._cancel.set()
            return self._starting or self._rx

    def stop(self):
        rx = self._cancel_reach()
        if rx is None:
            self._run_log('Goggles -> PC: Stop pressed')
            return _answer(True, 'shell.rx_msg_idle')
        rx.stop()           # first: the recording's store limit counts from the Stop, even with a stuck log
        self._run_log('Goggles -> PC: Stop pressed')
        return _answer(True, 'shell.rx_msg_idle')

    def _collect_tile_warnings(self):
        """Under the API lock, give each warning a number unique across Starts of this tab."""
        source = getattr(self._rx, 'source', None)
        take = getattr(source, 'take_tile_warnings', None)
        if take:
            for _, text in take():
                self._tile_seq += 1
                self._tile_warnings.append((self._tile_seq, text))

    def dismiss_tile_warning(self, number=None):
        """Dismiss just the rendered card. A delayed duplicate click cannot dismiss its successor."""
        with self._lock:
            if self._tile_warnings and (number is None or number == self._tile_warnings[0][0]):
                self._tile_warnings.popleft()
        return _answer(True, 'shell.rx_msg_idle')

    def record(self, on):
        rx = self._rx
        if rx is None or not rx.running():
            return _answer(False, 'shell.rx_msg_idle', 'nothing is received')
        ok, message, detail = rx.set_record(on is True)
        return _answer(ok, message, detail)

    def setup_network(self):
        with self._lock:
            if self._setting_up:
                return _answer(False, 'shell.rx_msg_needs_setup', 'the network step is running')
            self._setting_up = True
        try:
            try:
                out = self._net_setup() or {}
            except Exception as error:  # noqa: BLE001
                out = {'result': 'failed', 'detail': str(error)}
            self._refresh_net(block=True)
        finally:
            self._setting_up = False
        result, detail = out.get('result'), out.get('detail', '')
        if result == 'ok':
            return _answer(True, 'shell.rx_msg_idle', detail)
        if result == 'cancelled':
            return _answer(False, 'shell.rx_msg_setup_cancelled', detail)
        return _answer(False, 'shell.rx_msg_setup_failed', detail)

    def choose_folder(self):
        try:
            chosen = self._dialog(self.folder)
        except Exception as error:  # noqa: BLE001
            return _answer(False, 'shell.rx_msg_error', 'the folder dialog failed: %s' % error)
        if not chosen:
            return _answer(False, 'shell.rx_msg_idle', '')
        self._folder = str(chosen)
        if not save_folder(self._folder, self._settings_base):
            return _answer(False, 'shell.rx_msg_error', 'could not save the folder setting: ' + self._folder)
        detail = ('next Start: ' if self._running() else '') + self._folder
        return _answer(True, 'shell.rx_msg_idle', detail)

    def open_folder(self):
        rx = self._rx
        folder = rx.folder if rx is not None and rx.running() else self.folder
        try:
            os.makedirs(folder, exist_ok=True)
            self._opener(folder)
        except OSError as error:
            return _answer(False, 'shell.rx_msg_error', 'could not open %s: %s' % (folder, error))
        return _answer(True, 'shell.rx_msg_idle', folder)

    # -- Python only (not page methods) -------------------------------------------------------------------
    def _preview_feed(self, token):
        """gui/host.py /recv/live.mjpg: the JPEG stream for a viewer with the right token, else None (403)."""
        rx = self._rx
        return rx.preview_feed(token) if rx is not None else None

    def _close(self, wait=30.0):
        """The window closes: a running service-mode step begins nothing; stop receiving and let the recording be
        saved (bounded by `wait`)."""
        rx = self._cancel_reach()
        if rx is not None:
            rx.stop(wait=wait)
