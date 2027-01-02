"""Album playback on the PC (gui/recv/playback.py): the goggles' log -> the same file from a local copy.

The log excerpts in tests/fixtures/recv_playback_*.txt are real (DJI Goggles 3, firmware 01.00.16.00, 18.12.2026):
`_full` = a file played to its end, `_exit` = BACK out of the player. No adb and no ffmpeg run here: adb, the copy
and ffmpeg are fakes.
"""
import io
import json
import re
import threading
import time
from pathlib import Path

import pytest

from gui.recv import playback as pb
from gui.recv.preview import FrameHub, preview_command

FIX = Path(__file__).parent / 'fixtures'
I18N = Path(__file__).resolve().parent.parent / 'gui' / 'ui' / 'i18n'
CLIP = '/mnt/media_rw/sdcard0/DCIM/100MEDIA/DJI_0294.MOV'
_STAMP = re.compile(r'^\d\d-\d\d (\d\d):(\d\d):(\d\d\.\d{3}) ')


def _lines(name):
    return (FIX / name).read_text(encoding='utf-8').splitlines()


def _stamp(line):
    h, m, s = _STAMP.match(line).groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def _time_line(ms):
    return ('12-18 15:11:22.496 I/DUSS70  ( 2397): [app_utils] player_listener() line 227: gs_player: '
            'msg:MEDIA_NOTIFY_TIME, cur time:%d ms, Fps: 60 fps' % ms)


def _play_line(path):
    return '12-18 15:11:21.838 I/DUSS4A  ( 2397): trace: "[player]to play file", "%s"' % path


EXIT_LINE = '12-18 15:12:21.222 I/DUSS4A  ( 2397): trace: "[player] WorkMode changed to ", 1'
END_LINE = '12-18 15:11:51.350 I/DUSS4A  ( 2397): trace: "[player] play to the end of file, wait to replay or exit"'


# -- the parser on the real log ---------------------------------------------------------------------------------------
def test_the_parser_reads_start_positions_and_end_of_a_real_capture():
    lines = _lines('recv_playback_full.txt')
    events = [e for e in map(pb.parse_line, lines) if e]
    assert [e for e in events if e[0] == 'play'] == [('play', CLIP)]
    times = [e[1] for e in events if e[0] == 'time']
    assert times[0] == 25 and times[-1] == 29095 and times == sorted(times)
    assert len(times) == sum('gs_player: msg:MEDIA_NOTIFY_TIME' in x for x in lines)   # DjiPlayerClient's not taken
    assert ('end', None) in events and ('exit', None) not in events
    assert pb.parse_line('trace: "[player] WorkMode changed to ", 8') is None               # the player's own mode


def test_the_exit_capture_is_an_exit_and_its_eos_line_is_not_an_end():
    events = [e for e in map(pb.parse_line, _lines('recv_playback_exit.txt')) if e]
    assert ('exit', None) in events and all(e[0] == 'exit' for e in events), events


def test_the_state_follows_the_real_capture_by_its_own_clock():
    t = pb.Tracker()
    seen = []
    for line in _lines('recv_playback_full.txt') + _lines('recv_playback_exit.txt'):
        now = _stamp(line)
        event = pb.parse_line(line)
        if event:
            t.feed(event, now)
        if not seen or seen[-1] != t.state:
            seen.append(t.state)
    assert seen[:4] == ['idle', 'loading', 'playing', 'ended'] and seen[-1] == 'idle', seen
    assert t.seeks == 1          # the excerpt leaves 29 s of lines out: a pause, then a jump (a seek)


# -- the state machine ------------------------------------------------------------------------------------------------
def _playing(at=100.0):
    t = pb.Tracker()
    t.feed(('play', CLIP), at)
    t.feed(('time', 0), at)
    return t


