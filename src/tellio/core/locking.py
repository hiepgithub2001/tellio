"""The NAS holds one process lock per worker; a crash releases it automatically."""

from contextlib import contextmanager


@contextmanager
def worker_lock(database, worker):
    database.parent.mkdir(parents=True, exist_ok=True)
    path = database.with_name(f"{database.name}.{worker}.lock")
    with path.open("a+b") as handle:
        try:
            try:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except ImportError:
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except (BlockingIOError, PermissionError):
            yield False
            return
        yield True
