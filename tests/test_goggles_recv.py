"""The goggles' LiveView UDP session (tools/goggles-recv/live_protocol.py).

These mirror goggle-3-liveview's ProtocolTests.cs (knpuma, MIT) packet for packet:
the same fixed session, the same hand-built datagrams, the same expectations. They
prove the port reassembles the stream exactly the way the reference does, with no
goggles and no network -- the handshake byte string is the one the reference's own
test pins against its macOS receiver.
"""
import struct

import pytest

from live_protocol import LiveProtocol

SESSION = 0xdd3a


def packet(part=0, count=1, sequence=0x1000, payload=None):
    """One video datagram, laid out the way the goggles lay theirs out."""
    if payload is None:
        payload = bytes([0, 0, 0, 1, 0x65])
    out = bytearray(bytes(20) + payload)
    n = len(out)
    struct.pack_into('<H', out, 0, n | 0x8000)
    struct.pack_into('<H', out, 2, SESSION)
    struct.pack_into('<H', out, 4, sequence)
    out[6] = 2
    out[7] = LiveProtocol.header_xor(out)
    out[17] = count | ((part & 1) << 7)
    out[18] = (part >> 1) & 0xFF
    out[19] = (part >> 9) & 0xFF
    return bytes(out)


def test_handshake_matches_the_reference_when_the_session_is_fixed():
    expected = bytes.fromhex(
        '30803ADD00000057D0E964006400C0051400000A0064006400C005'
        '140000640014006400C00514000064000101040A02')
    assert LiveProtocol(SESSION).create_handshake() == expected


def test_accept_emits_complete_video_and_ack_when_a_single_part_arrives():
    r = LiveProtocol(SESSION)
    result = r.accept(packet())
    assert result.video == bytes([0, 0, 0, 1, 0x65])
    assert result.acknowledgement is not None
    assert result.acknowledgement[6] == 4
    assert struct.unpack_from('<H', result.acknowledgement, 2)[0] == SESSION
    assert struct.unpack_from('<H', result.acknowledgement, 8)[0] == 0x1000
    assert result.acknowledgement[7] == LiveProtocol.header_xor(result.acknowledgement)
    assert r.video_bytes == 5


def test_accept_reorders_parts_and_suppresses_duplicates():
    r = LiveProtocol(SESSION)
    last = packet(1, 2, 0x1008, bytes([3, 4]))
    assert r.accept(last).video is None
    assert r.accept(last).video is None
    assert r.accept(packet(0, 2, 0x1000, bytes([1, 2]))).video == bytes([1, 2, 3, 4])
    assert r.accept(last).video is None
    assert r.video_bytes == 4


def test_accept_reassembles_across_a_sequence_wrap():
    r = LiveProtocol(SESSION)
    assert r.accept(packet(0, 2, 0xFFF8, bytes([1]))).video is None
    assert r.accept(packet(1, 2, 0, bytes([2]))).video == bytes([1, 2])


@pytest.mark.parametrize('offset', [2, 7, 0])
def test_accept_rejects_an_invalid_header_when_a_header_byte_is_corrupted(offset):
    data = bytearray(packet())
    data[offset] ^= 1
    r = LiveProtocol(SESSION)
    assert r.accept(bytes(data)).video is None
    assert r.video_bytes == 0


def test_accept_rejects_invalid_part_counts_without_emitting_video():
    r = LiveProtocol(SESSION)
    assert r.accept(packet(1, 1)).video is None
    assert r.accept(packet(0, 0)).video is None
    assert r.accept(bytes(3)).video is None


def test_accept_does_not_emit_incomplete_units_when_the_cache_has_to_evict_them():
    r = LiveProtocol(SESSION)
    for i in range(50):
        assert r.accept(packet(0, 2, i * 16, bytes([1]))).video is None
    assert r.accept(packet(1, 2, 8, bytes([2]))).video is None


