# Tellio

Vietnamese audiobooks: a web chapter goes in; an mp3, subtitles and a video come out,
and the video can go up to YouTube.
The default audiobook narrator is `cdwhy`, loaded from `voices/cdwhy.wav` by
VieNeu-TTS v3 Turbo. No LLM in the pipeline.

```
fetch-truyenfull → clean   →  split      →  voice    →  join      →  package         →  upload
             (tellio publish runs clean … upload in one command)
   (other sources: fetch-youtube-video, fetch-youtube-playlist, import-pdf;
    transcribe makes subtitles for videos that have none)
   raw.txt       clean.txt  script.json  segments/   out/*.wav   out/*.mp4 .srt        YouTube
                                         (wavs are deleted once the mp4 is made)
```

Only `tellio voice` is heavy: it runs on the GPU PC (RTX 4080 SUPER, about 50-70× real time);
the NAS CPU manages about 1.2×. Measured: one 9-minute chapter goes from web page to a
playable YouTube video in about 90 s; voicing 10 min of audio peaks at 2.9 GB of VRAM.

Job dispatcher design, with the job state machine (open in a browser):
[`docs/dispatcher.html`](docs/dispatcher.html); its source is `docs/dispatcher.src.html`.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt          # CPU
.venv/bin/pip install "vieneu[cuda]"               # GPU PC (NVIDIA), instead of plain vieneu
```

On Windows use `.venv\Scripts\python` and `.venv\Scripts\pip`. The first voice run
downloads the model from Hugging Face. ffmpeg comes with `imageio-ffmpeg`.

## NAS job dispatcher

One cron line runs `tellio dispatch` every two minutes. Each tick starts every job
that fits now, then exits; it never waits for work. Each job runs in its own
detached process (`tellio exec <id>`), logged to `logs/jobs/<id>.log`.

By hand, a tick takes two more flags:

```bash
.venv/bin/tellio dispatch --dry-run                        # what would start now, and why each job waits; changes nothing
.venv/bin/tellio dispatch --kind film_voice,film_keyframe  # start only these kinds (repeat or comma-separate)
```

A dry run takes no lock, saves no reason and starts nothing. `--kind` leaves jobs of
other kinds as they are; a dependency of another kind must still be done.
Manual submissions and the film production workflow create jobs with their dependencies
in `depends_on`.

| Kind | What it does | Runs on |
| --- | --- | --- |
| `fetch_truyenfull` | downloads new chapters of a story | NAS |
| `fetch_youtube` | a YouTube playlist or video of a reading becomes a story | NAS |
| `import_pdf` | a text-based PDF becomes a story | NAS |
| `whisper_subtitles` | transcribes playlist videos without Vietnamese subtitles | GPU PC |
| `audiobook_render` | clean → split → voice → join → package for one chapter group | GPU PC + NAS |
| `ytb_clip_upload` | joins the group's videos, uploads the video and adds it to its playlists (API quota) | NAS + YouTube API |
| `ytb_metadata_upload` | after its clip job: thumbnail and subtitles (a film's playlist too) in YouTube Studio, no quota | NAS + Studio browser |
| `film_dubbing` | a Vietnamese voice-over track for a film in Jellyfin | GPU PC + NAS |

### One tick

1. Take `state/dispatch.lock`; a second tick at the same time exits.
2. Recover: a `running` job whose lock (`state/jobs/<id>.lock`) can be taken has no
   executor (a crash, `kill -9` or a NAS restart). It goes back to `pending` and runs again.
3. Read the probes once (`gpu_ssh`, `cpu`, `disk:/mnt/ssd`). A probe that fails means
   unknown, and unknown means wait.
4. List the ready jobs: `pending`, due, and every job in `depends_on` done. Try them in
   this order: highest priority (a job takes the highest priority of the pending jobs
   waiting on it); then jobs whose `depends_on` is done before jobs with none, so a
   started chain goes on before a new one; then the lowest id. A failed, missing or
   cyclic dependency, or a retry time not reached yet, is recorded as the job's
   `blocked_reason` (shown by `jobs list`).
5. Admit: kind enabled, fewer running than `max_concurrent` and any shared concurrency
   caps, no kind cooldown, every
   resource in the kind's `peak` known and free enough, one start per resource per
   tick, and the kind's own check (GPU kinds: no earlier run still holds its GPU lock).
   Nothing is reserved.
6. Take the job lock, claim the job in SQLite (`pending → running`, attempts + 1) and
   start the executor, which inherits the lock and holds it until it exits.

Cron runs a tick every two minutes; it wakes the queue for retries, cooldowns, crash recovery
and new jobs. When a job ends `Done` or `Fatal` (which frees its resource), its executor also runs one
tick at once, so the jobs that needed it start without waiting for cron if resources
allow. When a job ends `Retry` due within 30 minutes, its executor lets the job lock go,
waits until the retry is due and runs a tick then; later retries are left to cron.
All take the same `state/dispatch.lock`: when it is busy, a cron tick exits, and
the tick after a Done or a retry waits up to 60 s for it. All write to `logs/dispatch.log`.
The film review API also requests a tick after a successful review that may queue work,
a reconciliation or a manual retry, using the same lock and log.

A handler ends with `Done`, `Retry` (after `retry_after_min`), `Cooldown` (the whole
kind waits; `ytb_clip_upload` after a quota 403, for `cooldown_after_quota_h`) or
`Fatal` (waits for `tellio jobs retry`). An unexpected error is a `Retry`. Work is
saved in the job's checkpoint after each step, so a rerun continues: a render keeps
finished voice clips; an upload resumes its session or, once the video exists, adds
only the missing playlist; its `ytb_metadata_upload` job then sets only what is still missing.
A group whose rendered files are missing and that has no video fails: add an `audiobook_render`
job, then retry. `ytb_clip_upload` jobs and the manual `upload`/`publish` commands share one
upload lock; Studio work is serialised by its own lock.

### Job states

```
jobs add · plan · migrate
        │
        ▼
     pending ──── claim (tick) ───► running ──── Done ────► done (final)
      ▲  ▲  ▲                        │   │   │
      │  │  └─ died · spawn failed ──┘   │   └─── Fatal ──► failed
      │  │                               │                    │
      │  │      Retry · Cooldown · error ▼                    │
      │  └─ time passes · retry ── pending (run_after later)  │
      │                                                       │
      └────────────── jobs retry · jobs resolve ──────────────┘
