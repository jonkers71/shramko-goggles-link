"""eyepiece-pc: stream the Windows desktop into DJI Goggles 3 (Eyepiece receiver).

Screen capture -> H.264 1080p -> Annex-B access units -> Eyepiece protocol over TCP
(adb-forwarded to the goggles). Head pose coming back is forwarded to opentrack (UDP 4242).

It works on any PC, not only on the one it was written on:
  - the encoder is picked by trying them for real: NVIDIA (h264_nvenc), AMD (h264_amf),
    Intel (h264_qsv), then software x264 which needs no particular graphics card;
  - the screen grabber is picked the same way: Desktop Duplication (ddagrab), then GDI;
  - a choice only counts once the goggles report frames on their display; if they do not,
    the next encoder is tried;
  - when the capture stops (resolution change, a game taking the screen, the lock screen)
    the stream is started again instead of ending.

Usage:
    python eyepiece_pc.py                      # desktop -> 127.0.0.1:42420
    python eyepiece_pc.py --source test        # synthetic moving pattern
    python eyepiece_pc.py --encoder libx264 --capture gdigrab

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import argparse
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'orchestrator'))
import ep_protocol as ep  # noqa: E402
from annexb import AccessUnitSplitter, is_idr  # noqa: E402
from _paths import bundled_exe  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
ENCODERS = ['h264_nvenc', 'h264_amf', 'h264_qsv', 'libx264']
ENCODER_NAMES = {'h264_nvenc': 'NVIDIA', 'h264_amf': 'AMD', 'h264_qsv': 'Intel', 'libx264': 'processor (x264)'}
CAPTURES = ['ddagrab', 'gdigrab']
SOFTWARE_FPS = 60          # x264 on the processor: 60 frames per second is what most PCs keep up with
FFMPEG_CANDIDATES = [
    bundled_exe('ffmpeg.exe'),        # frozen build: ffmpeg.exe next to the app; None in dev
    os.environ.get('SHRAMKO_FFMPEG', ''),
    r'C:\Program Files\Shutter Encoder\Library\ffmpeg.exe',
    r'C:\ffmpeg\bin\ffmpeg.exe',
]
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class StreamError(RuntimeError):
    """The stream could not be started with any encoder / grabber."""


class GogglesLost(RuntimeError):
    """The connection to the goggles ended (unplugged, switched off)."""


def find_ffmpeg(explicit=None):
    for c in [explicit] + FFMPEG_CANDIDATES:
        if c and Path(c).is_file() and Path(c).stat().st_size > 0:
            return str(Path(c))
    w = shutil.which('ffmpeg')
    if w and Path(w).stat().st_size > 0:
        return w
    raise SystemExit('ffmpeg not found; set SHRAMKO_FFMPEG')


def _encoder_args(encoder, fps, mbit, keyframe_s):
    """Encoder settings the goggles' hardware decoder accepts.

    1 reference frame, no B-frames, real IDRs on a fixed period (the receiver waits for an IDR
    before decoding), an access unit delimiter before each picture, constant bitrate, low latency.
    """
    bitrate = mbit * 1_000_000
    vbv = max(bitrate * 2 // fps, 200_000)
    period = fps * keyframe_s
    rate = ['-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(vbv)]
    gop = ['-g', str(period), '-force_key_frames', 'expr:not(mod(n,%d))' % period]
    if encoder == 'h264_nvenc':
        return (['-c:v', 'h264_nvenc', '-preset', 'p1', '-tune', 'ull', '-rc', 'cbr', '-zerolatency', '1',
                 '-delay', '0', '-profile:v', 'high', '-level:v', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced-idr', '1', '-aud', '1'] + gop)
    if encoder == 'h264_amf':
        return (['-c:v', 'h264_amf', '-usage', 'ultralowlatency', '-quality', 'speed', '-rc', 'cbr',
                 '-latency', '1', '-profile:v', 'high', '-level', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced_idr', '1', '-aud', '1', '-header_spacing', str(period)] + gop)
    if encoder == 'h264_qsv':
        return (['-c:v', 'h264_qsv', '-preset', 'veryfast', '-async_depth', '1', '-look_ahead', '0',
                 '-low_delay_brc', '1', '-profile:v', 'high'] + rate +
                ['-bf', '0', '-refs', '1', '-forced_idr', '1', '-aud', '1', '-idr_interval', '0'] + gop)
    if encoder == 'libx264':
        x264 = ('aud=1:keyint=%d:min-keyint=%d:scenecut=0:ref=1:bframes=0:nal-hrd=cbr:force-cfr=1:'
                'repeat-headers=1' % (period, period))
        return (['-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-pix_fmt', 'yuv420p',
                 '-profile:v', 'high', '-level:v', '5.1'] + rate + ['-x264-params', x264] + gop)
    raise ValueError('unknown encoder %r' % encoder)


def encoder_command(ffmpeg, source, fps, mbit, display, keyframe_s, frames=0,
                    encoder='h264_nvenc', capture='ddagrab', out='pipe:1'):
    """Full ffmpeg command: grab the screen, fit it into 1920x1080, encode, write raw H.264."""
    fit = ('scale=%d:%d:force_original_aspect_ratio=decrease:flags=fast_bilinear,'
           'pad=%d:%d:(ow-iw)/2:(oh-ih)/2,format=nv12' % (WIDTH, HEIGHT, WIDTH, HEIGHT))
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error']
    if source == 'test':
        cmd += ['-re', '-f', 'lavfi', '-i', 'testsrc2=size=%dx%d:rate=%d' % (WIDTH, HEIGHT, fps),
                '-vf', 'format=nv12']
    elif capture == 'gdigrab':
        cmd += ['-f', 'gdigrab', '-framerate', str(fps), '-draw_mouse', '1', '-i', 'desktop', '-vf', fit]
    else:
        cmd += ['-f', 'lavfi', '-i', 'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1' % (display, fps),
                '-vf', 'hwdownload,format=bgra,' + fit]
    cmd += ['-r', str(fps), '-fps_mode', 'cfr', '-an'] + _encoder_args(encoder, fps, mbit, keyframe_s)
    cmd += ['-flush_packets', '1']
    if frames:
        cmd += ['-frames:v', str(frames)]
    if out == 'null':
        return cmd + ['-f', 'null', '-']
    return cmd + ['-f', 'h264', out]


def probe(ffmpeg, source, capture, encoder, fps, display):
    """Encode a few real frames with this grabber + encoder. Returns (ok, last error lines)."""
    cmd = encoder_command(ffmpeg, source, fps, 20, display, 1, frames=6, encoder=encoder, capture=capture,
                          out='null')
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, 'no frames within 25 s'
    except OSError as e:
        return False, str(e)
    err = (r.stderr or b'').decode('utf-8', 'replace').strip()
    return r.returncode == 0, ' | '.join(err.splitlines()[-3:])


def working_pipelines(ffmpeg, source, display, want_encoder=None, want_capture=None, log=print):
    """Yield (capture, encoder) pairs that really produce frames on this PC, best first."""
    encoders = [want_encoder] if want_encoder else ENCODERS
    captures = [want_capture] if want_capture else CAPTURES
    if source == 'test':
        captures = ['test']
    found = False
    for capture in captures:
        for encoder in encoders:
            fps = SOFTWARE_FPS if encoder == 'libx264' else 100
            ok, err = probe(ffmpeg, source, capture, encoder, fps, display)
            log('  try %-8s + %-10s: %s' % (capture, encoder, 'ok' if ok else 'no (%s)' % (err[:160] or 'failed')))
            if ok:
                found = True
                yield capture, encoder
        if found and not want_capture:
            return          # the first grabber that works is enough; the second is only a fallback


class OpentrackForwarder:
    """Send yaw/pitch/roll to opentrack's 'UDP over network' input (6 doubles)."""

    def __init__(self, port):
        self.addr = ('127.0.0.1', port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if port else None

    def send(self, pose):
        if self.sock:
            pkt = struct.pack('<6d', 0.0, 0.0, 0.0, pose['yaw'], pose['pitch'], pose['roll'])
            self.sock.sendto(pkt, self.addr)


def reader_loop(sock, stats, opentrack, stop, on_log):
    rd = ep.Reader()
    sock.settimeout(0.5)
    while not stop.is_set():
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            break
        if not data:
            break
        for mtype, _flags, payload in rd.feed(data):
            if mtype == ep.EP_POSE:
                pose = ep.parse_pose(payload)
                stats['pose'] = pose
                opentrack.send(pose)
            elif mtype == ep.EP_FRAME:
                fr = ep.parse_frame(payload)
                stats['shown'] += 1
                stats['dropped'] = fr['dropped']
                stats['decode_us'] = fr['decode_us']
            elif mtype == ep.EP_INFO:
                stats['info'] = ep.parse_info(payload)
            elif mtype == ep.EP_LOG:
                line = payload.decode('utf-8', 'replace').rstrip()
                stats['goggles_log'].append(line)
                del stats['goggles_log'][:-200]
                if on_log:
                    on_log(line)
    stats['lost'] = True
    stop.set()


def event(kind, **fields):
    print(json.dumps(dict(event=kind, **fields)), flush=True)


def require_video_receiver(sock, structured=False):
    """Read the waiting receiver's initial INFO on this same connection."""
    deadline = time.monotonic() + 3
    reader = ep.Reader()
    try:
        while time.monotonic() < deadline:
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            chunk = sock.recv(256)
            if not chunk:
                break
            for kind, _, payload in reader.feed(chunk):
                if kind != ep.EP_INFO:
                    continue
                info = ep.parse_info(payload)
                if info['version'] != ep.EP_VERSION or info['decoder'] not in (1, 2):
                    raise StreamError('Eyepiece INFO reports an incompatible protocol or inactive video decoder')
                if structured:
                    event('receiver', **info)
                print('Eyepiece INFO: protocol %d, decoder %d' % (info['version'], info['decoder']))
                return
    except (OSError, ValueError, struct.error) as error:
        raise StreamError('could not read compatible Eyepiece INFO: %s' % error) from error
    finally:
        sock.settimeout(None)
    raise StreamError('no compatible Eyepiece INFO from an already-running receiver')


class SendRates:
    """Annex-B payload accepted by sendall, sampled on a monotonic clock."""
    def __init__(self, started):
        self.started = self.since = started
        self.total = self.window = self.frames = self.window_frames = 0
        self.window_keys = 0
        self.longest_send = 0.0
        self.peak = None

    def add(self, size, key, send_seconds):
        self.total += size
        self.window += size
        self.frames += 1
        self.window_frames += 1
        self.window_keys += int(key)
        self.longest_send = max(self.longest_send, send_seconds)

    def sample(self, now):
        seconds = now - self.since
        if seconds < 1:
            return None
        rate = self.window * 8 / seconds / 1e6
        self.peak = rate if self.peak is None else max(self.peak, rate)
        values = dict(bitrate_mbps=rate, sample_seconds=seconds, sample_bytes=self.window,
                      send_fps=self.window_frames / seconds, peak_mbps=self.peak,
                      average_mbps=self.total * 8 / (now - self.started) / 1e6,
                      sample_idrs=self.window_keys, max_send_ms=self.longest_send * 1000)
        self.since = now
        self.window = self.window_frames = self.window_keys = 0
        self.longest_send = 0.0
        return values

    def average(self, seconds):
        elapsed = max(0.001, seconds)
        return dict(average_mbps=self.total * 8 / elapsed / 1e6,
                    send_fps=self.frames / elapsed, peak_mbps=self.peak, payload_bytes=self.total)


def session(args, ffmpeg, capture, encoder, fps, *, connected_socket=None):
    """One connection to the goggles with one grabber + encoder.

    Returns a dict: reason ('lost' = goggles gone, 'ended' = ffmpeg stopped, 'blind' = the
    goggles never displayed a frame), shown, sent, seconds, err.
    """
    native = encoder == 'VideoToolbox'
    if native:
        cmd = [args.macos_helper, args.source, str(fps), str(args.frames), str(args.display),
               str(args.mbit), str(args.keyframe_seconds)]
        if getattr(args, 'macos_window', None):
            cmd.append(args.macos_window)
    else:
        cmd = encoder_command(ffmpeg, args.source, fps, args.mbit, args.display, args.keyframe_seconds,
                              frames=args.frames, encoder=encoder, capture=capture)
    try:
        sock = connected_socket or socket.create_connection((args.host, args.port), timeout=10)
    except OSError as e:
        raise GogglesLost('cannot reach the receiver in the goggles (%s)' % e)
    if connected_socket is None:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(None)
    stats = dict(sent=0, keys=0, bytes=0, shown=0, dropped=0, decode_us=0, pose=None, info=None,
                 goggles_log=[], lost=False)
    stop = threading.Event()
    result = dict(reason='ended', shown=0, sent=0, seconds=0.0, err='')
    proc = None
    reader = None
    rates = None
    encoder_finished = False
    structured = getattr(args, 'telemetry_json', False)
    try:
        if getattr(args, 'require_eyepiece_info', False):
            require_video_receiver(sock, structured)
        sock.sendall(ep.stream_msg(WIDTH, HEIGHT, fps))
        if args.headtrack:
            sock.sendall(ep.ctrl_msg(ep.EP_OP_HEADTRACK, 1))
        opentrack = OpentrackForwarder(args.opentrack_port)
        reader = threading.Thread(
            target=reader_loop, args=(sock, stats, opentrack, stop, args.on_goggles_log), daemon=True,
        )
        reader.start()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=None if native else subprocess.PIPE, bufsize=0,
                                creationflags=NO_WINDOW)
        splitter = AccessUnitSplitter()
        t0 = time.monotonic()
        last = t0
        if structured:
            rates = SendRates(t0)
        confirmed = False
        while not stop.is_set():
            chunk = proc.stdout.read(1 << 16)
            if chunk:
                units = splitter.feed(chunk)
            else:
                returncode = proc.wait()
                if native and returncode:
                    raise StreamError('macOS encoder exited with status %d' % returncode)
                encoder_finished = returncode == 0
                units = splitter.flush() if encoder_finished else []
            for au in units:
                key = is_idr(au)
                send_start = time.monotonic()
                sock.sendall(ep.video_msg(au, int(send_start * 1e6), key))
                if rates is not None:
                    rates.add(len(au), key, time.monotonic() - send_start)
                stats['sent'] += 1
                stats['keys'] += key
                stats['bytes'] += len(au)
            if not chunk:
                break
            now = time.monotonic()
            if not confirmed and stats['shown'] >= 30:
                confirmed = True
                args.on_picture(capture, encoder, fps, stats)
            if not confirmed and now - t0 > args.blind_seconds and stats['sent'] > fps * 3:
                result['reason'] = 'blind'
                break
            if rates is not None:
                if sample := rates.sample(now):
                    event('transport', elapsed_seconds=now - t0, sent=stats['sent'], frame_reports=stats['shown'],
                          dropped=stats['dropped'] if stats['shown'] else None,
                          decode_us=stats['decode_us'] if stats['shown'] else None,
                          **sample)
            elif now - last >= 3:
                dt = now - last
                args.on_stats("send %5.1f fps avg | %5.1f Mbit/s | keys %d | shown %d dropped %d decode %dus"
                              % (stats['sent'] / max(now - t0, 1e-6), stats['bytes'] * 8 / dt / 1e6, stats['keys'],
                                 stats['shown'], stats['dropped'], stats['decode_us']))
                stats['bytes'] = 0
                last = now
    except OSError as e:
        stats['lost'] = True
        result['err'] = str(e)
    finally:
        result['seconds'] = time.monotonic() - (locals().get('t0') or time.monotonic())
        if proc is not None:
            proc.kill()
            try:
                if proc.stderr is not None:
                    result['err'] = (result['err'] + ' ' +
                                     proc.stderr.read().decode('utf-8', 'replace').strip()[-800:]).strip()
            except OSError:
                pass
            finally:
                proc.wait()
                proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
        if native and (args.frames or getattr(args, 'single_session', False)) and reader is not None:
            # Let the receiver see EOF while the reader collects final FRAME messages.
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            reader.join(timeout=1)
        stop.set()
        try:
            sock.close()
        except OSError:
            pass
        if rates is not None:
            rates.sample(rates.started + result['seconds'])
            event('session_average', elapsed_seconds=result['seconds'], sent=stats['sent'], frame_reports=stats['shown'],
                  dropped=stats['dropped'] if stats['shown'] else None, **rates.average(result['seconds']))
    result['shown'], result['sent'] = stats['shown'], stats['sent']
    result['goggles_log'] = stats['goggles_log'][-12:]
    if stats['lost'] and not (encoder_finished and getattr(args, 'single_session', False)) and result['reason'] != 'blind':
        result['reason'] = 'lost'
    return result


