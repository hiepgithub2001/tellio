#!/usr/bin/env python3
"""Voice: chapters/NNNN/script.json -> segments/*.wav (one file per block)

Runs VieNeu-TTS v3 Turbo with one narrator voice from config/voice.json.
On a GPU PC (with `pip install "vieneu[cuda]"`) it batches blocks for speed;
on CPU it still works, at about real time.

Each block's file name holds a hash of its text, voice and settings, so a
block is generated only once: rerun after a crash and it continues; change one
paragraph and only that block is generated again.

Usage:
  python src/voice.py <slug> [--chapters 1] [--voice "Thanh Bình"]
  python src/voice.py <slug> --voices-test [--blocks 4]   # same text, every candidate voice
  python src/voice.py <slug> --voices-test --voices north_male,north_female
  python src/voice.py <slug> --voices-test --voices "my-voice"   # cloned from voices/my-voice.wav
  python src/voice.py <slug> --whole --chapters 1         # whole clean.txt in one call (experiment)
"""

import hashlib
import json
import time

import soundfile as sf

from tellio.core.config import ROOT, load_config

from tellio.adapters.storage import chapter_dir, load_json, parse_chapters, save_json, set_status

from tellio.core.arguments import chapter_parser

MODEL = "vieneu-v3turbo"


def load_tts():
    from vieneu import Vieneu  # slow import: only when we really generate
    print("Loading VieNeu-TTS v3 Turbo (first run downloads the model)…")
    t = time.time()
    tts = Vieneu()
    print(f"  loaded in {time.time() - t:.0f} s")
    return tts


VOICES = ROOT / "voices"   # cloned voices: voices/<name>.wav (3-8 s of one clear speaker)


def check_voice(tts, voice):
    """A preset name, or the name of a clip in voices/, which is cloned on first use."""
    clip = VOICES / f"{voice}.wav"
    if clip.exists():
        if voice not in [vid for _, vid in tts.list_preset_voices()]:
            tts.add_voice(voice, str(clip))
        return
    names = [vid for _, vid in tts.list_preset_voices()]
    if voice not in names:
        raise SystemExit(f"Unknown voice {voice!r}. Presets: {', '.join(names)}; "
                         f"or put {voice}.wav in {VOICES}")


def block_hash(text, voice, temperature, take=1):
    """take 2, 3 … give the same text a new file: another reading, for a film line that
    came out too long. Take 1 keeps the old key, so existing audiobook blocks stay valid."""
    clip = VOICES / f"{voice}.wav"   # a re-recorded clip must regenerate the blocks
    clip_id = hashlib.sha1(clip.read_bytes()).hexdigest() if clip.exists() else ""
    parts = [MODEL, voice, clip_id, temperature, text] + ([take] if take > 1 else [])
    key = json.dumps(parts, ensure_ascii=False)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]


def voice_chapter(tts, slug, n, voice, cfg):
    voice_folder(tts, chapter_dir(slug, n), voice, cfg, label=f"{n:04d}")
    set_status(slug, n, "voiced")


def voice_folder(tts, folder, voice, cfg, label=None):
    """Voice every block of folder/script.json into folder/segments/: a chapter or a film."""
    label = label or folder.name
    script_path = folder / "script.json"
    script = load_json(script_path)
    seg_dir = folder / "segments"
    seg_dir.mkdir(exist_ok=True)

    todo = []
    for b in script["blocks"]:
        h = block_hash(b["text"], voice, cfg["temperature"], b.get("take", 1))
        b["wav"] = f"segments/{b['id']:04d}-{h}.wav"
        b["voice"] = voice
        if (folder / b["wav"]).exists():
            b["duration"] = round(sf.info(str(folder / b["wav"])).duration, 3)
        else:
            todo.append(b)
    print(f"  [{label}] {len(script['blocks'])} blocks, {len(todo)} to generate with {voice}")

    started, audio_s = time.time(), 0.0
    size = max(1, cfg["batch_size"])
    for i in range(0, len(todo), size):
        group = todo[i:i + size]
        audios = tts.infer_batch([b["text"] for b in group], voice=voice,
                                 temperature=cfg["temperature"])
        for b, audio in zip(group, audios):
            part = folder / (b["wav"][:-4] + ".part.wav")  # renamed when complete: a crash
            tts.save(audio, part)                           # never leaves a half file that
            part.replace(folder / b["wav"])                 # a rerun would take as done
            b["duration"] = round(len(audio) / tts.sample_rate, 3)
            audio_s += b["duration"]
        save_json(script_path, script)  # checkpoint after every group
        print(f"    {min(i + size, len(todo))}/{len(todo)} blocks done")

    save_json(script_path, script)
    if todo:
        took = time.time() - started
        print(f"  [{label}] {audio_s / 60:.1f} min of audio in {took / 60:.1f} min "
              f"({audio_s / took:.1f}× real time)")


