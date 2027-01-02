"""DJI Goggles 3 LiveView over the OTG / RNDIS USB link: the UDP session layer.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

When the goggles are set to *OTG Wired Connection to Computer*, they
enumerate as a RNDIS network adapter and stream their liveview to the computer over
UDP: the computer is 192.168.60.1, the goggles 192.168.60.2:9003. This module is the
session layer of that stream -- a faithful port of goggle-3-liveview's
``LiveProtocol.cs`` (knpuma, MIT; notice in ``goggle-3-liveview-LICENSE.txt``), the
session that project runs on Windows, macOS and Linux.

The receiver picks a random 16-bit session id and sends a 48-byte handshake to the
goggles. The goggles answers with a confirmation (packet type 0) and then streams the
liveview as H.264 Annex-B. The video is cut into units; each unit is split into at
most 127 UDP packets (packet type 2) that may arrive out of order or be retransmitted.
The receiver reassembles each unit from its parts and acknowledges the last packet of
every unit (packet type 4).

Every packet starts with the same 8-byte header (little-endian):

    [0:2]  total packet length | 0x8000
    [2:4]  session id
    [4:6]  sequence number (video only; a unit's part p carries base + p*8, mod 65536)
    [6]    packet type: 0 confirmed, 2 video, 4 acknowledgement
    [7]    XOR of bytes [0:7] -- the checksum of the seven bytes before it

A video packet carries its part index and its unit's part count in bytes 17..19 and
its payload from byte 20 on. Because a unit's part p has sequence ``base + p*8``, the
key ``(sequence & 0xfff8) - p*8`` (mod 65536) is the same for every part of a unit and
survives the sequence wrapping past 65535.

The receiver is single-threaded, like the reference implementation.
"""
import hashlib
import random
import struct
from collections import deque, namedtuple

from gui.recv.ingress import Ingress, Lost

#: What one accepted datagram produced: a whole video unit (or None), the
#: acknowledgement packet to send back for it (or None), and whether this datagram
#: was the goggles' handshake confirmation.
PacketResult = namedtuple('PacketResult', 'video acknowledgement confirmed')


class _Unit:
    """One video unit being reassembled from its parts."""

    __slots__ = ('parts', 'received', 'complete', 'counted', 'first', 'last', 'passed')

    def __init__(self, count):
        self.first = self.last = self.passed = None     # positions of its parts (gui/recv/ingress.py)
        self.parts = [None] * count
        self.received = 0
        self.complete = False
        self.counted = False    # already in dropped_units (see abandon_unfinished)


