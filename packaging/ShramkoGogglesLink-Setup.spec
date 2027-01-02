# -*- mode: python ; coding: utf-8 -*-
# Single-file installer ShramkoGogglesLink-Setup-<version>.exe (PyInstaller 6.x, windowed: console=False; --cli and command-line options get a console).
# Build from the repo root: powershell -ExecutionPolicy Bypass -File scripts\build_onefile.ps1
# Part of Shramko Goggles Link (AGPL-3.0-or-later).
#
# The version is read from __version__ in shramko_goggles_link.py - the one place it is written.
# It goes into the file name, into the Windows version resource and into the program's first line.
#
# Programs bundled next to the launcher (run as separate processes, not linked):
#   SHRAMKO_FFMPEG   ffmpeg.exe with h264_nvenc + ddagrab (a GPL build); only the build whose SHA-256 is on the
#                    'SHA-256 of ffmpeg.exe:' line of packaging/licenses/ffmpeg-SOURCE.txt (packaging/ffmpeg_pin.py)
#   SHRAMKO_ADB_DIR  Android platform-tools folder with adb.exe, AdbWinApi.dll, AdbWinUsbApi.dll
# goggles-mods/dist comes from goggles-mods/build.sh (unmodified natartos PR #5 sources, see THIRD_PARTY.md).
import importlib.util
import os
import re
from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, '..'))
# The build stops here, before Analysis bundles anything, unless FFMPEG is the pinned build (1.7.0 was first
# built with the gates' SHRAMKO_FFMPEG: another FFmpeg than ffmpeg-SOURCE.txt names, 49 fps instead of 60).
_pin_spec = importlib.util.spec_from_file_location('ffmpeg_pin', os.path.join(ROOT, 'packaging', 'ffmpeg_pin.py'))
_pin = importlib.util.module_from_spec(_pin_spec)
_pin_spec.loader.exec_module(_pin)
FFMPEG = _pin.ffmpeg_to_bundle(ROOT)
_pin.require_pinned(FFMPEG)
# And it stops unless this is Python 3.13 (it goes into the installer; packaging/python_pin.py says why).
_py_spec = importlib.util.spec_from_file_location('python_pin', os.path.join(ROOT, 'packaging', 'python_pin.py'))
_py_pin = importlib.util.module_from_spec(_py_spec)
_py_spec.loader.exec_module(_py_pin)
_py_pin.require_python()
ADB_DIR = os.environ.get('SHRAMKO_ADB_DIR') or r'C:\dev\_tools\platform-tools'

with open(os.path.join(ROOT, 'shramko_goggles_link.py'), encoding='utf-8') as _f:
    VERSION = re.search(r"^__version__ = '(\d+)\.(\d+)\.(\d+)'", _f.read(), re.M).groups()
VER = '.'.join(VERSION)
NAME = 'ShramkoGogglesLink-Setup-' + VER

# Windows version resource, generated from the template so the numbers cannot drift apart.
with open(os.path.join(ROOT, 'packaging', 'version_info.txt'), encoding='utf-8') as _f:
    _info = _f.read().replace('{VERSION}', VER).replace('{VERSION_TUPLE}', ', '.join(VERSION) + ', 0')
os.makedirs(os.path.join(ROOT, 'installer-out'), exist_ok=True)
VERSION_FILE = os.path.join(ROOT, 'installer-out', 'version_info.generated.txt')
with open(VERSION_FILE, 'w', encoding='utf-8') as _f:
    _f.write(_info)

hiddenimports = ['_paths', 'goggles_usb', 'deploy_goggles3', 'duml', 'eyepiece_pc', 'ep_protocol', 'annexb',
                 'winpnp', 'winreg', 'deadman', 'update_notice']
# Imported inside functions (T1/T2): without them the built file says "autotune not available" and the
# one-copy guard, notices and device profiles depend on PyInstaller's guess. tests/test_spec_hiddenimports.py
# checks that every in-repo module the launcher can reach is listed here.
hiddenimports += ['device_profiles', 'instance_guard', 'notices', 'bridge_goggles2', 'n3_report', 'n3_adb', 'n3_check',  # orchestrator
                  'n3_firmware', 'n3_video0', 'n3_screen', 'n3_transport', 'n3_encode',   # 181-n3 + 187-n3-whole: the firmware gate and the OpenN3Display v0.6.3 picture chain
                  'n3_onebutton',               # 181-n3-onebutton: temp-root -> analog Try, one start
                  'autotune', 'gpu_probe', 'settings', 'capture_base', 'capture_win', 'capture_pace',  # eyepiece-pc (t2-a, t2-b, 187)
                  'latency', 'health', 'flvdemux', 'reverse_relay',   # reverse_relay: the N3 one-command video path (n3_video)
                  'latprobe', 'analyze', 'marker', 'clockfit', '_lp_paths',
                  'fake_receiver']                                                      # tools/latprobe (t2-c, --tune-full)
