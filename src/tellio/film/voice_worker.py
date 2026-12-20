"""Run one shot's Vietnamese dialogue on the existing GPU TTS environment."""

import sys

from tellio.adapters.config import load_config
from tellio.adapters.ffmpeg import ffmpeg, part
from tellio.film.project import Project
from tellio.shared.voice import check_voice, load_tts


def run(story, episode, scene, shot, version):
    project = Project(story, episode)
    payload = {"scene": scene, "shot": shot, "version": version}
    spec = project.spec(scene, shot, version)
    target = project.audio(payload)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return
    temporary = part(target)
    if spec.get("dialogue", "").strip():
        cfg = load_config("voice.json")
        voice = spec.get("voice") or load_config("film.json")["voice"]
        tts = load_tts()
        check_voice(tts, voice)
        tts.save(tts.infer(spec["dialogue"], voice=voice, temperature=cfg["temperature"]), temporary)
    else:
        ffmpeg("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", str(spec["seconds"]), str(temporary))
    temporary.replace(target)


if __name__ == "__main__":
    run(*sys.argv[1:])
