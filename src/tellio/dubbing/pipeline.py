#!/usr/bin/env python3
"""Film voice-over: a film + its Vietnamese subtitle -> a Vietnamese voice track in Jellyfin

    python src/dub.py "Infernal Affairs"                   the whole film
    python src/dub.py "Infernal Affairs" --scene 10:00-13:00   a test scene: out/scene.mp4

Steps (each one is skipped when its result is already there):
  1. film.json      which video, subtitle and sound track to use       (this machine)
  2. script.json    one line per subtitle, with its time slot           srt_to_script.py
  3. segments/      each line voiced with `basic`                       voice.py, GPU PC
  4. out/voice.wav  each line at its subtitle's time, sped up if needed place.py
                    (lines needing over 1.5× are voiced once more first)
  5. the track      dialogue (5.1 centre) down duck_db under the voice  mix.py
                    whole film: <film>.vie.mka next to the video, Jellyfin rescans

Work files go to films/<film>/. The film's own files are never changed.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

from tellio.dubbing import mix
from tellio.dubbing import place
from tellio.dubbing import srt_to_script
from tellio.core.storage import film_dir, load_json, save_json
from tellio.core.config import ROOT, load_config

MOVIES = Path("/mnt/hdd/film-data/media/movies")
VIDEO = (".mkv", ".mp4", ".avi", ".m4v", ".mov")


def find_film(name):
    """A folder name (or part of it) under the movie library, or a path to the video."""
    p = Path(name)
    if p.is_file():
        return p
    folders = [d for d in MOVIES.iterdir() if d.is_dir() and name.lower() in d.name.lower()]
    exact = [d for d in folders if re.sub(r" \(\d{4}\)$", "", d.name).lower() == name.lower()]
    folders = exact or folders                     # "Infernal Affairs" is not "… II"
    if len(folders) != 1:
        found = ", ".join(d.name for d in folders[:8]) or "none"
        raise SystemExit(f'"{name}" matches {len(folders)} films ({found}): be more exact')
    videos = sorted((f for f in folders[0].iterdir() if f.suffix.lower() in VIDEO
                     and "sample" not in f.name.lower()), key=lambda f: f.stat().st_size)
    if not videos:
        raise SystemExit(f"no video in {folders[0]}")
    return videos[-1]


def find_srt(video):
    """The Vietnamese subtitle beside the video; a plain one before a hearing-impaired one."""
    subs = [f for f in video.parent.iterdir() if f.suffix.lower() == ".srt"
            and re.search(r"\.(vi|vie)(\.|$)", f.stem.lower())]
    if not subs:
        raise SystemExit(f"no Vietnamese .srt beside {video.name}")
    return sorted(subs, key=lambda f: (".hi" in f.stem.lower() or ".sdh" in f.stem.lower(), f.name))[0]


def clock(text):
    """'10:00' or '1:02:03' or '600' -> seconds"""
    s = 0.0
    for part in text.split(":"):
        s = s * 60 + float(part)
    return s


def prepare(film_name, audio=None, srt=None):
    video = find_film(film_name)
    name = video.parent.name
    folder = film_dir(name)
    folder.mkdir(parents=True, exist_ok=True)
    tracks = mix.audio_tracks(video)
    if not tracks:
        raise SystemExit(f"{video.name} has no sound track")
    if audio is None:
        audio = next((t["index"] for t in tracks if t["default"]), 0)
    info = {"video": str(video), "srt": str(srt or find_srt(video)), "audio": audio,
            "duration": mix.duration(video), "tracks": tracks}
    save_json(folder / "film.json", info)
    print(f"[{name}]\n  video  {video.name}\n  subs   {Path(info['srt']).name}")
    for t in tracks:
        mark = "→" if t["index"] == audio else " "
        print(f"  {mark} sound {t['index']}: {t['lang']} {t['desc']}")
    if len(tracks) > 1:
        print("    (another track: --audio N)")
    return name, folder, info


def voice_on_gpu(name):
    """Voice the lines of films/<name>/script.json where the TTS model is."""
    gpu = load_config("gpu.json")
    code = ("import sys; from pathlib import Path; from tellio.core.storage import film_dir; from tellio.core.config import load_config; "
            "from tellio.rendering.voice import load_tts, check_voice, voice_folder; "
            "cfg = load_config('voice.json'); v = load_config('dub.json')['voice']; "
            "tts = load_tts(); check_voice(tts, v); "
            "voice_folder(tts, film_dir(sys.argv[1]), v, cfg)")
    if gpu.get("ssh"):
        import shlex
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=4", gpu["ssh"],
               f"cd {gpu['root']}/src && {gpu['python']} -c {shlex.quote(code)} {shlex.quote(name)}"]
    else:
        cmd = [sys.executable, "-c", code, name]
    subprocess.run(cmd, check=True, cwd=ROOT / "src")


def jellyfin_rescan():
    """Ask Jellyfin to scan the library so the new track shows up (best effort)."""
    try:
        subprocess.run(["docker", "exec", "jellyfin", "true"], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        return print("  Jellyfin: rescan the library to see the track")
    print("  Jellyfin: the track appears at the next library scan "
          "(or Dashboard → Libraries → Scan, or the film's ⋯ → Refresh metadata)")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("film", help="part of the film's folder name, or the video's path")
    p.add_argument("--scene", help="only this part, e.g. 10:00-13:00: makes out/scene.mp4 to watch")
    p.add_argument("--audio", type=int, help="which of the film's sound tracks to mix under the voice")
    p.add_argument("--srt", help="another subtitle file")
    p.add_argument("--no-gpu", action="store_true", help="stop before voicing (check the script)")
    a = p.parse_args()

    name, folder, info = prepare(a.film, a.audio, a.srt)
    scene = None
    if a.scene:
        lo, hi = a.scene.split("-")
        scene = (clock(lo), clock(hi))
    srt_to_script.run(name, scene)
    if a.no_gpu:
        return

    cfg = load_config("dub.json")
    for _ in range(cfg["retakes"] + 1):
        voice_on_gpu(name)
        if not place.run(name):          # [] when every line is placed
            break
    else:
        raise SystemExit("lines still waiting for a retake: run again")

    script = load_json(folder / "script.json")
    out = folder / "out"
    if scene:
        track = out / "scene.vie.mka"
        mix.mix(info["video"], info["audio"], out / "voice.wav", track, script["blocks"],
                origin=scene[0], length=scene[1] - scene[0], cfg=cfg)
        mix.verify(track, scene[1] - scene[0])
        mix.scene_video(info["video"], track, scene[0], scene[1] - scene[0], out / "scene.mp4")
        print(f"  watch: {out / 'scene.mp4'}")
        return

    video = Path(info["video"])
    part = out / "film.vie.part.mka"
    mix.mix(video, info["audio"], out / "voice.wav", part, script["blocks"], cfg=cfg)
    mix.verify(part, info["duration"])
    final = video.with_name(video.stem + ".vie.mka")
    tmp = final.with_name(final.name + ".part")         # Jellyfin ignores this name
    import shutil
    shutil.copyfile(part, tmp)
    tmp.replace(final)
    part.unlink()
    print(f"  installed: {final}")
    jellyfin_rescan()


if __name__ == "__main__":
    main()