hiddenimports += ['feedback', 'foreground', 'timeline']   # t3-d: report a problem (orchestrator, eyepiece-pc)
hiddenimports += ['foreign_mods', 'receiver_files']   # lane 190: other programs' mods; our own files by name and hash
hiddenimports += ['tinkerglass_guard', 'tg_coexist']   # the install path stops on goggles that run tinkerglass
hiddenimports += ['tinkerglass_mode', 'goggles_link', 'tg_usb', 'tg_wire']   # --tinkerglass only (docs/TINKERGLASS.md)
hiddenimports += ['hand_over']   # 1.6.7 F3: goggles_usb's memory of a Goggles 3 that Windows calls e3t
hiddenimports += ['simcaps', 'nvcap']   # --sim-cap (eyepiece-pc)
hiddenimports += ['phone_source']   # #287: experimental `--source phone` (eyepiece-pc), off by default, not in the window
hiddenimports += ['bridge_intel']     # 1.8.7: Intel Quick Sync on the Goggles 2 / Integra path (orchestrator, imported inside bridge_goggles2)
hiddenimports += ['integra_native']   # 1.6.9: --experimental-integra-native-capture (orchestrator, imported inside bridge_goggles2)
# t5-a's 360 player (contract 15): the sender imports vr360.backend; the player and its parts load with --play360
hiddenimports += ['vr360', 'vr360.backend', 'vr360.player', 'vr360.decode', 'vr360.gl_view', 'vr360.view_math',
                  'vr360.audio_win', 'vr360.pose_predict']
# web360: lane t3-a stage 4; the sender imports web360.session and web360.browser with --web360
hiddenimports += ['web360', 'web360.session', 'web360.sites', 'web360.proof', 'web360.browser', 'web360.cdp_ws',
                  'web360.display', 'web360.posestep', 'web360.predict', 'web360.videoq', 'web360.drag']
# train GUI contract: the window package (gui/ at the repo root; --gui imports it lazily). Lane A adds its modules
# here through a request to the lead (gui.host, gui.stream, gui.home, gui.settings; lane B gui.goggles; C gui.report).
hiddenimports += ['gui', 'gui.jsapi']
# --- lane A: gui modules ---
hiddenimports += ['gui.host', 'gui.stream', 'gui.home']
# --- end lane A ---
# --- lane B: gui modules ---
hiddenimports += ['gui.goggles']
# --- end lane B ---
# --- lane D: gui modules/datas ---
# Simulator and Community tabs; their data (gui/ui/community/snapshot.json, gui/ui/community/ecosystem.json, the
# author's photo) rides with gui/ui. gui.ecosystem reads the Community tab's "Our projects for DJI goggles" feed (#288).
hiddenimports += ['gui.sim', 'gui.community', 'gui.ecosystem']
# --- end lane D ---
# gui/host.py lane_handler() imports these with __import__ (PyInstaller cannot see it): without them the built file
# answers with the contract class (34af1f2: `state NotImplementedError` from gui.update on every launch).
# tests/test_gui_spec_lane_modules.py: every lane_handler module and every gui/*.py file is listed.
hiddenimports += ['gui.report', 'gui.update', 'gui.links']
hiddenimports += ['gui.moves']   # 1.10.0: Million Moves (the card on Home, its screen)
hiddenimports += ['gui.argates']   # 1.10.3: AR gates (the card on Home, its screen)
hiddenimports += ['gui.stats']   # 1.6.9: optional anonymous version statistics (started by gui.host)
hiddenimports += ['gui.texts']   # u161-ux S2: window words for the launcher's texts
hiddenimports += ['gui.i18n']    # u161-i18n: the window's languages (a package; its tables are gui/ui/i18n/*.json)
# --- lane 171-analog: the Analog FPV panel ---
hiddenimports += ['gui._ed25519', 'gui.analog', 'gui.analog_channel', 'gui.analog_runner']
# The analog package's Python (analog_cli.py and its menu/orchestrator/*.py, v0.5.1-alpha 570d9d16) runs inside this
# exe in the hidden --analog-run mode: every standard module it imports must be in the build (A8 q8; the same 20
# names over all 7 .py files of that zip). tests/test_analog_release.py pins the list.
ANALOG_STDLIB = ['argparse', 'collections', 'contextlib', 'ctypes', 'hashlib', 'io', 'json', 'ntpath', 'os', 'pathlib',
                 're', 'shutil', 'struct', 'subprocess', 'sys', 'tempfile', 'threading', 'time', 'uuid', 'zipfile']
