"""Technical checks, review proxies and assembly of the approved immutable cut."""

import tempfile

from tellio.adapters.config import load_config
from tellio.adapters.ffmpeg import duration, ffmpeg, info, part
from tellio.film.project import object_hash, read, save
from tellio.shared.subtitles import stamp


def normalize(video, audio, target, seconds, width, height, fps):
    temporary = part(target)
    scale = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,fps={fps}"
    ffmpeg("-i", str(video), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0", "-vf", scale,
           "-af", "apad", "-t", str(seconds), "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(temporary))
    temporary.replace(target)


def check(project, job, ctx):
    p = job.payload
    spec = project.spec(p["scene"], p["shot"], p["version"])
    directory = project.take_dir(p)
    clip = project.verify(read(directory / "result.json")["artifact"])
    audio = project.verify(read(project.audio(p).with_suffix(".json"))["artifact"])
    length, voice_length = duration(clip), duration(audio)
    if not length or "Video:" not in info(clip) or length < spec["seconds"] - 0.15:
        raise ValueError("Clip has a missing video stream or insufficient duration")
    if not voice_length or voice_length > spec["seconds"] + 0.1:
        raise ValueError("Dialogue exceeds planned shot duration; revise shot timing before rendering again")
    ffmpeg("-xerror", "-i", str(clip), "-f", "null", "-")
    cfg = load_config("film.json")
    preview = directory / "preview.mp4"
    normalize(clip, audio, preview, spec["seconds"], cfg["width"], cfg["height"], cfg["fps"])
    poster = directory / "poster.jpg"
    ffmpeg("-i", str(preview), "-frames:v", "1", str(part(poster)))
    part(poster).replace(poster)
    subtitles = directory / "preview.vtt"
    cue = f"00:00:00.000 --> {stamp(min(voice_length, spec['seconds'])).replace(',', '.')}\n{spec.get('dialogue', '')}\n"
    subtitle_tmp = subtitles.with_suffix(".part.vtt")
    subtitle_tmp.write_text("WEBVTT\n\n" + (cue if spec.get("dialogue") else ""), encoding="utf-8")
    subtitle_tmp.replace(subtitles)
    manifest = {"artifact": project.manifest(preview), "extras": [project.manifest(poster), project.manifest(subtitles)],
                "duration": duration(preview),
                "voice_duration": voice_length, "warnings": [], "input_hash": object_hash([read(directory / "result.json"), spec])}
    path = directory / "check.json"
    save(path, manifest)
    ctx.save(stage="checked", manifest=project.relative(path), output=project.relative(preview))


def merge(project, job, ctx):
    p = job.payload
    directory = project.export_dir(p["version"])
    frozen = read(directory / "selection.json")
    if frozen["input_hash"] != p["input_hash"] or object_hash(frozen["shots"]) != p["input_hash"]:
        raise ValueError("Frozen assembly manifest changed")
    with project.lock():
        state = project.state()
        if state["export"]["version"] != p["version"]:
            raise ValueError("Export was superseded")
        for shot in frozen["shots"]:
            if project.selection(shot["scene"], shot["shot"])["take_approved"] != shot["take"]:
                raise ValueError("Selected take changed before assembly")
    cfg = load_config("film.json")
    target = directory / "episode.mp4"
    subtitles = directory / "episode.srt"
    entries, elapsed = [], 0
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        from pathlib import Path
        temp = Path(tmp)
        lines = []
        for index, shot in enumerate(frozen["shots"], 1):
            preview = project.verify(shot["take"])
            segment = temp / f"{index:04d}.mp4"
            normalize(preview, preview, segment, shot["seconds"], cfg["export_width"], cfg["export_height"], cfg["fps"])
            lines.append(f"file '{segment.name}'")
            if shot["dialogue"].strip():
                end = elapsed + min(shot.get("voice_seconds", shot["seconds"]), shot["seconds"])
                entries.append(f"{len(entries) + 1}\n{stamp(elapsed)} --> {stamp(end)}\n{shot['dialogue']}\n")
            elapsed += shot["seconds"]
        listing = temp / "concat.txt"
        listing.write_text("\n".join(lines), encoding="utf-8")
        ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(part(target)))
        part(target).replace(target)
    temporary = subtitles.with_suffix(".part.srt")
    temporary.write_text("\n".join(entries), encoding="utf-8")
    temporary.replace(subtitles)
    webvtt = directory / "episode.vtt"
    webvtt_tmp = webvtt.with_suffix(".part.vtt")
    # VTT uses periods in timestamps, while subtitle text may contain commas.
    vtt_entries = [entry.split("\n", 2)[1].replace(",", ".") + "\n" + entry.split("\n", 2)[2] for entry in entries]
    webvtt_tmp.write_text("WEBVTT\n\n" + "\n".join(vtt_entries), encoding="utf-8")
    webvtt_tmp.replace(webvtt)
    manifest = {"artifact": project.manifest(target), "extras": [project.manifest(subtitles), project.manifest(webvtt)],
                "duration": duration(target),
                "input_hash": p["input_hash"], "shots": frozen["shots"]}
    path = directory / "manifest.json"
    save(path, manifest)
    ctx.save(stage="assembled", manifest=project.relative(path), output=project.relative(target))
