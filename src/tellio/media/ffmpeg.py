"""Shared FFmpeg execution and temporary output paths."""

import subprocess

import imageio_ffmpeg

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def ffmpeg(*args):
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args], check=True)


def part(path):
    """chuong-0001.mp4 -> chuong-0001.part.mp4: written first, renamed when complete."""
    return path.with_name(path.stem + ".part" + path.suffix)
