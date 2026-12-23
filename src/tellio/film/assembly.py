"""Technical checks, review proxies and assembly of the approved immutable cut."""

import tempfile

from tellio.adapters.config import load_config
from tellio.adapters.ffmpeg import duration, ffmpeg, info, part, sound_spans
from tellio.film.previews import prepare_preview
from tellio.film.project import object_hash, read, save, with_chinese, with_audio_line
from tellio.shared.subtitles import stamp


VOICE_BAND = "highpass=f=300,lowpass=f=3400"   # where speech is; most ambience and effects sit outside it


def normalize(video, audio, target, seconds, width, height, fps, mix=None):
    """Picture from video, sound from audio. mix (a take): keep video's own sound as a bed under the voice,
    {"offset": s, "duck": (start, end), "bed_db": dB, "duck_db": dB}; the voice starts at offset and the bed
    drops by duck_db between start and end (Flow's Chinese line and our voice), with 0.15 s ramps."""
    temporary = part(target)
    scale = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,fps={fps}"
    encode = ["-vf", scale, "-t", str(seconds), "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(temporary)]
    if mix is None or "Audio:" not in info(video):
        delay = int(round((mix or {}).get("offset", 0) * 1000))
        ffmpeg("-i", str(video), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
               "-af", f"adelay={delay}:all=1,apad", *encode)
    else:
        start, end = mix.get("duck") or (-1, -1)
        low = 10 ** (mix["duck_db"] / 20)
        graph = (f"[1:a]aresample=48000,adelay={int(round(mix['offset'] * 1000))}:all=1,apad[voice];"
                 f"[0:a]aresample=48000,volume={mix['bed_db']}dB,"
                 f"volume='max({low:.4f},min(1,max(({start}-t)/0.15,(t-{end})/0.15)))':eval=frame,apad[bed];"
                 "[bed][voice]amix=inputs=2:normalize=0:duration=longest[a]")
        ffmpeg("-i", str(video), "-i", str(audio), "-filter_complex", graph, "-map", "0:v:0", "-map", "[a]", *encode)
    temporary.replace(target)


def take_mix(clip, spec, delivery, seconds, voice_length, cfg):
    """Where our voice goes and when Flow's bed is lowered. A line Flow says (spoken or a thought's voice-over)
    sets where our voice starts, and the bed stays low under both voices."""
    sound = cfg.get("original_audio", {})
    mix = {"offset": 0.0, "duck": None, "bed_db": sound.get("bed_db", 0), "duck_db": sound.get("duck_db", -14)}
    if not spec.get("dialogue", "").strip():
        return mix, None
    speech = None
    if spec.get("dialogue_zh"):   # Flow says it, aloud on camera or as a voice-over: our voice starts with it
        spans = sound_spans(clip, VOICE_BAND)
        speech = (spans[0][0], spans[-1][1]) if spans else None
    if speech:
        mix["offset"] = round(min(max(speech[0], 0.0), max(seconds - voice_length, 0.0)), 2)
    voice = (mix["offset"], mix["offset"] + voice_length)
    mix["duck"] = (round(min(voice[0], speech[0] if speech else voice[0]) - 0.1, 2),
                   round(max(voice[1], speech[1] if speech else voice[1]) + 0.1, 2))
    return mix, speech


def fit_voice(audio, length, seconds, target):
    """A voice longer than the video is sped up (atempo keeps the pitch) to end 0.05 s inside it, into `target`.
    The raw voice may need at most film.json "max_voice_speedup" (1.25x); a longer one would sound rushed and is
    refused. Returns (voice file, its length, speed)."""
    speed = length / (seconds - 0.05)
    if speed <= 1:
        return audio, length, 1.0
    limit = load_config("film.json").get("max_voice_speedup", 1.25)
    if speed > limit:
        raise ValueError(f"The voice is {length:.1f} s for a {seconds:.1f} s video: fitting it needs more than {limit}x "
                         "speed and would rush it. Shorten the line, or lengthen the shot.")
    ffmpeg("-i", str(audio), "-af", f"atempo={speed:.4f}", str(part(target)))
    part(target).replace(target)
    return target, duration(target), round(speed, 3)


def check(project, job, ctx):
    p = job.payload
    selection = project.selection(p["scene"], p["shot"])
    if selection.get("audio_revision") != p.get("audio_revision") or selection["version"] != p["version"]:
        raise ValueError("Narration or storyboard revision is superseded")
    spec = with_audio_line(with_chinese(project.spec(p["scene"], p["shot"], p["version"]), selection), p)
    directory = project.check_dir(p)
    directory.mkdir(parents=True, exist_ok=True)
    clip_manifest = read(project.take_dir(p) / "result.json")
    clip = project.verify(clip_manifest["artifact"])
    audio = project.verify(read(project.audio(p).with_suffix(".json"))["artifact"])
    length, voice_length = duration(clip), duration(audio)
    if not length or "Video:" not in info(clip) or length < spec["seconds"] - 0.15:
        raise ValueError("Clip has a missing video stream or insufficient duration")
    if not voice_length:
        raise ValueError("Generated voice file is invalid")
    # The voice is made before the video; it is fitted here, to the video Flow made.
    audio, voice_length, voice_speed = fit_voice(audio, voice_length, length, directory / "voice.wav")
    ffmpeg("-xerror", "-i", str(clip), "-f", "null", "-")
    cfg = load_config("film.json")
    preview = directory / "preview.mp4"
    if p.get("thought"):
        # The original clip may contain the earlier Mandarin thought. Keep its ambience subdued
        # throughout the shot while the revised Vietnamese voice-over tells the new line.
        mix, speech = take_mix(clip, {**spec, "dialogue_zh": ""}, "thought", spec["seconds"], voice_length, cfg)
        mix.update(duck=(0, spec["seconds"] + 0.15), duck_db=min(mix["duck_db"], -28))
    else:
        mix, speech = take_mix(clip, spec, p.get("delivery"), spec["seconds"], voice_length, cfg)
    warnings = []
    if spec.get("dialogue_zh") and (p.get("delivery") or spec.get("delivery")) == "speech":
        if not speech:
            warnings.append("Flow made no audible line: the mouth may not move")
        elif speech[1] > spec["seconds"]:
            warnings.append("Flow's Chinese line runs past the end of the shot")
    # The preview is what ships: 1080p (a 1080p clip keeps its detail; an older 720p clip is resized).
    normalize(clip, audio, preview, spec["seconds"], cfg["export_width"], cfg["export_height"], cfg["fps"], mix)
    prepare_preview(preview)
    poster = directory / "poster.jpg"
    ffmpeg("-i", str(preview), "-frames:v", "1", str(part(poster)))
    part(poster).replace(poster)
    subtitles = directory / "preview.vtt"
    cue = (f"{stamp(mix['offset']).replace(',', '.')} --> "
           f"{stamp(min(mix['offset'] + voice_length, spec['seconds'])).replace(',', '.')}\n{spec.get('dialogue', '')}\n")
    subtitle_tmp = subtitles.with_suffix(".part.vtt")
    subtitle_tmp.write_text("WEBVTT\n\n" + (cue if spec.get("dialogue") else ""), encoding="utf-8")
    subtitle_tmp.replace(subtitles)
    manifest = {"artifact": project.manifest(preview), "extras": [project.manifest(poster), project.manifest(subtitles)],
                "duration": duration(preview),
                "voice_duration": voice_length, "voice_speed": voice_speed, "voice_offset": mix["offset"],
                "flow_speech": speech,
                "warnings": warnings, "input_hash": object_hash([clip_manifest, spec])}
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
                start = elapsed + shot.get("voice_offset", 0)
                end = min(start + shot.get("voice_seconds", shot["seconds"]), elapsed + shot["seconds"])
                entries.append(f"{len(entries) + 1}\n{stamp(start)} --> {stamp(end)}\n{shot['dialogue']}\n")
            elapsed += shot["seconds"]
        listing = temp / "concat.txt"
        listing.write_text("\n".join(lines), encoding="utf-8")
        ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(part(target)))
        part(target).replace(target)
    prepare_preview(target)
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
