"""What arrived during each Record interval (gui/recv/ingress.py), through the source parsers.
Offline: datagrams, relay output and Screen Cast records are made here; no goggles, no disk faults."""
import struct
from types import SimpleNamespace

import pytest

from gui.recv import screencast
from gui.recv.ingress import DETAILS_MAX, Ingress, Lost
from gui.recv.live_protocol import LiveProtocol
from gui.recv.source import AdbLiveSource, UdpLiveSource

SESSION = 0x1234
SPS = b'\x00\x00\x00\x01\x67\x42\xc0\x1f\xda\x01\x40\x16\xe9'
PPS = b'\x00\x00\x00\x01\x68\xce\x3c\x80'
IDR = SPS + PPS + b'\x00\x00\x00\x01\x65\x88\x84\x00\x10'
P = b'\x00\x00\x00\x01\x41\x9a\x24\x6c'


def datagram(unit, part=0, count=1, payload=P):
    b = bytearray(20) + payload
    struct.pack_into('<HHH', b, 0, len(b) | 0x8000, SESSION, (unit * 1024 + part * 8) & 0xffff)
    b[6] = 2
    b[17], b[18], b[19] = count | (part & 1) << 7, part >> 1 & 0xff, part >> 9
    b[7] = LiveProtocol.header_xor(b)
    return bytes(b)


class Relay(AdbLiveSource):
    """The real service-mode source over chunks fed here; open() starts no relay."""

    def __init__(self):
        super().__init__(find=lambda: object(), switch_share=False)
        self._start()

    def open(self):
        pass

    def close(self):
        pass

    def _start(self):
        from gui.recv.source import _Chunks
        self._chunks, self._proc = _Chunks(), object()

    def _stop_relay(self):
        self._proc = None

    def feed(self, *datagrams):
        self._chunks.put(b''.join(datagrams))

    def drain(self):
        out = []
        while self._units or self._chunks.unread > len(self._buffer):
            unit = self.read()
            if unit is not None:
                self.ingress.take()
                out.append(unit)
        return out


# -- the relay and UDP: which interval a lost unit belongs to ------------------------------------------------------
def test_a_loss_belongs_to_the_interval_it_happened_in_however_late_it_is_given_up():
    """Interval A, a unit damaged in A, then interval B; the unit is given up 32 units later, while B runs."""
    src = Relay()
    a = src.ingress.open(1)
    src.feed(datagram(0), datagram(1, 0, 2), datagram(2), datagram(3))
    assert len(src.drain()) == 3
    assert src.ingress.seal() is a
    assert [(x.kind, x.have, x.total) for x in a.lost] == [('late', 1, 2)] and (a.inside, a.at_start) == (1, 0)
    src.feed(datagram(4))
    src.drain()
    b = src.ingress.open(2)
    src.feed(*(datagram(n) for n in range(5, 45)))
    src.drain()
    assert src.dropped == 1                                     # the running total only says so now, during B
    src.ingress.seal()
    assert (b.number, b.inside, b.at_start, b.lost) == (2, 0, 0, []) and a.inside == 1


def test_a_loss_given_up_in_the_same_interval_is_counted_once():
    src = Relay()
    a = src.ingress.open(1)
    src.feed(datagram(0), datagram(1, 0, 2), *(datagram(n) for n in range(2, 60)))
    src.drain()
    src.ingress.seal()
    assert [x.kind for x in a.lost] == ['parts'] and a.inside == 1 and a.seen == 59


def test_a_loss_across_the_start_touches_both_sides_and_says_so():
    src = Relay()
    a = src.ingress.open(1)
    src.feed(datagram(0), datagram(1, 0, 2))
    src.drain()
    src.ingress.seal()
    assert a.lost == [] and [(x.kind, x.have, x.total) for x in a.tail] == [('tail', 1, 2)]
    b = src.ingress.open(2)
    src.feed(datagram(2))
    src.drain()
    src.ingress.seal()
    assert (b.inside, b.at_start) == (0, 1)


def test_the_end_counts_what_is_still_on_its_way():
    """One whole unit given out and not seen yet, one whole unit still queued, a part of a third, half a datagram."""
    src = Relay()
    a = src.ingress.open(1)
    half = datagram(3)
    src.feed(datagram(0), datagram(1), datagram(2, 0, 2), half[:11])
    assert src.read() is not None                               # in the receiving thread's hand: take() not reached
    src._chunks.put(half[11:15])
    src.ingress.seal()
    assert a.seen == 0 and a.in_hand == (1, 1, len(P)) and a.queued == [(2, 2)]
    assert len(a.tail) == 1 and a.unread_bytes == 15


