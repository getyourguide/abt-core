"""Files and directories that may hold secrets: readable by the current user only.

Prompts, fetched context, run logs and credentials sit in them, and a project directory is often shared (a
pod volume, a team host), so its own mode is the only other barrier. Windows has no POSIX modes: there these
helpers create the file or directory and change nothing else.
"""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path

_POSIX = os.name == "posix"
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700


def ensure_private_dir(path: Path) -> Path:
    """Create *path* (and missing parents) and close it to ``0700``; a directory not ours is left as it is."""
    path.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    if _POSIX and path.is_dir() and not path.is_symlink() and path.stat().st_uid == os.geteuid():
        # mkdir's mode is cut by the umask and ignored for a directory that exists already.
        with contextlib.suppress(OSError):
            path.chmod(PRIVATE_DIR_MODE)
    return path


def _through_symlink(path: Path) -> Path:
    """Where *path* really is. A file linked to persistent storage (a checkpoint database, a log) is a setup that
    works, so it is opened where it points; creating a file through a dangling link in a directory anyone can write
    to is what a planted link looks like, and is refused."""
    if not path.is_symlink():
        return path
    real = Path(os.path.realpath(path))
    if not real.exists() and real.parent.is_dir() and real.parent.stat().st_mode & 0o002:
        raise OSError(
            errno.ELOOP, "refusing to create a file through a dangling symlink in a world-writable directory", str(path)
        )
    return real


def _open_private(path: Path) -> int:
    """Open *path* for writing without truncating it, creating it ``0600``; the descriptor is the checked file.

    Content goes in through this descriptor rather than a second open of the pathname, which someone able to write
    the directory could point elsewhere in between.
    """
    fd = os.open(_through_symlink(path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), PRIVATE_FILE_MODE)
    try:
        if _POSIX:
            euid = os.geteuid()
            # Root can read the file whoever owns it, so a bind-mounted file from the host stays usable there.
            if os.fstat(fd).st_uid != euid and euid != 0:
                raise PermissionError(errno.EPERM, "refusing private data in a file owned by another user", str(path))
            # The creation mode is cut by the umask and ignored for a file that exists already. Best effort: vfat,
            # exFAT, CIFS, some FUSE and WSL mounts refuse chmod, and a log or a database there must still work.
            with contextlib.suppress(OSError):
                os.fchmod(fd, PRIVATE_FILE_MODE)
    except BaseException:
        os.close(fd)
        raise
    return fd


def create_private_file(path: Path) -> None:
    """Make sure *path* exists and is ``0600``; its content is kept.

    A symlink is followed to the file it names; a new file is never created through one planted at its name.
    A file owned by another user is refused (unless this is root): what is written next would be theirs to read.
    """
    os.close(_open_private(path))


def write_private_text(path: Path, text: str) -> None:
    """Replace the content of *path* with *text*, creating it ``0600`` (or closing an existing one to ``0600``)."""
    fd = _open_private(path)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.truncate(0)
        fh.write(text)
