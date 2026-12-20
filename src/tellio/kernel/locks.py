import fcntl
import os
import time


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


def wait_lock(path, timeout: float, sleep=time.sleep, clock=time.monotonic) -> int | None:
    """try_lock again every second until `timeout` seconds have passed: the fd, or None."""
    end = clock() + timeout
    while (fd := try_lock(path)) is None and clock() < end:
        sleep(1)
    return fd
