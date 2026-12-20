import os
import time


def now() -> float:
    """Current time; TELLIO_CLOCK_SHIFT moves it forward, for tests only."""
    return time.time() + float(os.environ.get("TELLIO_CLOCK_SHIFT", 0))
