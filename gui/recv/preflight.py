"""Reject known output failures before starting reception. The real open stays exclusive."""

import os
import shutil
import stat
import threading
from pathlib import Path

from gui.recv import rawwriter

# A metadata query on a disconnected volume can block even without opening a file.
_checks = threading.BoundedSemaphore(rawwriter.STUCK_WRITERS_MAX)


def _directory(folder):
    while True:
        try:
            info = folder.stat()
        except FileNotFoundError:
            if folder.is_symlink() or folder.parent == folder:
                raise
            folder = folder.parent   # the writer may create missing subdirectories
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError('not a recording directory: %s' % folder)
        if not os.access(folder, os.W_OK | os.X_OK):
            raise PermissionError('recording directory is not writable: %s' % folder)
        return


def _check(inspect):
    if not _checks.acquire(blocking=False):
        raise OSError('earlier recording location checks are still waiting for the disk')
    done = threading.Event()
    errors = []
    result = []

    def check():
        try:
            result.append(inspect())
        except BaseException as error:
            errors.append(rawwriter.describe(error))
        finally:
            _checks.release()
            done.set()

    try:
        rawwriter.launch('recv-preflight', check)
    except BaseException:
        _checks.release()
        raise
    if not done.wait(rawwriter.WAIT_LIMIT_S):
        raise OSError('the recording location check did not finish within %g s' % rawwriter.WAIT_LIMIT_S)
    if errors:
        raise OSError(errors[0])
    return result[0]


def movie(get_folder, find_ffmpeg):
    """Pass the checked choices on to the receiver, even over a service-mode transition."""
    def inspect():
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not shutil.which(str(ffmpeg)):
            raise OSError('MP4 requested but FFmpeg is unavailable')
        folder = get_folder()
        _directory(Path(folder))
        return folder, ffmpeg

    return _check(inspect)


def raw(path):
    def inspect():
        target = Path(path)
        try:
            target.lstat()
        except FileNotFoundError:
            _directory(target.parent)
        else:
            raise FileExistsError('recording file already exists: %s' % target)

    _check(inspect)