def native_capture_name(args):
    if args.source == 'test':
        return 'test pattern'
    if getattr(args, 'macos_window', None) or os.environ.get('SHRAMKO_CAPTURE_WINDOW_ID'):
        return 'ScreenCaptureKit window'
    return 'ScreenCaptureKit display'


def run(args, log=print):
    """Keep the picture in the goggles: pick a working pipeline, restart it when capture stops."""
    if getattr(args, 'macos_helper', None):
        if sys.platform != 'darwin':
            raise StreamError('--macos-helper requires macOS')
        if args.capture or args.encoder:
            raise StreamError('--macos-helper cannot be combined with --capture or --encoder')
        helper = Path(args.macos_helper).expanduser().resolve()
        if not helper.is_file() or not os.access(helper, os.X_OK):
            raise StreamError('macOS encoder is missing or not executable: %s' % helper)
        args.macos_helper = str(helper)
        ffmpeg = None
        pipelines = [(native_capture_name(args), 'VideoToolbox')]
    else:
        if getattr(args, 'macos_window', None):
            raise StreamError('--macos-window requires --macos-helper')
        ffmpeg = find_ffmpeg(args.ffmpeg)
        log('Choosing how to grab and encode the screen on this PC...')
        pipelines = working_pipelines(ffmpeg, args.source, args.display, args.encoder, args.capture, log=log)
    total = dict(sent=0, shown=0, sessions=0)
    tried = []
    for capture, encoder in pipelines:
        fps = args.fps or (SOFTWARE_FPS if encoder in ('libx264', 'VideoToolbox') else 100)
        tried.append('%s+%s' % (capture, encoder))
        log('Streaming with %s (%s), %d frames per second.' % (ENCODER_NAMES.get(encoder, encoder), capture, fps))
        quick_fails = 0
        while True:
            r = session(args, ffmpeg, capture, encoder, fps)
            total['sent'] += r['sent']
            total['shown'] += r['shown']
            total['sessions'] += 1
            if getattr(args, 'single_session', False):
                if r['reason'] != 'ended':
                    raise StreamError('Eyepiece session ended early (%s)' % r['reason'])
                return total
            if args.frames:
                return total
            if r['reason'] == 'lost':
                raise GogglesLost('the goggles stopped answering (%s)' % (r['err'][:200] or 'connection closed'))
            if r['reason'] == 'blind':
                log('The goggles received %d frames but showed none with this encoder - trying the next one.'
                    % r['sent'])
                for line in r['goggles_log'][-4:]:
                    log('  [goggles] ' + line)
                break
            # ffmpeg stopped by itself
            if r['shown'] >= 30:
                quick_fails = 0
                log('Screen capture stopped (%s). Starting it again...'
                    % ((r['err'].splitlines() or ['no message'])[-1][:160]))
            else:
                quick_fails += 1
                log('Capture ended after %d frames (%s).' % (r['sent'], r['err'][-300:] or 'no message'))
                if quick_fails >= 3:
                    break
            time.sleep(1.0)
    raise StreamError('could not get a picture into the goggles with any encoder (tried: %s)'
                      % (', '.join(tried) or 'none worked on this PC'))


