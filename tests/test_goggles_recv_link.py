"""tools/goggles-recv/recv.py when the link is not perfect: no goggles network, nothing listening yet, a picture
that stops, a busy port, a full disk. Everything runs against a fake goggles on 127.0.0.1; no goggles, no USB."""
import socket
import struct
import threading

import pytest

import recv
from live_protocol import LiveProtocol
from test_recv_ingress import IDR

SESSION = 0xdd3a
PICTURE = IDR + bytes(range(1, 40))
SECOND = bytes([0, 0, 0, 1, 0x41, 0x9a]) + bytes(range(1, 60))


def video(session, sequence, payload, part=0, count=1):
    out = bytearray(bytes(20) + payload)
    struct.pack_into('<HHH', out, 0, len(out) | 0x8000, session, sequence)
    out[6] = 2
    out[7] = LiveProtocol.header_xor(out)
    out[17] = count | ((part & 1) << 7)
    out[18] = part >> 1
    return bytes(out)


class FakeGoggles:
    """Answers the n-th request for the stream with the n-th of `answers` (nothing after the last one)."""

    def __init__(self, *answers, port=0):
        self.answers = answers
        self.requests = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', port))
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, name='fake-goggles', daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stop.is_set():
            try:
                data, peer = self.sock.recvfrom(2048)
            except OSError:
                continue
            if len(data) == 48 and data[6] == 0:
                answer = self.answers[self.requests:self.requests + 1]
                self.requests += 1
                if answer:
                    self.sock.sendto(video(struct.unpack_from('<H', data, 2)[0], 0x1000, answer[0]), peer)

    def close(self):
        self.stop.set()
        self.thread.join(5)
        self.sock.close()


@pytest.fixture
def goggles():
    made = []

    def make(*answers, **kw):
        made.append(FakeGoggles(*answers, **kw))
        return made[-1]
    yield make
    for fake in made:
        fake.close()


def run(port, out, local_port=0, duration=1.0, timeout=5.0, host='127.0.0.1'):
    return recv.record_live(host, port, local_port, str(out), duration, timeout)


def test_nothing_leaves_through_another_network(tmp_path, monkeypatch):
    # 192.0.2.1 (TEST-NET) is reachable only through the default route: that is what 192.168.60.2 is on a PC
    # whose goggles adapter has no address yet. Not one packet may go out to somebody's router.
    sent = []

    class Spy(socket.socket):
        def send(self, data, *flags):
            sent.append(bytes(data))
            return len(data)
    monkeypatch.setattr(recv.socket, 'socket', Spy)
    assert run(9003, tmp_path / 'a.h264', duration=0.5, host='192.0.2.1') == 1
    assert sent == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('duration, timeout', [(0.6, 5.0), (None, 0.6)])
def test_no_picture_is_a_failure_and_names_the_retained_empty_file(tmp_path, goggles, duration, timeout, capsys):
    assert run(goggles().port, tmp_path / 'a.h264', duration=duration, timeout=timeout) == 1
    path = tmp_path / 'a.h264'
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == b''
    output = capsys.readouterr().out
    assert 'Raw recorded' not in output and 'Check the empty recording path: %s' % path in output


def test_an_earlier_recording_is_never_overwritten(tmp_path, goggles):
    out = tmp_path / 'flight.h264'
    out.write_bytes(b'the flight before')
    assert run(goggles(PICTURE).port, out) == 1
    assert out.read_bytes() == b'the flight before'


def test_it_waits_for_goggles_that_do_not_listen_yet(tmp_path, goggles):
    # Windows reports the closed port as a connection reset on the UDP socket.
    free = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    free.bind(('127.0.0.1', 0))
    port = free.getsockname()[1]
    free.close()
    late = threading.Timer(0.6, lambda: goggles(PICTURE, port=port))
    late.start()
    try:
        assert run(port, tmp_path / 'a.h264', duration=2.5) == 0
    finally:
        late.join()
    assert (tmp_path / 'a.h264').read_bytes() == PICTURE


def test_a_picture_that_stopped_is_asked_for_again(tmp_path, goggles, monkeypatch):
    monkeypatch.setattr(recv, 'STALL_SECONDS', 0.5, raising=False)
    fake = goggles(PICTURE, SECOND)
    assert run(fake.port, tmp_path / 'a.h264', duration=2.0) == 0
    assert (tmp_path / 'a.h264').read_bytes() == PICTURE + SECOND


def test_a_port_somebody_else_holds_is_refused(tmp_path, goggles, capsys):
    other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    other.bind(('127.0.0.1', 0))
    try:
        assert run(goggles(PICTURE).port, tmp_path / 'a.h264', local_port=other.getsockname()[1]) == 1
    finally:
        other.close()
    assert 'Could not open UDP port' in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_a_full_disk_stops_the_recording_with_a_sentence(tmp_path, goggles, monkeypatch, capsys):
    opener = recv.Path.open

    class Full:
        def __init__(self, file):
            self.file = file

        def __getattr__(self, name):
            return getattr(self.file, name)

        def write(self, data):
            raise OSError(28, 'No space left on device')
    monkeypatch.setattr(recv.Path, 'open', lambda self, *a, **k: Full(opener(self, *a, **k)))
    assert run(goggles(PICTURE).port, tmp_path / 'a.h264') == 1
    assert 'No space left on device' in capsys.readouterr().out


def test_units_that_never_arrived_whole_are_counted():
    r = LiveProtocol(SESSION)
    for i in range(40):
        half, whole = video(SESSION, i * 32, b'x', count=2), video(SESSION, i * 32 + 16, b'y')
        assert r.accept(half).video is None
        assert r.accept(whole).video == b'y'
    # 80 units, 32 remembered: of the 48 forgotten ones every second was incomplete.
    assert r.dropped_units == 24


def test_the_picture_rate_is_measured_without_the_stalls():
    r = recv._Recorder(None)
    for i in range(61):
        r.write(PICTURE, i / 30)
    assert r.rate() == pytest.approx(30)
    for i in range(61):
        r.write(SECOND, 100 + i / 30)
    assert r.pictures == 122
    assert r.rate() == pytest.approx(30, rel=0.02)
    assert recv._pictures(PICTURE + SECOND + bytes([0, 0, 1, 0x41, 0x1a, 0])) == 2     # the last: a second slice


def test_the_ffmpeg_line_carries_the_measured_rate(tmp_path, goggles, capsys, monkeypatch):
    monkeypatch.setattr(recv._Recorder, 'rate', lambda self: 59.94)
    assert run(goggles(PICTURE).port, tmp_path / 'a.h264') == 0
    assert '-r 59.94 -i "%s"' % (tmp_path / 'a.h264') in capsys.readouterr().out


@pytest.mark.parametrize('record', [True, False])
def test_an_empty_unit_does_not_end_the_startup_timeout(tmp_path, goggles, capsys, record):
    out = tmp_path / 'empty.h264'
    code = recv.record_live('127.0.0.1', goggles(b'').port, 0, out if record else None, 1.2, .5)
    assert code == 1 and 'No liveview' in capsys.readouterr().out
    if record:
        assert out.read_bytes() == b''
