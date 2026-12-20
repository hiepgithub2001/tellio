import fcntl
import os


def try_lock(path) -> int | None:
    """Take an exclusive flock without waiting: the fd, or None if another process holds it.
    The kernel frees the lock when its holder dies, even on kill -9 or a NAS restart."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd
