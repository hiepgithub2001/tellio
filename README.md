# Tellio

Vietnamese audiobooks: a web chapter goes in; an mp3, subtitles and a video come out,
and the video can go up to YouTube.
The default audiobook narrator is `cdwhy`, loaded from `voices/cdwhy.wav` by
VieNeu-TTS v3 Turbo. No LLM in the pipeline.

```
truyen_full_live_fetcher.py → clean.py → split.py → voice.py → join.py → package.py → upload.py
               (txt_to_youtube.py runs clean … upload in one command)
   (other sources: ytb_video_fetcher.py, ytb_playlist_fetcher.py, pdf_to_story.py;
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

## NAS services and video queue

The NAS schedules two independent services through the user's crontab. Each
invocation consumes at most one video task. The old two-hour Quan Khí uploader
has been disabled.

| Service | Schedule | Execution | Log |
| --- | --- | --- | --- |
| Render worker | Every 10 minutes | NAS scheduler, GPU PC (RTX 4080 SUPER) for rendering | `logs/render-worker.log` |
| Upload worker | Every 10 minutes | NAS, YouTube Data API | `logs/upload-worker.log` |

The render scheduler can start up to three concurrent video groups when GPU
resources are available. The uploader runs independently, one video at a time.
The GPU PC reads the story files and writes chapter videos to the NAS over NFS.
The database and task claims remain on the NAS.

### Worker configuration

Edit `config/workers.json` on the NAS. Each cron invocation reads these settings.

```json
{
  "render": {
    "enabled": true,
    "max_concurrent": 3,
    "min_free_vram_gb": 4,
    "min_available_ram_gb": 4
  },
  "upload": {
    "enabled": true,
    "max_concurrent": 1
  }
}
```

The render scheduler starts at most one task per invocation when there is an
available slot, at least 4 GiB of free VRAM and 4 GiB of available system RAM on
the GPU PC. Setting `enabled` to `false` pauses new tasks for that worker;
already running tasks finish normally.

The scheduler holds a short admission lock while checking resources and claiming
a task. SQLite uses `BEGIN IMMEDIATE` to count active render tasks and select
and update one eligible task in one transaction. A separate process lock for
that task is held until rendering finishes. YouTube uploads use their own
exclusive worker lock, and changes to a story's `book.json` use its file lock.
Task locks on the GPU PC also protect against duplicate rendering if an SSH
session or NAS process is interrupted.

### Schedule

These are the active crontab entries on the NAS:

```cron
*/10 * * * * cd /mnt/ssd/tellio && PYTHONPATH=src .venv/bin/python -u -m tellio worker upload --once >> logs/upload-worker.log 2>&1 # tellio-upload-worker
*/10 * * * * cd /mnt/ssd/tellio && PYTHONPATH=src .venv/bin/python -u -m tellio worker render --once >> logs/render-worker.log 2>&1 # tellio-render-worker
```

### Queue storage and lifecycle

SQLite is stored locally on the NAS at `/mnt/ssd/tellio/state/tasks.sqlite3`
(gitignored). Each row represents one video and its ordered chapter numbers,
with a priority, status, retry count, next retry time, YouTube video ID,
duration, error and resumable upload information.

| Status | Meaning |
| --- | --- |
| `PENDING` | Waiting for rendering |
| `RENDERING` | Generating the chapter videos and Vietnamese subtitles |
| `RENDER_FAILED` | Rendering failed and will be retried after 30 minutes |
| `RENDERED` | All chapter videos and subtitles are ready for upload |
| `UPLOADING` | Merging and uploading the video |
| `UPLOAD_FAILED` | Video upload failed and is eligible for retry at `next_retry_at` |
| `VIDEO_UPLOADED` | YouTube video ID saved durably |
| `UPLOADING_METADATA` | Completing subtitles, thumbnail and playlist membership |
| `METADATA_FAILED` | Metadata will be retried using the existing video ID |
| `UPLOADED` | Video and required metadata complete |
| `UPLOAD_REVIEW` | Upload outcome is uncertain and needs manual verification |

### Retry and ordering

- The render worker skips an unavailable GPU and checks again on the next cron
  tick. It reuses completed chapter files and retries eligible failed renders
  before pending tasks.
- The upload worker processes an eligible upload or metadata failure first,
  then an existing video with incomplete metadata, then a rendered video.
  Uploading is gated until the current time reaches the maximum
  `next_retry_at` among all upload and metadata failures.
- Ordinary upload and metadata failures wait two hours. API quota exhaustion
  waits until the next midnight in America/Los_Angeles. Rendering can continue
  while uploads wait. YouTube channel upload limits use the two-hour retry.
- Higher priorities are processed first among otherwise eligible tasks. A
  story's videos are uploaded in chapter order, including metadata completion.
- After a NAS restart, workers recover interrupted tasks from SQLite. Rendering
  recovers a task only when its NAS and GPU PC task locks are free. An
  interrupted resumable upload queries YouTube for its offset. If an expired
  session leaves the outcome uncertain, the task enters `UPLOAD_REVIEW`.

### Enqueue a story

Prepare the story's `cover.jpg` and create its dedicated playlist (steps 2 and 4
below) before enqueuing. The default narrator is `cdwhy`.

```bash
cd /mnt/ssd/tellio
export PYTHONPATH=src
.venv/bin/python -m tellio queue enqueue quan-sach --group 50 --dry-run
.venv/bin/python -m tellio queue enqueue quan-sach --group 50
.venv/bin/python -m tellio queue status
.venv/bin/python -m tellio queue list --story quan-sach
```

The queue groups the chapter numbers actually present on disk, including stories
with gaps. `--chapters` limits the selected chapters, and `--priority` gives a
story higher scheduling priority. Re-enqueuing the same groups is safe. The
queue preserves existing video IDs and rejects overlapping groups.

Initial batches enqueued on 2026-12-19:

| Story | Chapters | Max chapters/video | Video tasks |
| --- | ---: | ---: | ---: |
| Quan Khí (backlog, chapters 721–1730) | 1,010 | 80 | 13 |
| Quan Sách | 1,315 | 50 | 27 |
| Quan Thương | 449 | 50 | 9 |
| Lộng Triều | 2,016 | 50 | 41 |
| Quan Lộ Thương Đồ | 1,423 | 50 | 29 |
| **Total** | **6,213** | | **119** |

### Operate the services

```bash
cd /mnt/ssd/tellio
systemctl is-active cron
crontab -l
tail -f logs/render-worker.log
tail -f logs/upload-worker.log
PYTHONPATH=src .venv/bin/python -m tellio queue status
PYTHONPATH=src .venv/bin/python -m tellio queue list --status METADATA_FAILED
# Optional immediate invocation, using the same locks as cron
PYTHONPATH=src .venv/bin/python -m tellio worker render --once
PYTHONPATH=src .venv/bin/python -m tellio worker upload --once
```

Workers use the saved YouTube OAuth token without prompting. If authentication
needs attention, sign in manually with `src/upload.py --login` for a story.

After checking YouTube, resolve an uncertain upload with its existing video
ID, or explicitly confirm that no video was published:

```bash
PYTHONPATH=src .venv/bin/python -m tellio queue resolve 42 --youtube-id EXISTING_ID
PYTHONPATH=src .venv/bin/python -m tellio queue resolve 42 --retry-upload
PYTHONPATH=src .venv/bin/python -m tellio queue retry 42
```

The uploader retains the merged video while a resumable upload is in progress.
Once the YouTube ID is saved, temporary merged media can be removed and the
original chapter MP4s and SRTs remain available for metadata retries.

### Source layout

`src/tellio/` contains the implementation. Existing scripts under `src/` are
compatibility entry points.

| Package | Responsibility |
| --- | --- |
| `ingestion/` | Web, YouTube and PDF import |
| `text/` | Text cleaning and script splitting |
| `rendering/` | TTS, joining audio and packaging chapters |
| `publishing/` | YouTube uploads and metadata |
| `jobs/` | SQLite repository, task planning and the two workers |
| `infrastructure/` | Remote GPU execution and Wake-on-LAN |
| `media/` | FFmpeg, subtitles and chapter video merging |
| `core/` | Configuration, shared files and process locks |
| `dubbing/` | Film voice-over |

Use `PYTHONPATH=src .venv/bin/python -m tellio --help` from the repo root, or
install the package with `.venv/bin/pip install -e . --no-deps`.

## Use: end to end

Two machines share one copy of the project. The **NAS** (`/mnt/ssd/tellio`) fetches
and uploads. The **GPU PC** (WSL, reached from the NAS as `lehiep@100.69.57.57` over
Tailscale) voices and packages; it sees the same folder at `/mnt/nas-ssd/tellio` over
NFS, so nothing is copied back and forth. Each machine has its own venv:
`/mnt/ssd/tellio/.venv` on the NAS, `~/tellio/.venv` on the GPU PC.
Use the IP, not the name `wsl-rtx4080`: the SSH host key is saved under the IP.

Every step skips finished work (tracked per chapter in `book.json`), so any command
can simply be run again after a crash, a dropped connection or a full quota.

For long stories, fetch the chapters, prepare the thumbnail and dedicated playlist,
then enqueue the story. The NAS services above render and upload the groups automatically.
For manual processing, steps 3 and 5 can be run individually or combined through
`src/txt_to_youtube.py`.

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
(one YouTube video or subtitle files), `ytb_playlist_fetcher.py` (a YouTube playlist), and
`pdf_to_story.py` (a text-based PDF).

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

### 2. Prepare the story thumbnail (NAS)

Place an original, finished 16:9 thumbnail at `stories/<slug>/cover.jpg`
(1280x720 recommended) before rendering. The same image is baked into every
chapter video and sent to YouTube as each video's thumbnail. See "Story
picture" below for automatic cover generation from a source image.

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

### 4. Create a dedicated playlist for the story (NAS)

Books is the fallback for uploads without another channel playlist. To give a
story its own playlist, run this once for that story.

```bash
cd /mnt/ssd/tellio/src
../.venv/bin/python upload.py quan-khi --create-playlist "Quan Khí"
```

The command finds or creates the playlist and saves `playlist_id` under that story
in `config/youtube.json`. The shared Books playlist uses `books_playlist_id` and
is reserved for videos that have no other channel playlist.

### 5. Upload the chapters as one video (NAS)

```bash
cd /mnt/ssd/tellio/src
../.venv/bin/python upload.py quan-khi --chapters 4-23 --dry-run   # title, length, chapter markers; sends nothing
../.venv/bin/python upload.py quan-khi --chapters 4-23             # one video
```

For unattended publishing, use the NAS queue described above. The upload command
merges the selected chapters into one video titled like "Quan Khí - Chương 4-23",
uploads Vietnamese subtitles and adds chapter markers to the description.
The worker completes the thumbnail and dedicated playlist, and retries
failed uploads automatically.

### Check progress (NAS)

```bash
cd /mnt/ssd/tellio
PYTHONPATH=src .venv/bin/python -m tellio queue status
PYTHONPATH=src .venv/bin/python -m tellio queue list --story quan-khi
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
- **Quota and daily upload cap:** the queue handles API `quotaExceeded` by waiting
  until the next midnight Pacific time. Channel `uploadLimitExceeded` and other
  upload failures are retried after two hours. Render work can continue.
