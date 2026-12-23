"""The Flow browser adapter against a local page shaped like Flow's media grid (headless Chromium)."""

import base64
import io
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image  # noqa: E402

from tellio.adapters import flow_browser as fb  # noqa: E402

# On the NAS the browser lives on the SSD, not in ~/.cache on the small system disk.
NAS_BROWSERS = Path("/mnt/ssd/cache/lehiep/ms-playwright")
if NAS_BROWSERS.is_dir():
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(NAS_BROWSERS))

try:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as _p:
        _p.chromium.launch().close()
    CHROMIUM = True
except Exception:          # no browser installed (CI): the adapter's page tests are skipped
    CHROMIUM = False


def png(color, size=(40, 24)):
    data = io.BytesIO()
    Image.new("RGB", size, color).save(data, format="PNG")
    return base64.b64encode(data.getvalue()).decode()


def tile(media_id, color, *, generated, name=""):
    """A Flow tile: a generated result has "Reuse prompt"; an upload shows only its file name."""
    data = png(color)
    label = '<button aria-label="Reuse prompt">Reuse prompt</button>' if generated else f'<button aria-label="{name}">{name}</button>'
    return (f'<flow-tile-container style="display:block"><img class="image" data-media-id="{media_id}" '
            f'src="data:image/png;base64,{data}">'
            f'<button aria-label="Download" onclick="save(\'{data}\', \'{media_id}.png\')">download</button>'
            f'<button aria-label="More options">more_vert</button>{label}</flow-tile-container>')


def video_tile(color):
    """A Flow video tile: no media id, only a signed thumbnail link (here the picture itself)."""
    return (f'<flow-tile-container style="display:block"><flow-video-tile><img class="thumbnail" '
            f'src="data:image/png;base64,{png(color)}"></flow-video-tile>'
            '<button aria-label="Reuse prompt">Reuse prompt</button></flow-tile-container>')


PAGE = """<html><head><style>
flow-tile-container button { display: none }            /* Flow shows a tile's buttons on hover only */
flow-tile-container:hover button { display: inline }
</style></head><body><script>
function save(data, name) {
  const a = document.createElement('a');
  a.href = 'data:image/png;base64,' + data; a.download = name; document.body.appendChild(a); a.click();
}
</script>%s</body></html>"""


class LinkTests(unittest.TestCase):
    def test_a_saved_project_link_opens_in_english(self):
        # 21 Dec: a resumed job opened its project in Vietnamese and found no "All media".
        base = "https://flow.google.com/project/p1/chat/new"
        self.assertEqual(fb.english(base), base + "?hl=en")
        self.assertEqual(fb.english(base + "?hl=vi&x=1"), base + "?x=1&hl=en")