hiddenimports += ANALOG_STDLIB
# --- end lane 171-analog ---
# --- lane 181-recv: the Goggles -> PC tab (gui/recv/, host.receive_api imports it inside a function) ---
hiddenimports += ['gui.recv', 'gui.recv.api', 'gui.recv.h264', 'gui.recv.live_protocol', 'gui.recv.netsetup',
                  'gui.recv.ingress', 'gui.recv.rawwriter',
                  'gui.recv.preview', 'gui.recv.record', 'gui.recv.session', 'gui.recv.source',
                  'gui.recv.rndis', 'gui.recv.rndis_framing', 'gui.recv.rndis_session', 'gui.recv.usbnet',
                  'gui.recv.screencast', 'gui.recv.share_switch', 'gui.recv.playback']
hiddenimports += collect_submodules('usb')
# train GUI contract: pywebview (requirements-gui.txt) when the build Python has it; stage A0 measures what it adds.
# Without it the build goes on and --gui says the window is not in this build.
try:
    import webview as _webview  # noqa: F401
    hiddenimports += collect_submodules('webview')
except ImportError:
    print('NOTE: pywebview is not installed in the build Python: the window (--gui) is left out of this build')
# moderngl picks its GL context backend (glcontext.wgl) by name at run time: collect both packages whole.
# Build environment: pip install moderngl (brings glcontext); licences in packaging/licenses/ (MIT).
hiddenimports += collect_submodules('moderngl') + collect_submodules('glcontext')
# Build check (review t5a-s5 m5): without these the exe would refuse every 360 video; stop the build instead.
_gl_missing = [n for n in ('moderngl', 'moderngl.mgl', 'glcontext', 'glcontext.wgl') if n not in hiddenimports]
if _gl_missing:
    raise SystemExit('build stopped: %s not collected; run "pip install moderngl" in the build Python'
                     % ', '.join(_gl_missing))

# --- goggles-bridge (begin) ---
# The --experimental-bridge path (Goggles 2 / Integra) runs goggles-bridge (GPL-3.0, unmodified) from the bundle.
# Source: SHRAMKO_GOGGLES_BRIDGE, else _upstream/goggles-bridge filled by scripts\fetch_upstreams.ps1 at the pin.
# bridge_goggles2.bundle_datas runs the loader's own check (verified_sources against
# orchestrator/goggles_bridge.sha256): a changed, missing or extra file stops the build. Only the files the
# manifest lists go in (with the manifest), under goggles-bridge/; their imports become hidden imports
# (PyInstaller does not read data files), those the build Python cannot find (macOS-only, the GUI) left out.
import importlib.util
import sys
sys.path.insert(0, os.path.join(ROOT, 'orchestrator'))
import bridge_goggles2 as _bridge
try:
    BRIDGE_DATAS, _bridge_imports = _bridge.bundle_datas(os.environ.get(_bridge.UPSTREAM_ENV) or None)
except _bridge.BridgeError as _e:
    raise SystemExit('build stopped: %s' % _e)
# lane 171-analog: the built-in analog channel copy (serial floor and offline texts) and its signature
ANALOG_DATAS = [(os.path.join(ROOT, 'gui', 'analog_channel_builtin.json'), 'gui'),
                (os.path.join(ROOT, 'gui', 'analog_channel_builtin.json.sig'), 'gui')]


def _importable(name):
    try:
        return importlib.util.find_spec(name.split('.')[0]) is not None and importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


hiddenimports += [n for n in _bridge_imports if _importable(n)]
# --- goggles-bridge (end) ---