# --- abandon_unfinished: units preceding a completed one are counted provisionally ---

def test_abandon_unfinished_keeps_units_while_nothing_has_completed():
    r = LiveProtocol(SESSION)
    assert r.accept(packet(0, 2, 0x1000, b'A0')).video is None
    assert r.accept(packet(0, 2, 0x1020, b'C0')).video is None
    assert r.abandon_unfinished() == 0, 'no unit completed: both may still be in flight'
    assert r.dropped_units == 0
    assert r.accept(packet(1, 2, 0x1008, b'A1')).video == b'A0A1'   # the unfinished one was kept


def test_abandon_unfinished_counts_the_gap_before_a_completed_unit_and_keeps_the_tail():
    r = LiveProtocol(SESSION)
    assert r.accept(packet(0, 2, 0x1000, b'A0')).video is None      # A: part 0 of 2, stuck
    assert r.accept(packet(0, 2, 0x1010, b'B0')).video is None
    assert r.accept(packet(1, 2, 0x1018, b'B1')).video == b'B0B1'   # B: complete
    assert r.accept(packet(0, 2, 0x1020, b'C0')).video is None      # C: after the last complete
    assert r.dropped_units == 0, 'nothing was evicted: the cache holds three units'
    assert r.abandon_unfinished() == 1, 'A alone: C may still be in flight'
    assert r.dropped_units == 1
    assert r.abandon_unfinished() == 0, 'a counted unit stays marked: never counted twice'
    assert r.accept(packet(1, 2, 0x1028, b'C1')).video == b'C0C1'   # the kept tail still completes


def test_abandon_unfinished_orders_by_arrival_so_a_wrapped_gap_is_counted():
    r = LiveProtocol(SESSION)
    # A begins at 0xFFF8; its missing part 1 would carry sequence 0 (past the wrap). B follows.
    assert r.accept(packet(0, 2, 0xFFF8, b'A0')).video is None
    assert r.accept(packet(0, 2, 0x0010, b'B0')).video is None
    assert r.accept(packet(1, 2, 0x0018, b'B1')).video == b'B0B1'
    # A's numeric key (0xFFF8) is above B's (0x0010); arrival order is what counts: A is the gap.
    assert r.abandon_unfinished() == 1
    assert r.dropped_units == 1


def test_a_late_part_joins_an_abandoned_unit_and_a_completion_is_not_lost():
    """One count for one logical unit: the late part joins what had arrived, the unit is
    delivered when it completes, and it does not stay counted as dropped."""
    r = LiveProtocol(SESSION)
    assert r.accept(packet(0, 2, 0x1000, b'A0')).video is None
    assert r.accept(packet(0, 1, 0x1010, b'B0')).video == b'B0'
    assert r.abandon_unfinished() == 1                              # A counted, kept where it stands
    assert r.accept(packet(1, 2, 0x1008, b'A1')).video == b'A0A1'   # the late part joins A0: delivered
    assert r.accept(packet(0, 1, 0x1018, b'C0')).video == b'C0'     # a completed unit behind it
    assert r.abandon_unfinished() == 0, 'the same logical A is never counted a second time'
    assert r.dropped_units == 0, 'A completed after all: it must not stay counted as lost'
    assert r.accept(packet(0, 1, 0x1010, b'B0')).video is None, 'B: a retransmit is still deduplicated'


def test_an_abandoned_unit_that_never_completes_is_counted_once_even_when_evicted():
    r = LiveProtocol(SESSION)
    assert r.accept(packet(0, 3, 0x1000, b'A0')).video is None      # A: two of three parts missing
    assert r.accept(packet(0, 1, 0x1010, b'B0')).video == b'B0'
    assert r.abandon_unfinished() == 1
    assert r.accept(packet(1, 3, 0x1008, b'A1')).video is None      # still one part short
    for i in range(40):                                             # enough units to evict A
        assert r.accept(packet(0, 1, 0x2000 + 16 * i, bytes([i]))).video is not None
    assert r.dropped_units == 1, 'evicting a counted unit adds no second count'
    assert len(r._units) <= LiveProtocol._MAX_UNITS, 'the cache stays bounded as before'