def test_start_then_positions_play_and_the_position_follows_the_clock():
    t = pb.Tracker()
    t.feed(('play', CLIP), 100.0)
    assert (t.state, t.path) == ('loading', CLIP)
    for i in range(1, 50):
        t.feed(('time', i * 11), 100.0 + i * 0.011)
    assert t.state == 'playing' and t.seeks == 0
    assert t.position(100.0 + 49 * 0.011 + 0.2) == pytest.approx(0.539 + 0.2)


def test_a_position_that_stands_still_is_a_pause_and_moving_again_resumes():
    t = _playing()
    t.feed(('time', 1000), 101.0)
    t.tick(101.3)
    assert t.state == 'playing'
    t.tick(101.41)
    assert t.state == 'paused' and t.position(105.0) == 1.0
    t.feed(('time', 1000), 103.0)                                   # the same position again: still paused
    assert t.state == 'paused'
    t.feed(('time', 1011), 106.0)
    assert t.state == 'playing' and t.seeks == 0


def test_a_jump_is_a_seek_and_small_jitter_is_not():
    t = _playing()
    for i in range(1, 11):
        t.feed(('time', i * 100), 100.0 + i * 0.1)
    t.feed(('time', 1300), 101.0)                                   # 0.3 s from where it should be: jitter
    assert t.seeks == 0
    t.feed(('time', 9000), 101.05)
    assert t.seeks == 1 and t.position(101.05) == 9.0
    t.feed(('time', 2000), 101.06)                                  # back
    assert t.seeks == 2


def test_the_end_holds_and_the_exit_goes_idle():
    t = _playing()
    t.feed(('time', 29095), 129.0)
    t.feed(('end', None), 129.1)
    t.feed(('time', 29095), 129.2)
    assert t.state == 'ended' and t.position(200.0) == pytest.approx(29.095)
    t.feed(('exit', None), 130.0)
    assert (t.state, t.path) == ('idle', '')


def test_positions_of_a_file_whose_start_was_not_seen_are_ignored():
    t = pb.Tracker()
    t.feed(('time', 5000), 1.0)
    t.feed(('end', None), 2.0)
    assert t.state == 'idle'


# -- the path from the log is untrusted -------------------------------------------------------------------------------
@pytest.mark.parametrize('path', [
    CLIP, '/mnt/media_rw/sdcard0/DCIM/100MEDIA/dji_0001.mp4', '/mnt/media_rw/sdcard0/DCIM/My clip (2)+x-y.Mov'])
def test_plain_files_on_the_card_are_accepted(path):
    assert pb.safe_path(path) == path


@pytest.mark.parametrize('path', [
    '/mnt/media_rw/sdcard0/DCIM/a.MOV; rm -rf /', '/mnt/media_rw/sdcard0/$(reboot).MOV',
    '/mnt/media_rw/sdcard0/`reboot`.MOV', "/mnt/media_rw/sdcard0/a'b.MOV", '/mnt/media_rw/sdcard0/a"b.MOV',
    '/mnt/media_rw/sdcard0/../../data/x.MOV', '/mnt/media_rw/sdcard0/DCIM/..MOV',
    '/mnt/media_rw/sdcard0//DCIM/a.MOV', '/data/local/tmp/a.MOV', '/mnt/media_rw/sdcard1/a.MOV',
    '/mnt/media_rw/sdcard0/a.MOV.sh', '/mnt/media_rw/sdcard0/a.MOV\nb', '/mnt/media_rw/sdcard0/a|b.MOV',
    '/mnt/media_rw/sdcard0/' + 'a' * 180 + '.MOV', 'mnt/media_rw/sdcard0/a.MOV', '', None, b'/mnt/x.MOV'])
def test_hostile_paths_are_refused(path):
    assert pb.safe_path(path) is None
    with pytest.raises(ValueError):
        pb.shell_quote(path)


def test_a_refused_start_stays_idle_and_says_file_not_shown_without_touching_adb(tmp_path):
    goggles = FakeGoggles()
    w = _watcher(tmp_path, goggles)
    w.handle(_play_line('/mnt/media_rw/sdcard0/x.MOV; reboot'), 1.0)
    view = w.view()
    assert w.tracker.state == 'idle' and view['message'] == '' and view['detail'].startswith('file not shown')
    assert 'reboot' not in view['detail'] and goggles.cmds == [] and goggles.pulls == []
    w.handle(EXIT_LINE, 2.0)
    assert w.view() is None


