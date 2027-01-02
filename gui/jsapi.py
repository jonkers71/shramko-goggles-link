"""The one bridge between the window's JavaScript and the Python core (train GUI, lead contract file, frozen).

pywebview exposes the public methods of the `js_api` object and of its public attribute objects to JavaScript as
`window.pywebview.api.<namespace>.<method>(...)`, each returning a Promise. The object is `Desktop`; its three
namespaces are the lanes' handlers:

    home.*     HomeApi     lane A  gui/home.py     window, Home, Start/Stop, Picture, Diagnostics, About, settings
    goggles.*  GogglesApi  lane B  gui/goggles.py  device table, Watch DeoVR 360 (web360), 360 file, Goggles 2/Integra, N3
    report.*   ReportApi   lane C  gui/report.py   Report a problem over orchestrator/feedback.py
    sim.*      SimApi      lane D  gui/sim.py      Simulator tab: opens a whitelisted ShramkoGSFPV page in the browser
    community.* CommunityApi lane D gui/community.py Community tab: author, honor board, everyone, how to join
    update.*   UpdateApi   lane gui-andrey gui/update.py  "a newer version exists" banner (orchestrator/update_notice)

A lane subclasses its base class here in its own file and implements every method; it does not add a method JS can
call without a contract change by the lead (tests/test_gui_contract.py pins the names and signatures).

Rules every method keeps:
  * No flag is re-implemented. Each method calls the launcher's existing function for that mode (plan section 2).
  * Every session (picture, web360, 360 file, Goggles 2/Integra bridge, uninstall, restore USB) is started only
    through `Session.run_session()` (lane A, gui/stream.py): one live session per process, a second start is
    refused with `busy`. Lanes B and C never start threads, adb or USB themselves.
  * Results are plain JSON values: `ok(...)` -> {'ok': True, ...}; `fail(code, text)` -> {'ok': False, 'error':
    {'code': ..., 'text': ...}}. The window shows `text`; it never shows a Python trace.
  * Nothing in this module imports pywebview, touches USB, adb or the goggles at import time.

Safety contract S1 (single exit path): Stop, closing the window, an exception in the window thread, SIGTERM and
interpreter exit all end in `Session.clean_stop(reason)`, which performs exactly the console's Ctrl+C stop:
the dead-man stop request to the goggles (orchestrator/deadman.py), the launcher's `stop_once()` (stop the receiver,
SELinux back to enforcing, /vendor read-only), `eyepiece_pc.web360_stop(args)` for a web360 session (the browser
never outlives the program, the display mode comes back), then the session thread is joined. A windowed process has
no console, so `deadman`'s SetConsoleCtrlHandler never sees the window close: `Desktop.closing()` is the hook the
host binds to pywebview's `closing` event, and it returns only after `clean_stop` finished. A hard kill falls back
to the goggles' own watchdog and keep-alive (no handler can run).
"""
import inspect

API_VERSION = 1

