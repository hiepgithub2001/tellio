"""Generate and download media through the visible Google Flow Chrome interface."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

import requests
from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright

from tellio.adapters.config import ROOT

HOME = "https://flow.google.com/?hl=en"
TRANSFER = ROOT / "secrets" / "flow-transfer"
PROMPT_BAR = "flow-base-prompt-box"
TILE = "flow-tile-container"
# Only a generated result offers "Reuse prompt"; an uploaded reference shows its file name instead.
GENERATED = "Reuse prompt"


class Unavailable(RuntimeError):
    pass


class Lost(Unavailable):
    """The clicked generation cannot be followed any further: Flow refused or removed it, or the results
    cannot be told apart. Waiting again would find nothing, so a person's retry clicks Generate again."""


class NotStarted(Unavailable):
    """Generate was clicked but Flow never showed the generation in progress: nothing was made,
    so the next attempt may click Generate again."""


# Flow shows its interface in the account's language: English and Vietnamese ("Đã xoá video" = video deleted).
REFUSED = re.compile(r"(?:video|image) has been deleted|couldn.t generate|could not generate|unable to generate|"
                     r"violat|policy|not allowed|try again|"
                     r"đã xo[áà] (?:video|hình ảnh|ảnh)|không thể tạo|vi phạm|chính sách|thử lại", re.I)
# An error Flow shows on the project page while generating (English and Vietnamese); QUOTA tells the two kinds apart.
QUOTA = re.compile(r"usage limit|not enough credits|hạn mức|không đủ tín dụng", re.I)
PAGE_ERROR = re.compile(r"could not generate|couldn.t generate|generation failed|failed to generate|try again later|"
                        r"không thể tạo|" + QUOTA.pattern, re.I)
START_SECONDS = 120   # Flow shows the progress tile within seconds of Generate
GONE_SECONDS = 30     # after the progress tile goes, how long a result may take to appear


class Busy(RuntimeError):
    pass


class CostsCredits(Unavailable):
    """The option exists but the plan charges credits for it: never spend them unasked."""


def available(url):
    try:
        return requests.get(f"{url}/json/version", timeout=3).ok
    except requests.RequestException:
        return False


