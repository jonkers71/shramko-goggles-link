"""The Goggles -> PC tab's run log in the window process (G8 59c28050 F2a).

The sending console's run log comes from start_log() in the launcher. The window opens no log of its own: each
PC -> goggles session opens one and closes it when it ends (gui/stream.py _close_log), so between
sessions log_only() wrote nothing and every line of this tab was lost, the service-mode step's own lines with them.

This tab, the receiving CLI and the Mac helper each use a log per Start in the launcher's logs folder.
The same keep-the-last-19 rule as start_log applies, with the same run-*.log pattern. Its path
becomes the launcher's LOG['path'], so Report a problem (gui/report.py) and the 360 tab's lines (gui/goggles.py _log) read
and write the log of this tab's last run, as they do after a PC -> goggles session. While a PC -> goggles session's log is
open (LOG['fh']) lines go there instead, as before. During the service-mode step `capture()` makes this log the
launcher's LOG['fh'] and tees sys.stdout into it, so reach_service_mode's say() and log_only() lines land in it as they
land in the console's log. Nothing here ever raises: a log line never stops a start.
"""
import contextlib
import os
import queue
import sys
import threading
import time
from pathlib import Path

PREFIX, SUFFIX = 'run-', '-recv.log'
KEEP = 19                       # start_log() keeps the last 19 run-*.log files; one rule for both

_LOCK = threading.Lock()
_CUR = {'path': None}
_ORIGIN = threading.local()


def _launcher():
    try:
        import shramko_goggles_link as sl
        return sl
    except Exception:  # noqa: BLE001 - a bare test without the launcher: no log
        return None


def _folder(sl):
    get = getattr(sl, 'logs_folder', None)
    return Path(get()) if callable(get) else None


def _stamp():
    return time.strftime('%H:%M:%S')


def begin(title, launcher=None, *, where='window, Goggles -> PC tab'):
    """A new log for one Start of the tab: header lines (program, Windows, time, `title`), the launcher's LOG['path']
    pointed at it. -> its Path, or None when it cannot be written (then lines go nowhere, as before)."""
    sl = launcher or _launcher()
    if sl is None:
        return None
    try:
        base = _folder(sl)
        if base is None:
            return None
        base.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            for f in sorted(base.glob(PREFIX + '*.log'))[:-KEEP]:     # as start_log: the last 19 and the new one
                f.unlink(missing_ok=True)
            head = []
            for part in ('program_text', 'windows_text'):
                fn = getattr(sl, part, None)
                try:
                    head.append(fn() if callable(fn) else '')
                except Exception:  # noqa: BLE001 - a header line is evidence only
                    pass
            head.append(time.strftime('Started %Y-%m-%d %H:%M:%S') + ' (%s): %s' % (where, title))
            # Separate processes share the folder. Never truncate another Start's log,
            # even if it was created between listing the directory and opening ours.
            stem = time.strftime(PREFIX + '%Y%m%d-%H%M%S') + '-%09d' % (time.time_ns() % 1_000_000_000)
            for n in range(KEEP + 2):
                path = base / (stem + ('-%d' % n if n else '') + SUFFIX)
                try:
                    with open(path, 'x', encoding='utf-8', errors='replace') as fh:
                        fh.write('\n'.join(h for h in head if h) + '\n')
                    break
                except FileExistsError:
                    continue
            else:
                return None
            _CUR['path'] = path
            if not sl.LOG.get('fh'):    # a PC -> goggles session's own log stays the one it reports on
                sl.LOG['path'] = path
        return path
    except Exception:  # noqa: BLE001
        return None


def logged(route, announce, start, *args):
    """One standalone receiver invocation, including setup failures after consent.

    Use the tab's rotation and the launcher's optional, sanitised report input. Never
    tee the video pipe or copy arbitrary URLs, paths, command lines or event payloads.
    Only the generated filename goes into the Mac app's public log.
    """
    sl = _launcher()
    if sl is None:
        return start(*args)
    path = begin('Start', sl, where='Goggles -> ' + route)
    if path is None:
        _CUR['path'] = None
        if not sl.LOG.get('fh'):
            sl.LOG['path'] = None
        return start(*args)
    try:
        announce('Run log: %s' % (path.name if route == 'Mac' else path))
    except Exception:  # noqa: BLE001 - a log notification cannot prevent a Start
        pass
    result = 'interrupted'
    try:
        code = start(*args)
        result = 'exit %s' % code
        return code
    finally:
        try:
            post(line, 'Receiver ' + result, wait=1.0, path=path)
        except Exception:  # noqa: BLE001 - keep the receiver outcome even if its log worker fails
            pass