# Events Python -> JS: the host calls window.ggl.emit(name, payload) (shell.html). Payloads are JSON objects.
EVENTS = {
    'status':      "{'state': 'idle'|'starting'|'waiting'|'picture'|'stopping'|'ended'|'error', 'kind': SESSION_KINDS or None, 'text': str}",
    'stats':       "the sender's stats keys the console prints: shown, dropped, decode_us, lat_p50_ms, lat_p95_ms, send_fps, paused, health",
    'picture':     "{'capture': str, 'encoder': str, 'fps': int, 'shown': int}  (the launcher's on_picture)",
    'pose':        "{'yaw': float, 'pitch': float, 'roll': float, 'age_ms': float}  (stats['pose'], for the 360 indicator)",
    'goggles_log': "{'line': str}  (on_goggles_log)",
    'health':      "{'temp_c': float|None, 'battery_pct': int|None, 'state': 'ok'|'warn'|'stop'|'unknown', 'why': str}",
    'report_offer': "{'trigger': 'error'|'trouble'|'unclean', 'text': str}  (where the console prints OFFER_*)",
    'session_end': "{'kind': str, 'reason': str, 'clean': bool, 'text': str, 'code': str (only when set: C1 consent "
                   "refusal, 'analog_pause' = ask P1, Continue = home.pause_analog(True) restarts that start)}",
    # u164-q Q2 (lead 33): once per 360 session when its page keeps drawing slowly (gui/stream.Events.slow_draw_line)
    'notice':      "{'kind': str, 'id': 'slow_draw'|'slow_refresh'|'nvenc_driver'|'mode_change'|'game_load'|'processor'|"
                   "'encoder_stall'|'nvenc_old_card'|'low_fps'|'bridge_processor'|'foreign_mod', 'n': int, 'gpu': str|None, "
                   "'text': str}  (English "
                   "text; game_load adds 'fps': int, low_fps 'fps': int and 'cause': 'link', "
                   "nvenc_old_card 'card': str, bridge_processor 'advice': None|'driver'|'amd'|'busy'|'again' and 'need': int|None "
                   "(the NVIDIA driver), foreign_mod 'mods': [{'mod', 'name', 'state': 'installed'|'running', 'how': [{'kind': "
                   "'button'|'file'|'page'|'own', 'program', 'button'}]}]; the 360 screen shows video360.slow_draw / "
                   "video360.slow_draw_nogpu, Home home.nvenc_driver / home.mode_change / home.game_load / "
                   "home.processor / home.encoder_stall / home.nvenc_old_card / home.low_fps_link / "
                   "home.bridge_processor / home.foreign_mod, home.foreign_running)",
    # u161-quality B1 item 2 (lead 28): the settings the session runs with, from its own run-log lines and plan
    'settings':    "{'path': 'receiver'|'bridge', 'preset': str|None, 'fps': int|None, 'mbit': float|None, "
                   "'vbv_frames': int|None, 'encoder': str|None, 'encoder_preset': str|None, 'capture': str|None, "
                   "'chain': 'gpu'|'copy'|None, 'encoder_mbit': float|None (lane 182-b006: the bitrate the "
                   "encoder really gets when the NVENC per-fps cap lowers 'mbit', else None), "
                   "'vbv_bytes': int|None (lane 182-b006: the encoder buffer the window shows, the largest one "
                   "picture may be; 'vbv_ms' and 'vbv_cut' come with it, ms never shown), "
                   "'change': None | {'why': 'step_down'|'step_up'|'idr_cap'|'bridge_fallback'|'bridge_slow', "
                   "'from': {'fps', 'mbit'}, 'to': {'fps', 'mbit'}}}  (gui/stream.Events.settings_line). "
                   "encoder_preset = the words the sender passes to the encoder (eyepiece_pc.encoder_words, review 29 "
                   "M1: 'p1 ull', 'veryfast low_delay_brc'), never the plan's raw words; preset on the bridge = the chip "
                   "its start passed ('' = Auto); chain = the picture stays on the screen's GPU or is copied",
    # lane 171-analog (issue #302 item 1): the Analog FPV panel's own status, pushed while a run is under way, so the
    # drawer needs no analog.status() polling (gui/analog.py AnalogApi._set/_progress/_on_event through host's Bus)
    'analog':      "the panel snapshot {'state': str, 'still_working': bool, 'step': dict|None, 'last_code': str|None, "
                   "'last': dict|None, 'row': dict, 'news': dict|None, 'read': dict, 'goggles': str|None} "
                   "(gui/analog.py AnalogApi.snapshot; the drawer renders it with ggl.on('analog', …))",
}

SESSION_KINDS = ('picture', 'web360', 'play360', 'bridge', 'uninstall', 'restore_usb', 'n3_report', 'n3_stream',
                 'n3_analog')
STOP_REASONS = ('button', 'window', 'exception', 'signal', 'exit', 'ended')
WEB360_TARGETS = ('deovr', 'youtube')          # or an http(s) address, as `--web360=<address>`
REPORT_TRIGGERS = ('user', 'error', 'trouble', 'unclean')   # = orchestrator/feedback.TRIGGERS
REPORT_GROUPS = (1, 2, 3, 4, 5)                # = feedback.GROUPS; default ticked 1, 2, 3 (feedback.DEFAULT_TICKED)
SETTINGS_FILE = 'settings.json'                # eyepiece-pc/settings.py: %APPDATA%\ShramkoGogglesLink\settings.json (Windows); the window's choices: block `window`
DEOVR_COUNT_PATH = '/go/deovr?from=goggles-app&v={version}'   # lead 24 decision 1: one GET, not followed
# one GET after a DeoVR 360 session ended: its seconds (web360.session.DeoVRTime), owner 05.12.2026; &t=1 from a PC with
# SHRAMKO_GOGGLES_LINK_TEST_PC=1 (ours: the site keeps it apart from the people we bring to DeoVR), on both paths
DEOVR_TIME_PATH = '/go/deovr-time?from=goggles-app&v={version}&open={open}&track={track}'
SIM_LINK_KINDS = ('fly', 'more', 'sound')      # = gui/sim.LINKS keys (lane D); the page passes a kind, never a URL
COMMUNITY_KINDS = ('code', 'goggles_test', 'translation', 'bug_report', 'review', 'idea', 'help')   # no 'recommendation' (owner 04.12)
UPDATE_WHERE = ('banner', 'about')             # the Download buttons of the update notice (= utm_content)
FUND_WHERE = ('header', 'community')           # 1.8.0: the two Support the project buttons (community.support)
COMMUNITY_FEED_URLS = (                        # lane D: the only network reads of the Community tab, in this order
    'https://raw.githubusercontent.com/AndriiShramko/shramko-goggles-link/update-feed/community.json',
    'https://cdn.jsdelivr.net/gh/AndriiShramko/shramko-goggles-link@update-feed/community.json',
)
ECOSYSTEM_FEED_URLS = (                        # issue #288: the "Our projects for DJI goggles" list, next to community.json
    'https://raw.githubusercontent.com/AndriiShramko/shramko-goggles-link/update-feed/ecosystem.json',
    'https://cdn.jsdelivr.net/gh/AndriiShramko/shramko-goggles-link@update-feed/ecosystem.json',
)