def idle():
    """True when no job holds the one Flow browser: the dispatcher's flow_browser probe."""
    TRANSFER.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(TRANSFER / "worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(lock)


@contextlib.contextmanager
def connection(url):
    TRANSFER.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(TRANSFER / "worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy("Google Flow browser is working on another job") from error
        if not available(url):
            # The Chrome container may have restarted; restore its loopback relay.
            subprocess.run(["docker", "exec", "-d", "--user", f"{os.getuid()}:{os.getgid()}",
                            "tellio-flow-chrome", "python3", "/config/flow-cdp-proxy.py"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            for _ in range(5):
                if available(url):
                    break
                time.sleep(1)
            else:
                raise Unavailable("Google Flow Chrome is not reachable")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(url, timeout=15000)
            context = browser.contexts[0]
            page = context.new_page()
            try:
                page.set_default_timeout(15000)
                yield Client(browser, page)
            finally:
                page.close()
    except Error as error:
        raise Unavailable("Google Flow browser interface is unavailable or has changed") from error
    finally:
        os.close(lock)


def english(url):
    """The same Flow link with hl=en, whatever language the account uses."""
    parts = urlparse(url)
    query = [item for item in parts.query.split("&") if item and not item.startswith("hl=")]
    return parts._replace(query="&".join([*query, "hl=en"])).geturl()


def visible(locator):
    return next((item for item in locator.all() if item.is_visible()), None)


class Client:
    def __init__(self, browser, page):
        self.browser, self.page = browser, page

    def _click(self, locator, label, timeout=15000):
        try:
            target = locator.filter(visible=True).first
            target.wait_for(state="visible", timeout=timeout)
            target.click()
        except BrowserTimeout as error:
            raise Unavailable(f"Flow control unavailable: {label}") from error

    def open_project(self, project_url=None):
        if project_url is not None and (urlparse(project_url).hostname != "flow.google.com" or "/project/" not in project_url):
            raise ValueError("Invalid Flow project URL")
        # Every control is found by its English name: a saved project link must also ask for English.
        self.page.goto(english(project_url) if project_url else HOME, wait_until="domcontentloaded")
        if project_url is None:
            self._click(self.page.get_by_text("Projects", exact=True), "Projects")
            self._click(self.page.get_by_role("button", name=re.compile(r"new project|proyecto nuevo|dự án mới", re.I)), "New project")
            self.page.wait_for_url("**/project/**", timeout=30000)
        self.page.locator(PROMPT_BAR).wait_for(state="visible", timeout=30000)
        return self.page.url

    def _option(self, text):
        pattern = re.compile(text, re.I)
        self._click(self.page.get_by_role("radio", name=pattern).or_(self.page.get_by_role("radio").filter(has_text=pattern)), text)

    def configure(self, *, video, model, aspect, resolution, seconds=None):
        bar = self.page.locator(PROMPT_BAR)
        remove = visible(bar.get_by_role("button", name="Remove command"))
        if remove is not None:
            remove.click()
        editor = bar.locator('[contenteditable="true"]').first
        editor.fill("/")
        self._click(self.page.get_by_text("/animate" if video else "/image", exact=True), "direct generation")
        settings = bar.get_by_role("button", name="Settings trigger")
        self._click(settings, "generation settings")
        picker = self.page.get_by_role("button", name="Select model family")
        self._click(picker, "model picker")
        aliases = r"Omni\s+(?:Flash\s+1\.2|1\.2\s+Flash)" if model == "Omni Flash 1.2" else re.escape(model)
        self._click(self.page.get_by_role("menuitem").filter(has_text=re.compile(aliases, re.I)), "configured model")
        if visible(picker) is None:
            self._click(settings, "generation settings")
        if video:
            self._option(re.escape(aspect))
        else:
            aspect_button = self.page.get_by_role("button", name=re.compile(r"Aspect ratio:"))
            if aspect not in (aspect_button.get_attribute("aria-label") or ""):
                self._click(aspect_button, "aspect ratio")
                self._click(self.page.get_by_text(aspect, exact=True), aspect)
        self._option(r"(?:^|\b)x\s*1(?:\b|$)")
        self._option(re.escape(resolution))
        if video:
            slider = visible(self.page.get_by_role("slider", name="Length"))
            if slider is not None:
                self._set_length(slider, seconds)
            else:
                self._option(rf"\b{seconds}\s*(?:s|sec)\b")
        self.page.keyboard.press("Escape")
        if video and not re.search(rf"\b{seconds}s\b", settings.inner_text()):
            raise Unavailable("Flow did not select the requested clip duration")

    def _set_length(self, slider, seconds):
        """Flow's Length slider starts at 3 s and moves 1 s a key. Keys pressed back to back get
        dropped (a 6 s clip came out 5 s), so press one at a time and read the value after each."""
        target = seconds - 3
        if not int(slider.get_attribute("min") or 0) <= target <= int(slider.get_attribute("max") or 0):
            raise Unavailable(f"Flow cannot make a {seconds} s clip")
        slider.focus()
        slider.press("Home")
        for _ in range(40):
            self.page.wait_for_timeout(200)
            now = int(slider.input_value())
            if now == target:
                return
            slider.press("ArrowRight" if now < target else "ArrowLeft")
        raise Unavailable("Flow did not select the requested clip duration")

    def assets(self):
        results = self.page.locator(TILE).evaluate_all("""(tiles, generated) => tiles.flatMap(tile => {
            const img = tile.querySelector('img.image, img.thumbnail, img');
            if (!img || !img.src || !img.complete || img.naturalWidth === 0) return [];
            return [{id: img.dataset.mediaId || img.src, src: img.src,
                     kind: tile.querySelector('flow-video-tile') || img.src.includes('/video/') ? 'video' : 'image',
                     generated: [...tile.querySelectorAll('button')].some(b => b.getAttribute('aria-label') === generated)}];
        })""", GENERATED)
        return results

    def show_media(self):
        if "/chat/" in self.page.url:
            self._click(self.page.get_by_role("link", name="All media"), "All media")
            self.page.wait_for_timeout(1000)
        for label in ("Get started", "Skip"):
            button = visible(self.page.get_by_role("button", name=label, exact=True))
            if button is not None:
                button.click()
                self.page.wait_for_timeout(1000)

    def _upload(self, path, *, video):
        """Attach exactly this file and return its Flow media id. Its name is a hash of its content, so the
        picker row with that name is this picture: an earlier upload of it is reused, otherwise it is uploaded.
        22 Dec: the picker opens with the project's latest image selected, and clicking "Add to prompt" after an
        upload attached that one: in the shared project 001/002's video started from 005/007's still."""
        self._open_picker(path.name, video=video)
        row = self._picker_row(path.name, timeout=8)
        if row is None:
            self._click_upload(self.page.get_by_role("button", name="Upload media"), path)
            # The new row is listed at once but without its thumbnail, which carries the media id the attachment
            # is checked against; a reopened picker shows it.
            if self._picker_row(path.name, timeout=90, thumbnail=False) is None:
                raise Unavailable(f"Flow did not list the uploaded reference {path.name}")
            end = time.monotonic() + 90
            while row is None and time.monotonic() < end:
                self.page.keyboard.press("Escape")
                self.page.get_by_placeholder("Search assets").first.wait_for(state="hidden", timeout=10000)
                self._open_picker(path.name, video=video)
                row = self._picker_row(path.name, timeout=10)
            if row is None:
                raise Unavailable(f"Flow did not show the uploaded reference {path.name}")
        return self._attach(row, path.name)

    def _open_picker(self, name, *, video):
        """Open the start-frame or reference picker and search it for `name`: the list draws only the rows on
        screen, so a row is found by its name, not by scrolling."""
        bar = self.page.locator(PROMPT_BAR)
        if video:
            self._click(bar.get_by_role("button", name="Start", exact=True), "approved start frame")
        else:
            self._click(bar.get_by_role("button", name="Add ingredients to the prompt box"), "add reference")
        search = self.page.get_by_placeholder("Search assets").first
        try:
            search.wait_for(state="visible", timeout=15000)
        except BrowserTimeout as error:
            raise Unavailable("Flow asset picker is unavailable") from error
        search.fill(name)

    def _picker_row(self, name, timeout, thumbnail=True):
        """The picker row titled exactly `name` (with its thumbnail, unless thumbnail=False); None if it never shows."""
        title = re.compile(rf"^\s*{re.escape(name)}\s*$")
        rows = self.page.get_by_role("option").filter(has=self.page.locator(".asset-title").filter(has_text=title))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            row = visible(rows)
            if row is not None and (not thumbnail or row.locator("img[src]").count()):
                return row
            self.page.wait_for_timeout(500)
        return None

    def _attach(self, row, name):
        """Click the row (Flow attaches it and closes the picker) and check that exactly this row's picture
        was attached: the new attachment's media id must be the row's own."""
        before = set(self._attachments())
        key = self._asset_key(row.locator("img[src]").first.get_attribute("src"))
        row.click()
        end = time.monotonic() + 30
        while time.monotonic() < end:
            fresh = set(self._attachments()) - before
            if fresh:
                if fresh != {key}:
                    raise Unavailable(f"Flow attached another picture than {name}")
                return key
            add = visible(self.page.get_by_role("button", name="Add to prompt", exact=True))
            if add is not None and len(self.page.get_by_role("option", selected=True).filter(
                    has=self.page.get_by_text(name, exact=True)).all()) == 1:
                add.click()   # a picker that selects first and attaches on "Add to prompt"
            self.page.wait_for_timeout(500)
        raise Unavailable(f"Flow did not attach {name}")

    def _click_upload(self, upload, path):
        try:
            upload.first.wait_for(state="visible", timeout=10000)
            file_input = self.page.locator('input[type="file"]')
            if file_input.count() == 1:
                file_input.set_input_files(str(path))
                return
            with self.page.expect_file_chooser(timeout=10000) as chooser:
                upload.first.click(force=True)
            chooser.value.set_files(str(path))
        except BrowserTimeout as error:
            raise Unavailable("Flow reference upload control is unavailable") from error

    @staticmethod
    def _asset_key(src):
        return urlparse(src).path.rsplit("/", 1)[-1].split("=", 1)[0]

    def _attachments(self):
        return [self._asset_key(src) for src in self.page.locator(PROMPT_BAR).locator('img[src]').evaluate_all(
            "images => images.map(img => img.src)")]

    def media_ids(self):
        """Every tile's media id in the media grid, loaded or not: a thumbnail still loading is not new later."""
        return self.page.locator(TILE).evaluate_all("""tiles => tiles.flatMap(tile => {
            const img = tile.querySelector('img');
            const id = img && (img.dataset.mediaId || img.getAttribute('src'));
            return id ? [id] : [];
        })""")

    def _baseline(self, uploads):
        """What the project's media grid holds before Generate: the uploads plus every tile already there.
        The grid is read on its own page, since the chat composer shows none; in the shared project an empty
        baseline would take an older result for this job's. Waits until the grid stops growing."""
        media_url = self.page.get_by_role("link", name="All media").get_attribute("href")
        page = self.page.context.new_page()
        try:
            page.goto(f"https://flow.google.com{media_url}?hl=en", wait_until="domcontentloaded")
            media = Client(self.browser, page)
            ids, end = None, time.monotonic() + 15
            while time.monotonic() < end:
                page.wait_for_timeout(1500)
                current = media.media_ids()
                if current == ids and len(current) >= len(uploads):
                    break
                ids = current
            # An upload can appear in the media grid after the composer attaches it.
            # The verified attachment keys also exclude those late-arriving uploads.
            return uploads + media.media_ids()
        finally:
            page.close()

    def prepare(self, prompt, refs, *, video, model, aspect, resolution, seconds=None):
        if video and len(refs) != 1:
            raise ValueError("A video requires exactly one approved first frame")
        self.configure(video=video, model=model, aspect=aspect, resolution=resolution, seconds=seconds)
        with TemporaryDirectory(dir=TRANSFER) as staging:
            uploads = []
            for ref in refs:
                # Named by content: the picker row with this name is exactly this picture, uploaded once.
                dest = Path(staging) / f"tellio-{hashlib.sha256(ref.read_bytes()).hexdigest()[:20]}{ref.suffix}"
                shutil.copyfile(ref, dest)
                uploads.append(self._upload(dest, video=video))
            editor = self.page.locator(PROMPT_BAR).locator('[contenteditable="true"]')
            editor.first.fill(prompt)
            if not set(uploads).issubset(self._attachments()):
                raise Unavailable("The reference attachments were lost when entering the prompt")
            return self._baseline(uploads)

    def submit(self):
        self._click(self.page.locator(PROMPT_BAR).get_by_role("button", name=re.compile(
            r"generate|start generation|iniciar generaci|tạo", re.I)), "Generate")
        self.page.wait_for_url(re.compile(r"/chat/(?!new(?:\?|$))[^/?]+"), timeout=30000)
        self.chat_url = self.page.url

    def _refusal(self):
        """Flow says why a generation went away in its chat, not in the media grid."""
        url = getattr(self, "chat_url", None)
        if not url:
            return "no reason shown"
        self.page.goto(url, wait_until="domcontentloaded")
        self.page.wait_for_timeout(4000)
        lines = [line.strip() for line in self.page.locator("body").inner_text().splitlines()]
        return next((line for line in lines if REFUSED.search(line)), "no reason shown")

    def wait(self, before, *, video, timeout, submitted=False):
        """The one new generated result. submitted: Generate was clicked just now, in this run.
        A video tile has no media id, only a signed thumbnail link that Flow can change (22 Dec: job 768 took
        job 868's video, made 16 minutes earlier, as its own 20 s after Generate). So, right after Generate, a
        video that is already finished before this generation shows its progress tile is an older one."""
        self.show_media()
        end = time.monotonic() + timeout
        previous = {self._asset_key(asset) for asset in before}
        started, seen, last_seen = time.monotonic(), False, None
        while time.monotonic() < end:
            expected = "video" if video else "image"
            # An uploaded reference can reach the grid after the baseline: never take it for the result.
            fresh = [item for item in self.assets()
                     if self._asset_key(item["id"]) not in previous and self._asset_key(item["src"]) not in previous
                     and item["kind"] == expected and item["generated"]]
            pending = self.page.locator("flow-pending-tile").count()
            if video and submitted and not seen and not pending and fresh:
                previous |= {self._asset_key(item[key]) for item in fresh for key in ("id", "src")}
                fresh = []
            if len(fresh) == 1 and not pending:
                return fresh[0]["id"]
            if len(fresh) > 1:
                raise Lost("Flow produced multiple unexpected candidates")
            if pending:
                seen, last_seen = True, time.monotonic()
            elif not fresh and seen and time.monotonic() - last_seen > GONE_SECONDS:
                raise Lost(f"Flow removed or refused the generation: {self._refusal()}")
            elif not fresh and not seen and time.monotonic() - started > START_SECONDS:
                raise NotStarted(f"Flow shows no generation in progress and no result: {self._refusal()}")
            shown = visible(self.page.get_by_text(PAGE_ERROR))
            if shown is not None:
                # Lost, not Unavailable: nothing was made, so a person's retry clicks Generate again instead of
                # waiting on the old baseline (23 Dec: retries of 1793 and 1795 found other jobs' videos there).
                # Keep Flow's own words: a refusal is read and fixed by a person, a quota only waits.
                words = " ".join(shown.inner_text().split())[:300]
                if QUOTA.search(words):
                    raise Lost(f"Flow usage limit reached: {words}")
                raise Lost(f"Flow refused the generation: {words}")
            self.page.wait_for_timeout(2000)
        raise TimeoutError("Flow generation is still unfinished")

    def _only_generated_video(self, asset):
        """Older takes stored the video's signed /asb/ link, which Flow re-signs on each page load. Each take
        has its own project, so its video is the project's one generated video; None when that is unclear."""
        if "/asb/" not in asset:
            return None
        videos = [tile for tile in self.page.locator(TILE).all()
                  if tile.locator(f'button[aria-label="{GENERATED}"]').count() and tile.evaluate(
                      "t => !!t.querySelector('flow-video-tile, video') || /video|play_circle/.test(t.innerText)")]
        return videos[0] if len(videos) == 1 else None

    def _tile(self, asset):
        self.show_media()
        key = self._asset_key(asset)
        image = self.page.locator(f'img[data-media-id={json.dumps(key)}], img[src*={json.dumps(key)}], '
                                  f'video[src*={json.dumps(key)}]')
        tile = self.page.locator(TILE).filter(has=image).first
        try:
            tile.wait_for(state="visible", timeout=15000)
        except BrowserTimeout as error:
            tile = self._only_generated_video(asset)
            if tile is None:
                raise Unavailable("Flow result is not in the project") from error
        if not tile.locator(f'button[aria-label="{GENERATED}"]').count():   # hidden until hover: not by role
            raise Unavailable("Flow asset is an uploaded reference, not a generated result")
        return tile

    def media_link(self, asset):
        """The result's own page, /project/<p>/edit/<media id>: a permanent link. A tile's thumbnail link is
        re-signed on each load, so in a shared project it cannot find the video again later."""
        tile = self._tile(asset)
        tile.locator("img").first.click()
        self.page.wait_for_url("**/edit/**", timeout=30000)
        link = self.page.url.split("?", 1)[0]
        self.page.go_back(wait_until="domcontentloaded")
        return link

    def _download_from_page(self, link, target, upscaled):
        """Download from a result's own page: its "Download media" menu lists 720p Original size,
        1080p Upscaled (free) and 4K (credits)."""
        self.page.goto(english(link), wait_until="domcontentloaded")
        with TemporaryDirectory(dir=TRANSFER) as folder:
            session = self.browser.new_browser_cdp_session()
            session.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": folder})
            try:
                self._click(self.page.get_by_role("button", name="Download media"), "result download", timeout=30000)
                items = self.page.get_by_role("menuitem")
                item = (items.filter(has_text="1080p").filter(has_text="Upscaled") if upscaled
                        else items.filter(has_text="Original size")).first
                try:
                    item.wait_for(state="visible", timeout=15000)
                except BrowserTimeout as error:
                    raise Unavailable("Flow offers no such download for this result") from error
                if "credit" in item.inner_text().lower():
                    raise CostsCredits(f"Flow's download costs credits: {item.inner_text()!r}")
                item.click()
                self._saved(folder, target, 900 if upscaled else 180)
            finally:
                session.send("Browser.setDownloadBehavior", {"behavior": "default"})
                session.detach()

    @staticmethod
    def _saved(folder, target, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            files = [p for p in Path(folder).iterdir() if p.is_file() and not p.name.endswith((".crdownload", ".tmp"))]
            if len(files) == 1 and files[0].stat().st_size:
                shutil.copyfile(files[0], target)
                return
            time.sleep(0.5)
        raise TimeoutError("Flow download did not complete")

    def download(self, asset, target, resolution, upscaled=False):
        """Save a generated result with its tile's Download button. Flow's Download gives the
        generated size (2K here) in one click; it no longer offers an "original size" menu.
        upscaled: a video's free "1080p Upscaled" from the ⋮ → Download menu (Flow makes it on request,
        so it takes longer); CostsCredits when the plan charges for it."""
        if "/edit/" in asset:
            return self._download_from_page(asset, target, upscaled)
        tile = self._tile(asset)
        tile.hover(force=True)
        with TemporaryDirectory(dir=TRANSFER) as folder:
            session = self.browser.new_browser_cdp_session()
            session.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": folder})
            try:
                self.page.wait_for_timeout(800)
                if upscaled:
                    self._click(tile.get_by_role("button", name="More options", exact=True), "result menu")
                    self._click(self.page.get_by_role("menuitem").filter(has_text=re.compile("Download")),
                                "result download")
                    item = self.page.get_by_role("menuitem").filter(has_text="1080p").filter(has_text="Upscaled")
                    try:
                        item.first.wait_for(state="visible", timeout=15000)
                    except BrowserTimeout as error:
                        raise Unavailable("Flow offers no 1080p upscale for this result") from error
                    if "credit" in item.first.inner_text().lower():
                        raise CostsCredits(f"Flow's 1080p upscale costs credits: {item.first.inner_text()!r}")
                    item.first.click()
                elif visible(tile.get_by_role("button", name="Download", exact=True)) is not None:
                    self._click(tile.get_by_role("button", name="Download", exact=True), "result download")
                else:
                    # A tall, narrow tile (a full-body portrait) has no room for Download: it is in the ⋮ menu.
                    self._click(tile.get_by_role("button", name="More options", exact=True), "result menu")
                    # The item's text is "downloadDownload" (icon name, then label): match the capitalised label.
                    self._click(self.page.get_by_role("menuitem").filter(has_text=re.compile("Download")),
                                "result download")
                    self._click(self.page.get_by_role("menuitem").filter(has_text="Original size"),
                                "original-size download")
                end = time.monotonic() + (900 if upscaled else 180)
                while time.monotonic() < end:
                    files = [p for p in Path(folder).iterdir()
                             if p.is_file() and not p.name.endswith((".crdownload", ".tmp"))]
                    if len(files) == 1 and files[0].stat().st_size:
                        shutil.copyfile(files[0], target)
                        return
                    self.page.wait_for_timeout(500)
                raise TimeoutError("Flow download did not complete")
            finally:
                session.send("Browser.setDownloadBehavior", {"behavior": "default"})
                session.detach()