def test_a_counted_unit_that_straddles_the_wrap_completes_as_without_the_method():
    r = LiveProtocol(SESSION)                                       # A spans 0xFFF8 and 0x0000
    assert r.accept(packet(0, 2, 0xFFF8, b'A0')).video is None
    assert r.accept(packet(0, 1, 0x0010, b'B0')).video == b'B0'
    assert r.abandon_unfinished() == 1
    assert r.accept(packet(1, 2, 0x0000, b'A1')).video == b'A0A1'   # (0 - 8) & 0xffff = 0xFFF8: joins A
    assert r.dropped_units == 0
    control = LiveProtocol(SESSION)                                      # control: this code, method never called
    assert control.accept(packet(0, 2, 0xFFF8, b'A0')).video is None
    assert control.accept(packet(0, 1, 0x0010, b'B0')).video == b'B0'
    assert control.accept(packet(1, 2, 0x0000, b'A1')).video == b'A0A1'
    assert control.dropped_units == r.dropped_units and control.video_bytes == r.video_bytes


def test_a_later_unit_reusing_an_abandoned_key_behaves_as_without_the_method():
    # The reusing unit has the abandoned one's part count (its part 1 comes first), or another
    # (a single-part packet whose key is the abandoned unit's). Without the call, both are merged into
    # the cached unit: the first completes it (count comes back), the second is ignored for the
    # count mismatch (the unit stays counted, once).
    for count, want, left in ((2, b'A0D1', 0), (1, None, 1)):
        r, control = LiveProtocol(SESSION), LiveProtocol(SESSION)
        assert r.accept(packet(0, 2, 0x1000, b'A0')).video is None
        assert r.accept(packet(0, 1, 0x1010, b'B0')).video == b'B0'
        assert r.abandon_unfinished() == 1
        reused = packet(1, 2, 0x1008, b'D1') if count == 2 else packet(0, 1, 0x1000, b'D0')
        assert control.accept(packet(0, 2, 0x1000, b'A0')).video is None
        assert control.accept(packet(0, 1, 0x1010, b'B0')).video == b'B0'
        assert r.accept(reused).video == want
        assert control.accept(reused).video == want                      # the same as the control instance
        assert r.dropped_units == left, 'a delivered late unit uncounts; an ignored one stays counted'
        assert r.abandon_unfinished() == 0, 'a kept counted unit is never counted a second time'


def test_a_late_completion_is_delivered_in_completion_order_as_without_the_method():
    seq = [packet(0, 2, 0x1000, b'A0'), packet(0, 1, 0x1010, b'B0'),
           packet(0, 1, 0x1020, b'C0'), packet(1, 2, 0x1008, b'A1')]
    got, plain = [], []
    r, control = LiveProtocol(SESSION), LiveProtocol(SESSION)
    for k, p in enumerate(seq):
        v = r.accept(p).video
        if v is not None:
            got.append(v)
        if k == 2:
            assert r.abandon_unfinished() == 1     # A counted between C and A's own late part
        v = control.accept(p).video
        if v is not None:
            plain.append(v)
    assert got == [b'B0', b'C0', b'A0A1'] == plain, 'no reordering: A comes last, when it completes'
    assert r.dropped_units == 0 == control.dropped_units


def _confirmation(session):
    """The 8-byte type-0 packet the goggles send to confirm a subscription."""
    conf = bytearray(8)
    struct.pack_into('<H', conf, 0, 8 | 0x8000)
    struct.pack_into('<H', conf, 2, session)
    conf[6] = 0
    conf[7] = LiveProtocol.header_xor(conf)
    return bytes(conf)


