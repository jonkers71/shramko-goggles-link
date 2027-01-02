"""Offline CLI boundaries. No socket, device, encoder or video decoder."""
import os
from unittest.mock import Mock

import pytest

import recv
from gui.recv import rawwriter
from test_recv_ingress import IDR as VIDEO


def test_an_empty_recording_cannot_delete_a_replacement(tmp_path):
    path = tmp_path / 'empty.h264'
    rec = recv._Recorder(path)
    finish = rec._writer.wait_done

    def replace_after_close(deadline=None):
        result = finish(deadline)
        if deadline is not None:
            other = tmp_path / 'other'
            other.write_bytes(b'belongs to someone else')
            os.replace(other, path)
        return result

    rec._writer.wait_done = replace_after_close
    rec.close()
    assert path.read_bytes() == b'belongs to someone else'


@pytest.mark.parametrize('failure', [None, MemoryError('allocation')])
def test_console_offer_failure_has_an_exit_status(tmp_path, monkeypatch, capsys, failure):
    sock = Mock()
    sink = Mock(url='fake', units=2, dropped=0, format=next(iter(recv.FORMAT_NAMES)))
    monkeypatch.setattr(recv, '_link_address', lambda *args: 'fake')
    monkeypatch.setattr(recv, '_open_socket', lambda *args: sock)

    def feed(sock, rec, duration, timeout, streams):
        recv._deliver(VIDEO, 0, rec, streams)
        if failure:
            rec._writer.offer = Mock(side_effect=failure)
        recv._deliver(VIDEO, 1, rec, streams)
        return 0

    monkeypatch.setattr(recv, '_receive', feed)
    path = tmp_path / 'cli.h264'
    code = recv.record_live('fake', 0, 0, path, 1, 1, [sink])
    output = capsys.readouterr().out
    sock.close.assert_called_once()
    sink.close.assert_called_once()
    assert sink.write.call_count == 2
    if failure:
        assert code == 1 and 'allocation' in output and 'Raw recorded' not in output
        assert path.read_bytes() == VIDEO
    else:
        assert code == 0 and 'Raw recorded' in output
        assert path.read_bytes() == VIDEO * 2


def test_cli_reservation_covers_the_open_file(tmp_path):
    active = [recv._Recorder(tmp_path / ('video%d.h264' % i)) for i in range(rawwriter.STUCK_WRITERS_MAX)]
    try:
        for rec in active:
            assert rec._writer.owner.ready.wait(1)
        with pytest.raises(OSError):
            extra = recv._Recorder(tmp_path / 'fourth.h264')
            extra.close()
    finally:
        for rec in active:
            rec.close()
    assert not (tmp_path / 'fourth.h264').exists()
    recv._Recorder(tmp_path / 'retry.h264').close()
