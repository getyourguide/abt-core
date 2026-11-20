"""A temp directory only the current user can use."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def per_user_private_dir(base: str) -> Path:
    """``<tmp>/<base>-<uid>`` as a private directory (see :func:`private_dir`); no uid suffix where there is no uid.

    The uid keeps users apart: one fixed name on a shared host is owned by whoever ran first, so everyone
    else would be refused it and fall back to a fresh directory each time.
    """
    getuid = getattr(os, "getuid", None)
    name = f"{base}-{getuid()}" if getuid else base
    return private_dir(Path(tempfile.gettempdir()) / name, fallback_prefix=f"{base}-")


def private_dir(shared: Path, *, fallback_prefix: str) -> Path:
    """*shared* as a directory only this user can use, else a fresh private one under the system temp dir.

    On a shared ``/tmp`` another user can pre-create a predictable name (as a symlink, or a directory they own or
    can write to); whatever is written there would be readable or replaceable by them, and anything read back
    from it is theirs. A directory they can write to is refused; one they can only read is closed to ``0700``, since
    files written in it would be readable by them. *shared* must sit directly in a sticky directory such as ``/tmp``, so they cannot rename
    it away after the check.
    """
    try:
        shared.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        # A file or a dangling symlink planted at the name makes mkdir fail: use a directory of our own instead.
        return Path(tempfile.mkdtemp(prefix=fallback_prefix))
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return shared
    # lstat: a symlink planted at the name must not pass for a directory we own.
    st = shared.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != geteuid() or st.st_mode & 0o022:
        return Path(tempfile.mkdtemp(prefix=fallback_prefix))
    if st.st_mode & 0o077:
        # Ours, and others can only read it, so nothing of theirs is in it: close it rather than orphan it.
        try:
            shared.chmod(0o700)
        except OSError:
            return Path(tempfile.mkdtemp(prefix=fallback_prefix))
    return shared
