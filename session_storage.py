"""Private session storage with actionable, credential-free diagnostics."""
import errno
import logging
import os
import sqlite3
import stat
import tempfile
import traceback
from contextlib import closing
from pathlib import Path


class SessionStorageError(PermissionError):
    def __init__(self, stage, path, cause):
        super().__init__(cause.errno or errno.EACCES, "Session storage unavailable", str(path))
        self.stage = stage


def secure_path(path, mode, *, directory=False, allow_fixed_mode=False):
    """Protect session files even on hosts that prohibit changing directory modes."""
    path = Path(path)
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise PermissionError(errno.ELOOP, "Session storage cannot be a symlink", str(path))
        check_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not check_type(info.st_mode):
            raise PermissionError(errno.EACCES, "Unexpected session storage type", str(path))
        chmod_error = None
        if stat.S_IMODE(info.st_mode) != mode:
            try:
                path.chmod(mode)
            except PermissionError as exc:
                chmod_error = exc
            info = path.lstat()
        actual_mode = stat.S_IMODE(info.st_mode)
        if check_type(info.st_mode) and actual_mode == mode:
            return
        # Some panels fix directories at 0755 and deny chmod. Others may
        # traverse such a directory, but must not be able to replace its files.
        if (allow_fixed_mode and directory and chmod_error is not None and stat.S_ISDIR(info.st_mode)
                and info.st_uid in (0, os.geteuid()) and actual_mode & ~0o755 == 0):
            return
        if chmod_error is not None:
            raise chmod_error
        raise PermissionError(errno.EACCES, "Session permissions were not applied", str(path))
    except PermissionError as exc:
        raise SessionStorageError("permissions", path, exc) from exc


def prepare_storage(folder, name, *, allow_fixed_mode=True):
    """Check an existing session before opening it; never delete/recreate it."""
    folder = Path(folder)
    # Keep SQLite-created sessions and journals private from the outset. This
    # process-wide mask is deliberately never restored to a more permissive one.
    os.umask(0o077)
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    except PermissionError as exc:
        raise SessionStorageError("mkdir", folder, exc) from exc
    secure_path(folder, 0o700, directory=True, allow_fixed_mode=allow_fixed_mode)
    if not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
        raise SessionStorageError("directory_access", folder, PermissionError(errno.EACCES, "Access denied"))
    for suffix in (".session", ".session-journal", ".session-wal", ".session-shm"):
        path = folder / f"{name}{suffix}"
        if path.is_symlink() or path.exists():
            secure_path(path, 0o600)
            if not os.access(path, os.R_OK | os.W_OK):
                raise SessionStorageError("file_access", path, PermissionError(errno.EACCES, "Access denied"))


def migrate_session(source, destination, user_id):
    """Snapshot a matching session into a prepared private directory."""
    if source.parent.is_symlink():
        raise SessionStorageError("migration_source", source.parent, PermissionError(errno.ELOOP, "Unexpected session source"))
    for path in (source, *(source.with_name(source.name + suffix) for suffix in ("-journal", "-wal", "-shm"))):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path == source:
                raise
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SessionStorageError("migration_source", path, PermissionError(errno.EACCES, "Unsafe session source"))

    # A SQLite backup includes committed WAL data, and the old file stays intact.
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp_dir:
        snapshot = Path(temp_dir) / "snapshot.session"
        with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=1)) as old, \
                closing(sqlite3.connect(snapshot)) as new:
            old.backup(new)
            row = new.execute("SELECT user_id FROM sessions LIMIT 1").fetchone()
            if not row or row[0] != user_id:
                raise ValueError("account_mismatch")
        secure_path(snapshot, 0o600)
        if not destination.exists():
            snapshot.replace(destination)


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
