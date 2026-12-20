#!/usr/bin/env python3
"""Mix: the film's own sound + out/voice.wav -> the Vietnamese voice-over track

While a line is spoken the film's dialogue is turned down by duck_db (with short
ramps, so it dips and comes back smoothly), the voice is laid on top, and a limiter
stops clipping. duck_mode "centre" (5.1 films): only the centre channel, where the
actors' voices are, is turned down; music and effects stay at full volume. For a
stereo film, or duck_mode "all", the whole film is turned down as before. The result is one stereo AAC track in a .mka file:

    <film file name>.vie.mka   next to the film: Jellyfin lists it as an extra audio
                               track (checked on Jellyfin 12: it plays by remux, the
                               video is copied, and it stays in sync after seeking)

The film's own file is only read, never changed.

Everything streams through pipes, so a two-hour film needs little memory.
"""

import re
import subprocess

import numpy as np

from tellio.core.config import load_config

from tellio.adapters.storage import load_json
from tellio.dubbing.place import ffmpeg_exe

RATE = 48000
# ffmpeg's own 5.1 -> stereo downmix (measured: L = FL + 0.7071 FC + 0.7071 BL, no LFE,
# no normalising), split in two: "bed" (everything but the centre) and the centre.
# bed + centre equals what "-ac 2" gives, so the film's level between lines is unchanged.
SPLIT_51 = ("pan=4c|c0=c0+0.70710678*c4|c1=c1+0.70710678*c5"
            "|c2=0.70710678*c2|c3=0.70710678*c2")
CHUNK = RATE * 10          # 10 s at a time


def audio_tracks(video):
    """-> [{'index': n (among audio streams), 'lang': 'eng', 'default': bool, 'desc': str}]"""
    err = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(video)],
                         capture_output=True, text=True, errors="replace").stderr
    tracks = []
    for line in err.splitlines():
        m = re.match(r"\s*Stream #\d+:\d+(?:\[\w+\])?(?:\((\w+)\))?: Audio: (.*)", line)
        if m:
            tracks.append({"index": len(tracks), "lang": m.group(1) or "und",
                           "default": "(default)" in line, "desc": m.group(2)[:60],
                           "surround": bool(re.search(r", 5\.1(\(side\))?,", m.group(2)))})
    return tracks


def duration(video):
    err = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(video)],
                         capture_output=True, text=True, errors="replace").stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


def speech_spans(blocks, origin, cfg):
    """When the film must be quiet: each placed line, padded a little, overlaps merged."""
    spans = sorted((b["cue_start"] - origin - cfg["duck_pad_before_s"],
                    b["end"] - origin + cfg["duck_pad_after_s"]) for b in blocks if "end" in b)
    merged = []
    for a, b in spans:
        if merged and a <= merged[-1][1] + cfg["duck_attack_s"] + cfg["duck_release_s"]:
            merged[-1][1] = max(merged[-1][1], b)       # short gaps stay down: no pumping
        else:
            merged.append([a, b])
    return np.array(merged, dtype=np.float64).reshape(-1, 2)


def duck_filter(t, spans, cfg):
    """Gain of the film at times t (seconds): 1 between lines, 10^(-duck/20) under them,
    with a linear ramp of duck_attack_s before a line and duck_release_s after it."""
    att, rel = cfg["duck_attack_s"], cfg["duck_release_s"]
    depth = np.zeros_like(t)
    if len(spans):
        lo = np.searchsorted(spans[:, 1] + rel, t[0], side="left")
        hi = np.searchsorted(spans[:, 0] - att, t[-1], side="right")
        for a, b in spans[lo:hi]:
            d = np.minimum((t - (a - att)) / att, ((b + rel) - t) / rel)
            np.maximum(depth, np.clip(d, 0.0, 1.0), out=depth)
    low = 10 ** (-cfg["duck_db"] / 20)
    return 1.0 - depth * (1.0 - low)