def _video(session, sequence, payload):
    """One whole video unit (a single part) carrying `payload`."""
    out = bytearray(bytes(20) + payload)
    n = len(out)
    struct.pack_into('<H', out, 0, n | 0x8000)
    struct.pack_into('<H', out, 2, session)
    struct.pack_into('<H', out, 4, sequence)
    out[6] = 2
    out[7] = LiveProtocol.header_xor(out)
    out[17] = 1
    return bytes(out)


def test_records_the_liveview_end_to_end_over_a_fake_goggles(tmp_path):
    import socket
    import threading

    from recv import record_live

    # Bytes standing in for the H.264 Annex-B the real goggles would stream.
    stream = STREAM

    # The fake goggles is bound before the receiver starts, so it is always listening.
    goggles = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    goggles.bind(('127.0.0.1', 0))
    port = goggles.getsockname()[1]
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            goggles.settimeout(0.2)
            try:
                data, addr = goggles.recvfrom(2048)
            except socket.timeout:
                continue
            if len(data) == 48 and data[0] == 0x30:      # a handshake
                session = struct.unpack_from('<H', data, 2)[0]
                goggles.sendto(_confirmation(session), addr)
                goggles.sendto(_video(session, 0x1000, stream), addr)

    thread = threading.Thread(target=serve, name='fake-goggles', daemon=True)
    thread.start()
    out = tmp_path / 'liveview.h264'
    try:
        code = record_live('127.0.0.1', port, 0, str(out), duration=2.0, timeout=5.0)
    finally:
        stop.set()
        thread.join(5)
        goggles.close()
    assert code == 0
    assert out.read_bytes() == stream

# --- #280: every unit also goes to a network stream (tools/goggles-recv/stream_sink.py) ---

# The high bit after the NAL header marks a picture start (first_mb_in_slice = 0).
PREFIX = bytes.fromhex('000000016742c01fda014016e9 0000000168ce3c80 0000000165')
STREAM = PREFIX + bytes.fromhex('88840010') + bytes(range(40))


def _record_from_fake_goggles(tmp_path, streams, units=(STREAM,), record=True):
    """record_live against a fake goggles that sends `units` once per handshake."""
    import socket
    import threading

    from recv import record_live

    goggles = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    goggles.bind(('127.0.0.1', 0))
    port = goggles.getsockname()[1]
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            goggles.settimeout(0.2)
            try:
                data, addr = goggles.recvfrom(2048)
            except socket.timeout:
                continue
            if len(data) == 48 and data[0] == 0x30:
                session = struct.unpack_from('<H', data, 2)[0]
                goggles.sendto(_confirmation(session), addr)
                for k, unit in enumerate(units):
                    goggles.sendto(_video(session, 0x1000 + 16 * k, unit), addr)

    thread = threading.Thread(target=serve, name='fake-goggles', daemon=True)
    thread.start()
    out = tmp_path / 'liveview.h264'
    try:
        code = record_live('127.0.0.1', port, 0, str(out) if record else None,
                           duration=1.5, timeout=5.0, streams=streams)
    finally:
        stop.set()
        thread.join(5)
        goggles.close()
    return code, out


class _FakeSink:
    def __init__(self, fail=False):
        self.url, self.format = 'udp://fake', 'mpegts'
        self.units, self.dropped, self.got, self.closed, self.fail = 0, 0, [], False, fail

    def write(self, unit, now):
        if self.fail:
            raise OSError('ffmpeg stopped with exit code 1')
        self.got.append(unit)
        self.units += 1

    def close(self):
        self.closed = True


def test_one_receive_loop_feeds_both_the_file_and_the_stream(tmp_path):
    sink = _FakeSink()
    units = (STREAM, bytes([0, 0, 0, 1, 0x41, 0x9A]) + bytes(range(30)))
    code, out = _record_from_fake_goggles(tmp_path, [sink], units)
    assert code == 0
    assert out.read_bytes() == b''.join(units)
    assert b''.join(sink.got) == out.read_bytes()     # the same units, in the same order
    assert sink.closed