def ok(**values):
    return {'ok': True, **values}


def fail(code, text):
    return {'ok': False, 'error': {'code': str(code), 'text': str(text)}}


class Session:
    """Lane A (gui/stream.py). The only owner of a live session and of the S1 exit path."""

    def run_session(self, kind, options):
        """Start one session of `kind` (SESSION_KINDS) with launcher options `options` (list of str, exactly what
        the console would get) in a worker thread, through the launcher's own path. Returns ok(kind=...) or
        fail('busy', ...) when a session runs, fail('refused', <launcher text>) when the launcher's own checks stop
        it before any goggles contact."""
        raise NotImplementedError

    def clean_stop(self, reason):
        """S1: the console's Ctrl+C stop for `reason` (STOP_REASONS). Idempotent; safe with no session. Returns
        ok(clean=bool, text=str) only after the goggles were asked to stop, stop_once() ran, the web360 browser was
        closed and the thread joined (bounded by the deadman timeouts). With no session: ok(clean=True,
        code='nothing_runs', text=...). `text` is shown in the window's language: code decides on `code`, never on it."""
        raise NotImplementedError

    def busy(self):
        """True while a session runs."""
        raise NotImplementedError


class HomeApi:
    """Lane A (gui/home.py)."""

    def start(self, opts):
        """Start / Start button. `opts` = {'preset': 'latency'|'fps'|'quality'|None, 'monitor': str|None,
        'goggles': bus name|None}. -> Session.run_session('picture', [...]). ok(kind='picture') | fail(...)."""
        raise NotImplementedError

    def stop(self):
        """Stop button. -> Session.clean_stop('button')."""
        raise NotImplementedError

    def status(self):
        """ok(state=str, kind=str|None, text=str, version=str) — the last 'status' event."""
        raise NotImplementedError

    def stats(self):
        """ok(stats={...}) — the last 'stats' event payload ({} before the first)."""
        raise NotImplementedError

    def close_assistant(self, end_background):
        """The person's yes in the window's DJI Assistant 2 question (asked when a start answers 'assistant_open').
        False: only press its close button; True (a second yes): also end a program of it that has no window.
        ok(closed=True) | fail('assistant_background' | 'assistant_not_ended' | 'assistant_window' | 'busy', text)."""
        raise NotImplementedError

    def pause_analog(self, consent):
        """172-keep-screen: the person's answer in the window's P1 question (asked when a start answers 'analog_pause':
        Analog FPV (Keep) on the goggles; the text is orchestrator/tg_coexist.py TEXTS['P1']). True (Continue): the
        next start of a PC screen session carries the yes, for that one start (gui/stream.py Session.allow_pause; the
        launcher's coexist path pauses Analog FPV until the next power-off). Anything else (Cancel): no yes is kept.
        ok(armed=bool). 172 item 1: asked also on a session_end with code 'analog_pause' (goggles with Analog FPV
        Permanent this PC's panel never saw: the session ended at P1); then True starts that same session again (same
        kind and options) and answers run_session's result plus armed=True, restarted=True; Cancel forgets it."""
        raise NotImplementedError

    def environment(self):
        """ok(text=str) — shramko_goggles_link.environment_report() (Diagnostics)."""
        raise NotImplementedError

    def monitors(self):
        """ok(monitors=[{'id': str, 'name': str, 'width': int, 'height': int, 'refresh': int, 'adapter': str,
        'primary': bool}]) — the --list-monitors data, no goggles contact."""
        raise NotImplementedError

    def get_settings(self):
        """ok(settings={...}) from SETTINGS_FILE; missing file -> defaults."""
        raise NotImplementedError

    def set_settings(self, values):
        """Validate and store `values` (only known keys); ok(settings=...) | fail('invalid', ...).
        u161-quality B2 (lead to approve): {'manual': {'receiver': {fps, mbit, vbv_frames, keyframe_s, encoder,
        capture}, 'bridge': {fps, mbit, encoder, capture}}} (a group left out stays; a field left out of a sent group becomes Auto; None = Auto; only the values of
        gui/home.MANUAL_FIELDS) -> ok(manual={'values': {...}, 'on': bool}) | fail('invalid'|'busy'|'not_saved', text);
        {'manual': None} = Back to defaults (every autotune option None, no bridge value). Nothing is written when a
        value is refused."""
        raise NotImplementedError

    def quality_plan(self, preset):
        """u161-quality B1 item 1 (lead 28): what every Quality chip sets on this PC, data only (the page words it).
        `preset` = the chip shown as chosen ('' | None = Auto). Reads no goggles (Home's last listing gives the path);
        autotune.analyse() reads this PC's graphics cards and monitors on every call.
        ok(chosen=str, path='receiver'|'bridge', problem=str ('' or why the Goggles 3 plan could not be read),
        receiver={'' (Auto) | preset: {'preset', 'fps', 'mbit', 'encoder_mbit', 'vbv_frames', 'vbv_bytes', 'vbv_ms',
        'vbv_cut', 'encoder', 'encoder_preset',
        'may_step': bool, 'measured': bool}} | None  (autotune.plan with the sender's ffmpeg, as the sender's start;
        measured = from this PC's `--tune-full` cache; encoder_preset = the words the sender passes to the encoder,
        eyepiece_pc.encoder_words),
        auto={'preset', 'why': 'option'|'settings'|'hybrid'|'one_gpu'|'default'} | None,
        bridge={'' | preset: {'fps', 'mbit', 'tries': [[fps, mbit], ...]}}, step={'fps', 'hot_c'} | None,
        screen={'width', 'height', 'refresh_hz', 'fit': ['shrink'] ['bars']} | None,
        named=bool | None (r2-m2: False = the bridge device has no USB name, no chip or manual flag reaches it; None on
        the receiver path), manual={'values': {'receiver': {...}, 'bridge': {...}}, 'on': bool, 'ranges': {'receiver':
        {field: [values]}, 'bridge': {...}}} (B2; the bridge rows already include the manual bridge values))
        | fail('invalid', ...). Never a delay number: none was measured per choice."""
        raise NotImplementedError

    def about(self):
        """ok(version=str, text=str, contributors=[str], links={...}) — notices.ABOUT, CONTRIBUTORS.md."""
        raise NotImplementedError

    def uninstall(self):
        """Remove the receiver button. -> Session.run_session('uninstall', ['--uninstall'])."""
        raise NotImplementedError

    def restore_usb(self):
        """Restore the USB driver. -> Session.run_session('restore_usb', ['--restore-usb'])."""
        raise NotImplementedError

    def open_logs(self):
        """Open the log folder in Explorer. ok()."""
        raise NotImplementedError