def mix(video, track_index, voice_wav, out_path, blocks, origin=0.0, length=None, cfg=None):
    cfg = cfg or load_config("dub.json")
    ff = ffmpeg_exe()
    span = (["-ss", f"{origin:.3f}"] if origin else []) + (["-t", f"{length:.3f}"] if length else [])
    centre = cfg.get("duck_mode", "centre") == "centre" and audio_tracks(video)[track_index]["surround"]
    chans = 4 if centre else 2
    film = subprocess.Popen(
        [ff, "-v", "error", *span, "-i", str(video), "-map", f"0:a:{track_index}", "-vn",
         *(["-af", SPLIT_51] if centre else ["-ac", "2"]),
         "-ar", str(RATE), "-f", "f32le", "pipe:"], stdout=subprocess.PIPE)
    print(f"  mix: {'centre channel (dialogue) ducked, music and effects kept' if centre else 'whole film ducked'}"
          f" by {cfg['duck_db']} dB under the voice")
    voice = subprocess.Popen(
        [ff, "-v", "error", "-i", str(voice_wav), "-ac", "1", "-ar", str(RATE),
         "-f", "f32le", "pipe:"], stdout=subprocess.PIPE)
    enc = subprocess.Popen(
        [ff, "-v", "error", "-y", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", "pipe:",
         "-af", "alimiter=limit=0.89:level=false",
         "-c:a", "aac", "-b:a", cfg["bitrate"],
         "-metadata:s:a:0", f"language={cfg['track_language']}",
         "-metadata:s:a:0", f"title={cfg['track_title']}",
         # A cluster, and so a seek point, every 0.1 s. Jellyfin seeks the dub
         # with the same -ss as the film and copies it from the seek point
         # before; with ffmpeg's default clusters (~5 s) the voice started up to
         # 4 s before the picture after every seek or resume, and the iPhone
         # player showed the subtitles late against it. Costs ~2% in size.
         "-cluster_time_limit", "100", "-cluster_size_limit", "65536",
         "-f", "matroska", str(out_path)], stdin=subprocess.PIPE)
    spans = speech_spans(blocks, origin, cfg)
    gain = 10 ** (cfg["voice_gain_db"] / 20)
    pos = 0
    try:
        while True:
            fb = film.stdout.read(CHUNK * chans * 4)
            if not fb:
                break
            f = np.frombuffer(fb[: len(fb) // (chans * 4) * (chans * 4)], dtype=np.float32).reshape(-1, chans)
            vb = voice.stdout.read(f.shape[0] * 4)
            v = np.frombuffer(vb[: len(vb) // 4 * 4], dtype=np.float32)
            if v.size < f.shape[0]:
                v = np.concatenate([v, np.zeros(f.shape[0] - v.size, np.float32)])
            t = (pos + np.arange(f.shape[0])) / RATE
            duck = duck_filter(t, spans, cfg)[:, None]
            if centre:      # bed untouched, only the dialogue dips
                out = f[:, :2] + f[:, 2:] * duck + (v * gain)[:, None]
            else:
                out = f * duck + (v * gain)[:, None]
            enc.stdin.write(out.astype(np.float32).tobytes())
            pos += f.shape[0]
    finally:
        enc.stdin.close()
        for p in (film, voice):
            p.stdout.close()
            p.wait()
        enc.wait()
    if enc.returncode or film.returncode:
        raise SystemExit(f"ffmpeg failed while mixing (film {film.returncode}, encoder {enc.returncode})")
    return pos / RATE


def verify(path, expect_s):
    """The track must decode end to end and be as long as the film (or scene)."""
    got = duration(path)
    if got is None or abs(got - expect_s) > 1.0:
        raise SystemExit(f"{path.name}: {got} s long, expected {expect_s:.1f} s — not installed")
    return got


def scene_video(video, track, origin, length, out_path):
    """A short mp4 to watch the scene with the new voice (video re-encoded, small)."""
    subprocess.run(
        [ffmpeg_exe(), "-v", "error", "-y", "-ss", f"{origin:.3f}", "-t", f"{length:.3f}",
         "-i", str(video), "-i", str(track), "-map", "0:v:0", "-map", "1:a:0",
         "-vf", "scale=-2:720,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "24", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
         str(out_path)], check=True)


if __name__ == "__main__":
    import sys
    from tellio.adapters.storage import film_dir
    folder = film_dir(sys.argv[1])
    info = load_json(folder / "film.json")
    print(audio_tracks(info["video"]))