def test_no_picture_start_keeps_the_file_and_feeds_the_stream(tmp_path, capsys):
    sink = _FakeSink()
    unit = PREFIX + bytes(range(40))
    code, out = _record_from_fake_goggles(tmp_path, [sink], [unit])
    assert code == 1 and out.read_bytes() == unit
    assert sink.got == [unit] and sink.closed
    text = capsys.readouterr().out
    assert 'No picture' in text and str(out) in text and 'Raw recorded' not in text


def test_a_stream_that_stops_does_not_stop_the_recording(tmp_path):
    sink = _FakeSink(fail=True)
    code, out = _record_from_fake_goggles(tmp_path, [sink])
    assert code == 0
    assert out.read_bytes() == STREAM
    assert sink.closed


def test_with_no_file_a_stream_that_stops_ends_the_run(tmp_path):
    sink = _FakeSink(fail=True)
    code, out = _record_from_fake_goggles(tmp_path, [sink], record=False)
    assert code == 1
    assert not out.exists()
    assert sink.closed


def test_the_streams_are_closed_when_the_goggles_network_is_missing():
    from recv import record_live
    sink = _FakeSink()
    # TEST-NET-1: no route from this PC through a goggles' /24, so nothing is sent.
    assert record_live('192.0.2.2', 9003, 0, None, 1.0, 1.0, streams=[sink]) == 1
    assert sink.closed


def test_ffmpeg_copies_into_mpegts_and_udp_gets_whole_ts_packets():
    from stream_sink import ffmpeg_command
    cmd = ffmpeg_command('ffmpeg', 'udp://127.0.0.1:5000')
    assert cmd[cmd.index('-c') + 1] == 'copy'
    assert cmd[cmd.index('-f', cmd.index('-c')) + 1] == 'mpegts'
    assert '-fflags' not in cmd                      # nobuffer leaves the first pictures out
    assert cmd[-1] == 'udp://127.0.0.1:5000?pkt_size=1316'
    assert ffmpeg_command('ffmpeg', 'udp://h:1?ttl=2')[-1] == 'udp://h:1?ttl=2&pkt_size=1316'
    assert ffmpeg_command('ffmpeg', 'udp://h:1?pkt_size=188')[-1] == 'udp://h:1?pkt_size=188'
    assert ffmpeg_command('ffmpeg', 'srt://h:1')[-1] == 'srt://h:1'


@pytest.mark.parametrize('url, fmt', [('-y', 'mpegts'), ('udp://h:1', 'rtsp')])
def test_ffmpeg_command_refuses_an_option_as_url_or_an_unknown_format(url, fmt):
    from stream_sink import ffmpeg_command
    with pytest.raises(ValueError):
        ffmpeg_command('ffmpeg', url, fmt)


class _SlowFfmpeg:
    """A Popen stand-in whose stdin blocks until released, like an ffmpeg that is behind."""

    def __init__(self, cmd, stdin=None):
        import threading
        self.cmd, self.returncode, self.release, self.written = cmd, None, threading.Event(), []
        self.stdin = self

    def write(self, data):
        self.release.wait(5)
        self.written.append(data)

    def flush(self):
        pass

    def close(self):
        self.returncode = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_the_receive_loop_never_waits_on_a_slow_stream():
    import time

    from stream_sink import StreamSink
    procs = []
    sink = StreamSink('udp://h:1', ffmpeg='ffmpeg', queue_units=2,
                      popen=lambda cmd, stdin: procs.append(_SlowFfmpeg(cmd)) or procs[0])
    started = time.monotonic()
    for k in range(10):
        sink.write(bytes([k]), 0.0)
    assert time.monotonic() - started < 0.5
    assert sink.dropped >= 7 and sink.units + sink.dropped == 10
    procs[0].release.set()
    sink.close()
    assert b''.join(procs[0].written) == bytes(range(sink.units))   # kept units stay in order


