#!/usr/bin/env python3
"""Timing: films/<film>/segments/*.wav -> out/voice.wav, report.json

Each line starts when its subtitle appears and gets its own speed:

    speed = max(1, line length ÷ (next subtitle appears − this one appears))

so a line that fits plays at normal speed and a long one is sped up just enough
(ffmpeg atempo, which keeps the pitch). A line that would need more than
speed_cap (1.5×) is voiced once more; the shorter take is kept. If it still needs
more, it plays at speed_cap and runs a little into the next line's time.

The silence VieNeu leaves at both ends is cut first (join.trim), or every line
would look longer than it is.

Returns the ids that need another take; tellio dub then voices them and runs this again.

Usage:  tellio dub-place <film>
"""

import json
import subprocess
import sys

import numpy as np
import soundfile as sf

from tellio.adapters.storage import film_dir, load_json, save_json

from tellio.core.config import load_config
from tellio.rendering.join import trim

FADE = 0.01   # 10 ms fade at both ends of each line, so cuts never click


def speed_for(length, room, cap):
    """Your rule: the smallest speed ≥ 1 that ends the line in its room.
    -> (speed to use, speed it would need)."""
    need = max(1.0, length / room) if room > 0 else float("inf")
    return min(need, cap), need


def ffmpeg_exe():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def speed_up(audio, sr, speed):
    if speed <= 1.0005:
        return audio
    out = subprocess.run(
        [ffmpeg_exe(), "-v", "error", "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", "pipe:",
         "-af", f"atempo={speed:.4f}", "-f", "f32le", "pipe:"],
        input=audio.astype(np.float32).tobytes(), capture_output=True, check=True).stdout
    return np.frombuffer(out, dtype=np.float32)


