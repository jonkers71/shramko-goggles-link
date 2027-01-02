"""Record the DJI Goggles 3 liveview on a Windows PC, over the OTG / RNDIS USB link.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

With the goggles set to *OTG Wired Connection to Computer*, they appear
as a RNDIS network adapter and stream their liveview as H.264 Annex-B over UDP
(the computer is 192.168.60.1, the goggles 192.168.60.2:9003). This tool subscribes
to that stream, reassembles it (see ``gui/recv/live_protocol.py``) and writes the video units
to a file as they complete -- a raw H.264 elementary stream that VLC and ffmpeg
play as-is, with no re-encode.

Before the first run, give the goggles' adapter the address the stream expects
(once, as Administrator; it touches only that adapter):

    powershell -ExecutionPolicy Bypass -File setup-usb.ps1

Then run this with the goggles plugged in:

    python recv.py

It records to a timestamped ``goggles-liveview-<date>.h264`` next to where you run
it and prints the live bitrate. Stop it with Ctrl+C. Use ``--help`` for the rest.

With ``--stream udp://127.0.0.1:5000`` the same units also go, copied as they are, to
the local network as MPEG-TS (``stream_sink.py``, through ffmpeg), so a player, OBS or
another device can watch while the file is written.

What goes to the goggles: two kinds of small UDP packets, the request for the stream
and the acknowledgement of each video unit. No DUML command, no adb, no file.

The session layer is a port of goggle-3-liveview's LiveProtocol.cs / UdpVideoReceiver.cs
(knpuma, MIT); the recording-by-copy idea is the one docs/goggles-to-device/PLAN.md asks
for.
"""
import argparse
import ipaddress
import os
import socket
import sys
import time
import threading
from datetime import datetime
from urllib.parse import urlsplit
from pathlib import Path

# One implementation: the protocol and the link helpers live in the program (gui/recv/), this script uses them.
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from gui.recv.h264 import RecordingHeader, pictures as _pictures  # noqa: E402
from gui.recv.live_protocol import LiveProtocol  # noqa: E402
from gui.recv import preflight, rawwriter, runlog  # noqa: E402  (the same async raw-file writer the window's receiver uses)
from gui.recv.source import (GOGGLES_HOST, GOGGLES_PORT, LOCAL_PORT, PC_ADDRESS,  # noqa: E402,F401
                             STALL_SECONDS, NOT_LISTENING as _NOT_LISTENING,
                             link_address as _link_address, open_socket as _open_socket)
from stream_sink import FORMAT_NAMES, FORMATS, StreamSink  # noqa: E402