def test_a_stopped_ffmpeg_is_reported_on_the_next_unit():
    from stream_sink import StreamSink
    proc = _SlowFfmpeg([])
    proc.release.set()
    sink = StreamSink('udp://h:1', ffmpeg='ffmpeg', popen=lambda cmd, stdin: proc)
    proc.returncode = 1
    with pytest.raises(OSError, match='exit code 1'):
        sink.write(b'\x00', 0.0)
    sink.close()


def test_the_stream_carries_the_received_bytes_unchanged_through_real_ffmpeg(tmp_path):
    """A real H.264 file through StreamSink to UDP MPEG-TS and back: the same bytes."""
    import socket
    import subprocess
    import threading
    import time

    from stream_sink import StreamSink, find_ffmpeg
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        pytest.skip('ffmpeg is not installed')
    source = tmp_path / 'test.h264'
    made = subprocess.run(
        [ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=30',
         '-t', '1', '-c:v', 'libx264', '-bf', '0', '-g', '15',
         '-bsf:v', 'h264_metadata=aud=insert', '-f', 'h264', str(source)],
        capture_output=True)
    if made.returncode:
        pytest.skip('this ffmpeg cannot make an H.264 test file (no libx264)')
    data = source.read_bytes()
    units = [b'\x00\x00\x00\x01\x09' + p for p in data.split(b'\x00\x00\x00\x01\x09') if p]
    assert b''.join(units) == data

    viewer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    viewer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    viewer.bind(('127.0.0.1', 0))
    viewer.settimeout(3.0)
    got = bytearray()

    def listen():
        while True:
            try:
                got.extend(viewer.recv(65536))
            except OSError:
                return

    thread = threading.Thread(target=listen, name='viewer', daemon=True)
    thread.start()
    sink = StreamSink('udp://127.0.0.1:%d' % viewer.getsockname()[1])
    for unit in units:
        sink.write(unit, time.monotonic())
        time.sleep(1 / 120)
    sink.close()
    thread.join(10)
    viewer.close()
    assert sink.units == len(units) and sink.dropped == 0
    assert got and len(got) % 188 == 0 and got[0] == 0x47
    ts = tmp_path / 'stream.ts'
    ts.write_bytes(bytes(got))
    back = subprocess.run([ffmpeg, '-v', 'error', '-i', str(ts), '-c', 'copy', '-f', 'h264', '-'],
                          capture_output=True, check=True).stdout
    assert back == data                                   # copied, not re-encoded


@pytest.mark.parametrize('url', ['udp://192.168.60.2:9003',
                                 'udp://@192.168.60.7:5000?pkt_size=188',
                                 'rtp://[::ffff:192.168.60.2]:5000'])
def test_a_stream_to_the_goggles_own_network_is_refused_before_anything_starts(
        monkeypatch, url):
    """The stream is for a player or another device: never sent to the goggles."""
    import recv
    started = []
    monkeypatch.setattr(recv, 'StreamSink', lambda *a, **k: started.append('ffmpeg'))
    monkeypatch.setattr(recv, 'record_live', lambda *a, **k: started.append('goggles') or 0)
    assert recv.main(['--no-record', '--stream', url]) == 1
    assert started == []


def test_a_stream_to_this_pc_or_the_local_network_still_starts(monkeypatch):
    import recv
    started = []
    monkeypatch.setattr(recv, 'StreamSink', lambda url, fmt: started.append(url) or 'sink')
    monkeypatch.setattr(recv, 'record_live', lambda *a: 0)
    for url in ('udp://127.0.0.1:5000', 'udp://192.168.1.20:5000', 'srt://viewer.lan:9000'):
        assert recv.main(['--no-record', '--stream', url]) == 0
    assert started == ['udp://127.0.0.1:5000', 'udp://192.168.1.20:5000',
                       'srt://viewer.lan:9000']