def utf8_line_output():
    """Print any text (the goggles' log has arrows and such) and flush each line."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        except Exception:  # noqa: BLE001 - not a TextIOWrapper (embedded console, a tee, etc.)
            pass


def parse_args(argv=None):
    p = argparse.ArgumentParser(description='Stream the PC screen into DJI Goggles 3 (Eyepiece).')
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=ep.EP_PORT)
    p.add_argument('--source', choices=('desktop', 'test'), default='desktop')
    p.add_argument('--display', type=int, default=0, help='monitor index for ddagrab')
    p.add_argument('--fps', type=int, default=0, choices=(0, 60, 75, 90, 100, 120),
                   help='0 = automatic (100 on a graphics card encoder, 60 on the processor)')
    p.add_argument('--mbit', type=int, default=40)
    p.add_argument('--keyframe-seconds', type=int, default=1)
    p.add_argument('--frames', type=int, default=0, help='stop after N frames (testing)')
    p.add_argument('--headtrack', action='store_true', help='ask goggles for head pose')
    p.add_argument('--opentrack-port', type=int, default=4242, help='0 disables')
    p.add_argument('--encoder', choices=ENCODERS, default=os.environ.get('SHRAMKO_ENCODER') or None,
                   help='force one encoder instead of trying them in order')
    p.add_argument('--capture', choices=CAPTURES, default=os.environ.get('SHRAMKO_CAPTURE') or None,
                   help='force one screen grabber')
    p.add_argument('--blind-seconds', type=float, default=10.0,
                   help='give up on an encoder when the goggles show nothing for this long')
    p.add_argument('--ffmpeg')
    p.add_argument('--macos-helper', help='path to the native macOS capture and encode executable')
    p.add_argument('--macos-window', help='capture the largest window matching this app or title')
    p.add_argument('--require-eyepiece-info', action='store_true',
                   help='require compatible video INFO before sending STREAM')
    p.add_argument('--single-session', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--telemetry-json', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--quiet', action='store_true')
    args = p.parse_args(argv)
    args.on_stats = print
    args.on_goggles_log = None if args.quiet else (lambda line: print('[goggles]', line))
    args.on_picture = lambda capture, encoder, fps, stats: print(
        'PICTURE IN GOGGLES: %d frames displayed (%s + %s, %d fps)' % (stats['shown'], capture, encoder, fps))
    return args


def main(argv=None):
    utf8_line_output()
    args = parse_args(argv)
    if args.single_session:
        signal.signal(signal.SIGTERM, interrupt_session)
    total = run(args)
    if args.telemetry_json:
        event('sender_complete', sent=total['sent'], frame_reports=total['shown'])
    print('done: sent %d frames, goggles displayed %d' % (total['sent'], total['shown']))


def interrupt_session(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
