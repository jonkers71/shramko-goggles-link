"""Controllable terminal failures. No UI, discovery or network."""
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gui.recv import api, rawwriter, session


@pytest.mark.parametrize('failure', [None, RuntimeError('finisher fault')])
def test_unexpected_finisher_exit_is_reported(tmp_path, monkeypatch, failure):
    rx = session.ReceiveSession(None, folder=tmp_path)
    rx.phase = 'live'
    gate, release = threading.Event(), threading.Event()

    def exit_early(job):
        gate.set()
        assert release.wait(5)
        if failure:
            raise failure

    monkeypatch.setattr(rx, '_finish_interval', exit_early)
    try:
        assert rx.set_record(True)[0] and gate.wait(3)
        video = b'\0\0\0\1\x67\x42\0\x1e\0\0\0\1\x65\x80'
        rx._on_unit(video, 0)
        job = rx._current
        release.set()
        assert job.done.wait(3)
        assert not rx.snapshot()['recording']
        row, = rx.snapshot()['recordings']
        assert row['result'] == 'failed'
        assert ('finisher fault' if failure else 'without a result') in row['detail']
        assert job.value._writer.wait_done()[0]
        assert Path(row['file']).read_bytes() == video
    finally:
        release.set()
        rx._finish()
    assert not rawwriter._OPERATIONS


def test_change_folder_during_run_is_for_next_start(tmp_path, monkeypatch):
    next_folder = str(tmp_path / 'next')
    opened = []
    app = api.ReceiveApi(folder=tmp_path, settings_base=tmp_path, dialog=lambda _: next_folder,
                         opener=opened.append, net_status=lambda: 'ready', tg_present=lambda: False)
    app._rx = session.ReceiveSession(SimpleNamespace(name='fake'), folder=tmp_path)
    app._rx.phase = 'live'
    app._rx.running = Mock(return_value=True)
    monkeypatch.setattr(api, 'save_folder', lambda *_: False)
    answer = app.choose_folder()
    assert not answer['ok'] and next_folder in answer['detail']
    assert app.state()['folder'] == str(tmp_path)
    assert app.open_folder()['ok'] and opened == [str(tmp_path)]
    app._rx.running.return_value = False
    assert app.folder == next_folder
