#!/usr/bin/env python3
"""whisper_subtitles: transcribe YouTube videos that have no Vietnamese subtitles, on the GPU PC.

Writes stories/<slug>/subtitles/NN-<id>.vi.vtt, the same names tellio fetch-youtube-playlist
downloads to, so rerunning the fetcher then builds the story from every video.
Model: Whisper large-v3 (faster-whisper, batched, voice-activity filter), ~50x real time on
the RTX 4080, fed in 30-minute pieces. Tested against
PhoWhisper-large on this kind of narration: closer to YouTube's captions, and punctuated.

Runs in its own venv on the GPU PC (VieNeu's venv stays untouched):
  python3 -m venv ~/whisper-venv && ~/whisper-venv/bin/pip install faster-whisper yt-dlp nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"
  ln -s <any ffmpeg> ~/whisper-venv/bin/ffmpeg

Usage (on the GPU PC):
  ~/whisper-venv/bin/python -m tellio transcribe <slug> <playlist url> [--videos 5,9] [--prompt "Names, ..."]
  (no --videos: every video of the playlist that has no subtitle file yet)
"""

import argparse
import ctypes
import glob
import os
import shutil
import subprocess
import sys
import time

import numpy as np

from tellio.adapters.storage import story_dir


def load_cuda_libs():
    """faster-whisper needs cuBLAS 12 and cuDNN 9 from the pip wheels: load them before it does."""
    import nvidia.cublas.lib
    import nvidia.cudnn.lib
    for pkg in (nvidia.cublas.lib, nvidia.cudnn.lib):
        for lib in sorted(glob.glob(os.path.join(list(pkg.__path__)[0], "lib*.so*"))):
            ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)


def playlist_ids(url):
    import yt_dlp
    from urllib.parse import parse_qs, urlparse
    list_id = parse_qs(urlparse(url).query).get("list")
    if list_id:
        url = f"https://www.youtube.com/playlist?list={list_id[0]}"
    with yt_dlp.YoutubeDL({"extract_flat": True, "quiet": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    return [e["id"] for e in info["entries"] if e]


def downloaded(work, video_id):
    return [f for f in glob.glob(os.path.join(work, f"{video_id}.*")) if not f.endswith((".part", ".ytdl"))]


def audio_16k(video_id, work):
    """(the video's audio as 16 kHz mono float32, the downloaded file: delete it once transcribed)"""
    import yt_dlp
    opts = {"format": "bestaudio", "quiet": True, "no_warnings": True, "noprogress": True,
            "retries": 10, "fragment_retries": 10, "outtmpl": os.path.join(work, f"{video_id}.%(ext)s")}
    for attempt in range(5):  # YouTube sometimes answers 403 for a while
        if downloaded(work, video_id):
            break
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
        except yt_dlp.utils.DownloadError as e:
            print(f"  download failed ({e}), retrying in a minute", flush=True)
            time.sleep(60)
    src = downloaded(work, video_id)[0]
    pcm = subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-loglevel", "error", "-i", src,
                          "-f", "s16le", "-ac", "1", "-ar", "16000", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(pcm, np.int16).astype(np.float32) / 32768, src


def pieces(audio, minutes=30, rate=16000):
    """Start/end samples of ~30-minute pieces, each cut at the quietest 0.1 s within 20 s of the
    mark: a whole 10-hour video in one call runs the GPU out of memory."""
    cuts, step, frame = [0], minutes * 60 * rate, rate // 10
    while cuts[-1] + step + 20 * rate < len(audio):
        lo = cuts[-1] + step - 20 * rate
        window = audio[lo:lo + 40 * rate][: 400 * frame].reshape(400, frame)
        cuts.append(lo + int(np.argmin((window ** 2).mean(axis=1))) * frame + frame // 2)
    return list(zip(cuts, cuts[1:] + [len(audio)]))


def transcribe_piece(model, audio, batch, prompt):
    """Segments of one piece. Out of GPU memory (Whisper stuck repeating itself makes a batch
    spike) breaks the CUDA context for this process, so stop with exit code 3: the shell loop
    in the README restarts with a smaller --batch, and finished videos and downloads are kept."""
    try:
        segments, _ = model.transcribe(audio, language="vi", batch_size=batch, initial_prompt=prompt or None)
        return list(segments)
    except RuntimeError as e:
        if "out of memory" in str(e):
            print(f"  out of GPU memory at batch {batch}: rerun with a smaller --batch", flush=True)
            sys.exit(3)
        raise


def clock(s):
    h, rest = divmod(s, 3600)
    m, s = divmod(rest, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("slug")
    p.add_argument("url", help="the playlist (or a video link that carries it)")
    p.add_argument("--videos", help="playlist positions, e.g. 5,9,10 (default: those without subtitles)")
    p.add_argument("--prompt", default="", help="names to spell right; off by default: on this narration it fixed nothing, and a long one lost text")
    p.add_argument("--model", default="large-v3")
    p.add_argument("--batch", type=int, default=8, help="windows decoded at once; 16 runs out of memory on the 16 GB RTX 4080")
    args = p.parse_args()

    folder = story_dir(args.slug) / "subtitles"
    folder.mkdir(parents=True, exist_ok=True)
    ids = playlist_ids(args.url)
    wanted = ([int(x) for x in args.videos.split(",")] if args.videos else
              [n for n, v in enumerate(ids, 1) if not list(folder.glob(f"{n:02d}-{v}.vi.*"))])
    print(f"{len(ids)} videos in the playlist; transcribing {wanted}", flush=True)

    load_cuda_libs()
    from faster_whisper import BatchedInferencePipeline, WhisperModel
    model = BatchedInferencePipeline(WhisperModel(args.model, device="cuda", compute_type="float16"))
    work = os.path.expanduser("~/whisper-work")  # audio waits here until transcribed, so a rerun reuses it
    os.makedirs(work, exist_ok=True)
    for n in wanted:
        vid, t0 = ids[n - 1], time.time()
        audio, src = audio_16k(vid, work)
        hours = len(audio) / 16000 / 3600
        print(f"[{n:02d}] {vid}: {hours:.1f} h of audio downloaded in {time.time() - t0:.0f}s", flush=True)
        t0 = time.time()
        lines = ["WEBVTT", ""]
        for a, b in pieces(audio):
            for s in transcribe_piece(model, audio[a:b], args.batch, args.prompt):
                if s.text.strip():
                    lines += [f"{clock(a / 16000 + s.start)} --> {clock(a / 16000 + s.end)}", s.text.strip(), ""]
        out = folder / f"{n:02d}-{vid}.vi.vtt"
        for old in folder.glob(f"{n:02d}-{vid}.vi.*"):  # e.g. YouTube captions that stop early
            old.unlink()
        tmp = out.with_suffix(".tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        tmp.replace(out)
        os.remove(src)
        words = sum(len(x.split()) for x in lines[3::3])
        print(f"[{n:02d}] {words} words in {(time.time() - t0) / 60:.0f} min ({hours * 3600 / (time.time() - t0):.0f}x real time)",
              flush=True)


if __name__ == "__main__":
    sys.exit(main())