class _Recorder:
    """The file being written (none with --no-record) and the count of what went into it.

    The file is written on one thread of its own (gui/recv/rawwriter.py, as in the window): a slow or stuck
    disk never stalls the receiving, the accepted bytes stay an exact prefix of the stream, and a store
    failure -- the backlog limit, a write/close error, the stop store limit -- makes the recording failed
    (self.failed names the first cause): the raw is kept as far as written, never called done.
    """

    def __init__(self, path):
        self.path = Path(path) if path else None
        self.bytes = self.units = self.pictures = 0
        self.protocol = None
        self.header = RecordingHeader()
        self.dropped = 0        # units that never arrived whole, left out of the file
        self.seconds = 0.0      # time during which video was arriving, stalls left out
        self.failed = ''        # the first store failure's cause ('' while the raw file is sound)
        self.said = False       # the failure was printed already (it is reported once)
        self._last = None
        self._writer = None
        if self.path is not None:
            job = rawwriter.FileJob(threading.Lock())
            if job.reserve():
                job.start(self._create, self._confirm)
                try:
                    self._writer = job.wait()
                except BaseException:
                    with job.lock:
                        job.cancel('interrupted')
                        if job.value is not None:
                            job.value.end()
                    raise
            if self._writer is None:
                raise OSError(job.error)

    def _create(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        writer = rawwriter.RawWriter.create(self.path, rawwriter.WAIT_LIMIT_S, time.monotonic)
        return writer, writer

    def _confirm(self, job):
        # Keep the slot and any blocking metadata check off the console thread.
        try:
            job.value.wait_done()
            job.value.check_file(self.path)
        except Exception as error:
            job.error = rawwriter.describe(error)

    def write(self, unit, now):
        """Accept one unit for the file; False when the recording has failed (accepted data stays queued to be
        written; the failure is in self.failed, reported once by the caller)."""
        if self.failed:
            return False
        try:
            problem = self._writer.offer(unit, now) if (self._writer is not None and unit) else ''
        except Exception as error:
            self.failed = 'writing the file failed: ' + rawwriter.describe(error)
            self._writer.end()
            return False
        self.bytes += len(unit)
        self.units += 1
        self.pictures += _pictures(unit)
        if self.path is not None:
            self.header.observe(unit)
        if self._last is not None and now - self._last < STALL_SECONDS:
            self.seconds += now - self._last
        self._last = now
        if problem:
            self.failed = self.failed or problem
            return False
        return True

    def check_store(self):
        """Poll even on socket timeout. A failed last batch may never see another picture."""
        if self._writer is not None and self._writer.cause:
            self.failed = self.failed or self._writer.cause
        if self.failed and not self.said:
            self.said = True
            print('\nRecording failed: %s' % self.failed)

    def rate(self):
        """Pictures a second, or None when the recording is too short to tell."""
        if self.pictures < 2 or self.seconds < 1:
            return None
        return (self.pictures - 1) / self.seconds

    def close(self):
        """Close the file, within the one stop limit (WAIT_LIMIT_S from here, counted once): later than that,
        or on a write/close error, the recording is failed and the raw kept as far as written. Never unlink a path after close."""
        if self._writer is None:
            return
        deadline = time.monotonic() + rawwriter.WAIT_LIMIT_S
        if self.protocol is not None:
            self.dropped += self.protocol.abandon_unfinished()
        self._writer.end()
        ok, cause = self._writer.wait_done(deadline)
        owner = self._writer.owner
        checked = owner.done.wait(max(0, deadline - time.monotonic()))
        if ok and not checked:
            ok = None
        elif ok and owner.error:
            ok, cause = False, 'raw file identity unconfirmed'
        # If the last write failed and close is still stuck, keep the write fault.
        if ok is None and self._writer.cause:
            ok, cause = False, self._writer.cause
        if ok is None and not self.failed:
            self.failed = ('the disk did not store and close the file within the %g s limit after the stop'
                           % rawwriter.WAIT_LIMIT_S)
            print('\nRecording failed: %s' % self.failed)
            self.said = True
        elif not ok and not self.failed:
            self.failed = cause
            print('\nCould not finish the file: %s' % cause)
            self.said = True
        if self.failed:
            if checked and not owner.error:
                print('Raw file: %s' % self.path)
            else:
                print('File identity unconfirmed. Check %s' % self.path.parent)
        self._writer = None


def _print_checklist():
    print('Check that the goggles are on "OTG Wired Connection to Computer" (Settings > About;')
    print('change it with the cable out), that "Share Liveview to Mobile Device via Wi-Fi" is on,')
    print('that the cable is plugged in, and that setup-usb.ps1 has been run once as')
    print('Administrator (this PC needs %s on the goggles\' adapter).' % PC_ADDRESS)


def _deliver(unit, now, recorder, streams):
    """Give one video unit to the file recorder and to every network stream.

    A recording whose store failed is reported once and ends (the receiving goes on, its accepted bytes are
    kept as far as the disk took them); a stream that stops is taken out of `streams` with one line.
    """
    recorder.write(unit, now)
    recorder.check_store()
    for sink in list(streams):
        try:
            sink.write(unit, now)
        except OSError as error:
            streams.remove(sink)
            print('\nThe stream to %s stopped (%s); the rest goes on without it.'
                  % (sink.url, error))


def _receive(sock, recorder, duration, timeout, streams=()):
    """Ask for the stream and record it until `duration`, an error or Ctrl+C.

    Every unit goes to the recorder and to each sink in `streams` (see _deliver).
    Returns the exit code. A stream that stops is asked for again with a new session,
    the way starting the tool again would.
    """
    streams = list(streams)
    had_streams = bool(streams)
    protocol = recorder.protocol = LiveProtocol()
    started = last_stats = time.monotonic()
    last_handshake = last_unit = None
    last_bytes = 0
    confirmed = False
    while True:
        recorder.check_store()
        now = time.monotonic()
        if duration is not None and now - started >= duration:
            return 0
        if not recorder.bytes and now - started >= timeout:
            print('\nNo liveview after %d s.' % timeout)
            _print_checklist()
            return 1
        if last_unit is not None and now - last_unit >= STALL_SECONDS:
            print('\nThe picture stopped; asking the goggles for it again ...')
            recorder.dropped += protocol.abandon_unfinished()
            protocol = recorder.protocol = LiveProtocol()
            last_handshake = last_unit = None
        if last_unit is None and (last_handshake is None or now - last_handshake >= 1.0):
            try:
                sock.send(protocol.create_handshake())
            except _NOT_LISTENING:
                pass
            except OSError as error:
                print('\nCould not reach the goggles (%s).' % error)
                _print_checklist()
                return 1
            last_handshake = now
        if recorder.units and now - last_stats >= 1.0:
            rate = (recorder.bytes - last_bytes) * 8 / (now - last_stats) / 1e6
            sys.stdout.write('\r  %5.1f Mbit/s | %6.1f MB | %5d pictures | %3d s   '
                             % (rate, recorder.bytes / 1e6, recorder.pictures,
                                int(now - started)))
            sys.stdout.flush()
            last_stats, last_bytes = now, recorder.bytes
        try:
            data = sock.recv(65536)
        except (socket.timeout, *_NOT_LISTENING):
            continue
        except OSError as error:
            print('\nThe link to the goggles ended (%s).' % error)
            return 1
        dropped = protocol.dropped_units
        result = protocol.accept(data)
        recorder.dropped += protocol.dropped_units - dropped
        if result.confirmed and not confirmed:
            confirmed = True
            print('LiveView session confirmed by the goggles.')
        if result.acknowledgement is not None:
            try:
                sock.send(result.acknowledgement)
            except OSError:
                pass
        if result.video is not None:
            last_unit = time.monotonic()
            _deliver(result.video, last_unit, recorder, streams)
            if had_streams and not streams and recorder.path is None:
                print('Nothing is recorded or streamed any more; stopping.')
                return 1


def _close_streams(streams):
    for sink in streams:
        try:
            sink.close()
        except Exception as error:
            try:
                print('Could not close stream: ' + rawwriter.describe(error), file=sys.stderr)
            except (OSError, ValueError):
                pass


def _destination_ready(path):
    if path:
        try:
            preflight.raw(path)
        except Exception as error:
            print('Could not create the file: ' + rawwriter.describe(error))
            return False
    return True


def record_live(host, port, local_port, record_path, duration, timeout, streams=()):
    """Subscribe to the goggles and write the liveview to `record_path`.

    `streams` are sinks that get every unit as well (stream_sink.StreamSink); they are
    closed here, whatever happens. Returns the process exit code. Prints what it is
    doing so a person can follow it without a debugger; the live line is rewritten in
    place with a carriage return.
    """
    sock = recorder = None
    code = 1
    try:
        if not _destination_ready(record_path):
            return 1
        address = _link_address(host, port)
        if address is None:
            print("This PC is not on the goggles' network (%s), so nothing was sent." % host)
            _print_checklist()
            return 1
        try:
            sock = _open_socket(address, host, port, local_port)
        except OSError as error:
            print('Could not open UDP port %d on %s: %s' % (local_port, address, error))
            print('Close any other viewer or second copy of this tool, or try --local-port.')
            return 1
        try:
            recorder = _Recorder(record_path)
        except Exception as error:
            print('Could not create the file: ' + rawwriter.describe(error))
            return 1
        if recorder.path is not None:
            print('Recording the liveview to %s' % recorder.path)
        elif not streams:
            print('Recording is off (--no-record); showing the live bitrate only.')
        for sink in streams:
            print('Streaming the liveview to %s (%s, copied, not re-encoded)'
                  % (sink.url, FORMAT_NAMES.get(sink.format, sink.format)))
        print('Listening on this PC port %d, waiting for the goggles at %s:%d ...'
              % (local_port, host, port))
        try:
            code = _receive(sock, recorder, duration, timeout, streams)
        except KeyboardInterrupt:
            print('\nStopped.')
            code = 0
    finally:
        try:
            if recorder is not None:
                recorder.close()
        finally:
            try:
                if sock is not None:
                    sock.close()
            finally:
                _close_streams(streams)
    print()

    if recorder.failed:
        # a failed recording never ends as a success: no 'Recorded', exit non-zero (the failure line above
        # names the first cause; the raw file is kept as far as it was written)
        return 1
    if not recorder.units or (recorder.path is not None and not recorder.bytes):
        print('No picture arrived, so nothing was recorded.')
        if recorder.path is not None:
            print('Check the empty recording path: %s' % recorder.path)
        return 1
    if recorder.path is not None and not recorder.pictures:
        print('No picture starts detected. Raw data kept at %s' % recorder.path)
        if not (code or recorder.dropped):
            return 1
    elif recorder.path is not None and not recorder.header.usable:
        print('No usable video header detected before the first picture. Raw data kept at %s' % recorder.path)
        if not (code or recorder.dropped):
            return 1
    if recorder.path is not None and (code or recorder.dropped):
        code = 1  # A normal receive-loop exit can still leave an incomplete recording.
        print('Raw capture incomplete: %d incomplete %s, exit %d. Check %s'
              % (recorder.dropped, 'unit' if recorder.dropped == 1 else 'units', code, recorder.path))
        return code
    rate = recorder.rate()
    print('%s %.1f MB: %d pictures%s, %d incomplete units left out.'
          % ('Received' if recorder.path is None else 'Raw recorded', recorder.bytes / 1e6,
             recorder.pictures, '' if rate is None else ' (about %.1f a second)' % rate,
             recorder.dropped))
    for sink in streams:
        print('Streamed %d units to %s%s.'
              % (sink.units, sink.url, '' if not sink.dropped else
                 ', %d left out because ffmpeg was behind' % sink.dropped))
    if recorder.path is not None:
        print('Raw H.264 file: %s. Playback was not checked.' % recorder.path)
        if rate is None:
            print('No known recording frame rate. Confirm the rate before making an MP4.')
        else:
            print('To copy to MP4 using the measured nominal recording rate (raw H.264 stores no times):')
            print('    ffmpeg -r %.2f -i "%s" -c copy "%s"'
                  % (rate, recorder.path, recorder.path.with_suffix('.mp4')))
    return code


def _on_goggles_link(url, host):
    """True when the stream URL names an address on the goggles' own /24 (the USB link).

    The stream is for a player, OBS or another device; the goggles only ever get the
    request and the acknowledgements. Only a written IP address is checked: a name is
    not looked up here.
    """
    try:
        target = ipaddress.ip_address(urlsplit(url).hostname or '')
        link = ipaddress.ip_network('%s/24' % host, strict=False)
    except ValueError:
        return False
    if getattr(target, 'ipv4_mapped', None) is not None:
        target = target.ipv4_mapped
    return target in link


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Record the DJI Goggles 3 liveview on this PC (OTG / RNDIS USB link).')
    parser.add_argument('--record', metavar='PATH', default=None,
                        help='where to write the raw H.264 stream, a new file '
                             '(default: goggles-liveview-<timestamp>.h264 here)')
    parser.add_argument('--no-record', action='store_true',
                        help='receive and show the bitrate but write no file')
    parser.add_argument('--stream', metavar='URL', default=None,
                        help='also send the picture, copied as it is, to this URL through '
                             'ffmpeg, for example udp://127.0.0.1:5000 (watch it with '
                             'ffplay or VLC); works with or without a file')
    parser.add_argument('--stream-format', choices=FORMATS, default=FORMATS[0],
                        help='the stream\'s container (default: %s)' % FORMATS[0])
    parser.add_argument('--duration', type=float, metavar='SECONDS', default=None,
                        help='stop after this many seconds (default: until Ctrl+C)')
    parser.add_argument('--timeout', type=float, default=30.0, metavar='SECONDS',
                        help='give up if no liveview arrives (default: 30)')
    parser.add_argument('--host', default=GOGGLES_HOST,
                        help='goggles address (default: %s)' % GOGGLES_HOST)
    parser.add_argument('--port', type=int, default=GOGGLES_PORT,
                        help='goggles port (default: %d)' % GOGGLES_PORT)
    parser.add_argument('--local-port', type=int, default=LOCAL_PORT,
                        help='this PC\'s port to listen on (default: %d)' % LOCAL_PORT)
    args = parser.parse_args(argv)
    return runlog.logged('console', print, _start, args)


def _start(args):
    if args.no_record:
        record_path = None
    elif args.record:
        record_path = args.record
    else:
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        record_path = 'goggles-liveview-%s.h264' % stamp
    streams = []
    if args.stream and _on_goggles_link(args.stream, args.host):
        print('The stream address in %s is on the goggles\' own network (%s); the stream '
              'is for a player or another device, never for the goggles. Nothing was sent.'
              % (args.stream, args.host))
        return 1
    if args.stream:
        if not _destination_ready(record_path):
            return 1
        try:            # before anything is sent to the goggles
            streams.append(StreamSink(args.stream, args.stream_format))
        except (OSError, ValueError) as error:
            print('Could not start the stream: %s' % error)
            return 1
    return record_live(args.host, args.port, args.local_port, record_path,
                       args.duration, args.timeout, streams)


if __name__ == '__main__':
    sys.exit(main())
