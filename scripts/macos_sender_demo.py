"""Run one bounded macOS video demo against an already-running Eyepiece receiver."""
from collections import deque
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'work/macos/sckenc'
DEVICE_PORT = 'tcp:42420'
SUMMARY = re.compile(r'^done: sent (\d+) frames, goggles displayed (\d+)\s*$', re.M)


class DemoError(RuntimeError):
    pass


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('synthetic', 'desktop', 'window'))
    parser.add_argument('--serial', help='explicit, already-authorized USB serial')
    parser.add_argument('--receiver-ready', action='store_true',
                        help='confirm compatible Eyepiece is already running and waiting')
    parser.add_argument('--adb', default='adb', help='ADB executable or path (default: adb on PATH)')
    parser.add_argument('--helper', type=Path, default=HELPER,
                        help='native encoder path (default: work/macos/sckenc under the checkout)')
    parser.add_argument('--adb-key', type=Path, help='existing authorized private ADB key')
    parser.add_argument('--window', help='application or simulator window match')
    parser.add_argument('--display', type=int, default=0)
    parser.add_argument('--seconds', type=int, default=10, help='desktop/window duration (1–300)')
    parser.add_argument('--fps', type=int, choices=(60, 100), default=60)
    parser.add_argument('--validated-60fps', action='store_true',
                        help='confirm successful live 60 fps validation before a 100 fps trial')
    parser.add_argument('--simulate', action='store_true', help='use a local fake receiver without ADB')
    parser.add_argument('--mbit', type=int, default=40)
    parser.add_argument('--telemetry-json', action='store_true')
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument('--display-id', type=int)
    sources.add_argument('--window-id', type=int)
    length = parser.add_mutually_exclusive_group()
    length.add_argument('--continuous', action='store_true')
    length.add_argument('--timed', action='store_true')
    length.add_argument('--frame-count', type=int)
    parser.add_argument('--validated-live', action='store_true',
                        help='confirm the bounded 600-frame live 60 fps trial passed')
    args = parser.parse_args(argv)
    if args.frame_count is not None and not 1 <= args.frame_count <= 30000:
        parser.error('--frame-count must be 1–30000')
    if not args.simulate and not args.validated_live and (args.continuous or args.timed or
            (args.frame_count is not None and (args.frame_count != 600 or args.mode != 'synthetic' or args.fps != 60))):
        parser.error('this USB session mode requires --validated-live after a successful bounded 600-frame 60 fps trial')
    if not 1 <= args.mbit <= 100:
        parser.error('--mbit must be 1–100')
    if (args.display_id is not None and args.mode != 'desktop'
            or args.window_id is not None and args.mode != 'window'
            or any(value is not None and value < 1 for value in (args.display_id, args.window_id))):
        parser.error('capture IDs must be positive and match the capture mode')
    if args.simulate and (args.serial or args.receiver_ready or args.adb_key):
        parser.error('simulation does not accept device credentials or receiver confirmation')
    if not args.simulate and (not args.receiver_ready or not args.serial):
        parser.error('USB mode requires --serial and --receiver-ready')
    if args.serial and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', args.serial):
        parser.error('--serial must be a USB serial, without spaces or a TCP address')
    if (args.mode == 'window') != (bool(args.window and args.window.strip()) or args.window_id is not None):
        parser.error('--window is required for window capture and only applies to that mode')
    if not 1 <= args.seconds <= 300 or args.display < 0:
        parser.error('duration must be 1–300 seconds and display must be non-negative')
    if args.fps == 100 and not (args.validated_60fps or args.simulate):
        parser.error('100 fps requires --validated-60fps after live 60 fps validation')
    return args


def private_env(state, key):
    excluded = {'ADB_SERVER_SOCKET', 'ANDROID_ADB_SERVER_ADDRESS', 'ANDROID_ADB_SERVER_PORT',
                'ANDROID_SERIAL', 'ADB_VENDOR_KEYS', 'ANDROID_SDK_HOME', 'ADB_TRACE'}
    env = {name: value for name, value in os.environ.items() if name not in excluded}
    env.update(ANDROID_USER_HOME=str(state), ANDROID_EMULATOR_HOME=str(state),
               ADB_MDNS='0', ADB_MDNS_AUTO_CONNECT='0')
    if key:
        env['ADB_VENDOR_KEYS'] = str(key)
    return env


def stop_process(process):
    if process is None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=3)


