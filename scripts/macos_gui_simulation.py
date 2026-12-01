"""A socket-pair Eyepiece peer for the sender-only macOS GUI."""
from contextlib import closing
from pathlib import Path
import signal
import socket
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'eyepiece-pc'))
import ep_protocol as ep
import eyepiece_pc as sender


def receive(sock):
    with sock:
        try:
            info = ep._INFO.pack(ep.EP_VERSION, 1920, 1080, 2, 0, 0)
            sock.sendall(ep.header(ep.EP_INFO, len(info)) + info)
            parser = ep.Reader()
            while chunk := sock.recv(65536):
                for kind, _, _ in parser.feed(chunk):
                    if kind == ep.EP_VIDEO:
                        frame = ep._FRAME.pack(0, 0, 0, 0, 0, 0, 0)
                        sock.sendall(ep.header(ep.EP_FRAME, len(frame)) + frame)
        except OSError:
            return


def main():
    args = sender.parse_args()
    signal.signal(signal.SIGTERM, sender.interrupt_session)
    args.on_picture = lambda capture, encoder, fps, stats: print(
        f"Simulated receiver acknowledged {stats['shown']} frames ({capture}, {encoder}, {fps} fps)")
    client, peer = socket.socketpair()
    worker = threading.Thread(target=receive, args=(peer,), daemon=True)
    worker.start()
    with closing(client):
        result = sender.session(args, None, sender.native_capture_name(args), 'VideoToolbox', args.fps,
                                connected_socket=client)
    worker.join(timeout=2)
    sender.event('sender_complete', sent=result['sent'], frame_reports=result['shown'])
    print(f"Simulation complete: sent {result['sent']} frames, simulated FRAME reports {result['shown']}")
    return int(worker.is_alive() or result['reason'] != 'ended' or (args.frames and result['sent'] != args.frames))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except sender.StreamError as error:
        sys.exit(str(error))
