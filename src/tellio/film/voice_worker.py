"""Run one shot's Vietnamese dialogue on the existing GPU TTS environment."""

import sys

from tellio.adapters.config import load_config
from tellio.adapters.ffmpeg import ffmpeg, part
from tellio.film.project import Project, review_assets, with_audio_line
from tellio.shared.voice import check_voice, load_tts


def run(story, episode, scene, shot, version, voice_id=None, audio_revision=None, narration=None, thought=None, thought_zh=None):
    project = Project(story, episode)
    payload = {"scene": scene, "shot": shot, "version": version}
    if audio_revision:
        payload.update(audio_revision=audio_revision, narration=narration, thought=thought, thought_zh=thought_zh)
    spec = with_audio_line(project.spec(scene, shot, version), payload)
    target = project.audio(payload)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return
    temporary = part(target)
    if spec.get("dialogue", "").strip():
        cfg = load_config("voice.json")
        voice = voice_id or spec.get("voice") or load_config("film.json")["voice"]
        tts = load_tts()
        check_voice(tts, voice)
        tts.save(tts.infer(spec["dialogue"], voice=voice, temperature=cfg["temperature"]), temporary)
    else:
        ffmpeg("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", str(spec["seconds"]), str(temporary))
    temporary.replace(target)


def reference_sample(story, episode, asset_id, version, voice, sample):
    project = Project(story, episode)
    asset = next(a for a in review_assets(project.current_plan()) if a["id"] == asset_id)
    target = project.asset_dir(asset, version) / "voice.wav"
    if target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tts = load_tts()
    check_voice(tts, voice)
    temporary = part(target)
    tts.save(tts.infer(sample, voice=voice, temperature=load_config("voice.json")["temperature"]), temporary)
    temporary.replace(target)


if __name__ == "__main__":
    if sys.argv[1] == "--reference":
        reference_sample(*sys.argv[2:])
    else:
        run(*sys.argv[1:])