class GogglesApi:
    """Lane B (gui/goggles.py). Touches the goggles only through Session.run_session."""

    def devices(self):
        """ok(devices=[{'bus_name': str, 'model': str, 'code': str|None, 'path': 'receiver'|'bridge'|'refused',
        'supported': bool, 'experimental': bool, 'state': str}]) — winpnp.list_goggles + device_profiles; read-only."""
        raise NotImplementedError

    def select(self, bus_name):
        """Remember the device for the next session (= --goggles <bus_name>). ok(bus_name=...) | fail('unknown')."""
        raise NotImplementedError

    def watch_web360(self, target, fov, drag=None):
        """Watch DeoVR 360 / YouTube 360 / an address: one click. target in WEB360_TARGETS or an http(s) address;
        fov in degrees or None. Optional drag = signed [horizontal, vertical] gains for a URL.
        -> Session.run_session('web360', ['--web360=<target>',
        ...]) and, for deovr, one GET to DEOVR_COUNT_PATH (not followed, failure ignored)."""
        raise NotImplementedError

    def play360(self, path):
        """Play a local 360 file. -> Session.run_session('play360', ['--play360=<path>'])."""
        raise NotImplementedError

    def pose(self):
        """ok(yaw=float, pitch=float, roll=float, age_ms=float) | fail('no_pose', ...) — the last 'pose' event."""
        raise NotImplementedError

    def start_bridge(self, risk_ack):
        """Goggles 2 / Integra. fail('risk_not_accepted') unless risk_ack is True; else
        Session.run_session('bridge', ['--experimental-bridge'] + (['--goggles', bus] if chosen)). The launcher's
        bridge_path()/device_profiles.dispatch decide; this adds no path to the goggles."""
        raise NotImplementedError

    def n3_report(self, risk_ack):
        """N3 readiness report (read-only). fail('risk_not_accepted') unless risk_ack; else
        Session.run_session('n3_report', ['--experimental-n3-report'])."""
        raise NotImplementedError

    def n3_stream(self, risk_ack, firmware=None, monitor=None):
        """Experimental N3 picture. fail('risk_not_accepted') unless risk_ack is True; then the firmware gate
        (bug B-063): fail('n3_firmware_missing') with no firmware, fail('n3_firmware_blocked') unless `firmware`
        is one where a user got the picture (01.00.0900 / 01.00.0400); else Session.run_session('n3_stream',
        ['--experimental-n3-stream', '--n3-firmware=' + firmware]). The launcher runs the whole OpenN3Display
        v0.6.3 chain (orchestrator/n3_screen.py over orchestrator/n3_transport.py), not the old n3_video0 path;
        it also refuses unless the one DJI device on USB is an N3 by name; Stop brings the DJI screen back and
        removes the receiver. A refusal of a picked firmware carries help=True: the window offers n3_firmware_help().
        `monitor` = the id of a home.monitors() row (digits), added as '--monitor=' + monitor; None or anything else
        adds nothing."""
        raise NotImplementedError

    def n3_analog(self, risk_ack, firmware=None):
        """181-n3-onebutton: one start for the N3 analog Try. fail('risk_not_accepted') unless risk_ack is True;
        fail('n3_firmware_missing') with no firmware; fail('n3_firmware_blocked', help=True, downgrade=bool) unless
        it is 01.00.0900 (downgrade True on 1000+: the DJI Assistant 2 downgrade is the user's own step; nothing
        starts); fail('n3_no_package') without the analog panel's checked N3 package; else
        Session.run_session('n3_analog', ['--experimental-n3-analog', '--n3-firmware=01.00.0900',
        '--analog-package=' + folder])."""
        raise NotImplementedError

    def n3_firmware_help(self):
        """181-n3: open the N3 firmware page (docs/n3-firmware.md: how to check, update or roll back) in the
        browser. ok(url) or fail('no_browser'). A fixed page; nothing goes to the goggles."""
        raise NotImplementedError


