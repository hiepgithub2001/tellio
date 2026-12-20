"""FFmpeg: run it, read a file's streams and length, and stream raw audio through it."""

import re
import shutil
import subprocess

try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except ImportError:  # the GPU PC's whisper venv has its own ffmpeg on PATH
    FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


def ffmpeg(*args):
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], check=True)


def part(path):
    """chuong-0001.mp4 -> chuong-0001.part.mp4: written first, renamed when complete."""
    return path.with_name(path.stem + ".part" + path.suffix)


def info(path):
    """What ffmpeg prints about a file: its streams and length."""
    return subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                          capture_output=True, text=True, errors="replace").stderr


def duration(path):
    """Length in seconds; None when ffmpeg finds none."""
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info(path))
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


def audio_tracks(path):
    """-> [{'index': n (among audio streams), 'lang': 'eng', 'default': bool, 'desc': str, 'surround': bool}]"""
    tracks = []
    for line in info(path).splitlines():
        m = re.match(r"\s*Stream #\d+:\d+(?:\[\w+\])?(?:\((\w+)\))?: Audio: (.*)", line)
        if m:
            tracks.append({"index": len(tracks), "lang": m.group(1) or "und",
                           "default": "(default)" in line, "desc": m.group(2)[:60],
                           "surround": bool(re.search(r", 5\.1(\(side\))?,", m.group(2)))})
    return tracks


def pipe(*args, data=None):
    """Run ffmpeg once: data (bytes) in on stdin when given, its stdout back as bytes."""
    return subprocess.run([FFMPEG, "-v", "error", *args], input=data, capture_output=True, check=True).stdout


def reader(*args):
    """A running ffmpeg to read raw data from (.stdout). Close .stdout, then .wait()."""
    return subprocess.Popen([FFMPEG, "-v", "error", *args], stdout=subprocess.PIPE)


def writer(*args):
    """A running ffmpeg to write raw data into (.stdin). Close .stdin, then .wait()."""
    return subprocess.Popen([FFMPEG, "-v", "error", "-y", *args], stdin=subprocess.PIPE)