@unittest.skipUnless(CHROMIUM, "headless Chromium is not installed")
class FlowPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(fb, "TRANSFER", Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        # Production drives a running Chrome over its debugging port; do the same here, so the
        # download goes through that Chrome's own default context as it does in Flow.
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        chrome = self.playwright.chromium.launch(args=[f"--remote-debugging-port={port}"])
        self.addCleanup(chrome.close)
        self.browser = self.playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        self.page = self.browser.contexts[0].new_page()
        self.client = fb.Client(self.browser, self.page)

    def show(self, *tiles):
        self.page.set_content(PAGE % "".join(tiles))
        self.page.wait_for_function("[...document.images].every(i => i.complete && i.naturalWidth)")

    def test_a_late_upload_is_not_taken_for_the_result(self):
        # 21 Dec: reference-2 reached the grid after the baseline and was taken for the result.
        self.show(tile("up-1", "gray", generated=False, name="reference-1.png"),
                  tile("up-2", "gray", generated=False, name="reference-2.png"),
                  tile("gen-1", "blue", generated=True))
        self.assertEqual(self.client.wait(["up-1"], video=False, timeout=5), "gen-1")

    def test_only_an_upload_new_means_still_waiting(self):
        self.show(tile("up-2", "gray", generated=False, name="reference-2.png"))
        with self.assertRaises(TimeoutError):
            self.client.wait([], video=False, timeout=1)

    def test_a_generation_that_never_starts_fails_in_minutes_not_twenty(self):
        # 21 Dec: Flow dropped a request (no chat, no video) and the job waited 2 x 10 minutes.
        self.show(tile("up-2", "gray", generated=False, name="reference-2.png"))
        with patch.object(fb, "START_SECONDS", 0.5), self.assertRaisesRegex(fb.NotStarted, "no generation in progress"):
            self.client.wait([], video=False, timeout=30)

    def test_a_removed_generation_fails_with_flows_reason(self):
        # 21 Dec: Flow deleted a video (its chat said "Video has been deleted"); the job waited 2 x 10 minutes.
        self.show('<flow-pending-tile>11%</flow-pending-tile>'
                  '<script>setTimeout(() => document.querySelector("flow-pending-tile").remove(), 700)</script>')
        self.client.chat_url = "data:text/html,<main><p>Prompt</p><p>Video has been deleted</p></main>"
        with patch.object(fb, "GONE_SECONDS", 0.5), self.assertRaises(fb.Unavailable) as caught:
            self.client.wait([], video=True, timeout=30)
        self.assertNotIsInstance(caught.exception, fb.NotStarted)
        self.assertIsInstance(caught.exception, fb.Lost)   # so a retry by hand clicks Generate again
        self.assertIn("removed or refused the generation: Video has been deleted", str(caught.exception))

    def test_a_rejected_generation_is_lost_so_a_retry_clicks_generate_again(self):
        # 23 Dec: 1793 and 1795 were rejected; their retries kept the baseline and found other jobs' videos.
        self.show('<p>Could not generate this video. It may violate our policies.</p>')
        with self.assertRaisesRegex(fb.Lost, "Flow refused the generation: Could not generate this video. It may violate"):
            self.client.wait([], video=True, timeout=10)

    def test_a_usage_limit_is_told_apart_from_a_refusal(self):
        self.show('<p>Bạn đã đạt hạn mức sử dụng hôm nay</p>')
        with self.assertRaisesRegex(fb.Lost, "Flow usage limit reached: Bạn đã đạt hạn mức"):
            self.client.wait([], video=True, timeout=10)

    def test_an_older_video_with_a_new_link_is_not_taken_right_after_generate(self):
        # 22 Dec: job 768 took job 868's video, made 16 minutes earlier, 20 s after its own Generate: a video
        # tile is known only by its signed thumbnail link, and that link no longer matched the baseline.
        self.show(video_tile("red") +
                  '<script>setTimeout(() => document.body.insertAdjacentHTML("beforeend",'
                  ' "<flow-pending-tile>5%</flow-pending-tile>"), 2500);'
                  'setTimeout(() => { document.querySelector("flow-pending-tile").remove();'
                  f' document.body.insertAdjacentHTML("beforeend", {video_tile("green")!r}); }}, 5000)</script>')
        result = self.client.wait(["link-before-re-signing"], video=True, timeout=30, submitted=True)
        self.assertIn(png("green"), result)

    def test_a_resumed_wait_still_takes_a_finished_video(self):
        # A job interrupted after Generate finds its finished video on the next run, with no progress tile.
        self.show(video_tile("green"))
        self.assertIn(png("green"), self.client.wait([], video=True, timeout=5))

    def test_a_refusal_in_vietnamese_is_read_too(self):
        # 21 Dec: Flow switched to Vietnamese and the reason came back as "no reason shown".
        self.client.chat_url = "data:text/html;charset=utf-8,<main><p>Prompt</p><p>warning</p><p>Đã xoá video</p></main>"
        self.assertEqual(self.client._refusal(), "Đã xoá video")

    def test_length_slider_reaches_the_asked_length_when_keys_are_dropped(self):
        # 21 Dec: keys pressed back to back were dropped and a 6 s clip was set to 5 s.
        self.page.set_content("""<input type="range" aria-label="Length" min="0" max="12" step="1" value="7">
            <script>let last = 0; document.querySelector('input').addEventListener('keydown', e => {
                const now = Date.now(); if (now - last < 150) e.preventDefault(); last = now; });</script>""")
        slider = self.page.get_by_role("slider", name="Length")
        self.client._set_length(slider, 6)
        self.assertEqual(slider.input_value(), "3")
        self.client._set_length(slider, 15)
        self.assertEqual(slider.input_value(), "12")
        with self.assertRaisesRegex(fb.Unavailable, "16 s"):
            self.client._set_length(slider, 16)

    def test_download_uses_the_tile_download_button(self):
        self.show(tile("up-2", "gray", generated=False, name="reference-2.png"), tile("gen-1", "blue", generated=True))
        target = Path(self.tmp.name) / "result.png"
        self.client.download("gen-1", target, "2K")
        with Image.open(target) as image:
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 255))

    def test_a_narrow_tile_downloads_from_its_menu(self):
        # 21 Dec: a full-body portrait's tile was too narrow to show Download; it is under ⋮ > Download > Original size.
        data = png("green", (24, 40))
        narrow = (f'<flow-tile-container style="display:block"><img class="image" data-media-id="gen-9" '
                  f'src="data:image/png;base64,{data}"><button aria-label="Reuse prompt">Reuse prompt</button>'
                  '<button aria-label="More options" onclick="document.getElementById(\'menu\').hidden=false">more_vert'
                  '</button></flow-tile-container>'
                  '<div id="menu" hidden><div role="menuitem">favoriteFavorite</div>'
                  '<div role="menuitem" onclick="document.getElementById(\'sizes\').hidden=false">downloadDownload</div>'
                  f'<div id="sizes" hidden><div role="menuitem" onclick="save(\'{data}\', \'gen-9.png\')">2KOriginal size (2K)'
                  '</div><div role="menuitem">4KUpscaled</div></div></div>')
        self.show(narrow)
        target = Path(self.tmp.name) / "body.png"
        self.client.download("gen-9", target, "2K")
        with Image.open(target) as image:
            self.assertEqual((image.size, image.getpixel((0, 0))), ((24, 40), (0, 128, 0)))

    def test_an_upscaled_download_takes_the_free_1080p_and_never_spends_credits(self):
        # 21 Dec: a video's ⋮ > Download lists 270p GIF, 720p Original size, 1080p Upscaled, 4K Upscaled · 50 credits.
        data = png("green", (32, 18))

        def page(cost):
            return (f'<flow-tile-container style="display:block"><img class="image" data-media-id="vid-1" '
                    f'src="data:image/png;base64,{data}"><button aria-label="Reuse prompt">Reuse prompt</button>'
                    '<button aria-label="Download">download</button>'
                    '<button aria-label="More options" onclick="document.getElementById(\'menu\').hidden=false">more_vert'
                    '</button></flow-tile-container>'
                    '<div id="menu" hidden><div role="menuitem" onclick="document.getElementById(\'sizes\').hidden=false">'
                    'downloadDownload</div><div id="sizes" hidden><div role="menuitem">720pOriginal size</div>'
                    f'<div role="menuitem" onclick="save(\'{data}\', \'vid-1.mp4\')">1080pUpscaled{cost}</div>'
                    '<div role="menuitem">4KUpscaled · 50 credits</div></div></div>')
        self.show(page(""))
        target = Path(self.tmp.name) / "clip-1080.mp4"
        self.client.download("vid-1", target, "1080p", upscaled=True)
        self.assertTrue(target.stat().st_size)
        self.show(page(" · 10 credits"))
        with self.assertRaisesRegex(fb.CostsCredits, "costs credits"):
            self.client.download("vid-1", Path(self.tmp.name) / "paid.mp4", "1080p", upscaled=True)

    def test_an_old_signed_link_falls_back_to_the_projects_only_generated_video(self):
        # Older takes stored the signed /asb/ link; Flow re-signs it on each load, so it no longer matches.
        data = png("green", (32, 18))
        video = (f'<flow-tile-container style="display:block"><img class="image" '
                 f'src="data:image/png;base64,{data}"><flow-video-tile></flow-video-tile>'
                 '<button aria-label="Reuse prompt">Reuse prompt</button>'
                 f'<button aria-label="Download" onclick="save(\'{data}\', \'v.mp4\')">download</button>'
                 '</flow-tile-container>')
        self.show(video, tile("up-1", "gray", generated=False, name="still.png"))
        target = Path(self.tmp.name) / "old.mp4"
        self.client.download("https://flow.google.com/asb/OLDSIGNATURE", target, "720p")
        self.assertTrue(target.stat().st_size)
        with self.assertRaisesRegex(fb.Unavailable, "not in the project"):
            self.client.download("gen-missing", target, "720p")   # a media id never guesses

    def test_a_video_gets_its_permanent_page_and_downloads_1080p_from_it(self):
        # 21 Dec: in one shared project a tile's signed thumbnail link cannot find the video later;
        # its own page, /project/<p>/edit/<media id>, can, and has the same Download menu.
        data = png("green", (32, 18))
        grid = (PAGE % (f'<a href="#">All media</a><flow-tile-container style="display:block"><img class="image" '
                        f'src="data:image/png;base64,{data}" onclick="history.pushState({{}}, \'\', \'/project/p/edit/m-1\')">'
                        '<flow-video-tile></flow-video-tile><button aria-label="Reuse prompt">Reuse prompt</button>'
                        '</flow-tile-container>'))
        video_page = (PAGE % ('<button aria-label="Download media" onclick="document.getElementById(\'menu\').hidden=false">'
                              'download</button><div id="menu" hidden><div role="menuitem">720pOriginal size</div>'
                              f'<div role="menuitem" onclick="save(\'{data}\', \'m-1.mp4\')">1080pUpscaled</div>'
                              '<div role="menuitem">4KUpscaled · 50 credits</div></div>'))
        self.page.route("https://flow.google.com/**", lambda route: route.fulfill(
            content_type="text/html", body=video_page if "/edit/" in route.request.url else grid))
        self.page.goto("https://flow.google.com/project/p")
        self.assertEqual(self.client.media_link(f"data:image/png;base64,{data}"), "https://flow.google.com/project/p/edit/m-1")
        target = Path(self.tmp.name) / "clip-1080.mp4"
        self.client.download("https://flow.google.com/project/p/edit/m-1", target, "720p", upscaled=True)
        self.assertTrue(target.stat().st_size)

    def test_the_baseline_lists_the_shared_projects_older_media_even_without_uploads(self):
        # 22 Dec: a reference job (no uploads) read its baseline on the chat page, which shows no media, so in
        # the shared project every older image looked new: "Flow produced multiple unexpected candidates".
        chat = PAGE % '<a href="/project/p/media">All media</a>'
        loading = ('<flow-tile-container style="display:block"><img class="image" data-media-id="old-2" '
                   'src="https://flow.google.com/never-loads.png"></flow-tile-container>')
        media = PAGE % (tile("old-1", "blue", generated=True) + loading)
        self.page.context.route("https://flow.google.com/**", lambda route: route.fulfill(
            content_type="text/html", body=media if "/media" in route.request.url else chat)
            if not route.request.url.endswith(".png") else None)   # the .png never answers: still loading
        self.page.goto("https://flow.google.com/project/p/chat/new")
        self.assertEqual(self.client._baseline([]), ["old-1", "old-2"])
        self.assertEqual(self.client._baseline(["up-1"]), ["up-1", "old-1", "old-2"])

    def picker(self, wrong=False):
        """Flow's asset picker: the latest image is selected, our upload is listed late, a click attaches the
        clicked row's picture to the prompt bar and closes the picker (wrong: it attaches the latest instead)."""
        row = ('<button role="option" aria-selected="%s" data-src="https://flow.google.com/m/%s=s96">'
               '<img src="data:image/png;base64,' + png("gray", (8, 8)) + '"><div class="asset-text">'
               '<span class="asset-title">%s</span></div></button>')
        late = row % ("false", "ours", "tellio-abc.png")
        self.page.set_content(PAGE % ('<flow-base-prompt-box></flow-base-prompt-box><div role="listbox">'
                                      + row % ("true", "latest", "005-007-still.png")
                                      + row % ("false", "lookalike", "tellio-abc.png.png") + """</div><script>
          document.addEventListener('click', e => {
            const option = e.target.closest('[role=option]');
            if (!option) return;
            const chosen = %s;
            document.querySelector('flow-base-prompt-box').insertAdjacentHTML('beforeend',
              `<img src="${chosen.dataset.src}">`);
            document.querySelector('[role=listbox]').remove();
          });
          setTimeout(() => document.querySelector('[role=listbox]').insertAdjacentHTML('afterbegin', `%s`), 1500);
          </script>""" % ("document.querySelector('[aria-selected=true]')" if wrong else "option", late)))
        # The row's thumbnail carries the media id, as the attachment does.
        self.page.evaluate("""() => document.querySelectorAll('[role=option]').forEach(o =>
            o.querySelector('img').src = o.dataset.src)""")
        self.page.wait_for_timeout(1600)
        self.page.evaluate("""() => document.querySelectorAll('[role=option]').forEach(o =>
            o.querySelector('img').src = o.dataset.src)""")

    def test_the_upload_itself_is_attached_not_the_pickers_latest_image(self):
        # 22 Dec: the picker opens with the shared project's latest image selected; clicking "Add to prompt"
        # after an upload started 001/002's video from 005/007's still. The row titled exactly with our upload's
        # content-hash name is clicked, and the attachment must be that row's own picture.
        self.page.route("https://flow.google.com/m/**", lambda route: route.fulfill(
            content_type="image/png", body=base64.b64decode(png("gray", (8, 8)))))
        self.picker()
        row = self.client._picker_row("tellio-abc.png", timeout=5)
        self.assertEqual(self.client._attach(row, "tellio-abc.png"), "ours")
        self.assertIsNone(self.client._picker_row("tellio-missing.png", timeout=1))

    def test_an_attachment_of_another_picture_is_refused(self):
        self.page.route("https://flow.google.com/m/**", lambda route: route.fulfill(
            content_type="image/png", body=base64.b64decode(png("gray", (8, 8)))))
        self.picker(wrong=True)
        row = self.client._picker_row("tellio-abc.png", timeout=5)
        with self.assertRaisesRegex(fb.Unavailable, "attached another picture"):
            self.client._attach(row, "tellio-abc.png")

    def test_download_refuses_an_uploaded_reference(self):
        self.show(tile("up-2", "gray", generated=False, name="reference-2.png"))
        with self.assertRaisesRegex(fb.Unavailable, "uploaded reference"):
            self.client.download("up-2", Path(self.tmp.name) / "result.png", "2K")


if __name__ == "__main__":
    unittest.main()