def level(audio, target_db, peak=0.95):
    """Every line at the same loudness (RMS of its louder half), never clipping."""
    if audio.size == 0:
        return audio
    frames = audio[: audio.size // 256 * 256].reshape(-1, 256) if audio.size >= 256 else audio[None, :]
    rms = np.sqrt((frames ** 2).mean(axis=1))
    loud = rms[rms >= np.median(rms)]
    cur = float(np.sqrt((loud ** 2).mean())) if loud.size else 0.0
    if cur <= 1e-6:
        return audio
    out = audio * (10 ** (target_db / 20) / cur)
    top = float(np.abs(out).max())
    return out * (peak / top) if top > peak else out


def fade(audio, sr):
    n = min(int(FADE * sr), audio.size // 2)
    if n > 0:
        ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)
        audio = audio.copy()
        audio[:n] *= ramp
        audio[-n:] *= ramp[::-1]
    return audio


def read_line(path):
    audio, sr = sf.read(str(path), dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    return trim(audio, sr), sr


class Track:
    """Writes the voice track in time order without holding the whole film in memory.
    A line may overlap the one before it (a capped line running late): the tail that is
    not yet written is kept, and the next line is added into it."""

    def __init__(self, path, sr, length_s):
        self.f = sf.SoundFile(str(path), "w", samplerate=sr, channels=1, subtype="PCM_16")
        self.sr, self.total = sr, int(round(length_s * sr))
        self.written, self.buf, self.buf_at = 0, np.zeros(0, np.float32), 0

    def _flush_until(self, pos):
        pos = min(pos, self.total)
        end = self.buf_at + self.buf.size
        if self.buf.size and pos > self.buf_at:
            take = min(pos, end) - self.buf_at
            self.f.write(self.buf[:take])
            self.written = self.buf_at + take
            self.buf, self.buf_at = self.buf[take:], self.buf_at + take
        if pos > self.written and not self.buf.size:
            self.f.write(np.zeros(pos - self.written, np.float32))
            self.written = self.buf_at = pos

    def add(self, start_s, audio):
        at = max(int(round(start_s * self.sr)), self.written)
        self._flush_until(at)
        if not self.buf.size:
            self.buf, self.buf_at = audio.copy(), at
            return
        off = at - self.buf_at
        need = off + audio.size
        if need > self.buf.size:
            self.buf = np.concatenate([self.buf, np.zeros(need - self.buf.size, np.float32)])
        self.buf[off:off + audio.size] += audio

    def close(self):
        self._flush_until(self.buf_at + self.buf.size)
        self._flush_until(self.total)
        self.f.close()


def run(film):
    cfg = load_config("dub.json")
    folder = film_dir(film)
    script_path = folder / "script.json"
    script = load_json(script_path)
    info = load_json(folder / "film.json")
    cap, retakes = cfg["speed_cap"], cfg["retakes"]
    blocks = script["blocks"]
    missing = [b["id"] for b in blocks if not (folder / b.get("wav", "-")).exists()]
    if missing:
        raise SystemExit(f"[{film}] lines without audio: {missing[:10]}… voice them first")

    # 1. choose the shortest take of each line; ask for another take where needed
    want_retake = []
    for b in blocks:
        takes = [w for w in b.get("take_wavs", []) + [b["wav"]] if (folder / w).exists()]
        lengths = {w: read_line(folder / w)[0].size / sf.info(str(folder / w)).samplerate for w in takes}
        best = min(lengths, key=lengths.get)
        room = b["slot_end"] - b["cue_start"]
        _, need = speed_for(lengths[best], room, cap)
        b["use_wav"], b["length"] = best, round(lengths[best], 3)
        if need > cap and b.get("take", 1) < 1 + retakes:
            b["take_wavs"] = takes
            b["take"] = b.get("take", 1) + 1
            want_retake.append(b["id"])
    if want_retake:
        save_json(script_path, script)
        print(f"  [{film}] {len(want_retake)} line(s) need over {cap}×: voicing them once more")
        return want_retake

    # 2. place every line on the film's clock
    scene = script.get("scene")
    origin = scene[0] if scene else 0.0
    length = (scene[1] - scene[0]) if scene else info["duration"]
    sr = sf.info(str(folder / blocks[0]["use_wav"])).samplerate if blocks else 24000
    (folder / "out").mkdir(exist_ok=True)
    part = folder / "out" / "voice.part.wav"
    track = Track(part, sr, length)
    speeds, capped = [], []
    for b in sorted(blocks, key=lambda b: b["cue_start"]):
        audio, rate = read_line(folder / b["use_wav"])
        if rate != sr:
            raise SystemExit(f"[{film}] line {b['id']} has sample rate {rate}, expected {sr}")
        room = b["slot_end"] - b["cue_start"]
        speed, need = speed_for(audio.size / sr, room, cap)
        audio = fade(level(speed_up(audio, sr, speed), cfg["voice_rms_db"]), sr)
        start = b["cue_start"] - origin
        track.add(start, audio)
        b["speed"], b["end"] = round(speed, 3), round(b["cue_start"] + audio.size / sr, 3)
        speeds.append(speed)
        if need > cap:
            capped.append({"id": b["id"], "text": b["text"], "needed": round(need, 2),
                           "late_s": round(b["end"] - b["slot_end"], 2)})
    track.close()
    part.replace(folder / "out" / "voice.wav")

    s = np.array(speeds) if speeds else np.zeros(0)
    report = {"lines": len(blocks),
              "normal_1x": int((s <= 1.0005).sum()),
              "up_to_1.3x": int(((s > 1.0005) & (s <= 1.3)).sum()),
              "1.3_to_1.5x": int(((s > 1.3) & (s <= cap + 1e-6)).sum()),
              "capped": capped,
              "retaken": [b["id"] for b in blocks if b.get("take", 1) > 1]}
    save_json(folder / "report.json", report)
    save_json(script_path, script)
    print(f"  [{film}] {report['lines']} lines placed: {report['normal_1x']} at 1×, "
          f"{report['up_to_1.3x']} up to 1.3×, {report['1.3_to_1.5x']} at 1.3–{cap}×, "
          f"{len(capped)} capped (run late)")
    return []


if __name__ == "__main__":
    print(json.dumps(run(sys.argv[1])))