```

| Status | Meaning |
| --- | --- |
| `pending` | waits until its `run_after` has passed and every job in `depends_on` is done |
| `running` | claimed by a tick; its executor holds `state/jobs/<id>.lock` |
| `done` | finished; never touched again |
| `failed` | stopped by `Fatal`; only `jobs retry` or `jobs resolve` brings it back |

A claim adds 1 to `attempts`. `Retry` and errors wait `retry_after_min`; `Cooldown` makes
every job of the kind wait. A crashed executor's job goes back to `pending` at once.
A pending job that cannot start keeps its status and says why in `blocked_reason`
(`jobs list`). The checkpoint survives every move. `jobs plan` and `jobs migrate`
can also add a job directly as `done` (finished video) or `failed` (uncertain upload).

### Configuration

`config/jobs.json`: the probes, then one entry per kind. `peak` is the estimated free
amount a job needs to start (GB), first estimates until measured.

```json
"audiobook_render": { "max_concurrent": 3, "retry_after_min": 30, "peak": { "vram_gb": 4, "gpu_ram_gb": 3, "disk_gb": 5 } },
"ytb_clip_upload":   { "max_concurrent": 1, "retry_after_min": 120, "cooldown_after_quota_h": 2 },
"ytb_metadata_upload": { "max_concurrent": 1, "retry_after_min": 30 }
```

Set `"enabled": false` in a kind to stop new starts; running jobs finish.

### Schedule

```cron
*/2 * * * * cd /mnt/ssd/tellio && PYTHONUNBUFFERED=1 .venv/bin/tellio dispatch >> logs/dispatch.log 2>&1 # tellio-dispatch
```

The timer considers all configured kinds. Google Flow jobs share one slot; audiobook rendering,
film voice rendering and film dubbing share three slots; YouTube uploads have one slot.
Individual kind caps, live resource checks, dependency checks and retry/cooldown times still apply.
Every tick shares one dispatcher lock: a tick that finds it busy skips its turn.

The deploy line next to it is in "Tests, CI and deploy".

### Add and follow jobs

Add jobs only with `tellio jobs add` or `tellio jobs plan`, never with SQL into
`state/jobs.sqlite3`: the command checks the payload is JSON, that every `depends_on`
job exists, and that a `--key` is not taken. A job is picked up by the next tick
(within an hour; run `tellio dispatch` to start it now). For audiobooks, prepare the story's `cover.jpg` and dedicated
playlist (steps 2 and 4 below) first.

| Kind | Payload (JSON; `?` = optional) | Same as by hand |
| --- | --- | --- |
| `fetch_truyenfull` | `url`, `slug`, `all?`, `max?`, `delay?`, `refetch?` | `tellio fetch-truyenfull <url> <slug> --all` |
| `fetch_youtube` | `playlist` or `video` (a link), `slug?`, `title?`, `reverse?` (playlist only) | `tellio fetch-youtube-playlist` / `tellio fetch-youtube-video` |
| `import_pdf` | `pdf` (a path), `slug`, `title?`, `bookmark_level?`, `deep_work_layout?` | `tellio import-pdf <pdf> --slug …` |
| `whisper_subtitles` | `slug`, `url` (the playlist), `videos?` (e.g. `"5,9"`), `model?` | `tellio transcribe <slug> <url>` (on the GPU PC) |
| `audiobook_render` | `story`, `chapters` (a list) | `tellio render <story> --chapters … --video-only` |
| `ytb_clip_upload` | `story`, `chapters` (a list: one video) | `tellio upload <story> --chapters …` |
| `ytb_metadata_upload` | the same payload as its clip job, which it lists in `--depends-on` | — |
| `film_dubbing` | `film` (folder name, or part of it, or the video's path), `audio?`, `srt?` | `tellio dub "<film>"` |

`audiobook_render`, `ytb_clip_upload` and `ytb_metadata_upload` are normally added by `jobs plan`,
which also chains them. Every job that puts a video on YouTube is a `ytb_clip_upload` job with a
`ytb_metadata_upload` job that depends on it. Options: `--priority N` (higher starts first), `--depends-on 12,13` (start
only after those jobs are done), `--key NAME` (adding the same key again adds nothing).
`jobs add` and `jobs plan` are manual submissions and default to priority 0.
System-generated jobs, including final film uploads, default to priority 1.
Narrator reference jobs use priority 2.
`jobs add` prints the new job's id, for the next job's `--depends-on`.

```bash
cd /mnt/ssd/tellio
# a story's chapter groups: an audiobook_render job (if not rendered), a ytb_clip_upload job and a
# ytb_metadata_upload job each; each video waits for the story's previous video. Adding the same groups
# again adds nothing.
.venv/bin/tellio jobs plan quan-sach --group 50 --dry-run
.venv/bin/tellio jobs plan quan-sach --group 50 [--chapters 1-500] [--priority 5]
# any other job
.venv/bin/tellio jobs add fetch_truyenfull --payload '{"url": "https://truyenfull.vision/quan-sach/", "slug": "quan-sach", "all": true}'
# a chain: fetch the playlist, transcribe the videos it had no subtitles for, fetch again
.venv/bin/tellio jobs add fetch_youtube --payload '{"playlist": "<url>", "slug": "x"}'             # Added job 12.
.venv/bin/tellio jobs add whisper_subtitles --payload '{"slug": "x", "url": "<url>"}' --depends-on 12  # Added job 13.
.venv/bin/tellio jobs add fetch_youtube --payload '{"playlist": "<url>", "slug": "x"}' --depends-on 13
.venv/bin/tellio jobs add film_dubbing --payload '{"film": "Heat", "audio": 2}'
.venv/bin/tellio jobs status
.venv/bin/tellio jobs list --status pending     # with why each one waits
tail -f logs/dispatch.log logs/jobs/<id>.log
.venv/bin/tellio jobs retry 42                  # a failed job, or one waiting for its retry time
```

After checking YouTube, settle a failed upload whose outcome was uncertain:

```bash
.venv/bin/tellio jobs resolve 42 --youtube-id EXISTING_ID   # the video exists: finish its metadata
.venv/bin/tellio jobs resolve 42 --retry-upload             # no video was published: upload again
```

Jobs live in `state/jobs.sqlite3` (gitignored, readable only by its owner: it holds
upload session links). The old queue `state/tasks.sqlite3` was copied once with
`tellio jobs migrate` and is kept unchanged as a backup.

### Source layout

All code is in `src/tellio/`. Every command is `.venv/bin/tellio <command>` (or
`PYTHONPATH=src python -m tellio <command>`, as on the GPU PC); `tellio --help` lists them.

A microkernel: a kernel that knows no kind, one folder per kind (the plug-ins), code more
than one kind uses, and adapters for everything outside Tellio.

| Package | Responsibility |
| --- | --- |
| `kernel/` | job store, ready-job order, admission, locks, dispatcher and executor; knows no kind |
| `kinds/<kind>/` | one folder per job kind: `handler.py` (registered by name) and all the code only that kind uses |
| `shared/` | code more than one kind uses: clean, split, voice, join, package, render, chapter videos, subtitles |
| `adapters/` | everything outside Tellio: config and story files, the GPU PC over SSH and Wake-on-LAN, ffmpeg, yt-dlp, the web, the YouTube upload API, Jellyfin, child processes |

| Kind folder | Holds | Commands |
| --- | --- | --- |
| `fetch_truyenfull/` | the truyenfull fetcher | `fetch-truyenfull` |
| `fetch_youtube/` | stories from a video's or playlist's subtitles | `fetch-youtube-video`, `fetch-youtube-playlist` |
| `import_pdf/` | stories from a text-based PDF | `import-pdf` |
| `whisper_subtitles/` | transcription on the GPU PC | `transcribe` |
| `audiobook_render/` | only the handler: rendering is in `shared/`, which `publish` uses too | (`render` is in `shared/`) |
| `ytb_clip_upload/` | the uploader, metadata, job planning, publish, join-book | `upload`, `publish`, `join-book` |
| `film_dubbing/` | the dub: script, voicing, placing, mixing | `dub`, `dub-script`, `dub-place`, `dub-mix` |

Rules, checked by `tests/test_kernel.py`: the kernel imports no kind and no shared code; no kind
imports another kind; `shared/` imports only `shared/` and `adapters/`; `adapters/` import only
adapters; only `adapters/` call programs and services (subprocess, requests, yt-dlp, ffmpeg, sockets).

`.venv/bin/tellio` comes from `.venv/bin/pip install -e . --no-deps` (an editable install:
it runs the code in `src/`). Without it, `PYTHONPATH=src .venv/bin/python -m tellio` works the same.

## Use: end to end

Two machines share one copy of the project. The **NAS** (`/mnt/ssd/tellio`) fetches
and uploads. The **GPU PC** (WSL, reached from the NAS over Tailscale with the SSH
target in `config/gpu.json`) voices and packages; it sees the same folder at `/mnt/nas-ssd/tellio` over
NFS, so nothing is copied back and forth. Each machine has its own venv:
`/mnt/ssd/tellio/.venv` on the NAS, `~/tellio/.venv` on the GPU PC.
Use the IP, not the name `wsl-rtx4080`: the SSH host key is saved under the IP.

Every step skips finished work (tracked per chapter in `book.json`), so any command
can simply be run again after a crash, a dropped connection or a full quota.

For long stories, fetch the chapters, prepare the thumbnail and dedicated playlist,
then add its jobs with `tellio jobs plan`. The NAS dispatcher above renders and uploads them.
For manual processing, steps 3 and 5 can be run individually or combined through
`tellio publish`.

### 0. Once: verify the YouTube channel

Verify it by phone at youtube.com/verify. Without this YouTube refuses videos over
15 min (so several chapters cannot go into one video) and custom thumbnails.

### 1. Fetch the story (NAS)

```bash
cd /mnt/ssd/tellio
.venv/bin/tellio fetch-truyenfull https://truyenfull.live/quan-khi/ quan-khi --all
```

Writes `stories/quan-khi/chapters/NNNN/raw.txt`, `book.json` and the site's cover as
`cover-source.jpg`. It waits 1.5 s between pages: about 45 min for 1,730 chapters.
`--max 10` fetches only the first 10. As a job (see "Add and follow jobs"):
`tellio jobs add fetch_truyenfull --payload '{"url": "https://truyenfull.live/quan-khi/", "slug": "quan-khi", "all": true}'`.

**From one YouTube video of a book being read.** Downloads its Vietnamese subtitles and
thumbnail, finds the chapters, and makes every `script.json`. A `.vtt`/`.srt` file you
already have works the same way (then `--title` is needed):

```bash
.venv/bin/tellio fetch-youtube-video "https://www.youtube.com/watch?v=9dIdjVy4-dw"
.venv/bin/tellio fetch-youtube-video "Tâm Lý Học Về Tiền.vi.vtt" --slug tam-ly-hoc-ve-tien --title "Tâm Lý Học Về Tiền"
```

### Join a whole book into one video

For a short book uploaded as a single video (the Books playlist) or watched in Jellyfin:

```bash
.venv/bin/tellio join-book luoc-su-thoi-gian
```

It joins every chapter mp4 without re-encoding and writes `stories/<slug>/<slug>.mp4`, `<slug>.srt`
(subtitles shifted into place) and `<slug>-chapters.txt` (YouTube chapter markers). Every chapter
needs its mp4 first. Long stories go up in groups instead (`tellio upload --chapters A-B`), which use
the same join.

### Wake the GPU PC (Wake-on-LAN)

When the GPU PC is off or asleep, the NAS can switch it on (same home network only):

```bash
.venv/bin/tellio wake-gpu    # sends the magic packet to config/gpu.json "mac", waits for SSH
```

Needs, once: BIOS → Advanced → APM Configuration → Power On By PCI-E = Enabled, ErP Ready =
Disabled; Windows: the Ethernet adapter's "Wake on Magic Packet" and "Shutdown Wake-On-Lan" on,
Fast Startup off; a wired connection.

### Transcribe service (videos with no subtitles)

YouTube makes no captions for some videos (often very long ones), and some captions stop
early. `tellio transcribe` transcribes those videos on the GPU PC, then the playlist
fetcher builds the story from all of them:

```bash
# on the GPU PC (its own venv, so VieNeu's stays untouched)
cd /mnt/nas-ssd/tellio/src
PATH=~/whisper-venv/bin:$PATH ~/whisper-venv/bin/python -m tellio transcribe <slug> "<playlist url>"               # every video with no subtitle file yet
PATH=~/whisper-venv/bin:$PATH ~/whisper-venv/bin/python -m tellio transcribe <slug> "<playlist url>" --videos 9    # redo one (e.g. captions that stop early)
# then on the NAS
.venv/bin/tellio fetch-youtube-playlist "<playlist url>"
```

As jobs, the same three steps are a chain of `fetch_youtube` → `whisper_subtitles` →
`fetch_youtube` (example in "Add and follow jobs"). The `whisper_subtitles` job halves
its batch and runs again when the GPU runs out of memory (exit 3).

- **Model:** Whisper large-v3 (faster-whisper, batched, with a voice-activity filter). Tried
  against PhoWhisper-large on this narration: closer to YouTube's captions, and punctuated
  (PhoWhisper writes lowercase with no punctuation, and the voice needs sentence ends).
- **Speed:** about 50× real time on the RTX 4080 SUPER: a 10-hour video in about 12 minutes.
- **Output:** `stories/<slug>/subtitles/NN-<id>.vi.vtt`, the names the playlist fetcher reads.
  Without `--videos` it does every video that has no subtitle file yet.
- **Audio:** downloaded to `~/whisper-work/` on the GPU PC and deleted once that video's
  transcript is written. A rerun reuses a download that is still there.
- **GPU memory:** audio goes in 30-minute pieces cut at pauses. When Whisper gets stuck
  repeating itself, a batch can spike past the 16 GB, and that breaks CUDA for the whole
  process, so the script stops (exit 3) and the `whisper_subtitles` job restarts it with half the
  batch (8 → 4 → 2 → 1). Finished videos and the download are kept; the video restarts.
- **Names:** Whisper mishears some names ("hậu vệ đông" for "Hầu Vệ Đông", "tiểu dai" for
  "Tiểu Giai"). Fix them with a find-and-replace in the `.vtt` files before running the
  fetcher. `--prompt` with the names is there, but on this book it fixed nothing and a long
  one lost text.
- **Setup (once, on the GPU PC):**
  `python3 -m venv ~/whisper-venv && ~/whisper-venv/bin/pip install faster-whisper yt-dlp nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"`,
  then link any ffmpeg into `~/whisper-venv/bin/ffmpeg`.

