# Tellio

Vietnamese audiobooks: a web chapter goes in; an mp3, subtitles and a video come out,
and the video can go up to YouTube.
The default audiobook narrator is `cdwhy`, loaded from `voices/cdwhy.wav` by
VieNeu-TTS v3 Turbo. No LLM in the pipeline.

```
truyen_full_live_fetcher.py → clean.py → split.py → voice.py → join.py → package.py → upload.py
               (txt_to_youtube.py runs clean … upload in one command)
   (other sources: ytb_video_fetcher.py, ytb_playlist_fetcher.py, vietnamthuquan_fetcher.py;
    whisper_subtitles.py transcribes videos that have no subtitles)
   raw.txt       clean.txt  script.json  segments/   out/*.wav   out/*.mp4 .srt        YouTube
                                         (wavs are deleted once the mp4 is made)
```

Only `voice.py` is heavy: it runs on the GPU PC (RTX 4080 SUPER, about 50-70× real time);
the NAS CPU manages about 1.2×. Measured: one 9-minute chapter goes from web page to a
playable YouTube video in about 90 s; voicing 10 min of audio peaks at 2.9 GB of VRAM.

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

## Use: end to end

Two machines share one copy of the project. The **NAS** (`/mnt/ssd/tellio`) fetches
and uploads. The **GPU PC** (WSL, reached from the NAS as `lehiep@100.69.57.57` over
Tailscale) voices and packages; it sees the same folder at `/mnt/nas-ssd/tellio` over
NFS, so nothing is copied back and forth. Each machine has its own venv:
`/mnt/ssd/tellio/.venv` on the NAS, `~/tellio/.venv` on the GPU PC.
Use the IP, not the name `wsl-rtx4080`: the SSH host key is saved under the IP.

Every step skips finished work (tracked per chapter in `book.json`), so any command
can simply be run again after a crash, a dropped connection or a full quota.

**The short version.** After fetching (step 1) and creating the playlist (step 4), one
command takes chapters from text to one YouTube video:

```bash
cd /mnt/ssd/tellio/src
../.venv/bin/python txt_to_youtube.py --chapters 21-40 --dry-run   # the plan, changes nothing
../.venv/bin/python txt_to_youtube.py --chapters 21-40             # make + upload: one video
```

It checks each chapter for an mp4, makes the missing ones on the GPU PC (named in
`config/gpu.json`; leave `ssh` empty to run on this machine), then uploads chapters
21-40 as one video "Quan Khí - Chương 21-40". The range you give is always exactly one
video: `--chapters 41` makes a one-chapter video. To split a range into several videos
add `--group N`: `--chapters 41-120 --group 20` makes 4 videos of 20 chapters. Each group is
uploaded as soon as it is rendered; if YouTube refuses (daily quota), the rest is still
rendered, and the same command the next day only uploads. The story name can be left out while
`stories/` holds one story (`txt_to_youtube.py quan-khi --chapters 21-40` otherwise).
Steps 3 and 5 below are what it runs, for doing one part alone.

To use the GPU for the whole story first and upload later (the daily upload cap is the
slow part), render everything once, then upload in groups day by day:

```bash
tmux new -s render "../.venv/bin/python txt_to_youtube.py --chapters 1-1730 --render-only"  # ~18 h
../.venv/bin/python txt_to_youtube.py --chapters 121-1730 --group 20   # each day; stops at the cap
```

### 0. Once: verify the YouTube channel

Verify it by phone at youtube.com/verify. Without this YouTube refuses videos over
15 min (so several chapters cannot go into one video) and custom thumbnails.

### 1. Fetch the story (NAS)

```bash
cd /mnt/ssd/tellio/src
../.venv/bin/python truyen_full_live_fetcher.py https://truyenfull.live/quan-khi/ quan-khi --all
```

Writes `stories/quan-khi/chapters/NNNN/raw.txt`, `book.json` and the site's cover as
`cover-source.jpg`. It waits 1.5 s between pages: about 45 min for 1,730 chapters.
`--max 10` fetches only the first 10.

**From one YouTube video of a book being read.** Downloads its Vietnamese subtitles and
thumbnail, finds the chapters, and makes every `script.json`. A `.vtt`/`.srt` file you
already have works the same way (then `--title` is needed):

```bash
../.venv/bin/python ytb_video_fetcher.py "https://www.youtube.com/watch?v=9dIdjVy4-dw"
../.venv/bin/python ytb_video_fetcher.py "Tâm Lý Học Về Tiền.vi.vtt" --slug tam-ly-hoc-ve-tien --title "Tâm Lý Học Về Tiền"
```