# --- goggles-recv relay (begin) ---
# lane 181-recv: the goggles-side LiveView relay of the Goggles -> PC tab in service mode. Built from our own
# tools/goggles-recv/lvrelay/lvrelay.c by its build.sh (Android NDK r26d; dist/ is not committed, gate G6). The build
# stops unless the file has RELAY_SHA256 of gui/recv/source.py, the pin the program checks before copying it.
# Its own block (tests/test_recv_relay_spec.py runs it alone): the goggles-bridge block's tests need no relay build.
import hashlib
import os
import re
_LVRELAY = os.path.join(ROOT, 'tools', 'goggles-recv', 'lvrelay', 'dist', 'ggl_lvrelay')
with open(os.path.join(ROOT, 'gui', 'recv', 'source.py'), encoding='utf-8') as _f:
    _LVRELAY_PIN = re.search(r"^RELAY_SHA256 = '([0-9a-f]{64})'", _f.read(), re.M).group(1)
try:
    with open(_LVRELAY, 'rb') as _f:
        _lvrelay_ok = hashlib.sha256(_f.read()).hexdigest() == _LVRELAY_PIN
except OSError:
    _lvrelay_ok = False
if not _lvrelay_ok:
    raise SystemExit('build stopped: tools/goggles-recv/lvrelay/dist/ggl_lvrelay is missing or not the pinned build '
                     '(RELAY_SHA256 in gui/recv/source.py); run: bash tools/goggles-recv/lvrelay/build.sh')
ANALOG_DATAS += [(_LVRELAY, 'goggles-recv')]
# --- goggles-recv relay (end) ---

a = Analysis(
    [os.path.join(ROOT, 'shramko_goggles_link.py')],
    pathex=[os.path.join(ROOT, 'orchestrator'), os.path.join(ROOT, 'eyepiece-pc'),
            os.path.join(ROOT, 'tools', 'latprobe')],
    binaries=[
        (FFMPEG, '.'),
        (os.path.join(ADB_DIR, 'adb.exe'), '.'),
        (os.path.join(ADB_DIR, 'AdbWinApi.dll'), '.'),
        (os.path.join(ADB_DIR, 'AdbWinUsbApi.dll'), '.'),
    ],
    datas=ANALOG_DATAS + [(os.path.join(ROOT, 'gui', 'ui'), 'gui/ui'),        # train GUI: shell.html, manifest, screens
           (os.path.join(ROOT, 'goggles-mods', 'dist'), 'goggles-mods/dist'),
           (os.path.join(ROOT, 'goggles-mods', 'dist-n3'), 'goggles-mods/dist-n3'),  # N3-only 0002 bridge, --experimental-n3-stream
           # N3 receiver n3_video0_rx (OpenN3Display, GPL) with its LICENSE, src/ and build.sh, --experimental-n3-stream
           (os.path.join(ROOT, 'goggles-mods', 'dist-n3-video0'), 'goggles-mods/dist-n3-video0'),
           # OpenN3Display's PC sender for the N3 (GPL): our build of its source, with the source, LICENSE and build script;
           # orchestrator/n3_encode.py checks its SHA-256 before every start. As data: PyInstaller must not touch it.
           (os.path.join(ROOT, 'windows-native', 'openn3display'), 'windows-native/openn3display'),
           (os.path.join(ROOT, 'orchestrator', 'foreign_mods.json'), 'orchestrator'),    # lane 190: _paths.resource_path
           (os.path.join(ROOT, 'packaging', 'licenses'), 'licenses')] + BRIDGE_DATAS,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
# --- lane A: gui datas ---
# U1: the app icon for the window (title bar, taskbar) and the page (favicon, logo); gui/host.py icon_file() reads it
# at this same relative path in the bundle.
a.datas += [(os.path.join('packaging', 'icon', _n), os.path.join(ROOT, 'packaging', 'icon', _n), 'DATA')
            for _n in ('shramko-goggles-link.ico', 'shramko-goggles-link.png')]
# --- end lane A ---
# --- lane D: author photo ---
# The Community tab's author photo; gui/host.py ASSET_FILES serves it from this relative path (no copy in gui/ui).
a.datas += [(os.path.join('docs', 'assets', 'andrii-shramko.webp'),
             os.path.join(ROOT, 'docs', 'assets', 'andrii-shramko.webp'), 'DATA')]
# --- end lane D photo ---
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name=NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,                      # UPX-packed files get flagged by antivirus far more often
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    icon=os.path.join(ROOT, 'packaging', 'icon', 'shramko-goggles-link.ico'),
    version=VERSION_FILE,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
