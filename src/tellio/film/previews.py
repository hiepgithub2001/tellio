"""Small, seekable playback copies for the Studio review interface."""

import logging
import subprocess
import tempfile
from pathlib import Path

from tellio.adapters.ffmpeg import ffmpeg


def encode_preview(source, target):
    ffmpeg("-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=-2:480",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-maxrate", "1000k",
           "-bufsize", "1600k", "-pix_fmt", "yuv420p", "-threads", "2", "-c:a", "aac",
           "-b:a", "96k", "-movflags", "+faststart", "-f", "mp4", str(target))


def preview_path(source):
    return source.with_name(source.stem + "-480p.mp4")


def prepared_preview(source):
    target = preview_path(source)
    if target.is_file() and target.stat().st_mtime_ns >= source.stat().st_mtime_ns:
        return target
    return None


def prepare_preview(source):
    target = preview_path(source)
    temporary = None
    try:
        if prepared_preview(source):
            return
        version = source.stat()
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part.mp4", delete=False) as file:
            temporary = Path(file.name)
        encode_preview(source, temporary)
        current = source.stat()
        if (current.st_ino, current.st_size, current.st_mtime_ns) == (version.st_ino, version.st_size, version.st_mtime_ns):
            temporary.replace(target)
    except (OSError, subprocess.SubprocessError):
        logging.getLogger(__name__).warning("Unable to prepare review preview for %s", source, exc_info=True)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