Fetchers, by source: `tellio fetch-truyenfull` (truyenfull.live), `tellio fetch-youtube-video`
(one YouTube video or subtitle files), `tellio fetch-youtube-playlist` (a YouTube playlist), and
`tellio import-pdf` (a text-based PDF).

**From a YouTube playlist, one chapter per video** (downloads the Vietnamese subtitles,
the first video's thumbnail as the cover, then makes every `script.json`):

```bash
.venv/bin/tellio fetch-youtube-playlist "https://www.youtube.com/playlist?list=PLJfA7T6T-YRl4LchBLYhALY2b926aCjLr" --dry-run
.venv/bin/tellio fetch-youtube-playlist "https://www.youtube.com/playlist?list=PLJfA7T6T-YRl4LchBLYhALY2b926aCjLr"
```

`--dry-run` shows the book, folder and chapter titles first. `--reverse` when the playlist lists
the last part first. `--slug` / `--title` to override. Titles are the video titles without what
every video shares. A rerun downloads only missing subtitles. A video with no Vietnamese
subtitles stops it before anything is written.

A book split over several videos: download every video's subtitles into one folder, named
so they sort in reading order (`00-…vtt`, `01-…vtt`), and pass the folder:

```bash
../.venv/bin/yt-dlp --skip-download --write-subs --write-auto-subs --sub-langs vi --sub-format vtt \
  -o "00-%(id)s.%(ext)s" "https://www.youtube.com/watch?v=<id>"
.venv/bin/tellio fetch-youtube-video stories/deep-work/subtitles --slug deep-work --title "Deep Work"
```

New chapters start where the text says "Bài học N", "Chương N", "Phần N" or "Quy tắc N", in
order (numbering carries on across files), and at the start of each file. Some uploads play
the same reading two or three times: only one copy is kept.
A chapter over 5,000 words (a heading the speech recognition garbled) is cut into equal
parts titled "Phần N". Sentences that speak to the video's viewers ("đăng ký kênh") are dropped.
Auto subtitles misspell names and words: read `clean.txt` and fix it before voicing.

**From a PDF with selectable text.** From the repo root, install the optional dependency
and import the book into a new story folder.

```bash
.venv/bin/python -m pip install pymupdf
.venv/bin/tellio import-pdf book.pdf --slug my-book
```

Each bookmark at the selected level starts a chapter on its own page. Use
`--bookmark-level 2` for chapters nested under part headings. A PDF without bookmarks
imports as one chapter. Add `--deep-work-layout` when importing the original Vietnamese
*Deep Work* edition to preserve its printed footnotes in `raw.txt`.

### 2. Prepare the story thumbnail (NAS)

Place an original, finished 16:9 thumbnail at `stories/<slug>/cover.jpg`
(1280x720 recommended) before rendering. The same image is baked into every
chapter video and sent to YouTube as each video's thumbnail. See "Story
picture" below for automatic cover generation from a source image.

### 3. Voice and make the mp4s (GPU PC, started from the NAS)

```bash
tmux new -s render "ssh $(jq -r .ssh config/gpu.json) 'cd /mnt/nas-ssd/tellio && PYTHONPATH=src ~/tellio/.venv/bin/python -m tellio render quan-khi --chapters 24-83 --video-only'"
```

Runs clean → split → voice → join → package, about 1 min per chapter, and leaves
`chapters/NNNN/out/chuong-NNNN.mp4` and `.srt`. tmux keeps it alive if the connection
drops: `Ctrl-b d` to leave it, `tmux attach -t render` to look again.
One chapter without tmux:

```bash
ssh "$(jq -r .ssh config/gpu.json)" 'cd /mnt/nas-ssd/tellio && PYTHONPATH=src ~/tellio/.venv/bin/python -m tellio render quan-khi --chapters 4 --video-only'
```

### 4. Create a dedicated playlist for the story (NAS)

Books is the fallback for uploads without another channel playlist. To give a
story its own playlist, run this once for that story.

```bash
cd /mnt/ssd/tellio
.venv/bin/tellio upload quan-khi --create-playlist "Quan Khí"
```

The command finds or creates the playlist and saves `playlist_id` under that story
in `config/youtube.json`. The shared Books playlist uses `books_playlist_id` and
is reserved for videos that have no other channel playlist.

### 5. Upload the chapters as one video (NAS)

```bash
cd /mnt/ssd/tellio
.venv/bin/tellio upload quan-khi --chapters 4-23 --dry-run   # title, length, chapter markers; sends nothing
.venv/bin/tellio upload quan-khi --chapters 4-23             # one video
```

For unattended publishing, use the NAS dispatcher described above. The upload command
merges the selected chapters into one video titled like "Quan Khí - Chương 4-23",
uploads Vietnamese subtitles and adds chapter markers to the description.
A `ytb_clip_upload` job puts the video in its dedicated playlist and retries failed uploads;
its `ytb_metadata_upload` job then sets the thumbnail and subtitles in YouTube Studio.

### Check progress (NAS)

```bash
cd /mnt/ssd/tellio
.venv/bin/tellio jobs status --story quan-khi
.venv/bin/tellio jobs list --story quan-khi
```

### Other commands

```bash
cd /mnt/ssd/tellio
# compare narrators: the same text in every candidate voice → voice_test/
.venv/bin/tellio voice quan-khi --chapters 1 --voices-test --blocks 4
#   then set "voice" in config/voice.json (default: cdwhy)

# one step alone, or a range of steps
.venv/bin/tellio render quan-khi --chapters 4 --from voice --to join   # stops before package, so the wavs stay

# sign in to YouTube again (the token expires every 7 days while the Google app is in Testing)
.venv/bin/tellio upload quan-khi --login
```

`tellio render` takes `--from` / `--to` (clean, split, voice, join, package), `--voice NAME`,
`--video` (mp3 and mp4) or `--video-only` (mp4 only), and `--keep-wav`.
A block whose text, voice and settings did not change is never generated again
while its wav still exists.

## Disk space

The wav files are large (about 140 MB a chapter) and only feed the packager, so
`tellio package` deletes `segments/` and `out/chuong-NNNN.wav` once the mp3/mp4 is made.
A packaged chapter keeps only its mp4 (or mp3) and srt, about 10 MB. `tellio render` voices,
joins and packages one chapter at a time, so wavs never pile up. Pass `--keep-wav`
to keep them, for example to listen to single blocks. Re-voicing a chapter after its
wavs are gone generates every block again (about a minute on the GPU).

## Story picture (thumbnail)

One picture per story, used for every chapter. To use your own image, save it as
`stories/<slug>/cover-source.jpg` (any common format; replace the fetcher's one),
delete `stories/<slug>/cover.jpg`, then package again. The packager makes `cover.jpg`:
your image on the right, a blurred copy behind it, the book title on the left. With no
picture at all, `cover.jpg` is the title on a dark background. To use an image exactly
as it is, save it as `cover.jpg` yourself (16:9, 1280x720 is best).

Custom YouTube thumbnails need a phone-verified channel (youtube.com/verify). Until
then the upload skips the thumbnail; YouTube picks a frame of the video, which shows
the same picture. A rerun of `tellio upload` sets the thumbnail once the channel is verified.

## Upload to YouTube

`tellio upload` sends `out/chuong-NNNN.mp4` with its subtitles (`.srt`), the cover as
thumbnail, and the title and description from `config/youtube.json`. It is a separate
command on purpose: `tellio render` never publishes anything.

One-time setup (about 10 minutes):
1. In [Google Cloud Console](https://console.cloud.google.com/) create a project and
   enable **YouTube Data API v3**.
2. **OAuth consent screen**: type External, add your own Google account as a test user.
3. **Credentials → Create credentials → OAuth client ID → Desktop app**. Download the
   JSON to `secrets/youtube_client.json` (`secrets/` is gitignored).
4. `.venv/bin/tellio upload quan-khi --login`: open the link it prints, allow
   access, then paste back the localhost address the browser ends on (works over SSH).

```bash
.venv/bin/tellio upload quan-khi --create-playlist "Quan Khí"  # once; saves playlist_id
.venv/bin/tellio upload quan-khi --chapters 1-2 --dry-run   # check titles, send nothing
.venv/bin/tellio upload quan-khi --chapters 1-2             # public by default (config/youtube.json)
.venv/bin/tellio upload quan-khi --chapters 1-2 --privacy private   # override for one run
```

- Each video id is saved in `book.json` (`youtube_id`, status `uploaded`), so a rerun
  skips what is already up and finishes half-done chapters (subtitles, playlist).
- **Quota and daily upload cap:** after API `quotaExceeded` or channel `uploadLimitExceeded`,
  every `ytb_clip_upload` job waits two hours, then tries again. Other upload failures
  retry after two hours. Render work and `ytb_metadata_upload` jobs (Studio spends no quota) continue.
- **Several chapters per video:** the chapter MP4s are joined without re-encoding,
  their subtitles are merged, and the description lists the chapter start times.
  Videos over 15 min need a phone-verified channel. The manual commands accept
  `--group N` to split a range into groups of N chapters. `tellio jobs plan` uses the
  group size it is given.
- **Private until audited**: Google locks videos uploaded from an unverified API project to
  private. Change them to public in YouTube Studio, or pass Google's API audit
  (free form, takes weeks) to upload as unlisted or public directly.
- Videos are marked as AI-made (YouTube's altered or synthetic content label), as the
  voice is. Custom thumbnails need a phone-verified channel (youtube.com/verify).

## YouTube channel playback check

Queue a headless Chrome playback check with the ID of a published video on the channel.
The existing dispatcher picks it up, and Tellio Studio shows its result under **Jobs → Other jobs**.

```bash
.venv/bin/tellio jobs add ytb_playback_check --payload '{"youtube_id":"VIDEO_ID_HERE"}'
```

Use `"mode":"startup"` in the payload for an opening playback sample of up to 15 seconds.
The default `full` mode checks the opening, ten seeks, and a closing playback sample.

## Tests, CI and deploy

```bash
.venv/bin/pip install -r requirements-dev.txt    # lint and coverage tools (also needed for NAS deploy)
.venv/bin/python -m flake8 src tests           # lint only
.venv/bin/python tests/run.py --lint           # lint and test, as on the NAS
.venv/bin/python tests/run.py                  # every tests/test_*.py, after a compile check
.venv/bin/python tests/test_upload.py          # one file
```

Tests need no TTS model, GPU PC, YouTube account or network: a fake TTS, a fake YouTube API
and a fake web site stand in, and ffmpeg makes real 1-2 s clips in a temporary folder.

**CI** (`.github/workflows/ci.yml`, GitHub Actions) runs two checks on every push and pull request.
Flake8 checks `src` and `tests` for Python errors and style violations using `.flake8` (140-character
line limit). The test job runs `tests/run.py --coverage`, with a coverage report in the run's summary.
CI fails when lint or tests fail, or coverage drops below **70%** (`fail_under` in `.coveragerc`).

**Deploy** is pull-based: the NAS runs Tellio from this checkout, and the GPU PC uses the
same folder over NFS, so updating the checkout deploys both. Every 5 minutes cron runs
`tellio deploy`:

1. Fetch origin. Nothing new: stop, silently.
2. Skip when the checkout is not on main, has changed tracked files, or has commits
   origin lacks (work in progress here is never overwritten).
3. Skip when `requirements.txt`, `requirements-dev.txt` or `pyproject.toml` changed: install the dependencies by
   hand, then `git merge --ff-only origin/main`.
4. Run `tests/run.py --lint` on the new commit in a temporary checkout. A failure keeps the old
   code, and that commit is not tested again; a newer commit is.
5. Wait for no dispatcher tick to be running, then `git merge --ff-only`.

The log is `logs/deploy.log`; a repeated skip is written once. Running jobs keep the code
they started with; the next tick starts new jobs with the new code.

```cron
*/5 * * * * cd /mnt/ssd/tellio && .venv/bin/tellio deploy >> logs/deploy.log 2>&1 # tellio-deploy
```

## Files

```
stories/<slug>/
  source.txt, book.json          from the fetcher; book.json has a status per chapter
  source.vtt                     the subtitles, when fetch-youtube-video made the story
  cover-source.jpg               the story's picture (yours, or the site's cover the fetcher saved)
  cover.jpg                      finished original or generated 1280x720 story cover, used in
                                 every mp4 and as every video's YouTube thumbnail
  chapters/NNNN/
    raw.txt                      as fetched, never edited
    clean.txt                    tidied text, "— " marks dialogue, "***" a scene break
    script.json                  one block per title, paragraph or dialogue line:
                                 text, spoken (how VieNeu reads it), pause_after,
                                 then wav, duration, start, end
    segments/NNNN-<hash>.wav     one file per block (deleted after packaging)
    out/chuong-NNNN.wav          the joined chapter (deleted after packaging)
    out/chuong-NNNN.mp3 .srt .mp4
voice_test/<voice>.wav           from tellio voice --voices-test (one folder for every story), text.txt = what they read
config/
  youtube.json                   video metadata and dedicated playlist IDs by story slug
  jobs.json                      dispatcher probes, shared caps, per-kind concurrency, retries and peak resources
  gpu.json                       where tellio publish/render send work: ssh user@host, folder, python
  voice.json                     narrator voice, candidates, temperature, batch size
  pauses.json                    silence after each kind of block (seconds), jitter
  abbreviations.json             words to rewrite before speaking
src/tellio/                      all code: pipeline, kernel, kinds, adapters and the CLI
state/jobs.sqlite3               the NAS job database (gitignored)
state/jobs/<id>.lock             held by each running job's executor
state/tasks.sqlite3              the old task queue, kept as a backup
logs/dispatch.log, logs/jobs/    dispatcher ticks and one log per job (gitignored)
secrets/                         YouTube OAuth client and token (gitignored)
state/deploy-last, deploy-failed what tellio deploy last logged; the commit whose tests failed
logs/deploy.log                  tellio deploy (gitignored)
tests/run.py, tests/test_*.py    every test; run.py is what CI and tellio deploy run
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

## Film voice-over (thuyết minh)

A Vietnamese voice track for a film in Jellyfin, read from its Vietnamese subtitle in
the `basic` voice. The film's own files are never changed: the track is a separate
`<film>.vie.mka` next to the video, which Jellyfin lists as an extra audio track.

```bash
.venv/bin/tellio dub "Infernal Affairs" --scene 10:00-13:00   # test: films/<film>/out/scene.mp4
.venv/bin/tellio dub "Infernal Affairs"                       # whole film → Jellyfin
# or as a job: the dispatcher starts it when the GPU PC has room, and retries it if it fails
.venv/bin/tellio jobs add film_dubbing --payload '{"film": "Infernal Affairs"}'
```

Each line starts when its subtitle appears and must end before the next one appears.
It plays at normal speed when it fits; otherwise it is sped up just enough (pitch kept).
A line that would need over 1.5× is voiced once more and the shorter take is kept.
`films/<film>/report.json` counts the lines per speed. Settings: `config/dub.json`.
Tests: `.venv/bin/python tests/test_dub.py`.

## Original AI film production

The original-film pipeline uses the same dispatcher, `state/jobs.sqlite3`, job states,
resource probes and retry command as the audiobook and dubbing features. The
[approved creative workflow](docs/quan-khi-ai-film/index.html) and
[technical design](docs/quan-khi-ai-film/technical.html) describe the Chapter 1 pilot.

### GPU setup (WSL)

The `workflows/film/models.json` manifest pins ComfyUI, model revisions and model checksums.
The installer downloads the FLUX.2 Klein 4B FP8 and Wan 2.2 TI2V 5B checkpoints into
`~/ai-film/ComfyUI/models/` and uses a separate CUDA Python environment. Allow at
least 70 GiB of actual backing-disk space for installation and scratch. On the GPU PC's WSL:

```bash
bash /mnt/nas-ssd/tellio/workflows/film/install.sh
cd ~/ai-film/ComfyUI
.venv/bin/python main.py --listen 127.0.0.1 --port 8188 --lowvram
```

Production runs the loopback ComfyUI process as a user systemd service using
`workflows/film/tellio-comfyui.service` (copy into `~/.config/systemd/user/`, then
`systemctl --user daemon-reload` and `systemctl --user enable --now tellio-comfyui.service`). The NAS accesses
it over an SSH tunnel that holds the existing exclusive GPU render lock. `config/film.json`
controls dimensions, frame rate, model API port, default narrator and retention.
`config/jobs.json` sets provisional peak memory requirements and concurrency for each kind.
The two-minute dispatch schedule applies; review actions also run a tick at once. The engineering smoke test on the
RTX 4080 SUPER on 20 December 2026 produced a 1280×704 reference in 35 s, a
reference-conditioned 1280×704 keyframe in 31 s, and a 640×352, 25-frame video in 55 s.
The video test sampled 15,637 MiB total GPU memory use and 2.04 GiB minimum available
WSL RAM. These are low-duration smoke results; the three approved production shots
will establish 1280×704, six-second peak memory and render times. Dedicated film runs can disable the
other GPU job kinds in `config/jobs.json` after active jobs finish.

### Google Flow browser (NAS)

Google Flow is the preferred provider for visual generation. The worker uses Playwright
to operate the signed-in Chrome interface, upload approved references and download generated media.
Flow subscription credits pay for the video generation. The GPU's FLUX and Wan workflows
can be the fallback when Flow fails, but `"gpu_fallback": false` (the current setting) turns that off:
a Flow failure then fails the job with its reason, to retry from the review page. Set it to `true`
to render on the GPU instead. Configure the providers, models and resolutions in
`config/film.json`. Set `image_provider` or `video_provider` to `local` to use ComfyUI for new jobs.

On the NAS, install the existing Python requirements and start the dedicated browser:

```bash
.venv/bin/pip install -r requirements.txt
bash workflows/film/start-flow-browser.sh
```

The script creates an isolated Chrome container with its persistent profile in
`secrets/flow-browser/` and a password-protected desktop on Tailscale Serve port 8101.
Open the printed tailnet URL using the username `tellio` and the viewer password stored in
`secrets/flow-browser-password`. Sign in to Google Flow in the remote browser using the Ultra account.
Keep it signed in. Chrome's DevTools endpoint is bound to NAS loopback port 9225 and must stay private.

Each generated candidate records its Flow project URL and the original approved input hashes independently.
The browser worker serializes work with a file lock, and the dispatcher's `flow_browser` probe starts one Flow job at a time. It records the project and visible asset baseline
before submitting so an interrupted job resumes without clicking Generate again. Existing ComfyUI
checkpoints also retain their provider. The local fallback is re-admitted through the GPU resource checks.
Browser automation depends on Flow's current interface; use the browser viewer to resolve login prompts.

### YouTube Studio browser (NAS)

`ytb_metadata_upload` jobs set thumbnails, playlists and subtitles in YouTube Studio, which spends no
API quota (a caption upload costs 400 of the API's 10,000 daily units). The adapter
`src/tellio/adapters/studio_browser.py` drives a dedicated Chrome over CDP, like the Flow browser:

```bash
bash workflows/youtube/start-studio-browser.sh
```

The container `tellio-youtube-chrome` keeps its profile in `secrets/youtube-browser/` and serves a
password-protected desktop on Tailscale Serve port 8102 (user `tellio`, password in
`secrets/youtube-browser-password`). Sign in there with the Google account that owns the upload channel,
and keep it signed in. Its DevTools endpoint is NAS loopback port 9226 (`studio_cdp_url` in
`config/youtube.json`) and must stay private. When Studio is signed out or its page changes, the job retries
after 30 minutes and saves a screenshot of what Studio showed in `logs/studio/`. The manual
`tellio upload` command also uses Studio for thumbnail and subtitles while `metadata_via` is `"studio"`.

### Plan and review on the NAS

```bash
.venv/bin/pip install -r requirements.txt
.venv/bin/tellio film check quan-khi 0001 ai-films/quan-khi/episodes/0001/codex-draft.json   # every rule, no submit
.venv/bin/tellio film plan quan-khi 0001 ai-films/quan-khi/episodes/0001/codex-draft.json
.venv/bin/tellio film status quan-khi 0001
.venv/bin/tellio film sync quan-khi 0001
```

To start a new chapter's film, ask Claude Code or Codex for it: the shared `film-new-episode` skill
(`.agents/skills/`, linked from `.claude/skills/`) reads the rules, chapter, series cast and previous episode,
writes the draft, checks it, submits it and builds it for review. A series character is reused by copying it
exactly from the latest `series/vNNN/series.json`; `film check` rejects a changed copy.

The draft is a Codex-authored JSON document (`title`, `style`, `summary`, `assets`, `scenes`).
Give the authoring LLM the instructions in [screenplay-prompt.md](workflows/film/screenplay-prompt.md).
Every shot requires speech, thought or narration. Aim for 4–6 seconds of informative narration in six-second shots.
The review page also supports audio-only narration and inner-thought revisions that reuse the existing still and video.
Each scene has an ID, title and shot list. Include every recurring character visible in the shot
and its location in the shot’s `assets` list, even for characters described only by role in the prompt. Shots include `id`, `seconds`, `still`, `motion`,
`assets`, `dialogue` and `voice`. Flow sees one shot at a time, so its video prompt adds the scene title and
shot number, the shot this one continues, the picture's description and each character's look (the first
sentence of their casting prompt). Flow deletes videos that speak of the Party or the state, so a screenplay has two
layers: the Vietnamese dialogue (voice and subtitles) keeps the story as it is, with every name, office and title, while
everything Flow is given (scene titles, stills, motion, `dialogue_zh`, new cast and place prompts) is written without
Party or state titles and places; names are fine. `film check` rejects a draft that breaks this, and the
`film-new-episode` skill has the author rewrite only the Flow-facing field.

`continues_from` says which earlier shot a shot carries straight on from (`"003/003"`), or `null` when it
starts a new moment: a flashback, a memory insert, a jump in time. Left out, a shot continues the previous
shot in its scene; the first shot of a scene starts a new moment. A continuing shot's picture is drawn with
the earlier shot's approved picture attached, told to keep the place, time, clothing, injuries and props, so
its image job waits until that picture is approved (the job list says which). Its video prompt says it
continues that shot; a new moment's says it does not. A detail that must carry over still belongs in each
shot's `still` too. On the review page, Revise → "Continues from" changes it.
A line with a `speaker` (a character) must also set `delivery`:
`"speech"` when the character says it aloud on camera (the video prompt moves their lips), or `"thought"`
when it is their inner voice (same voice, mouth closed). A plan without it is rejected. Every character's
line also needs `dialogue_zh`, the same line in Mandarin, so the film sounds like a dubbed Chinese film: Flow
says it aloud on camera (the lips move for real) or, for a thought, as a voice-over with the mouth closed (not
quoted, or Flow writes it on screen), and our Vietnamese voice goes on top (thuyết minh). Each film's
`ai-films/<story>/context.json`, such as `{"Country": "China", "Language": "Mandarin Chinese"}`, is listed,
numbered, at the start of every picture and video prompt; add facts such as an era or region there (a film
without one states none, and Flow's language defaults to Mandarin Chinese). Flow speaks its `Language`; every prompt
without a line of its own says any voice speaks it, so a voice Flow adds unasked sounds like the original, not a second Vietnamese voice.
A shot planned without its Mandarin line can get one in its `selection.json` (`dialogue_zh`); its next take uses it. The check step keeps
Flow's own sound (ambience and effects; the prompt asks for no music) as a bed, starts our voice where Flow's
Chinese line starts, and lowers the bed by `original_audio.duck_db` (film.json, default −14 dB) while either voice
plays (for a thought's voice-over too). It warns when Flow made no audible line or its line runs past the shot. A line with no `speaker` is narration. If the speaker is not among the shot's `assets`
(a point-of-view or memory shot), the line is added off camera. When a line has no Mandarin, or for narration, the video
prompt asks for no voice at all: saying a voice "is heard" without its words made Flow invent one. On an existing shot, "Request retake" can switch
the line between speech and thought and keeps the approved still. Approving a shot's still queues its video at once; videos are made one at a time.
Visual prompts and the review interface use English; dialogue, narration and subtitles use Vietnamese.
The planning job freezes the source text hash and shot specifications. Before screenplay
approval, submit a changed draft with `--revision v002` to preserve the previous plan. All seven film kinds
register with the existing kernel.

| Job | Output and gate |
| --- | --- |
| `film_plan` | Versioned episode screenplay, series settings and shot specifications |
| `film_reference` | Flow Nano Banana 3 or FLUX cast and location references (pictures only: a character's voice is picked on the review page from its saved six-second sample and used at once) |
| `film_voice` | Vietnamese VieNeu-TTS narrator voice reference, or shot audio with the approved cast/narrator voice |
| `film_keyframe` | Reference-conditioned Flow Nano Banana 3 or FLUX storyboard stills, with measured voice timing |
| `film_clip` | Flow Omni Flash or Wan generated take, after approval of its exact still |
| `film_check` | FFmpeg validation, 1080p H.264 review preview, poster and Vietnamese captions |
| `film_merge` | Immutable selection of approved takes, 1080p export and Vietnamese subtitle files |

Videos are kept at 1080p. A Flow take is downloaded as Flow's free "1080p Upscaled" (⋮ → Download), never an
option that costs credits. When Flow asks for credits, the take downloads the 720p original (`clip-720p.mp4`)
and upscales it in ComfyUI on the GPU PC (`workflows/film/upscale-video.api.json`: Real-ESRGAN x2, pinned in
`models.json`, then lanczos to 1920×1056); `gpu_fallback` does not apply, it covers generation only. The
take's `result.json` records which (`upscale`: `flow` or `gpu`). The review preview is built at the export size,
so you approve what ships.

Each video on the review page also has **Upscale on local GPU**. It queues a `film_upscale` job: Real-ESRGAN
on the take's 720p original (kept as `clip-720p.mp4`), in place of `clip.mp4`; then the preview is rebuilt and
the video needs approving again. Older takes stored Flow's signed `/asb/` link, which Flow re-signs on each page
load; their download then uses the project's one generated video (each take has its own Flow project).

Flow jobs generate in one shared Flow project, `flow_project_url` in `config/film.json` (TellioProject);
each job opens it as a new chat, so jobs don't mix their prompts. One Flow job runs at a time (one browser).
A video's result keeps its own page link (`/project/<p>/edit/<media id>`) as `flow_asset`: a tile's thumbnail
link is re-signed on each load and cannot find the video again in a large project. Its 1080p can be
downloaded again from that page at any time.

The final episode has no separate approve button. **Upload to YouTube** on the final panel approves the export
and queues a `ytb_clip_upload` job and a `ytb_metadata_upload` job after it (payload `film: true`, priority 1), and starts
the dispatcher at once. Pick one of the channel's playlists, or "New playlist…" with a name (found by name or
created). The video is public, titled from the book and the screenplay ("Quan Khí – Tập 1: …"). It gets the
Vietnamese subtitles (required: no `episode.srt`, no upload), a description (the screenplay's `summary_vi`, or
the opening narration, then the cast, an AI-made notice and hashtags), tags (book, cast, genre), category, language,
the AI-content flag (the clip job, through the API); then the playlist and the first shot's approved still as its
thumbnail (the metadata job, in YouTube Studio). A failed or quota-limited try stays queued, and the two-minute
dispatcher checks when it may retry; the panel shows the jobs and then the YouTube link.

Prepare cast and location reference candidates while reviewing the screenplay, and approve each character’s images and voice and the dedicated narrator voice. After these approvals, batch-approve the valid stills
in each scene. Three approved representative video takes unlock the remaining videos. Review
individual generated takes before the merge. An approved final export is recorded separately.
The storyboard review exposes the exact linked reference images and model prompt.
Keep plot-specific visual effects in the relevant shot descriptions, with realistic continuity in other shots. Changing the reference selection
when requesting another still preserves the shot’s voice job and records a new keyframe candidate.
Storyboard revisions create new specification versions. Retakes preserve earlier candidates
and use a new take ID. If a local clip needs an alternative provider, import the manually
obtained video into the current approved waiting/failed take, then the normal check and
human review process continues:

```bash
.venv/bin/tellio film import-take quan-khi 0001 001 003 /path/to/clip.mp4 --provider Seedance
```

For the private NAS dashboard, set `TELLIO_FILM_OWNER` to the owner's Tailscale login in a
private service environment (`~/.config/tellio/film-review.env`), run `tellio film serve`
(or install `workflows/film/tellio-film-review.service` as a user systemd service), and expose its loopback port with
Tailscale Serve. The NAS service runs on port 8100 and validates the Tailscale identity header
on every request. The browser can play and seek generated media over HTTP range responses.
State-changing requests require the review request header. The review app is responsive
for use on a phone or computer. The app-wide Jobs view lists film production jobs across
all series and chapters, including final film uploads, with filters and status groups.
Install **Tellio Studio** from Chrome's Install app menu
on Android or Safari's Add to Home Screen action on iOS. Connect to Tailscale to review
projects, stream media and save decisions. See [Tailscale Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers).

The model workflows derive from the [FLUX.2 Klein guide](https://docs.comfy.org/tutorials/flux/flux-2-klein)
and [Wan 2.2 guide](https://docs.comfy.org/tutorials/video/wan/wan2_2). Automatic lip synchronization
and additional cinematic sound design are future pilot refinements.

The generated files and private plans are under `ai-films/<story>/`; this directory is gitignored.
The series, plan, specs, keyframes, voice, takes, reviews and exports retain their versioned IDs.
The daily `tellio film maintain` command verifies and archives approved exports/provenance to
`/mnt/hdd/tellio-ai-films/`. It removes unreferenced rejected media after 14 days from final
approval and retains the approved media and metadata. `tellio film cleanup STORY EPISODE`
can also run the retention policy explicitly.