def wait_server(process, socket_path, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise DemoError('isolated ADB server exited during startup')
        if socket_path.is_socket():
            return
        time.sleep(0.05)
    raise DemoError('isolated ADB socket did not become ready')


def wait_device(client, serial, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = [line.split() for line in client('devices').splitlines()[1:] if line.strip()]
        if rows == [[serial, 'device']]:
            return
        if rows:
            break
        time.sleep(0.2)
    raise DemoError('the explicit USB device is absent, unauthorized, offline or ambiguous')


def frame_limit(args):
    if args.continuous or args.timed:
        return 0
    if args.frame_count is not None:
        return args.frame_count
    return 600 if args.mode == 'synthetic' else args.seconds * args.fps


def sender_timeout(args, frames):
    if args.continuous:
        return None
    return (args.seconds if args.timed else frames / args.fps) + 25


def sender_command(args, port, frames):
    entry = 'scripts/macos_gui_simulation.py' if args.simulate else 'eyepiece-pc/eyepiece_pc.py'
    command = [sys.executable, '-u', str(ROOT / entry),
               '--host', '127.0.0.1', '--port', str(port),
               '--source', 'test' if args.mode == 'synthetic' else 'desktop',
               '--fps', str(args.fps), '--frames', str(frames), '--display', str(args.display),
               '--macos-helper', str(args.helper), '--opentrack-port', '0',
               '--blind-seconds', '3', '--require-eyepiece-info', '--quiet', '--mbit', str(args.mbit)]
    if args.continuous or args.timed or args.telemetry_json:
        command.append('--single-session')
    if args.telemetry_json or args.timed:
        command.append('--telemetry-json')
    if args.window:
        command.extend(('--macos-window', args.window))
    return command


def report(args, kind, **fields):
    if args.telemetry_json:
        print(json.dumps(dict(event=kind, **fields)), flush=True)


def start_sender(args, port, frames, output):
    env = dict(os.environ)
    for key, value in (('SHRAMKO_CAPTURE_DISPLAY_ID', args.display_id),
                       ('SHRAMKO_CAPTURE_WINDOW_ID', args.window_id),
                       ('SHRAMKO_CAPTURE_DURATION', args.seconds if args.timed else None),
                       ('SHRAMKO_TELEMETRY_JSON', 1 if args.telemetry_json else None)):
        env.pop(key, None)
        if value is not None:
            env[key] = str(value)
    pipe = subprocess.PIPE if args.telemetry_json else output
    child = subprocess.Popen(sender_command(args, port, frames), cwd=ROOT, env=env,
                             stdout=pipe, stderr=subprocess.STDOUT, start_new_session=True,
                             text=True, errors='replace')
    if not args.telemetry_json:
        return child, None

    def relay():
        with child.stdout:
            for line in iter(lambda: child.stdout.readline(8192), ''):
                output.write(line)
                print(line, end='', flush=True)

    reader = threading.Thread(target=relay, daemon=True)
    reader.start()
    return child, reader


def finish_reader(reader):
    if reader is not None:
        reader.join(timeout=3)
        if reader.is_alive():
            raise DemoError('sender telemetry pipe did not close')


def run_simulation(args, logs):
    frames = frame_limit(args)
    report(args, 'phase', state='Starting simulated receiver')
    with (logs / 'sender.log').open('w') as output:
        child, reader = start_sender(args, 0, frames, output)
        try:
            code = child.wait(timeout=sender_timeout(args, frames))
            if args.continuous:
                raise DemoError('continuous simulated sender ended unexpectedly')
            if code:
                raise DemoError(f'simulated sender exited with status {code}; see diagnostics')
        finally:
            stop_process(child)
            finish_reader(reader)


def run_demo(args, state, logs):
    socket_path = state / 'adb.sock'
    # Darwin sockaddr_un includes a path buffer of 104 bytes.
    if len(os.fsencode(socket_path)) >= 104:
        raise DemoError('temporary path is too long for the isolated ADB socket; use a shorter TMPDIR')
    adb = [str(args.adb), '-L', 'localfilesystem:' + str(socket_path)]
    env = private_env(state, args.adb_key)
    frames = frame_limit(args)
    result = dict(mode=args.mode, fps=args.fps, requested_frames=frames, status='failed')
    start = time.monotonic()
    server = sender = reader = None
    port = None

    def client(*command):
        if server.poll() is not None or not socket_path.is_socket():
            raise DemoError('isolated ADB is no longer running')
        response = subprocess.run([*adb, *command], env=env, capture_output=True, text=True,
                                  timeout=5)
        if response.returncode:
            raise DemoError('isolated ADB %s failed (exit %d)' % (
                'forward' if 'forward' in command else command[0], response.returncode))
        return response.stdout

    with (logs / 'adb.log').open('w') as adb_log, (logs / 'sender.log').open('w') as sender_log:
        try:
            report(args, 'phase', state='Connecting to selected USB device')
            server = subprocess.Popen([*adb, '--one-device', args.serial, 'server', 'nodaemon'],
                                      env=env, stdout=adb_log, stderr=subprocess.STDOUT,
                                      start_new_session=True)
            wait_server(server, socket_path)
            wait_device(client, args.serial)
            assigned = client('-s', args.serial, 'forward', '--no-rebind', 'tcp:0', DEVICE_PORT).strip()
            if not re.fullmatch(r'[0-9]{1,5}', assigned) or not 1 <= int(assigned) <= 65535:
                raise DemoError('ADB did not report a usable host forward port')
            port = int(assigned)
            report(args, 'phase', state='Waiting for compatible Eyepiece')
            sender, reader = start_sender(args, port, frames, sender_log)
            code = sender.wait(timeout=sender_timeout(args, frames))
            finish_reader(reader)
            sender_log.flush()
            samples = deque(maxlen=60)
            with (logs / 'sender.log').open(errors='replace') as recorded:
                for line in recorded:
                    if line.startswith('{"event": "sender_complete",'):
                        final = json.loads(line)
                        result.update(sent=final['sent'], frame_reports=final['frame_reports'])
                    elif match := SUMMARY.search(line):
                        result.update(sent=int(match[1]), frame_reports=int(match[2]))
                    elif line.startswith('frames='):
                        samples.append(dict(re.findall(r'([a-z0-9_]+)=([\d.]+)', line)))
            result['encoder_samples'] = list(samples)
            if args.continuous:
                raise DemoError('continuous sender ended unexpectedly')
            sent = result.get('sent', 0)
            if code or sent == 0 or (frames and sent != frames) or result.get('frame_reports', 0) * 100 < sent * 95:
                raise DemoError('sender failed or frame counts were below the demo threshold')
            result['status'] = 'telemetry-passed'
        except BaseException as error:
            result['error'] = str(error) or type(error).__name__
            if isinstance(error, KeyboardInterrupt):
                result['status'] = 'stopped'
            raise
        finally:
            cleanup_errors = []
            try:
                stop_process(sender)
                finish_reader(reader)
            except (DemoError, OSError, subprocess.SubprocessError) as error:
                cleanup_errors.append(f'sender stop: {error}')
            try:
                if port is not None:
                    client('-s', args.serial, 'forward', '--remove', f'tcp:{port}')
            except (DemoError, OSError, subprocess.SubprocessError) as error:
                cleanup_errors.append(f'forward removal: {error}')
            try:
                stop_process(server)
            except (OSError, subprocess.SubprocessError) as error:
                cleanup_errors.append(f'ADB stop: {error}')
            if cleanup_errors:
                result.update(cleanup_errors=cleanup_errors, status='cleanup-failed')
            result['elapsed_seconds'] = round(time.monotonic() - start, 3)
            (logs / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
            if cleanup_errors:
                raise DemoError('cleanup failed; inspect summary.json')
    return result


def main(argv=None):
    args = parse_args(argv)
    if sys.platform != 'darwin':
        raise DemoError('this runner requires macOS')
    if not args.simulate:
        adb = shutil.which(os.path.expanduser(args.adb))
        if adb is None:
            raise DemoError('ADB executable not found; put it on PATH or set --adb')
        args.adb = Path(adb).resolve()
    args.helper = args.helper.expanduser().resolve()
    if not args.helper.is_file() or not os.access(args.helper, os.X_OK):
        raise DemoError(f'native encoder is missing or not executable: {args.helper}')
    if args.adb_key:
        args.adb_key = args.adb_key.expanduser().resolve()
        if not args.adb_key.is_file() or ':' in str(args.adb_key):
            raise DemoError('--adb-key must be an existing private key file with no colon in its path')
    work = ROOT / 'work'
    log_root = work / 'macos/live'
    log_root.mkdir(parents=True, exist_ok=True)
    logs = Path(tempfile.mkdtemp(prefix='demo-', dir=log_root))
    print(f'Logs: {logs}', flush=True)
    report(args, 'logs', path=str(logs))

    def terminate(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        if args.simulate:
            run_simulation(args, logs)
            return 0
        with tempfile.TemporaryDirectory(prefix='eyepiece-') as directory:
            result = run_demo(args, Path(directory), logs)
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(f"Sent {result['sent']} frames, {result['frame_reports']} FRAME reports. Confirm visible motion and stock UI return separately.")
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (DemoError, OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