class ReportApi:
    """Lane C (gui/report.py). A second front end to the console R/S keys over orchestrator/feedback.py."""

    def build(self, trigger):
        """Build a feedback.Report for `trigger` (REPORT_TRIGGERS) via the launcher's report_build().
        ok(ticked=[int], groups={n: title}, preview=str, sha256=str, contact_ok=bool, contact=str); `contact` = the
        e-mail kept from the last report (1.8.0: the field is required; '' when none is kept)."""
        raise NotImplementedError

    def toggle(self, group):
        """Tick/untick group 1..5 (Report.toggle); writes a new preview. ok(ticked=[...], preview=..., sha256=...)."""
        raise NotImplementedError

    def set_note(self, text, contact):
        """Note and e-mail (group 5, ticked by the field). ok(ticked=..., preview=..., sha256=..., contact_ok=bool);
        an empty `contact` deletes the kept e-mail."""
        raise NotImplementedError

    def preview(self):
        """ok(preview=str, sha256=str, path=str) — byte for byte the preview file that Send would send."""
        raise NotImplementedError

    def send(self):
        """The one consent: send exactly the last preview (launcher report_send / feedback.send; queued when offline).
        ok(sent=bool, queued=bool, id=str|None, text=str) | fail(...); fail('no_contact') without a valid e-mail
        with group 5 (1.8.0); a valid one is kept for the next report."""
        raise NotImplementedError


class SimApi:
    """Lane D (gui/sim.py). Never touches the goggles and never starts a picture itself (the screen's Start is Home's
    `home.start`). u163-simpose: `open('fly')` while a Goggles 3 picture runs opens the simulator in the program's
    head-tracking browser session (GogglesApi's private `_open_head_tracked`, the same route as the 360 tab); without
    one, the default browser as before."""

    def links(self):
        """ok(links={'fly': url, 'more': url, 'sound': url}) — the whitelist (SIM_LINK_KINDS); each carries the app's
        UTM (gui/links.py: utm_source=shramko_goggles_link, utm_medium=app, utm_campaign=gsfpv,
        utm_content=sim_<kind>, utm_term=v<version>)."""
        raise NotImplementedError

    def open(self, kind):
        """Open the whitelisted page `kind` (SIM_LINK_KINDS) in the default browser (webbrowser.open). Anything else
        -> fail('unknown', ...): the page never passes a URL. ok(kind=..., url=...) | fail('no_browser', ...)."""
        raise NotImplementedError

    def state(self):
        """ok(picture=bool, busy=bool, state=str|None) — whether a picture runs (Session + the last 'status'), so the
        screen offers Start first and the fly button only while the goggles show the PC (U3)."""
        raise NotImplementedError


class MovesApi:
    """1.10.0 (gui/moves.py): Million Moves, the author's open game built by the players' own AI agents. Never touches the
    goggles. Contract default: nothing to show, so a window without the lane has no card."""

    def state(self):
        """ok(card=bool (the card on Home is shown until the person closes it), guide=url (what an AI reads about the
        game; the screen puts it into the question for the person's own agent))."""
        raise NotImplementedError

    def hide_card(self):
        """The person closed the card on Home: kept in the window's settings. ok(card=False) | fail('not_saved', ...)."""
        raise NotImplementedError

    def open(self, kind):
        """Open the whitelisted page `kind` ('ai', 'fly', 'site', 'code': gui/moves.LINKS) in the default browser; the
        page never passes a URL. ok(kind=..., url=...) | fail('unknown' | 'no_browser', ...)."""
        raise NotImplementedError

    def news(self, lang):
        """What is new in the game, from the game itself: one GET of moves.NEWS_URL per run (3 s, 128 KB, no redirect, no
        query, no identifier), started by the first call (the Million Moves screen shown), never with --no-update-check.
        ok(items=[{day, text}] (<= 4, newest first, in `lang` or English; [] = the screen hides the block))."""
        raise NotImplementedError


