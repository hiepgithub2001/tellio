"""Jellyfin, the media server, in Docker on the NAS."""

import subprocess


def running():
    """The jellyfin container answers."""
    try:
        subprocess.run(["docker", "exec", "jellyfin", "true"], check=True, capture_output=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False
