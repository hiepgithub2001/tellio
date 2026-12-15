# Tellio

Vietnamese audiobooks: a web chapter goes in; an mp3, subtitles and a video come out.
One northern male narrator on VieNeu-TTS v3 Turbo. No LLM in the pipeline.

```
fetch_story.py → clean.py → split.py → voice.py → join.py → package.py
   raw.txt       clean.txt  script.json  segments/   out/*.wav   out/*.mp3 .srt .mp4
```

Only `voice.py` is heavy: GPU recommended, CPU works at about 2× real time.

System design (open in a browser): [`docs/system-design.html`](docs/system-design.html).
Some details there predate the build; this README is current.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt          # CPU
.venv/bin/pip install "vieneu[cuda]"               # GPU PC (NVIDIA), instead of plain vieneu
```

On Windows use `.venv\Scripts\python` and `.venv\Scripts\pip`. The first voice run
downloads the model from Hugging Face. ffmpeg comes with `imageio-ffmpeg`.

## Use

Run commands from `src/`.

```bash
cd src
# 1. fetch chapters (writes stories/<slug>/chapters/NNNN/raw.txt and book.json)
../.venv/bin/python fetch_story.py <listing_url> quan-khi --all      # or --max 2 to try; rerun to resume

# 2. pick the narrator: same text read by every candidate voice → stories/quan-khi/voice_test/
../.venv/bin/python voice.py quan-khi --chapters 1 --voices-test --blocks 4
#    then set "voice" in config/voice.json

# 3. everything else in one go
../.venv/bin/python run.py quan-khi --chapters 1-2 --video

# experiment: chapter 1 read as one whole text, to compare with the block version
../.venv/bin/python voice.py quan-khi --chapters 1 --whole
```

`run.py` takes `--from` / `--to` (clean, split, voice, join, package) and `--voice "Name"`.
Every step can also run alone. Reruns are safe: a block whose text, voice and
settings did not change is never generated again.

Tests: `.venv/bin/python tests/test_text.py`

## Files

```
stories/<slug>/
  source.txt, book.json          from the fetcher; book.json has a status per chapter
  voice_test/<voice>.wav         from voice.py --voices-test
  cover.jpg                      optional picture for the mp4
  chapters/NNNN/
    raw.txt                      as fetched, never edited
    clean.txt                    tidied text, "— " marks dialogue, "***" a scene break
    script.json                  one block per title, paragraph or dialogue line:
                                 text, spoken (how VieNeu reads it), pause_after,
                                 then wav, duration, start, end
    segments/NNNN-<hash>.wav     one file per block
    out/chuong-NNNN.wav .mp3 .srt .mp4
config/
  voice.json                     narrator voice, candidates, temperature, batch size
  pauses.json                    silence after each kind of block (seconds), jitter
  abbreviations.json             words to rewrite before speaking
src/                             the modules
tests/test_text.py
```

## Notes

- VieNeu's own normalizer already reads numbers, money, dates, times, percentages and
  common abbreviations (UBND, HĐND, TP.HCM). Check the `spoken` field in script.json;
  add a word to `config/abbreviations.json` only if you hear it read wrongly.
- Pauses inside a paragraph come from VieNeu and punctuation; pauses between blocks
  come from `config/pauses.json`, varied by ±10% so they do not sound mechanical.
- Northern male presets in VieNeu 3.8.7: Thiện Minh, Thiền Tâm Đức, Thanh Bình
  (labelled storytelling), Hải Đăng, Phạm Tuyên, Xuân Vĩnh, Quốc Tuấn, Minh Đức (news),
  Adam bựa.
- VieNeu adds an inaudible AI watermark only when installed with the `watermark` extra
  (`pip install "vieneu[watermark]"`); the requirements here leave it out.
- Owning the site is not the same as holding audio rights to a novel: get the author's
  or translator's permission before publishing narrated chapters.