class ArGatesApi:
    """1.10.3 (gui/argates.py): AR gates, the author's open project Shramko FPV AR. Never touches the goggles and reads no
    network. Contract default: nothing to show, so a window without the lane has no card."""

    def state(self, lang='en'):
        """ok(card=bool (the card on Home is shown until the person closes it), link=url (the project's page in `lang`, English
        where it has none: the screen shows and copies it), guide=url (what an AI reads first; the screen puts it into the
        line for the person's own agent), paste=text (words and link, copied before a network that takes only the link))."""
        raise NotImplementedError

    def hide_card(self):
        """The person closed the card on Home: kept in the window's settings. ok(card=False) | fail('not_saved', ...)."""
        raise NotImplementedError

    def open(self, kind, lang='en'):
        """Open the whitelisted `kind` (gui/argates.KINDS: 'code', 'tasks', 'page', 'video' and the networks 'whatsapp',
        'telegram', 'facebook', 'x', 'reddit', 'linkedin') in the default browser; the page never passes a URL.
        ok(kind=..., url=...) | fail('unknown' | 'no_browser', ...)."""
        raise NotImplementedError


class CommunityApi:
    """Lane D (gui/community.py). Read-only data; the one network read is COMMUNITY_FEED_URLS."""

    def feed(self):
        """The community data. GET COMMUNITY_FEED_URLS in order (3 s timeout each, 256 KB cap, https only), schema-
        validated, cached in the app's data folder; on any failure the cache, else the bundled snapshot. The fetch
        runs in a worker thread with a capped wait, so a dead network never holds the call long. ok(source=
        'published'|'cache'|'snapshot'|'none', generated=str, author={...}, board=[{name, login, url, date,
        items: [{date, kind, what, link}] (<= 3, newest first)}] (the honor board of the week: people with a
        contribution in the 7 days ending at `generated`, newest first, the same day alphabetical, <= 8), everyone=[{login, name, url, initials, what, badges: [{kind, n}], total, step}]
        (alphabetical, case-insensitive; 1.7.0: + tier 'first-pr'|'builder'|'area-lead'|'core'|'supporter' (the code
        ladder by the own merged code count or the lead's mark, never a place), step = its English label, area = the
        marked area's name or ''), join=[{action, how, link, screen}], links={...},
        pilots={pilots, day, tiers, next, source: 'published'|'cache'} | None (1.7.0: GET community.PILOTS_URL once
        per run from the first feed(), one host, 3 s, 4 KB, validated; the last valid value cached; None = no valid
        value ever, the screen hides the block; a valid 0 is no data too), pilots_pending=bool (the read is still
        running after the capped wait: the screen asks feed() once more to show a late value in this run))."""
        raise NotImplementedError

    def open(self, url):
        """Open `url` in the default browser only if it is a link of the data last returned by feed() or one of the
        fixed GitHub links; anything else -> fail('unknown', ...). A link to our own sites opens with the app's UTM
        (gui/links.py, campaign 'community', content = the button). ok(url=<opened>) | fail('no_browser', ...)."""
        raise NotImplementedError

    def build_with_us(self, problem):
        """u161-ux S2 item 9: the Build it with us panel. ok(links={contributing, good_first, roadmap, start_here,
        ideas: url} (fixed GitHub links, opened through open()), prompt=str (the repository, AGENTS.md, the program
        version and `problem` without e-mail, paths, links or serials), version=str, recv={recv_plan, recv_prompt,
        recv_issue: url} (u167-recv-tab: the doors of the Goggles -> PC tab, which receives the goggles' LiveView
        picture on this PC: ReceiveApi), building={vista_repo,
        recv_issue, phone_page, n3_firmware: url} (1.6.8: the Being built now list of this panel; 1.6.9 adds
        phone_page, the page of the phone apps on our site). Opens and sends nothing."""
        raise NotImplementedError

    def fund(self):
        """1.8.0 (T17-13, owner 17.12): the fund line next to Support the project. The one read: GET
        community.FUND_STATUS_URL (the project site's /api/fund/status: no query, no identifier, no cookie, 3 s, at
        most 64 KB, no redirect off that host), started by the first fund() of the run (the window's start), never
        repeated (a failed read is not retried). Only two values survive the validation: ok(balance={amount: int
        (cents, >= 0), currency: str (three capitals)} | None (no answer, not 'live', or not valid: the window hides
        the line), pending=bool (the read still runs after the capped wait: the window asks once more)). Opens
        nothing."""
        raise NotImplementedError

    def support(self, where):
        """1.8.0: open the project's Open Collective page (community.FUND_URL, fixed in the code; the page passes no
        address, the fund answer never changes it) in the default browser; `where` in FUND_WHERE (the button).
        ok(url=...) | fail('unknown', ...) | fail('no_browser', ...). No payment happens in the program."""
        raise NotImplementedError