### Join a whole book into one video

For a short book uploaded as a single video (the Books playlist) or watched in Jellyfin:

```bash
.venv/bin/python src/join_book.py luoc-su-thoi-gian
```

It joins every chapter mp4 without re-encoding and writes `stories/<slug>/<slug>.mp4`, `<slug>.srt`
(subtitles shifted into place) and `<slug>-chapters.txt` (YouTube chapter markers). Every chapter
needs its mp4 first. Long stories go up in groups instead (`upload.py --chapters A-B`), which use
the same join.

### Wake the GPU PC (Wake-on-LAN)

When the GPU PC is off or asleep, the NAS can switch it on (same home network only):

```bash
.venv/bin/python src/wake_gpu.py    # sends the magic packet to config/gpu.json "mac", waits for SSH
```

Needs, once: BIOS → Advanced → APM Configuration → Power On By PCI-E = Enabled, ErP Ready =
Disabled; Windows: the Ethernet adapter's "Wake on Magic Packet" and "Shutdown Wake-On-Lan" on,
Fast Startup off; a wired connection.

### Transcribe service (videos with no subtitles)

YouTube makes no captions for some videos (often very long ones), and some captions stop
early. `whisper_subtitles.py` transcribes those videos on the GPU PC, then the playlist
fetcher builds the story from all of them:

```bash
# on the GPU PC (its own venv, so VieNeu's stays untouched)
cd /mnt/nas-ssd/tellio/src
./whisper_until_done.sh <slug> "<playlist url>"      # every video with no subtitle file yet
PATH=~/whisper-venv/bin:$PATH ~/whisper-venv/bin/python whisper_subtitles.py <slug> "<playlist url>" --videos 9   # redo one (e.g. captions that stop early)
# then on the NAS
../.venv/bin/python ytb_playlist_fetcher.py "<playlist url>"
```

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
  process, so the script stops (exit 3) and `whisper_until_done.sh` restarts it with half the
  batch (8 → 4 → 2 → 1). Finished videos and the download are kept; the video restarts.
- **Names:** Whisper mishears some names ("hậu vệ đông" for "Hầu Vệ Đông", "tiểu dai" for
  "Tiểu Giai"). Fix them with a find-and-replace in the `.vtt` files before running the
  fetcher. `--prompt` with the names is there, but on this book it fixed nothing and a long
  one lost text.
- **Setup (once, on the GPU PC):**
  `python3 -m venv ~/whisper-venv && ~/whisper-venv/bin/pip install faster-whisper yt-dlp nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"`,
  then link any ffmpeg into `~/whisper-venv/bin/ffmpeg`.

Fetchers, by source: `truyen_full_live_fetcher.py` (truyenfull.live), `ytb_video_fetcher.py`
(one YouTube video, or subtitle files), `ytb_playlist_fetcher.py` (a YouTube playlist), `vietnamthuquan_fetcher.py`
(vietnamthuquan.eu: blocked by the home ISP, so it goes through the WARP proxy on the NAS,
tmux `warp` on 127.0.0.1:40000; see `secrets/warp/`).

