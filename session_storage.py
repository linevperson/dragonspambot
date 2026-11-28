"""Private session storage with actionable, credential-free diagnostics."""
import errno
import logging
import os
import stat
import traceback
from pathlib import Path


class SessionStorageError(PermissionError):
    def __init__(self, stage, path, cause):
        super().__init__(cause.errno or errno.EACCES, "Session storage unavailable", str(path))
        self.stage = stage


def secure_path(path, mode):
    """Avoid redundant chmod (some isolated hosts prohibit it entirely).

    A denied chmod is NOT ignored if permissions still expose the session.
    Symlinks are rejected rather than changing permissions outside storage.
    """
    path = Path(path)
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise PermissionError(errno.ELOOP, "Session storage cannot be a symlink", str(path))
        if stat.S_IMODE(info.st_mode) != mode:
            try:
                path.chmod(mode)
            except PermissionError:
                # Another process may already have applied the requested mode.
                if stat.S_IMODE(path.lstat().st_mode) != mode:
                    raise
        if stat.S_IMODE(path.lstat().st_mode) != mode:
            raise PermissionError(errno.EACCES, "Session permissions were not applied", str(path))
    except PermissionError as exc:
        raise SessionStorageError("permissions", path, exc) from exc


def prepare_storage(folder, name):
    """Check an existing session before opening it; never delete/recreate it."""
    folder = Path(folder)
    # Keep SQLite-created sessions and journals private from the outset. This
    # process-wide mask is deliberately never restored to a more permissive one.
    os.umask(0o077)
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    except PermissionError as exc:
        raise SessionStorageError("mkdir", folder, exc) from exc
    secure_path(folder, 0o700)
    if not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
        raise SessionStorageError("directory_access", folder, PermissionError(errno.EACCES, "Access denied"))
    for suffix in (".session", ".session-journal", ".session-wal", ".session-shm"):
        path = folder / f"{name}{suffix}"
        if path.is_symlink() or path.exists():
            secure_path(path, 0o600)
            if not os.access(path, os.R_OK | os.W_OK):
                raise SessionStorageError("file_access", path, PermissionError(errno.EACCES, "Access denied"))


def log_account_error(logger, event, exc):
    """Log call sites, errno and filenames, NOT exception text/auth tokens."""
    frames = " -> ".join(
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in traceback.extract_tb(exc.__traceback__)
    )
    logger.warning(
        "%s: %s errno=%s path=%s stage=%s frames=%s",
        event, type(exc).__name__, getattr(exc, "errno", None),
        getattr(exc, "filename", None), getattr(exc, "stage", None), frames,
    )