- **Several chapters per video:** the chapter MP4s are joined without re-encoding,
  their subtitles are merged, and the description lists the chapter start times.
  Videos over 15 min need a phone-verified channel. The manual commands accept
  `--group N` to split a range into groups of N chapters. The queue uses the group
  size supplied when the tasks are enqueued.
- **Private until audited**: Google locks videos uploaded from an unverified API project to
  private. Change them to public in YouTube Studio, or pass Google's API audit
  (free form, takes weeks) to upload as unlisted or public directly.
- Videos are marked as AI-made (YouTube's altered or synthetic content label), as the
  voice is. Custom thumbnails need a phone-verified channel (youtube.com/verify).

Tests: `.venv/bin/python tests/test_text.py`, `.venv/bin/python tests/test_dub.py` and
`.venv/bin/python tests/test_queue.py`. GitHub Actions (`.github/workflows/ci.yml`)
runs all three and a compile check on each push. Tests do not require the TTS model.

## Files

```
stories/<slug>/
  source.txt, book.json          from the fetcher; book.json has a status per chapter
  source.vtt                     the subtitles, when ytb_video_fetcher.py made the story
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
voice_test/<voice>.wav           from voice.py --voices-test (one folder for every story), text.txt = what they read
config/
  youtube.json                   video metadata and dedicated playlist IDs by story slug
  workers.json                   worker enable flags, render concurrency and resource thresholds
  gpu.json                       where txt_to_youtube.py renders: ssh user@host, folder, python
  voice.json                     narrator voice, candidates, temperature, batch size
  pauses.json                    silence after each kind of block (seconds), jitter
  abbreviations.json             words to rewrite before speaking
src/                             compatibility commands
src/tellio/                      pipeline, services and CLI
state/tasks.sqlite3              local NAS video task database (gitignored)
logs/                            render/upload worker logs (gitignored)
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
