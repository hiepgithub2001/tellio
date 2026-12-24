"""Check a published channel video through the YouTube IFrame Player API."""

import json
import random
import re
from time import monotonic

from playwright.sync_api import Error, sync_playwright

from tellio.kernel.job import Done, Fatal
from tellio.kernel.registry import Handler, register


PAGE = "http://localhost:8100/playback-test"
PLAYER = """
<!doctype html><meta charset="utf-8"><title>Upload playback check</title>
<div id="player"></div>
<script>
function onYouTubeIframeAPIReady() {
    window.player = new YT.Player("player", {
        width: 640, height: 360, videoId: VIDEO_ID,
        playerVars: {origin: location.origin},
        events: {
            onReady: () => { window.ready = true; },
            onError: (event) => { window.playerError = event.data; }
        }
    });
}
</script>
<script src="https://www.youtube.com/iframe_api"></script>
"""


def sample(page):
    result = page.evaluate("""() => ({
        error: window.playerError,
        time: player.getCurrentTime(),
        state: player.getPlayerState()
    })""")
    if result["error"] is not None:
        raise ValueError(f"YouTube player returned error {result['error']} at {result['time']:.1f}s")
    return result


def watch(page, seconds, *, seek=None):
    if seek is not None:
        page.evaluate("(position) => player.seekTo(position, true)", seek)
        page.wait_for_function(
            "(position) => window.playerError || (player.getPlayerState() === 1 "
            "&& Math.abs(player.getCurrentTime() - position) <= 3)", arg=seek, timeout=15000)
    start = sample(page)["time"]
    last = start
    last_progress = monotonic()
    stalled = False
    stalls = 0
    while True:
        position = sample(page)
        current = position["time"]
        if current >= start + seconds - 0.25:
            return stalls
        if position["state"] == 0:
            raise ValueError("Playback ended before the sample completed")
        if current > last + 0.1:
            last, last_progress, stalled = current, monotonic(), False
        idle = monotonic() - last_progress
        if idle >= 15:
            raise ValueError(f"Playback stalled at {current:.1f}s for 15 seconds")
        if idle >= 2 and not stalled:
            stalls += 1
            stalled = True
        page.wait_for_timeout(250)


def check_playback(video_id, ctx, *, mode="full"):
    with sync_playwright() as playwright:
        with playwright.chromium.launch(channel="chrome", args=["--autoplay-policy=no-user-gesture-required"]) as browser:
            page = browser.new_page(viewport={"width": 900, "height": 650})
            page.route(PAGE, lambda route: route.fulfill(
                content_type="text/html", body=PLAYER.replace("VIDEO_ID", json.dumps(video_id))))
            page.goto(PAGE, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_function("window.ready || window.playerError", timeout=20000)
            sample(page)
            started = monotonic()
            page.evaluate("() => { player.mute(); player.playVideo(); }")
            page.wait_for_function(
                "window.playerError || (player.getPlayerState() === 1 && player.getCurrentTime() >= 0.1)", timeout=20000)
            sample(page)
            duration = page.evaluate("player.getDuration()")
            if duration < 8:
                raise ValueError(f"Video duration {duration:.1f}s is too short for a playback sample")
            startup_seconds = round(monotonic() - started, 2)
            ctx.save(stage="checking opening", duration=duration, startup_seconds=startup_seconds)
            if mode == "startup":
                stalls = watch(page, min(15, duration - 2))
                ctx.save(stage="startup check passed", stalls=stalls)
                return
            span = min(120, duration - 2)
            stalls = watch(page, span)
            ctx.save(stage="checking seeks")
            # One randomized point in each tenth of the playable range gives broad coverage.
            # Seed the plan by video so a failed seek can be reproduced when the job is retried.
            rng = random.Random(video_id)
            interval = (duration - 8) / 10
            positions = [(section + rng.random()) * interval for section in range(10)]
            rng.shuffle(positions)
            for number, position in enumerate(positions, 1):
                ctx.save(seek_seconds=round(position, 2))
                stalls += watch(page, 6, seek=position)
                ctx.save(seeks_checked=number, stalls=stalls)
            closing = max(0, duration - 240)
            ctx.save(stage="checking closing section", seek_seconds=round(closing, 2))
            stalls += watch(page, span, seek=closing)
            ctx.save(stage="playback passed", stalls=stalls)


@register
class PlaybackCheck(Handler):
    kind = "ytb_playback_check"

    def run(self, job, ctx):
        video_id = job.payload.get("youtube_id", job.checkpoint.get("youtube_id"))
        if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return Fatal("Set youtube_id to the 11-character ID of a published video on the channel")
        mode = job.payload.get("mode", "full")
        if mode not in ("full", "startup"):
            return Fatal("Playback check mode must be full or startup")
        ctx.save(stage="opening YouTube player", youtube_id=video_id, seeks_checked=0, stalls=0,
                 startup_seconds=None, duration=None, seek_seconds=None)
        try:
            check_playback(video_id, ctx, mode=mode)
        except (Error, ValueError) as exc:
            message = str(exc).partition("\n")[0] or type(exc).__name__
            return Fatal(f"YouTube playback check failed: {message}")
        return Done()
