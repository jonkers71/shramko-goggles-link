"""Run one bounded macOS video demo against an already-running Eyepiece receiver."""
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
    parser.add_argument('--serial', required=True, help='explicit, already-authorized USB serial')
    parser.add_argument('--receiver-ready', required=True, action='store_true',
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
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', args.serial):
        parser.error('--serial must be a USB serial, without spaces or a TCP address')
    if (args.mode == 'window') != bool(args.window and args.window.strip()):
        parser.error('--window is required for window capture and only applies to that mode')
    if not 1 <= args.seconds <= 300 or args.display < 0:
        parser.error('duration must be 1–300 seconds and display must be non-negative')
    if args.fps == 100 and not args.validated_60fps:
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


def sender_command(args, port, frames):
    command = [sys.executable, '-u', str(ROOT / 'eyepiece-pc/eyepiece_pc.py'),
               '--host', '127.0.0.1', '--port', str(port),
               '--source', 'test' if args.mode == 'synthetic' else 'desktop',
               '--fps', str(args.fps), '--frames', str(frames), '--display', str(args.display),
               '--macos-helper', str(args.helper), '--opentrack-port', '0',
               '--blind-seconds', '3', '--require-eyepiece-info', '--quiet']
    if args.window:
        command.extend(('--macos-window', args.window))
    return command


def run_demo(args, state, logs):
    socket_path = state / 'adb.sock'
    # Darwin sockaddr_un includes a path buffer of 104 bytes.
    if len(os.fsencode(socket_path)) >= 104:
        raise DemoError('temporary path is too long for the isolated ADB socket; use a shorter TMPDIR')
    adb = [str(args.adb), '-L', 'localfilesystem:' + str(socket_path)]
    env = private_env(state, args.adb_key)
    frames = 600 if args.mode == 'synthetic' else args.seconds * args.fps
    result = dict(mode=args.mode, fps=args.fps, requested_frames=frames, status='failed')
    start = time.monotonic()
    server = sender = None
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
            server = subprocess.Popen([*adb, '--one-device', args.serial, 'server', 'nodaemon'],
                                      env=env, stdout=adb_log, stderr=subprocess.STDOUT,
                                      start_new_session=True)
            wait_server(server, socket_path)
            wait_device(client, args.serial)
            assigned = client('-s', args.serial, 'forward', '--no-rebind', 'tcp:0', DEVICE_PORT).strip()
            if not re.fullmatch(r'[0-9]{1,5}', assigned) or not 1 <= int(assigned) <= 65535:
                raise DemoError('ADB did not report a usable host forward port')
            port = int(assigned)
            sender = subprocess.Popen(sender_command(args, port, frames), cwd=ROOT, stdout=sender_log,
                                      stderr=subprocess.STDOUT, start_new_session=True)
            code = sender.wait(timeout=frames / args.fps + 25)
            lines = (logs / 'sender.log').read_text(errors='replace')
            match = SUMMARY.search(lines)
            if match:
                result.update(sent=int(match[1]), frame_reports=int(match[2]))
            result['encoder_samples'] = [dict(re.findall(r'([a-z0-9_]+)=([\d.]+)', line))
                                         for line in lines.splitlines() if line.startswith('frames=')]
            if code or not match or int(match[1]) != frames or int(match[2]) * 100 < frames * 95:
                raise DemoError('sender failed or frame counts were below the demo threshold')
            result['status'] = 'telemetry-passed'
        except BaseException as error:
            result['error'] = str(error) or type(error).__name__
            raise
        finally:
            cleanup_errors = []
            interrupted = sys.exc_info()[0] is not None
            try:
                stop_process(sender)
            except (OSError, subprocess.SubprocessError) as error:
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
            if cleanup_errors and not interrupted:
                raise DemoError('cleanup failed; inspect summary.json')
    return result


def main(argv=None):
    args = parse_args(argv)
    if sys.platform != 'darwin':
        raise DemoError('this runner requires macOS')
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

    def terminate(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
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