def test_a_quick_new_record_does_not_claim_the_unit_that_was_in_hand():
    src = Relay()
    a = src.ingress.open(1)
    src.feed(datagram(0), datagram(1))
    assert src.read() is not None
    src.ingress.seal()
    b = src.ingress.open(2)
    assert src.ingress.take() is None                           # A names it as in_hand
    src.drain()
    src.ingress.seal()
    assert a.in_hand == (1, 1, len(P)) and a.queued == [(2, 2)]
    assert (b.seen, b.earlier) == (1, 1)                        # still queued then: seen in B, and said to be older


@pytest.mark.parametrize('broken, left', (('queue', 'tail'), ('tail', 'queue')))
def test_an_interval_ends_with_its_account_even_if_the_source_cannot_be_asked(broken, left):
    src = Relay()
    a = src.ingress.open(1)
    src.feed(datagram(0), datagram(1), datagram(2, 0, 2))
    assert src.read() is not None

    def fail():
        raise RuntimeError('gone')
    setattr(src.ingress, {'queue': '_waiting', 'tail': '_unfinished'}[broken], fail)
    assert src.ingress.seal() is a and a.end == src.ingress.position
    assert a.unknown == [broken + ': RuntimeError: gone'] and a.in_hand is not None
    assert {'queue': a.queued == [(2, 2)], 'tail': len(a.tail) == 1}[left]


def test_a_screen_cast_queue_emptied_by_another_thread_answers_nothing():
    assert cast()._next_unit() is None


def test_a_chunk_taken_from_the_queue_is_never_missing_from_the_count():
    src = Relay()
    src.feed(datagram(0))
    src._chunks.get()                                           # taken out, not yet in the buffer
    src.ingress.open(1)
    assert src.ingress.seal().unread_bytes == len(datagram(0))


def test_a_restart_accounts_for_everything_it_throws_away():
    src = Relay()
    src.feed(datagram(0), datagram(1), datagram(2, 0, 2), datagram(3)[:9])
    assert src.read() is not None
    src.ingress.take()
    a = src.ingress.open(1)                                      # armed after the last arrival: it still wanted them
    src.restart()
    assert sorted(x.kind for x in a.lost) == ['queued', 'restart'] and a.at_start == 2 and a.discarded_bytes == 9
    src.feed(datagram(0))                                       # the new stream numbers from the start again
    src.drain()
    assert src.ingress.seal().seen == 1


def test_a_unit_that_completes_after_a_newer_one_is_seen_out_of_order_not_lost():
    src = Relay()
    a = src.ingress.open(1)
    src.feed(datagram(0, 0, 2), datagram(1), datagram(0, 1, 2))
    src.drain()
    src.ingress.seal()
    assert (a.seen, a.out_of_order, a.lost, a.tail) == (2, 1, [], [])
    assert len(a.order_events) == 1 and a.order_events[0][1] == 'late'


def test_a_part_that_contradicts_its_unit_is_counted():
    src = Relay()
    a = src.ingress.open(1)
    src.feed(datagram(0, 0, 3), datagram(0, 1, 2))
    src.drain()
    src.ingress.seal()
    assert a.conflicts == 1


def test_the_udp_source_counts_the_same_way():
    class Socket:
        def __init__(self):
            self.todo = [datagram(0), datagram(1, 0, 2), datagram(2)]

        def send(self, _data):
            return 0

        def recv(self, _size):
            return self.todo.pop(0)

    src = UdpLiveSource(platform='test')
    src._protocol._session = SESSION
    src._sock = Socket()
    a = src.ingress.open(1)
    assert src.read() and src.ingress.take() is a and src.read() is None and src.read()
    src.ingress.seal()
    assert a.in_hand == (3, 3, len(P)) and a.inside == 1 and a.seen == 1
    b = src.ingress.open(2)
    src.restart()
    src.ingress.seal()
    assert b.lost == []                                         # overdue before B began: A's


def test_details_are_bounded_and_counts_are_not():
    ledger = Ingress(lambda: ([], 0), lambda: ())
    a = ledger.open(1)
    for _ in range(DETAILS_MAX + 10):
        at = ledger.step()
        ledger.lose(Lost('parts', at, at, at, 1, 2))
    ledger.seal()
    assert a.inside == DETAILS_MAX + 10 and len(a.lost) == DETAILS_MAX


# -- Screen Cast ------------------------------------------------------------------------------------------------------
def cast():
    src = screencast.ScreencastSource(nonce=7)
    src._reader = screencast.Reader(7)
    src._reader.feed(screencast.record(b'INFO', struct.pack('>6I', 5, 7, 1920, 1080, 30, 1)))
    src.info, src._heard, src._last_ping = {'pixfmt': 1}, src._clock(), src._clock()
    src._frame_by = src._clock() + 60
    return src


def frame(seq, pts, data=P):
    return screencast.record(b'FRAM', struct.pack('>QI', pts, seq) + data)