def test_the_only_shell_command_quotes_the_path_and_pull_gets_it_as_one_argument():
    goggles = FakeGoggles()
    assert pb.remote_stat(goggles, CLIP) == (1000, 1734530000)
    assert goggles.cmds == ["stat -c '%%s %%Y' '%s'" % CLIP]
    from gui.recv.source import ServiceGoggles

    class Adb:
        adb = 'C:/adb/adb.exe'

        def _target(self):
            return ['-t', '7']
    spaced = '/mnt/media_rw/sdcard0/DCIM/My clip (2).MOV'
    argv = pb.pull_argv(ServiceGoggles(Adb()), spaced, 'C:/cache/x.part')
    assert argv == ['C:/adb/adb.exe', '-t', '7', 'pull', spaced, 'C:/cache/x.part']
    with pytest.raises(ValueError):
        pb.pull_argv(ServiceGoggles(Adb()), '/mnt/media_rw/sdcard0/$(x).MOV', 'C:/cache/x.part')


# -- the copy ---------------------------------------------------------------------------------------------------------
class FakeGoggles:
    def __init__(self, size=1000, mtime=1734530000):
        self.size, self.mtime = size, mtime
        self.cmds, self.pulls, self.logcats = [], [], []
        self.log = b''

    def shell(self, cmd):
        self.cmds.append(cmd)
        return '%d %d\r\n' % (self.size, self.mtime)

    def exec_out(self, cmd):
        self.logcats.append(cmd)
        return FakeProc(self.log)

    def pull(self, goggles, remote, local, size, progress, cancel):
        self.pulls.append((remote, str(local)))
        with open(local, 'wb') as f:
            f.write(b'x' * (size // 2))
            f.flush()
            if progress is not None:
                progress(50)
            f.write(b'x' * (size - size // 2))


class FakeProc:
    def __init__(self, data=b'', argv=None, exit_code=None):
        self.argv = argv
        self.stdout = io.BytesIO(data)
        self.returncode = exit_code
        self.killed = False

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed, self.returncode = True, -9

    terminate = kill

    def wait(self, timeout=None):
        return self.returncode


def test_adb_pull_reports_progress_from_the_growing_file_and_an_error_exit_fails(tmp_path):
    local = tmp_path / 'a.part'
    steps = []

    class Pull(FakeProc):
        def poll(self):
            if self.returncode is None:
                with open(local, 'ab') as f:
                    f.write(b'x' * 250)
                if local.stat().st_size >= 1000:
                    self.returncode = 0
            return self.returncode

    seen = []
    pb.adb_pull(object.__new__(_GogglesWithAdb), CLIP, local, 1000, steps.append, threading.Event(),
                popen=lambda argv, **kw: seen.append(argv) or Pull(), poll_s=0)
    assert seen[0][-3:] == ['pull', CLIP, str(local)] and steps == [25, 50, 75]
    with pytest.raises(OSError, match='exit code 1'):
        pb.adb_pull(object.__new__(_GogglesWithAdb), CLIP, local, 1000, None, threading.Event(),
                    popen=lambda argv, **kw: FakeProc(exit_code=1), poll_s=0)


class _GogglesWithAdb:
    class _adb:
        adb = 'adb'

        @staticmethod
        def _target():
            return ['-t', '1']


def test_fetch_copies_once_and_reuses_the_copy_until_the_file_changes(tmp_path):
    goggles = FakeGoggles()
    got = []
    a = pb.fetch(goggles, CLIP, tmp_path, progress=got.append, pull=goggles.pull)
    assert a.stat().st_size == 1000 and got[-1] == 100 and len(goggles.pulls) == 1
    assert 'DJI_0294' not in a.name and goggles.pulls[0][1].endswith('.part')
    assert pb.fetch(goggles, CLIP, tmp_path, pull=goggles.pull) == a and len(goggles.pulls) == 1
    goggles.mtime += 1                                              # re-recorded under the same name
    b = pb.fetch(goggles, CLIP, tmp_path, pull=goggles.pull)
    assert b != a and len(goggles.pulls) == 2


def test_a_short_copy_is_deleted_and_fails(tmp_path):
    goggles = FakeGoggles()

    def short(g, remote, local, size, progress, cancel):
        Path(local).write_bytes(b'x' * 10)
    with pytest.raises(OSError, match='10 of 1000'):
        pb.fetch(goggles, CLIP, tmp_path, pull=short)
    assert list(tmp_path.iterdir()) == []


def test_the_cache_key_hides_the_name_and_changes_with_size_and_time():
    a = pb.cache_name(CLIP, 1000, 5)
    assert re.fullmatch(r'[0-9a-f]{40}\.mov', a)
    assert a != pb.cache_name(CLIP, 1001, 5) != pb.cache_name(CLIP, 1000, 6)
    assert pb.cache_name(CLIP.replace('.MOV', '.MP4'), 1000, 5).endswith('.mp4')
    assert pb.cache_dir({'LOCALAPPDATA': 'C:/L'}) == Path('C:/L/ShramkoGogglesLink/playback-cache')


def test_the_lru_deletes_the_oldest_copies_only_and_only_its_own_files(tmp_path):
    import os
    names = [pb.cache_name(CLIP, i, 1) for i in range(4)]
    for i, name in enumerate(names):
        (tmp_path / name).write_bytes(b'x' * 100)
        os.utime(tmp_path / name, (1000 + i, 1000 + i))
    (tmp_path / 'notes.txt').write_bytes(b'x' * 500)
    (tmp_path / ('0' * 40 + '.mov.bak')).write_bytes(b'x' * 500)
    (tmp_path / 'sub').mkdir()
    pb.prune(tmp_path, 250, keep=(tmp_path / names[0],))
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == sorted([names[0], names[3], 'notes.txt', '0' * 40 + '.mov.bak', 'sub'])
    assert pb.CACHE_LIMIT == 8 * 1024 ** 3


# -- ffmpeg -----------------------------------------------------------------------------------------------------------
def test_the_ffmpeg_command_starts_at_the_position_at_its_own_speed_with_the_preview_settings():
    cmd = pb.playback_command('ffmpeg', 'C:/c/x.mov', 12.3456)
    assert cmd[cmd.index('-ss') + 1] == '12.346' and cmd.index('-ss') < cmd.index('-re') < cmd.index('-i')
    assert cmd[cmd.index('-i') + 1] == 'C:/c/x.mov' and '-an' in cmd
    live = preview_command('ffmpeg')
    assert cmd[cmd.index('-map'):] == live[live.index('-map'):]
    assert pb.playback_command('ffmpeg', 'x', -2)[pb.playback_command('ffmpeg', 'x', -2).index('-ss') + 1] == '0.000'


# -- the watcher end to end (fake adb, fake copy, fake ffmpeg) --------------------------------------------------------
def _mpjpeg(*jpegs):
    return b''.join(b'--ffmpeg\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n' % (len(j), j)
                    for j in jpegs)


class Clock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def _watcher(tmp_path, goggles, clock=None, procs=None):
    procs = [] if procs is None else procs

    def popen(argv, **kw):
        p = FakeProc(_mpjpeg(b'J1', b'J2'), argv)
        procs.append(p)
        return p
    return pb.PlaybackWatcher(lambda: goggles, 'ffmpeg', FrameHub(), folder=tmp_path / 'cache',
                              clock=clock or Clock(), popen=popen, pull=goggles.pull, retry_s=0.05, tick_s=0.01)


def _wait(cond, s=5.0):
    end = time.monotonic() + s
    while not cond():
        assert time.monotonic() < end, 'timed out'
        time.sleep(0.01)


def _start_of(proc):
    return float(proc.argv[proc.argv.index('-ss') + 1])


def test_the_watcher_copies_then_plays_follows_seek_and_pause_and_stops_on_exit(tmp_path):
    goggles, clock, procs = FakeGoggles(), Clock(), []
    w = _watcher(tmp_path, goggles, clock, procs)
    w.handle(_play_line(CLIP))
    _wait(lambda: w.view()['message'] == pb.SHOWING)
    assert w.view() == {'active': True, 'message': pb.SHOWING, 'vars': {'name': 'DJI_0294.MOV'}, 'detail': ''}
    assert procs == []                                              # loading: nothing to play yet
    w.handle(_time_line(2000))
    assert len(procs) == 1 and _start_of(procs[0]) == 2.0
    _wait(lambda: w.hub.frames == 2)
    for i in range(1, 6):                                           # playing on: the same ffmpeg
        clock.now += 0.1
        w.handle(_time_line(2000 + i * 100))
    assert len(procs) == 1
    clock.now += 0.01
    w.handle(_time_line(15000))                                     # seek
    assert len(procs) == 2 and procs[0].killed and _start_of(procs[1]) == 15.0
    _wait(lambda: w.hub.frames == 4)
    clock.now += 0.5
    w.handle(b'')                                                   # nothing new for 0.5 s: paused
    assert w.tracker.state == 'paused' and procs[1].killed and w.hub.frames == 4 and not w.hub.closed
    clock.now += 2
    w.handle(_time_line(15050))                                     # resumes: again from the position
    assert len(procs) == 3 and _start_of(procs[2]) == 15.05
    w.handle(END_LINE)
    assert procs[2].killed and w.view()['active']                   # the last picture stays
    w.handle(EXIT_LINE)
    assert w.view() is None and all(p.killed for p in procs) and len(goggles.pulls) == 1


def test_the_watcher_starts_again_when_its_picture_drifts(tmp_path):
    goggles, clock, procs = FakeGoggles(), Clock(), []
    w = _watcher(tmp_path, goggles, clock, procs)
    w.handle(_play_line(CLIP))
    _wait(lambda: w.view()['message'] == pb.SHOWING)
    w.handle(_time_line(1000))
    _wait(lambda: w.hub.frames == 2)
    for i in range(1, 21):                                          # 2 s in step: the same ffmpeg
        clock.now += 0.1
        w.handle(_time_line(1000 + i * 100))
    assert len(procs) == 1
    w._player.first_at += 0.8                                       # the PC's picture is 0.8 s behind
    clock.now += 0.1
    w.handle(_time_line(3100))
    assert len(procs) == 2 and procs[0].killed and _start_of(procs[1]) == 3.1


def test_the_copy_shows_its_progress_and_a_failed_copy_says_why(tmp_path):
    goggles = FakeGoggles()
    gate, go = threading.Event(), threading.Event()

    def slow(g, remote, local, size, progress, cancel):
        progress(42)
        gate.set()
        go.wait(5)
        raise OSError('adb pull ended with exit code 1')
    goggles.pull = slow
    w = _watcher(tmp_path, goggles)
    w.handle(_play_line(CLIP))
    gate.wait(5)
    assert w.view() == {'active': False, 'message': pb.COPYING, 'vars': {'pct': 42}, 'detail': ''}
    go.set()
    _wait(lambda: w.view()['message'] == '')
    assert w.view()['detail'] == 'file not shown (DJI_0294.MOV): adb pull ended with exit code 1'


def test_the_watcher_thread_reads_the_log_without_clearing_it(tmp_path):
    goggles = FakeGoggles()
    goggles.log = '\n'.join(_lines('recv_playback_full.txt')).encode('ascii') + b'\n'
    w = _watcher(tmp_path, goggles)
    w.start()
    try:
        _wait(lambda: len(goggles.logcats) >= 2 and goggles.pulls)  # the log ended: idle, then read again
    finally:
        w.stop()
    assert set(goggles.logcats) == {'logcat -v time -T 1'} and len(goggles.pulls) >= 1
    assert w.view() is None and not w._thread.is_alive()


# -- the session and the tab ------------------------------------------------------------------------------------------
class FakePreview:
    def close(self, wait=3.0):
        pass


class FakeView:
    def __init__(self, view):
        self._view = view
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self, wait=5.0):
        self.stopped = True

    def view(self):
        return self._view


def test_the_session_shows_the_file_as_live_with_its_words():
    from gui.recv.session import ReceiveSession

    class Src:
        name = 'adb'
    view = {'active': True, 'message': pb.SHOWING, 'vars': {'name': 'DJI_0294.MOV'}, 'detail': ''}
    s = ReceiveSession(Src(), ffmpeg='ffmpeg', folder='.', make_preview=lambda f, h: FakePreview(),
                       make_playback=lambda src, f, hub: FakeView(view))
    s._prepare()
    assert s._playback.started
    s.phase = 'waiting_picture'
    snap = s.snapshot()
    assert (snap['phase'], snap['message'], snap['vars']) == ('live', pb.SHOWING, {'name': 'DJI_0294.MOV'})
    assert snap['preview_url'].startswith('/recv/live.mjpg?k=')
    s._playback._view = {'active': False, 'message': pb.COPYING, 'vars': {'pct': 7}, 'detail': ''}
    snap = s.snapshot()
    assert (snap['phase'], snap['message'], snap['vars']) == ('waiting_picture', pb.COPYING, {'pct': 7})
    s._finish()
    assert s._playback.stopped


def test_only_the_adb_source_gets_a_watcher():
    from gui.recv.session import ReceiveSession

    class Udp:
        name = 'udp'
    s = ReceiveSession(Udp(), ffmpeg='ffmpeg', folder='.', make_preview=lambda f, h: FakePreview(),
                       make_playback=lambda *a: pytest.fail('a watcher for the network source'))
    s._prepare()
    assert s._playback is None and s.snapshot()['vars'] == {}


def test_the_tab_knows_both_messages_in_every_language():
    from gui.recv.api import MESSAGES
    assert pb.SHOWING in MESSAGES and pb.COPYING in MESSAGES
    en = json.loads((I18N / 'en.json').read_text(encoding='utf-8'))
    for path in sorted(I18N.glob('*.json')):
        table = json.loads(path.read_text(encoding='utf-8'))
        assert '{name}' in table[pb.SHOWING] and '{pct}' in table[pb.COPYING], path.stem
        if path.stem != 'en':
            assert table[pb.SHOWING] != en[pb.SHOWING], path.stem
    shell = (I18N.parent / 'shell.html').read_text(encoding='utf-8')
    assert json.dumps(en[pb.COPYING], ensure_ascii=False) in shell


@pytest.mark.parametrize('message', [pb.SHOWING, pb.COPYING])
def test_album_playback_cannot_start_a_recording(tmp_path, message):
    from gui.recv.session import ReceiveSession
    from test_recv_ingress import IDR

    rx = ReceiveSession(None, folder=tmp_path)
    rx.phase = 'live'
    rx._playback = FakeView(dict(active=message == pb.SHOWING, message=message, vars={}, detail=''))
    try:
        ok, reason, detail = rx.set_record(True)
        assert not ok and reason == 'shell.rx_help_album' and 'record' in detail
        assert not rx.snapshot()['recording'] and not rx.snapshot()['recordings']
        assert not list(tmp_path.iterdir())
        view, rx._playback._view = rx._playback._view, None
        assert rx.set_record(True)[0]
        rx._on_unit(IDR, time.monotonic())
        rx._playback._view = view
        assert rx.set_record(False)[0]
    finally:
        rx.stop()
        rx._finish()
    row, = rx.snapshot()['recordings']
    assert row['result'] == 'saved' and Path(row['file']).read_bytes() == IDR