class UpdateApi:
    """Lane gui-andrey (gui/update.py). The console's update notice in the window: the same module, state file,
    daily stamp, jitter, ETag, feed URLs and validation (orchestrator/update_notice.py). Nothing goes to the owner's
    server; no request when the daily stamp is not due; `--no-update-check` = no file read and no request."""

    def state(self):
        """ok(current=str, latest=str, newer=bool, safety=bool, text=str, page=str, fixed=[str]) from the validated
        cached feed. `newer` only when latest > current and this PC is in the feed's rollout (as the console).
        text: 'Version X is available.', the safety line, 'You have the latest version.', or '' (no valid feed
        cached yet, or the check is switched off)."""
        raise NotImplementedError

    def open(self, where):
        """Open the download page (the launcher's PAGE) in the default browser with UTM campaign 'update', content
        `where` (UPDATE_WHERE). ok(url=...) | fail('unknown', ...) | fail('no_browser', ...)."""
        raise NotImplementedError


class AnalogApi:
    """Lane 171-analog (gui/analog.py AnalogPage over AnalogApi): the Analog FPV panel's page methods only. Each
    answers the panel snapshot {state, still_working, step, last_code, last, row, news, read} with ok, or
    fail(code, ...) of a refusal; nothing here waits for a run (runs report through the `analog` event). The PC
    screen's gate, the window-close wait and the panel's own facts are not page methods (gui/report.py rule)."""

    def open(self, goggles=None):
        """The USB list and the channel, no adb. `goggles`: the bus name of the row chosen on the Goggles screen."""
        raise NotImplementedError

    def check(self, goggles=None):
        """Check my goggles (the chosen Goggles 3): service mode, identity, the package's read-only status."""
        raise NotImplementedError

    def start(self, version=None, consent=False):
        """Try (Temporary) of the read firmware's main or an Other version."""
        raise NotImplementedError

    def install(self, consent=False):
        """Keep (Permanent): install, then usb-off."""
        raise NotImplementedError

    def update(self, consent=False):
        """Keep's Update: remove, the person's power cycle, install of the newer version."""
        raise NotImplementedError

    def cancel(self):
        """Cancel a download or an Update's wait; never a run on the goggles."""
        raise NotImplementedError

    def stop(self):
        """Stop analog (the Temporary)."""
        raise NotImplementedError

    def remove(self):
        raise NotImplementedError

    def boot(self, on, consent=False):
        """Analog at power-on on (consent) or off."""
        raise NotImplementedError

    def usb_off(self):
        raise NotImplementedError

    def clean_up(self):
        """Our own leftovers only."""
        raise NotImplementedError

    def retry_restore(self):
        raise NotImplementedError

    def more(self):
        """More on GitHub: the shown version's notes or the analog repository; the page passes no address."""
        raise NotImplementedError

    def report_context(self):
        """What "Send what I saw" attaches (versions, firmware, mode, states, run log tail); no adb."""
        raise NotImplementedError

    def snapshot(self):
        raise NotImplementedError