class LiveProtocol:
    """Reassembles the goggles' LiveView UDP stream into H.264 Annex-B bytes.

    A completed unit keeps only a dedup marker (its payload is dropped); at most 32
    units are kept and the oldest is evicted first, so a unit whose parts never all
    arrive is forgotten rather than leaking memory.
    """

    _MAX_UNITS = 32

    def __init__(self, session=None, ingress=None):
        # 1..0xFFFE: never 0 or 0xFFFF (docs/research/goggles-liveview-bitrate.md, hardening note)
        self._session = session if session is not None else random.randint(1, 0xFFFE)
        self._units = {}
        self._order = deque()
        self.video_bytes = 0
        self.dropped_units = 0      # forgotten before all their parts arrived
        self._ingress = ingress if ingress is not None else Ingress()
        self.completed = None       # (first, last, passed) positions of the unit accept() returned last

    @property
    def session(self):
        return self._session

    @staticmethod
    def header_xor(data):
        """The checksum byte: the XOR of the first seven bytes."""
        r = 0
        for i in range(7):
            r ^= data[i]
        return r

    def create_handshake(self):
        """The 48-byte subscription packet that starts (and renews) the session."""
        b = bytearray((
            0x30, 0x80, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
            0xd0, 0xe9, 0x64, 0x00, 0x64, 0x00, 0xc0, 0x05,
            0x14, 0x00, 0x00, 0x0a, 0x00, 0x64, 0x00, 0x64,
            0x00, 0xc0, 0x05, 0x14, 0x00, 0x00, 0x64, 0x00,
            0x14, 0x00, 0x64, 0x00, 0xc0, 0x05, 0x14, 0x00,
            0x00, 0x64, 0x00, 0x01, 0x01, 0x04, 0x0a, 0x02,
        ))
        b[2:4] = struct.pack('<H', self._session)
        b[7] = self.header_xor(b)
        return bytes(b)

    def _create_ack(self, sequence):
        """The 30-byte type-4 packet that acknowledges a unit's last part."""
        b = bytearray((
            0x1e, 0x80, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00,
            0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xd0, 0xe9,
            0xd0, 0xe9, 0x00, 0x00, 0xd0, 0xe9, 0xd8, 0xe9,
            0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        ))
        b[2:4] = struct.pack('<H', self._session)
        b[8:10] = struct.pack('<H', sequence)
        b[10:12] = struct.pack('<H', sequence)
        b[7] = self.header_xor(b)
        return bytes(b)

    def accept(self, message):
        """Feed one received UDP datagram; see the module docstring for the layout.

        Returns a :class:`PacketResult`. ``video`` is the reassembled H.264 Annex-B
        bytes of a whole unit (None until every part of a unit has arrived);
        ``acknowledgement`` is the packet to send back for this datagram (None when
        there is nothing to acknowledge); ``confirmed`` is True only for the goggles'
        handshake confirmation. A datagram that is short, corrupted, for another
        session, or not a video packet is ignored.
        """
        n = len(message)
        if n < 8:
            return PacketResult(None, None, False)
        if (struct.unpack_from('<H', message, 0)[0] & 0x7fff) != n:
            return PacketResult(None, None, False)
        if struct.unpack_from('<H', message, 2)[0] != self._session:
            return PacketResult(None, None, False)
        if message[7] != self.header_xor(message):
            return PacketResult(None, None, False)
        ptype = message[6]
        if ptype == 0:
            return PacketResult(None, None, True)
        if ptype != 2 or n < 20:
            return PacketResult(None, None, False)
        count = message[17] & 0x7f
        part = (message[17] >> 7) | (message[18] << 1) | (message[19] << 9)
        if count == 0 or part >= count:
            return PacketResult(None, None, False)
        sequence = struct.unpack_from('<H', message, 4)[0]
        key = ((sequence & 0xfff8) - part * 8) & 0xffff
        position = self._ingress.step()
        unit = self._units.get(key)
        if unit is None:
            if len(self._units) >= self._MAX_UNITS:
                gone = self._units.pop(self._order.popleft())
                if not (gone.complete or gone.counted):     # an already-counted unit is not counted twice
                    self.dropped_units += 1
                if not gone.complete:
                    self._ingress.lose(self._lost('parts', gone, position))
            unit = _Unit(count)
            unit.first = position
            self._units[key] = unit
            self._order.append(key)
        if len(unit.parts) != count:
            self._ingress.conflict()
            return PacketResult(None, None, False)
        ack = self._create_ack(sequence) if part + 1 == count else None
        if unit.complete or unit.parts[part] is not None:
            payload = bytes(message[20:])
            if unit.complete:
                payload = hashlib.sha256(payload).digest()
            if unit.parts[part] != payload:
                self._ingress.conflict()
            return PacketResult(None, ack, False)
        unit.parts[part] = bytes(message[20:])
        self.video_bytes += n - 20
        unit.received += 1
        unit.last = position
        if unit.received != count:
            return PacketResult(None, ack, False)
        frame = b''.join(unit.parts)
        if unit.counted:
            self.dropped_units -= 1               # it completed after all: not a lost unit
            unit.counted = False
        # Keep only bounded fingerprints for the existing 32-unit dedup window.
        unit.parts = [hashlib.sha256(data).digest() for data in unit.parts]
        unit.complete = True
        self.completed = (unit.first, unit.last, unit.passed)
        for older in self._order:
            if older == key:
                break
            waiting = self._units[older]
            if not waiting.complete and waiting.passed is None:
                waiting.passed = position       # a unit that began after it is whole: it is overdue from here on
        return PacketResult(frame, ack, False)

    @staticmethod
    def _lost(kind, unit, passed):
        return Lost(kind, unit.first, unit.last, unit.passed or passed, unit.received, len(unit.parts))

    def unfinished(self):
        """The units still missing parts, oldest first, as gui/recv/ingress.py Lost: 'late' when a newer unit is whole
        already, else 'tail'. Nothing is changed or counted by asking."""
        return [self._lost('late' if unit.passed else 'tail', unit, None)
                for unit in (self._units[key] for key in self._order) if not unit.complete]

    def discard(self):
        """This instance is about to be replaced: its unfinished units are lost to the interval they came in."""
        for key in self._order:
            if not self._units[key].complete:
                self._ingress.lose(self._lost('restart', self._units[key], self._ingress.position))

    def abandon_unfinished(self):
        """Provisionally count the units still missing parts that entered the cache before a
        unit that has completed. They may still complete later. A unit is otherwise counted
        only when it is evicted, so a stream that ends, or is asked for again, would forget
        these silently. Counted units stay in place, never deleted, so a part that arrives
        late joins what had already arrived: if the unit then completes it is delivered
        exactly like any late unit and its count is taken back. Units that entered after the
        last completed one are not counted. Returns how many this call newly counted, not a
        net figure: a caller that discards this instance right after can add it to its own
        total; one that goes on feeding the same instance must follow the ``dropped_units``
        deltas instead, because a late completion takes counts back out of it."""
        keys = list(self._order)
        done = [i for i, key in enumerate(keys) if self._units[key].complete]
        if not done:
            return 0                       # nothing completed: every unit may still be in flight
        lost = [key for key in keys[:done[-1]]
                if not (self._units[key].complete or self._units[key].counted)]
        for key in lost:
            self._units[key].counted = True     # kept for its parts and against a second count
        self.dropped_units += len(lost)
        return len(lost)