def _append_existing(path, flags):
    # Another process can rotate the file between is_file and open.
    return os.open(path, (flags & ~os.O_CREAT) | getattr(os, 'O_NOFOLLOW', 0))


def line(text, launcher=None):
    """One line of this tab: to the open PC -> goggles session log if there is one (log_only), else to this tab's log
    of the last Start (opened here when there is none yet)."""
    sl = launcher or _launcher()
    if sl is None:
        return
    try:
        # A queued line belongs to the Start that posted it. Do not redirect
        # it to a later run or recreate a log removed by rotation.
        origin = getattr(_ORIGIN, 'path', None)
        if origin is not None:
            # One worker drains these in order. Never hold the Start lock
            # through a stalled append to a previous run.
            if origin.is_file() and not origin.is_symlink():
                with open(origin, 'a', encoding='utf-8', errors='replace', opener=_append_existing) as fh:
                    fh.write('%s %s\n' % (_stamp(), str(text).rstrip('\n')))
            return
        if sl.LOG.get('fh'):
            sl.log_only(text, mark=False)
            return
        path = _CUR['path'] or begin('(a line before any Start)', sl)
        if path is None:
            return
        with _LOCK, open(path, 'a', encoding='utf-8', errors='replace') as fh:
            fh.write('%s %s\n' % (_stamp(), str(text).rstrip('\n')))
    except Exception:  # noqa: BLE001
        pass


def current():
    """The path of this tab's log of the last Start, or None."""
    return _CUR['path']


@contextlib.contextmanager
def capture(launcher=None):
    """The service-mode step (gui/recv/api.reach_service): the launcher's say() and log_only() lines go to this tab's
    log, as start_log's Tee sends them to the console's. Only when no PC -> goggles session log is open (one cannot
    start meanwhile: the step holds the receive claim). sys.stdout / sys.stderr and LOG are put back afterwards."""
    sl = launcher or _launcher()
    fh = None
    saved = None
    try:
        if sl is not None and not sl.LOG.get('fh'):
            path = _CUR['path'] or begin('(the service-mode step)', sl)
            if path is not None:
                fh = open(path, 'a', encoding='utf-8', errors='replace')
                saved = (sys.stdout, sys.stderr, dict(sl.LOG))
                sl.LOG.update(fh=fh, path=path)
                sys.stdout = sl.Tee(saved[0], fh)
                sys.stderr = sl.Tee(saved[1], fh)
    except Exception:  # noqa: BLE001 - without the capture the step runs as before
        fh = None
    try:
        yield
    finally:
        if saved is not None:
            try:
                sys.stdout, sys.stderr = saved[0], saved[1]
                if sl.LOG.get('fh') is fh:
                    sl.LOG.update(fh=saved[2].get('fh'), console=saved[2].get('console'))
            except Exception:  # noqa: BLE001
                pass
        if fh is not None:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass


_LOG_QUEUE = queue.Queue(256)          # (write-it function, text, landed-event, path), in order
_LOG_LOCK = threading.Lock()
_LOG_THREAD = None


def _log_worker():
    while True:
        fn, text, landed, origin = _LOG_QUEUE.get()
        if fn is None:
            return
        try:
            _ORIGIN.path = origin
            fn(text)
        except Exception:  # noqa: BLE001 - a log line never stops a start (nor a Stop), as before
            pass
        finally:
            _ORIGIN.path = None
            landed.set()


def post(fn, text, wait=0, *, path=None):
    """Hand one run-log line to the one worker; wait until it landed, at most wait seconds."""
    global _LOG_THREAD
    landed = threading.Event()
    with _LOG_LOCK:
        if _LOG_THREAD is None or not _LOG_THREAD.is_alive():
            from gui.recv.rawwriter import launch
            _LOG_THREAD = launch('recv-runlog', _log_worker)
        try:
            _LOG_QUEUE.put_nowait((fn, text, landed, path or current()))
        except queue.Full:
            return
    if wait:
        landed.wait(wait)