**From a YouTube playlist, one chapter per video** (downloads the Vietnamese subtitles,
the first video's thumbnail as the cover, then makes every `script.json`):

```bash
../.venv/bin/python ytb_playlist_fetcher.py "https://www.youtube.com/playlist?list=PLJfA7T6T-YRl4LchBLYhALY2b926aCjLr" --dry-run
../.venv/bin/python ytb_playlist_fetcher.py "https://www.youtube.com/playlist?list=PLJfA7T6T-YRl4LchBLYhALY2b926aCjLr"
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
../.venv/bin/python ytb_video_fetcher.py ../stories/deep-work/subtitles --slug deep-work --title "Deep Work"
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
.venv/bin/python src/pdf_to_story.py book.pdf --slug my-book
```

Each bookmark at the selected level starts a chapter on its own page. Use
`--bookmark-level 2` for chapters nested under part headings. A PDF without bookmarks
imports as one chapter. Add `--deep-work-layout` when importing the original Vietnamese
*Deep Work* edition to preserve its printed footnotes in `raw.txt`.

### 2. Optional: your own thumbnail (NAS), before step 3

```bash
cp /path/to/your-image.jpg /mnt/ssd/tellio/stories/quan-khi/cover-source.jpg
rm -f /mnt/ssd/tellio/stories/quan-khi/cover.jpg
```

The picture is baked into every mp4, and the wavs are gone after packaging, so pick
it before making the videos. See "Story picture" below.

### 3. Voice and make the mp4s (GPU PC, started from the NAS)

```bash
tmux new -s render "ssh lehiep@100.69.57.57 'cd /mnt/nas-ssd/tellio/src && ~/tellio/.venv/bin/python run.py quan-khi --chapters 24-83 --video-only'"
```

Runs clean → split → voice → join → package, about 1 min per chapter, and leaves
`chapters/NNNN/out/chuong-NNNN.mp4` and `.srt`. tmux keeps it alive if the connection
drops: `Ctrl-b d` to leave it, `tmux attach -t render` to look again.
One chapter without tmux:

```bash
ssh lehiep@100.69.57.57 'cd /mnt/nas-ssd/tellio/src && ~/tellio/.venv/bin/python run.py quan-khi --chapters 4 --video-only'
```

### 4. Optional: a dedicated playlist for the story (NAS)

Books is the fallback for uploads without another channel playlist. To give a
story its own playlist, run this once for that story.

```bash
cd /mnt/ssd/tellio/src
../.venv/bin/python upload.py quan-khi --create-playlist "Quan Khí"
```

The command finds or creates the playlist and saves `playlist_id` under that story
in `config/youtube.json`. The shared Books playlist uses `books_playlist_id`.

### 5. Upload the chapters as one video (NAS)

```bash
cd /mnt/ssd/tellio/src
../.venv/bin/python upload.py quan-khi --chapters 4-23 --dry-run   # title, length, chapter markers; sends nothing
../.venv/bin/python upload.py quan-khi --chapters 4-23             # one video
```

Render and upload a whole story unattended, one chapter (one video) per hour: the job renders
a chapter on the GPU PC over SSH when its .mp4 is missing, then uploads it; anything refused
(quota, PC off) is tried again the next hour.

```bash
tmux new -d -s upload-hvd "src/upload_hourly.sh hau-ve-dong-quan-truong-but-ky 2 18 cdwhy 2>&1 | tee logs/upload-hvd.txt"
```

Or render a range first (on the GPU PC; chapters that already have an .mp4 are skipped), and
upload later:

```bash
tmux new -d -s hvd "src/render_missing.sh hau-ve-dong-quan-truong-but-ky 5 18 cdwhy 2>&1 | tee -a logs/hvd-render.txt"
```

The range is one video, titled like "Quan Khí - Chương 4-23", with merged subtitles and a
chapter-marker line per chapter in the description. 4 videos fit the daily quota, so with
20 chapters each that is 80 chapters a day. The quota resets at midnight Pacific time
(15:00 in Vietnam); if it runs out mid-run, run the same command the next day. A video
never mixes chapters already uploaded with new ones: chapters 1-3 of quan-khi went up as
single videos, so start after them (or clear their `youtube_*` fields in book.json).

### Check progress (NAS)

```bash
cd /mnt/ssd/tellio && .venv/bin/python -c "import json,collections;b=json.load(open('stories/quan-khi/book.json'));print(collections.Counter(c['status'] for c in b['chapters']))"
```

### A day of quan-khi

```bash
# after 15:00 (fresh quota): 80 chapters as 4 videos of 20 (a full day's quota).
# It renders all missing chapters first (about 55 min on the GPU), then uploads.
cd /mnt/ssd/tellio/src
../.venv/bin/python txt_to_youtube.py --chapters 41-120 --group 20 --dry-run
tmux new -s yt "../.venv/bin/python txt_to_youtube.py --chapters 41-120 --group 20"
# next day: --chapters 121-200 --group 20, and so on
```

### Other commands

```bash
cd /mnt/ssd/tellio/src
# compare narrators: the same text in every candidate voice → voice_test/
../.venv/bin/python voice.py quan-khi --chapters 1 --voices-test --blocks 4
#   then set "voice" in config/voice.json (default: cdwhy)

# one step alone, or a range of steps
../.venv/bin/python run.py quan-khi --chapters 4 --from voice --to join   # stops before package, so the wavs stay

# sign in to YouTube again (the token expires every 7 days while the Google app is in Testing)
../.venv/bin/python upload.py quan-khi --login
```

`run.py` takes `--from` / `--to` (clean, split, voice, join, package), `--voice NAME`,
`--video` (mp3 and mp4) or `--video-only` (mp4 only), and `--keep-wav`.
A block whose text, voice and settings did not change is never generated again
while its wav still exists.

## Disk space

The wav files are large (about 140 MB a chapter) and only feed the packager, so
`package.py` deletes `segments/` and `out/chuong-NNNN.wav` once the mp3/mp4 is made.
A packaged chapter keeps only its mp4 (or mp3) and srt, about 10 MB. `run.py` voices,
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
the same picture. A rerun of `upload.py` sets the thumbnail once the channel is verified.

## Upload to YouTube

`upload.py` sends `out/chuong-NNNN.mp4` with its subtitles (`.srt`), the cover as
thumbnail, and the title and description from `config/youtube.json`. It is a separate
command on purpose: `run.py` never publishes anything.

One-time setup (about 10 minutes):
1. In [Google Cloud Console](https://console.cloud.google.com/) create a project and
   enable **YouTube Data API v3**.
2. **OAuth consent screen**: type External, add your own Google account as a test user.
3. **Credentials → Create credentials → OAuth client ID → Desktop app**. Download the
   JSON to `secrets/youtube_client.json` (`secrets/` is gitignored).
4. `../.venv/bin/python upload.py quan-khi --login`: open the link it prints, allow
   access, then paste back the localhost address the browser ends on (works over SSH).

```bash
../.venv/bin/python upload.py quan-khi --create-playlist "Quan Khí"  # once; saves playlist_id
../.venv/bin/python upload.py quan-khi --chapters 1-2 --dry-run   # check titles, send nothing
../.venv/bin/python upload.py quan-khi --chapters 1-2             # public by default (config/youtube.json)
../.venv/bin/python upload.py quan-khi --chapters 1-2 --privacy private   # override for one run
```

- Each video id is saved in `book.json` (`youtube_id`, status `uploaded`), so a rerun
  skips what is already up and finishes half-done chapters (subtitles, playlist).
- **Quota**: the API allows 10,000 units a day and one upload costs 2,050
  (video 1,600 + subtitles 400 + playlist 50), so **4 videos a day**. When the quota runs out
  the run stops cleanly; rerun the same command the next day. More quota needs a request to Google.
- **Daily upload cap**: separately from the API quota, YouTube caps how many videos a
  channel may upload per day (`uploadLimitExceeded`; lower for new channels). On
  2026-12-15 it refused the 11th upload in 24 hours. It is handled like the quota: uploads
  stop, rendering goes on, and the same command the next day uploads the rest.
- **Several chapters per video**: the range given to `upload.py` / `txt_to_youtube.py`
  is one video, and the quota counts uploads, not minutes, so 20 chapters a video puts up
  80 chapters a day instead of 4. The chapter mp4s are joined without re-encoding
  (seconds), their subtitles merged, and the description lists each chapter's start time,
  which YouTube shows as chapter markers. The joined files are deleted after the upload.
  Videos over 15 min need a phone-verified channel; the scripts check this first.
  `--group N` splits the range into videos of N chapters (`--chapters 4-83 --group 20`
  is 4 videos).
- **Private until audited**: Google locks videos uploaded from an unverified API project to
  private. Change them to public in YouTube Studio, or pass Google's API audit
  (free form, takes weeks) to upload as unlisted or public directly.
- Videos are marked as AI-made (YouTube's altered or synthetic content label), as the
  voice is. Custom thumbnails need a phone-verified channel (youtube.com/verify).

Tests: `.venv/bin/python tests/test_text.py` and `.venv/bin/python tests/test_dub.py`. GitHub Actions (`.github/workflows/ci.yml`) runs both, plus a compile check of every script, on each push. It does not install the TTS model.

## Files

```
stories/<slug>/
  source.txt, book.json          from the fetcher; book.json has a status per chapter
  source.vtt                     the subtitles, when ytb_video_fetcher.py made the story
  cover-source.jpg               the story's picture (yours, or the site's cover the fetcher saved)
  cover.jpg                      built from it once: 1280x720, used in every mp4 and as every
                                 video's YouTube thumbnail. Delete it to rebuild.
  chapters/NNNN/
    raw.txt                      as fetched, never edited
    clean.txt                    tidied text, "— " marks dialogue, "***" a scene break
    script.json                  one block per title, paragraph or dialogue line:
                                 text, spoken (how VieNeu reads it), pause_after,
                                 then wav, duration, start, end
    segments/NNNN-<hash>.wav     one file per block (deleted after packaging)
    out/chuong-NNNN.wav          the joined chapter (deleted after packaging)
    out/chuong-NNNN.mp3 .srt .mp4
voice_test/<voice>.wav           from voice.py --voices-test (one folder for every story), text.txt = what they read
config/
  youtube.json                   upload title, description, tags, privacy, playlist
  gpu.json                       where txt_to_youtube.py renders: ssh user@host, folder, python
  voice.json                     narrator voice, candidates, temperature, batch size
  pauses.json                    silence after each kind of block (seconds), jitter
  abbreviations.json             words to rewrite before speaking
src/                             the modules
secrets/                         YouTube OAuth client and token (gitignored)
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

## Film voice-over (thuyết minh)

A Vietnamese voice track for a film in Jellyfin, read from its Vietnamese subtitle in
the `basic` voice. The film's own files are never changed: the track is a separate
`<film>.vie.mka` next to the video, which Jellyfin lists as an extra audio track.

```bash
.venv/bin/python src/dub.py "Infernal Affairs" --scene 10:00-13:00   # test: films/<film>/out/scene.mp4
.venv/bin/python src/dub.py "Infernal Affairs"                       # whole film → Jellyfin
```

Each line starts when its subtitle appears and must end before the next one appears.
It plays at normal speed when it fits; otherwise it is sped up just enough (pitch kept).
A line that would need over 1.5× is voiced once more and the shorter take is kept.
`films/<film>/report.json` counts the lines per speed. Settings: `config/dub.json`.
Tests: `.venv/bin/python tests/test_dub.py`.

## Persistent video queue (NAS)

The Python implementation is organized under `src/tellio/`. Existing `src/*.py`
commands remain compatibility entry points. To run the unified CLI from the
repository root, install the package into the existing NAS virtual environment:

```bash
.venv/bin/pip install -e . --no-deps
.venv/bin/python -m tellio --help
```

Alternatively, prefix commands with `PYTHONPATH=src` to use the shared source
directly (including on the GPU PC).

Each task is one video with an ordered list of chapters. SQLite state lives at
`state/tasks.sqlite3` on the NAS. The enqueue operation preserves existing video
IDs for the selected chapters, rejects overlapping groups, and is safe to rerun.
A story with missing chapter numbers can be enqueued without specifying a range;
the queue groups the actual available chapter numbers.

```bash
.venv/bin/python -m tellio queue enqueue quan-khi --chapters 721-1730 --group 80 --dry-run
.venv/bin/python -m tellio queue enqueue quan-khi --chapters 721-1730 --group 80
.venv/bin/python -m tellio queue status
.venv/bin/python -m tellio queue list --story quan-khi
```

For new stories, choose the group size before enqueuing. Higher `--priority`
values take precedence when a task is eligible. A video is uploaded only after
earlier queued videos from the same story are complete.

The NAS runs two independent workers every ten minutes. Both consume one task per
invocation and skip if their worker is already active. Rendering is performed
on the configured GPU PC. The render worker skips unavailable GPUs and retries
failed renders after 30 minutes. The upload worker waits until the latest
`next_retry_at` among upload and metadata failures, retries an eligible failure
first, then consumes a rendered video. Standard upload retries wait two hours;
API quota failures wait until the next midnight in America/Los_Angeles.

```cron
*/10 * * * * cd /mnt/ssd/tellio && PYTHONPATH=src .venv/bin/python -u -m tellio worker upload --once >> logs/upload-worker.log 2>&1
*/10 * * * * cd /mnt/ssd/tellio && PYTHONPATH=src .venv/bin/python -u -m tellio worker render --once >> logs/render-worker.log 2>&1
```

Workers recover interrupted tasks from the database after NAS restarts. Completed
chapter files and YouTube video IDs are reused. A resumable upload session is
saved before sending media, so an interrupted transfer can query the server and
continue. If the session has expired and its outcome cannot be established, the
task enters `UPLOAD_REVIEW`. After checking YouTube, resolve it with the existing
video ID or explicitly confirm that no video was published:

```bash
.venv/bin/python -m tellio queue resolve 42 --youtube-id EXISTING_ID
.venv/bin/python -m tellio queue resolve 42 --retry-upload
.venv/bin/python -m tellio queue retry 42
```

The uploader reuses the saved video ID to complete subtitles, thumbnail and
playlist membership. It marks the task `UPLOADED` only after the required
metadata is complete. Temporary merged video files are deleted once a video ID
has been durably saved; chapter MP4s and subtitles remain available for retries.

Queue tests run with `.venv/bin/python tests/test_queue.py` and simulate uploads,
rendering and interruption without contacting YouTube or the GPU PC.