class ReceiveApi:
    """Lane 181-recv (gui/recv/api.py): the "Goggles -> PC" tab. Receives the DJI Goggles 3 liveview (OTG Wired
    Connection to Computer: a RNDIS adapter, H.264 over UDP from 192.168.60.2:9003); sends the goggles only
    the stream request and its acknowledgements. Goggles in this program's service mode (adb) instead: the relay
    /data/local/tmp/ggl_lvrelay (tools/goggles-recv/lvrelay, SHA-256 pinned) reads the same service on the goggles
    and its output comes over `adb exec-out`; no network step. One receive at a time; refused while
    Session.busy() (and Session.run_session refuses with 'receiving' while this receives).
    Every action answers {'ok': bool, 'message': i18n key, 'detail': plain text or ''}; message keys only
    shell.rx_msg_idle|busy_pc|no_adapter|several|needs_setup|setup_cancelled|setup_failed|waiting_picture|live|
    picture_stopped|no_ffmpeg|saved|record_failed|error|tile_off, and for the Screen Cast source
    tg_no_goggles|tg_not_installed|tg_busy|tg_no_frames|tg_ended. Second source 'screencast' (gui/recv/screencast.py):
    tinkerglass' Screen Cast mod over tinkerglass' USB mode, the whole goggles screen; it launches the mod's bridge
    over the control link and never switches the goggles' USB mode or installs anything."""

    def state(self):
        """{'phase': 'idle'|'preparing'|'waiting_link'|'waiting_picture'|'live'|'stopping'|'error', 'message': key,
        'detail': str, 'preview_url': '/recv/live.mjpg?k=<token>' or '' (same origin, MJPEG multipart),
        'recording': bool, 'record_file': str, 'folder': str, 'stats': {'width', 'height', 'fps', 'mbps',
        'pictures', 'dropped', 'seconds'} (numbers or None), 'can_start': bool,
        'net': 'no_adapter'|'several'|'needs_setup'|'ready'|'unknown', 'source': 'live'|'screencast' (of the last
        start), 'sources': ['live'] or ['live', 'screencast'] (while goggles in tinkerglass' USB mode are found),
        'step': 'service_mode' while Start's service-mode step runs (phase 'preparing': the button is an enabled Stop)
        else '', 'fallback': why service mode was not used while the session on the goggles' USB network path runs
        because of it, else '', 'tile_warning': str (gl-wp3-fix1, T5): this program switched the share tile on but
        could not confirm it off again; kept apart from 'message'/'detail' and kept, unchanged, until the user
        dismisses it (dismiss_tile_warning) — a new Start, a later success, another message or another warning
        never clears or overwrites it; '' when none is pending}.
        Never waits for the network read or the USB look."""
        raise NotImplementedError

    def start(self, opts):
        """Start receiving; `opts` = {'record': bool, 'source': 'live' (default) | 'screencast'}. Refused (busy_pc)
        while the PC -> goggles session runs. 'screencast' skips the network step."""
        raise NotImplementedError

    def stop(self):
        """Stop receiving; a recording is remuxed to .mp4 on the way out (state shows stopping, then idle/saved)."""
        raise NotImplementedError

    def dismiss_tile_warning(self, number=None):
        """Dismiss the share-tile warning of state()['tile_warning'] (T5): it goes and does not come back for that
        incident. Pass the displayed tile_warn_seq so a stale click does nothing. ok(rx_msg_idle) also before any session (a no-op)."""
        raise NotImplementedError

    def record(self, on):
        """Start (True) or end (anything else) recording while receiving: raw .h264, remuxed by copy to .mp4."""
        raise NotImplementedError

    def setup_network(self):
        """Give the goggles' adapter (USB VID_2CA3&PID_0020 only) 192.168.60.1/24 with one Windows elevation
        prompt. ok | setup_cancelled | setup_failed (detail = why)."""
        raise NotImplementedError

    def choose_folder(self):
        """The recordings folder (pywebview folder dialog); detail = the chosen folder. Kept in settings.json (window
        block, `recv_folder`) and read back on the next start; a saved folder that no longer exists -> Videos."""
        raise NotImplementedError

    def open_folder(self):
        """Open the recordings folder in Explorer (made when missing)."""
        raise NotImplementedError


class Desktop:
    """The `js_api` object. Built by lane A's host with the lanes' handlers and lane A's Session. `sim` and
    `community` (lane D) default to the contract classes, which answer NotImplementedError like a missing lane."""

    def __init__(self, home, goggles, report, session, version='', sim=None, community=None, update=None,
                 analog=None, receive=None, moves=None, argates=None):
        self.home = home
        self.goggles = goggles
        self.report = report
        self.sim = sim if sim is not None else SimApi()
        self.community = community if community is not None else CommunityApi()
        self.update = update if update is not None else UpdateApi()
        self.moves = moves if moves is not None else MovesApi()
        self.argates = argates if argates is not None else ArGatesApi()
        self.receive = receive if receive is not None else ReceiveApi()     # lane 181-recv: Goggles -> PC tab
        self._session = session
        self._version = version
        if analog is not None:
            # lane 171-analog: the window's Analog FPV panel (gui/analog.py AnalogApi). Active = the PC screen's Start
            # asks it (stream._analog_gate), the exit waits for its run, and its slot asks this Session.busy first.
            from gui import analog as analog_mod
            inner = getattr(analog, '_api', analog)
            analog_mod.set_active(inner, session_busy=session.busy)
            # the page sees only the AnalogApi contract above (closing, pc_screen_gate, facts, status stay Python's)
            self.analog = analog_mod.AnalogPage(inner)

    def api_version(self):
        return API_VERSION

    def version(self):
        return self._version

    def closing(self):
        """S1: bound by the host to pywebview's window `closing` event. Returns True (let the window close) only
        after Session.clean_stop('window') returned."""
        close_receive = getattr(self.receive, '_close', None)    # lane 181-recv: a recording is saved first
        if close_receive is not None:
            try:
                close_receive()
            except Exception:  # noqa: BLE001 - the S1 stop below runs in any case
                pass
        self._session.clean_stop('window')
        return True


NAMESPACES = {'home': HomeApi, 'goggles': GogglesApi, 'report': ReportApi, 'sim': SimApi, 'community': CommunityApi,
              'update': UpdateApi, 'analog': AnalogApi, 'receive': ReceiveApi, 'moves': MovesApi,
              'argates': ArGatesApi}


def public_methods(cls):
    """{name: signature string} of the methods JS may call on `cls`."""
    return {n: str(inspect.signature(f)) for n, f in inspect.getmembers(cls, inspect.isfunction)
            if not n.startswith('_')}
