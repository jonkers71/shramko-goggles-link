"""Exercise the demo with fake ADB processes and an in-process Eyepiece peer."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'eyepiece-pc')]
import ep_protocol as ep
import eyepiece_pc
import macos_sender_demo as demo


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='eyepiece-test-')
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        # The command tests stub the socket; its path need not share the log directory.
        self.state, self.logs = Path('/tmp/eyepiece-test-socket'), root / 'logs'
        self.logs.mkdir()
        self.args = demo.parse_args(['synthetic', '--serial', 'fixture-device', '--receiver-ready'])
        self.server = Mock()
        self.server.poll.return_value = None
        self.sender = Mock()
        self.sender.wait.return_value = 0
        self.sender.poll.return_value = 0
        self.devices = 'List of devices attached\nfixture-device\tdevice\n'
        self.forward_result = '32123\n'
        self.remove_status = 0
        self.frames = 600

    def start(self, command, **options):
        if command[-2:] == ['server', 'nodaemon']:
            return self.server
        options['stdout'].write('frames=600 fps=59.90 encode_ms_p50=7.50 encode_ms_p95=9.00\n')
        options['stdout'].write(f'done: sent 600 frames, goggles displayed {self.frames}\n')
        options['stdout'].flush()
        return self.sender

    def request(self, command, **_):
        if command[-1] == 'devices':
            return subprocess.CompletedProcess(command, 0, self.devices)
        if '--no-rebind' in command:
            return subprocess.CompletedProcess(command, 0, self.forward_result)
        return subprocess.CompletedProcess(command, self.remove_status, '')

    def run_mock(self, expected_error=None):
        with patch.object(demo.subprocess, 'Popen', side_effect=self.start) as self.start_calls, \
             patch.object(demo.subprocess, 'run', side_effect=self.request) as self.requests, \
             patch.object(demo, 'wait_server') as self.ready, \
             patch.object(Path, 'is_socket', return_value=True), \
             patch.object(demo, 'stop_process') as self.stops:
            if expected_error:
                with self.assertRaises(expected_error):
                    demo.run_demo(self.args, self.state, self.logs)
            else:
                demo.run_demo(self.args, self.state, self.logs)
        return json.loads((self.logs / 'summary.json').read_text())

    def test_scoped_forward_and_report(self):
        result = self.run_mock()
        self.assertEqual(result['status'], 'telemetry-passed')
        self.assertEqual(result['encoder_samples'][0]['encode_ms_p50'], '7.50')
        self.assertEqual(self.start_calls.call_args_list[0].args[0][-4:],
                         ['--one-device', 'fixture-device', 'server', 'nodaemon'])
        self.assertTrue(all(call.kwargs['start_new_session'] for call in self.start_calls.call_args_list))
        server_env = self.start_calls.call_args_list[0].kwargs['env']
        self.assertEqual(server_env['ANDROID_USER_HOME'], str(self.state))
        self.assertEqual(server_env['ADB_MDNS_AUTO_CONNECT'], '0')
        requests = [call.args[0] for call in self.requests.call_args_list]
        self.assertTrue(all(cmd[1:3] == ['-L', f'localfilesystem:{self.state / "adb.sock"}']
                            for cmd in requests))
        self.assertEqual(requests[1][3:], ['-s', 'fixture-device', 'forward', '--no-rebind',
                                          'tcp:0', 'tcp:42420'])
        self.assertEqual(requests[2][3:], ['-s', 'fixture-device', 'forward', '--remove', 'tcp:32123'])
        self.assertEqual([call.args[0] for call in self.stops.call_args_list], [self.sender, self.server])

    def test_unauthorized_device_does_not_forward_or_send(self):
        self.devices = 'List of devices attached\nfixture-device\tunauthorized\n'
        self.assertEqual(self.run_mock(demo.DemoError)['status'], 'failed')
        self.assertEqual(self.start_calls.call_count, 1)
        self.assertEqual(self.requests.call_count, 1)
        self.stops.assert_called_with(self.server)

    def test_invalid_forward_response_never_starts_sender(self):
        self.forward_result = 'not a port'
        self.assertEqual(self.run_mock(demo.DemoError)['status'], 'failed')
        self.assertEqual(self.start_calls.call_count, 1)
        self.stops.assert_called_with(self.server)

    def test_sender_interruption_and_timeout_remove_forward(self):
        for failure in (KeyboardInterrupt(), subprocess.TimeoutExpired('sender', 35)):
            with self.subTest(failure=type(failure).__name__):
                self.sender.wait.side_effect = failure
                status = 'stopped' if isinstance(failure, KeyboardInterrupt) else 'failed'
                self.assertEqual(self.run_mock(type(failure))['status'], status)
                self.assertEqual(self.requests.call_args.args[0][-2:], ['--remove', 'tcp:32123'])
                self.assertEqual([call.args[0] for call in self.stops.call_args_list],
                                 [self.sender, self.server])

    def test_insufficient_frame_reports_fail_and_remove_forward(self):
        self.frames = 569
        self.assertEqual(self.run_mock(demo.DemoError)['frame_reports'], 569)
        self.assertEqual(self.requests.call_args.args[0][-2:], ['--remove', 'tcp:32123'])

    def test_failed_forward_removal_still_stops_owned_server(self):
        self.remove_status = 1
        result = self.run_mock(demo.DemoError)
        self.assertEqual(result['status'], 'cleanup-failed')
        self.assertIn('forward removal', result['cleanup_errors'][0])
        self.stops.assert_called_with(self.server)

    def test_private_environment_discards_inherited_adb_selectors(self):
        inherited = {'ADB_SERVER_SOCKET': 'other', 'ANDROID_SERIAL': 'other',
                     'ADB_VENDOR_KEYS': 'other', 'ANDROID_ADB_SERVER_PORT': '5037'}
        with patch.dict(demo.os.environ, inherited):
            env = demo.private_env(self.state, None)
        self.assertTrue(inherited.keys().isdisjoint(env))
        self.assertEqual(env['ANDROID_USER_HOME'], str(self.state))

    def test_modes_and_100fps_gate(self):
        base = ['--serial', 'fixture-device', '--receiver-ready']
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            demo.parse_args(['synthetic', *base, '--fps', '100'])
        window = demo.parse_args(['window', *base, '--window', 'Simulator',
                                  '--fps', '100', '--validated-60fps'])
        command = demo.sender_command(window, 32123, 1000)
        self.assertEqual(command[-2:], ['--macos-window', 'Simulator'])
        self.assertIn('--require-eyepiece-info', command)
        desktop = demo.parse_args(['desktop', *base, '--display', '1'])
        self.assertNotIn('--macos-window', demo.sender_command(desktop, 32123, 600))

    def test_portable_executable_defaults_and_overrides(self):
        base = ['synthetic', '--serial', 'fixture-device', '--receiver-ready']
        defaults = demo.parse_args(base)
        self.assertEqual(defaults.adb, 'adb')
        self.assertEqual(defaults.helper, ROOT / 'work/macos/sckenc')
        custom = demo.parse_args([*base, '--adb', './tools/adb', '--helper', './tools/sckenc'])
        self.assertEqual(custom.adb, './tools/adb')
        self.assertEqual(custom.helper, Path('tools/sckenc'))

    def test_continuous_and_timed_usb_require_prior_bounded_trial(self):
        base = ['synthetic', '--serial', 'fixture-device', '--receiver-ready']
        for options in (['--continuous'], ['--timed'], ['--frame-count', '601']):
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                demo.parse_args([*base, *options])
        bounded = demo.parse_args([*base, '--frame-count', '600'])
        self.assertEqual(demo.frame_limit(bounded), 600)
        continuous = demo.parse_args([*base, '--validated-live', '--continuous'])
        self.assertEqual(demo.frame_limit(continuous), 0)
        self.assertIsNone(demo.sender_timeout(continuous, 0))
        self.assertIn('--single-session', demo.sender_command(continuous, 32123, 0))
        timed = demo.parse_args(['synthetic', '--simulate', '--timed', '--seconds', '15'])
        self.assertEqual(demo.frame_limit(timed), 0)
        self.assertEqual(demo.sender_timeout(timed, 0), 40)


class ConnectedSocket:
    """Keep real socketpair stream semantics and skip TCP-specific options."""
    def __init__(self, sock):
        self.sock = sock

    def setsockopt(self, *_):
        pass

    def __getattr__(self, name):
        return getattr(self.sock, name)


class FakeReceiverTests(unittest.TestCase):
    def test_sender_uses_one_connection_for_info_stream_and_frame_reports(self):
        received = []
        client, peer = socket.socketpair()
        with client, peer:
            peer.settimeout(3)

            def fake_receiver():
                info = ep._INFO.pack(ep.EP_VERSION, 1920, 1080, 2, 0, 0)
                payload = ep.header(ep.EP_INFO, len(info)) + info
                peer.sendall(payload[:4])
                peer.sendall(payload[4:])
                reader = ep.Reader()
                while data := peer.recv(8192):
                    for kind, flags, body in reader.feed(data):
                        received.append((kind, flags, body))
                        if kind == ep.EP_VIDEO:
                            frame = ep._FRAME.pack(0, 0, 0, 3000, 0, 0, 0)
                            peer.sendall(ep.header(ep.EP_FRAME, len(frame)) + frame)
                peer.shutdown(socket.SHUT_WR)

            thread = threading.Thread(target=fake_receiver, daemon=True)
            thread.start()
            args = eyepiece_pc.parse_args(['--source', 'test', '--frames', '2',
                                          '--macos-helper', 'mock', '--opentrack-port', '0',
                                          '--require-eyepiece-info'])
            aud = b'\0\0\0\1\x09\xf0'
            encoder = Mock()
            encoder.stdout = io.BytesIO(aud + b'\0\0\0\1\x65\x88' + aud + b'\0\0\0\1\x41\x88')
            encoder.stderr = None
            encoder.wait.return_value = 0
            with patch.object(eyepiece_pc.socket, 'create_connection', return_value=ConnectedSocket(client)) as connect, \
                 patch.object(eyepiece_pc.subprocess, 'Popen', return_value=encoder), \
                 redirect_stdout(io.StringIO()):
                result = eyepiece_pc.session(args, None, 'test', 'VideoToolbox', 60)
            thread.join(timeout=4)
            self.assertFalse(thread.is_alive())
        connect.assert_called_once()
        self.assertEqual((result['sent'], result['shown']), (2, 2))
        self.assertEqual([kind for kind, _, _ in received], [ep.EP_STREAM, ep.EP_VIDEO, ep.EP_VIDEO])
        self.assertEqual(ep._STREAM.unpack(received[0][2]), (1920, 1080, ep.EP_CODEC_H264, 60, 0))

    def test_incompatible_or_missing_info_never_starts_encoder(self):
        for payload in (None, ep._INFO.pack(99, 1920, 1080, 2, 0, 0),
                        ep._INFO.pack(ep.EP_VERSION, 1920, 1080, 0, 0, 0)):
            client, peer = socket.socketpair()
            with self.subTest(payload=payload), client, peer:
                if payload:
                    peer.sendall(ep.header(ep.EP_INFO, len(payload)) + payload)
                peer.shutdown(socket.SHUT_WR)
                args = eyepiece_pc.parse_args(['--require-eyepiece-info'])
                with patch.object(eyepiece_pc.socket, 'create_connection', return_value=ConnectedSocket(client)), \
                     patch.object(eyepiece_pc.subprocess, 'Popen') as encoder:
                    with self.assertRaises(eyepiece_pc.StreamError):
                        eyepiece_pc.session(args, None, 'test', 'VideoToolbox', 60)
                encoder.assert_not_called()
                self.assertEqual(peer.recv(128), b'')


if __name__ == '__main__':
    unittest.main()