def test_screen_cast_keeps_the_frames_before_a_broken_record():
    src = cast()
    data = frame(1, 100, IDR) + frame(2, 200) + struct.pack('>I', 2) + b'xxxx'
    src._pipe = SimpleNamespace(recv=lambda ms: data, send=lambda b: None)
    interval = src.ingress.open(1)
    with pytest.raises(screencast.ScreencastRefused):
        src.read()
    src.ingress.seal()
    assert interval.end == 2 and len(interval.queued) == 2 and interval.unread_bytes == 8


def stat(device_us, dropped=0):
    counts = (1000, 30, 30 - dropped, dropped, 0, 1, 1, 1, 1, 1, 1)
    return screencast.record(b'STAT', struct.pack('>Q11I', device_us, *counts))


def test_screen_cast_keeps_sequence_picture_time_and_each_window_with_a_drop():
    src = cast()
    data = [frame(4, 400) + stat(1000), frame(5, 500) + stat(2000, dropped=3), frame(9, 900) + stat(3000),
            stat(4000) + frame(10, 1000) + frame(11, 1100)[:20]]

    class Pipe:
        def send(self, *_a, **_k):
            pass

        def recv(self, _ms):
            return data.pop(0)

    src._pipe = Pipe()
    a = src.ingress.open(1)
    for _ in range(3):
        assert src.read() == P
        src.ingress.take()
    assert src.read() == P
    src.ingress.seal()
    assert (a.seen, a.in_hand, a.first_pts, a.last_pts) == (3, (4, 4, len(P)), 400, 1000)
    assert a.sequence_breaks == [(3, 5, 9)] and a.sequence_break_count == 1 and a.stat_dropped == 3
    assert [s['device_us'] for _at, s in a.stats] == [1000, 2000, 4000]
    assert a.unread_bytes == 20
    assert len(a.order_events) == 1 and a.order_events[0][1] == 'sequence'


@pytest.mark.parametrize('complete', [False, True])
@pytest.mark.parametrize('different', [False, True])
def test_a_repeat_is_not_a_conflicting_replacement(complete, different):
    src = Relay()
    a = src.ingress.open(1)
    first = datagram(1, 0, 2, b'first')
    last = datagram(1, 1, 2, b'last')
    repeat = datagram(1, 0, 2, b'other') if different else first
    src.feed(first, last if complete else repeat, repeat if complete else last)
    assert src.drain() == [b'firstlast']
    src.ingress.seal()
    assert a.conflicts == int(different)
    assert a.inside == 0
    assert [kind for _, kind in a.order_events] == (['conflict'] if different else [])


def _numbered(n, width, key=False, gaps=False):
    def ue(value):
        digits = format(value + 1, 'b')
        return '0' * (len(digits) - 1) + digits

    def body(bits):
        bits += '1'
        return int(bits.ljust((len(bits) + 7) // 8 * 8, '0'), 2).to_bytes((len(bits) + 7) // 8, 'big')

    # Baseline, progressive, POC type 2, one reference, cropped flag and VUI absent.
    settings = b'\0\0\1\x67\x42\0\x1e' + body(ue(0) + ue(width - 4) + ue(2) + ue(1)
                                                  + str(int(gaps)) + ue(9) + ue(8) + '1100')
    header = settings + PPS + b'\0\0\1\x65' if key else b'\0\0\1\x41'
    return header + body(ue(0) + ue(2 if key else 0) + ue(0) + format(n, '0%db' % width))


@pytest.mark.parametrize('width', [4, 5, 8])
@pytest.mark.parametrize('gap,permitted', [(0, False), (1, False), (1, True), ('modulus', False)])
def test_picture_numbers_are_interval_evidence(tmp_path, width, gap, permitted):
    from gui.recv.loss import assess

    from gui.recv.session import ReceiveSession

    ledger = Ingress(waiting=lambda: ([], 0), unfinished=lambda: [])
    rx = ReceiveSession(SimpleNamespace(ingress=ledger), folder=tmp_path)
    rx.phase = 'live'
    assert rx.set_record(True)[0]
    a = ledger._interval
    modulus = 1 << width
    missing = modulus if gap == 'modulus' else gap
    for index in range(modulus + 2):
        pos = ledger.step()
        ledger.give(pos, pos, size=100)
        number = (index + (missing if index else 0)) % modulus
        rx._on_unit(_numbered(number, width, index == 0, permitted), index / 100)
    rx.stop()
    rx._finish()
    assert a.admitted == modulus + 2 and a.inside == 0
    if gap == 1 and not permitted:
        assert assess(a, coverage=True, end_proven=True).verdict != 'saved'
        assert a.frame_breaks == [(0.01, 0, 2, modulus)]
    else:
        assert assess(a, coverage=True, end_proven=True).verdict == 'saved'
    # Even a whole modulus of loss can be invisible without independent coverage.
    assert assess(a).verdict != 'saved'
