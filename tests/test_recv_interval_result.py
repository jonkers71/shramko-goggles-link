"""Fake datagrams through the UDP parser. Stop before eviction, then force eviction during B."""
import struct
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gui.recv.live_protocol import LiveProtocol
from gui.recv.session import ReceiveSession
from gui.recv.source import UdpLiveSource


def packet(n, parts=1):
    data = bytearray(20) + b'\x00\x00\x00\x01\x67\x42\x00\x1e\x00\x00\x00\x01\x65\x80'
    struct.pack_into('<HHH', data, 0, len(data), 42, n * 8)
    data[6], data[17] = 2, parts
    data[7] = LiveProtocol.header_xor(data)
    return bytes(data)


@pytest.mark.parametrize('next_whole, result', [(True, 'incomplete'), (False, 'unknown')])
def test_a_gap_is_assessed_at_its_own_cut(tmp_path, next_whole, result):
    source = UdpLiveSource(platform='test')
    source._protocol._session = 42
    rx = ReceiveSession(source, folder=tmp_path)
    rx.phase = 'live'

    def send(data):
        source._sock = SimpleNamespace(send=lambda _: None, recv=lambda _: data)
        unit = source.read()
        if unit is not None:
            rx._on_unit(unit, time.monotonic())

    assert rx.set_record(True)[0]
    send(packet(0))
    send(packet(1, 2))
    if next_whole:
        send(packet(3))
    rx.set_record(False)
    assert rx._jobs[0].done.wait(3)
    assert rx.set_record(True)[0]
    for i in range(4, 42):
        send(packet(i))
    rx._finish()
    first, second = rx.snapshot()['recordings']
    assert source.dropped == 1
    assert first['result'] == result
    assert second['result'] == 'unknown'
    assert Path(first['file']).read_bytes() == packet(0)[20:] * (1 + int(next_whole))
    if next_whole:
        assert '.incomplete.' in first['file']
    assert Path(second['file']).read_bytes() == packet(0)[20:] * 38