def voices_test(tts, slug, chapter, voices, n_blocks, cfg):
    script = load_json(chapter_dir(slug, chapter) / "script.json")
    text = "\n".join(b["text"] for b in script["blocks"][:n_blocks])
    out = ROOT / "voice_test"  # one folder for every story: the samples compare voices, not stories
    out.mkdir(exist_ok=True)
    (out / "text.txt").write_text(text + "\n", encoding="utf-8")
    for voice in voices:
        t = time.time()
        audio = tts.infer(text, voice=voice, temperature=cfg["temperature"])
        path = out / f"{voice}.wav"
        tts.save(audio, path)
        print(f"  {voice:<14} {len(audio) / tts.sample_rate:5.1f} s audio, "
              f"{time.time() - t:5.1f} s to make → {path}")


def whole(tts, slug, n, voice, cfg):
    folder = chapter_dir(slug, n)
    text = (folder / "clean.txt").read_text(encoding="utf-8").replace("— ", "")
    t = time.time()
    audio = tts.infer(text, voice=voice, temperature=cfg["temperature"])
    (folder / "out").mkdir(exist_ok=True)
    path = folder / "out" / f"whole-{voice}.wav"
    tts.save(audio, path)
    print(f"  [{n:04d}] whole text: {len(audio) / tts.sample_rate / 60:.1f} min audio "
          f"in {(time.time() - t) / 60:.1f} min → {path}")


def run(slug, chapters, voice=None, tts=None):
    """Returns the loaded model, so a caller can pass it back in for the next chapter."""
    cfg = load_config("voice.json")
    voice = voice or cfg["voice"]
    tts = tts or load_tts()
    check_voice(tts, voice)
    for n in chapters:
        voice_chapter(tts, slug, n, voice, cfg)
    return tts


if __name__ == "__main__":
    p = chapter_parser(__doc__.splitlines()[0])
    p.add_argument("--voice", help="preset voice name (default: config/voice.json)")
    p.add_argument("--voices-test", action="store_true", help="read the same text with every candidate voice")
    p.add_argument("--voices", help='for --voices-test: comma-separated names, or a group from voice.json (e.g. "north_female")')
    p.add_argument("--blocks", type=int, default=4, help="blocks of text for --voices-test")
    p.add_argument("--whole", action="store_true", help="read clean.txt in one call (experiment)")
    args = p.parse_args()
    chapters = parse_chapters(args.chapters, args.slug)
    cfg = load_config("voice.json")

    if args.voices_test:
        tts = load_tts()
        if args.voices:
            voices = []
            for item in args.voices.split(","):
                voices += cfg.get("groups", {}).get(item.strip(), [item.strip()])
        else:
            voices = [args.voice] if args.voice else cfg["candidates"]
        for v in voices:
            check_voice(tts, v)
        voices_test(tts, args.slug, chapters[0], voices, args.blocks, cfg)
    elif args.whole:
        tts = load_tts()
        v = args.voice or cfg["voice"]
        check_voice(tts, v)
        for n in chapters:
            whole(tts, args.slug, n, v, cfg)
    else:
        run(args.slug, chapters, args.voice)
