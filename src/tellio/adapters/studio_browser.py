"""Set a video's thumbnail, playlist and subtitles through YouTube Studio, in its own signed-in Chrome
(workflows/youtube/start-studio-browser.sh, DevTools on NAS loopback port 9226). Studio costs no API quota;
through the API these steps cost about 500 units an upload (captions.insert alone is 400). The video itself is
still uploaded through the API. Controls are found by their Vietnamese or English labels."""

import contextlib
import fcntl
import os
import re
import subprocess
import time

from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright

from tellio.adapters.config import ROOT
from tellio.adapters.flow_browser import available

URL = "http://127.0.0.1:9226"
CONTAINER = "tellio-youtube-chrome"
LOCK = ROOT / "secrets" / "youtube-transfer" / "studio.lock"
SIGN_IN = "sign the channel's account in at Tailscale port 8102 (workflows/youtube/start-studio-browser.sh)"


def label(*names):
    # Studio's text carries line breaks and spaces around the words.
    return re.compile(r"^\s*(?:" + "|".join(re.escape(n) for n in names) + r")\s*$")


THUMBNAIL = label("Hình thu nhỏ", "Thumbnail")
UPLOAD = label("Tải tệp lên", "Upload file")
EDIT_AS_TEXT = re.compile(r"Chỉnh sửa ở dạng văn bản|Edit as text")
TIMED = re.compile(r"Có thông tin thời gian|With timing")
CONTINUE = label("Tiếp tục", "Continue")
DONE = label("Xong", "Done", "Publish", "Xuất bản")
SAVED = re.compile(r"Đã lưu thay đổi|Changes saved")
NO_ACCESS = re.compile(r"không có quyền|don.t have permission|đã xảy ra lỗi|something went wrong", re.I)


class Unavailable(RuntimeError):
    pass


@contextlib.contextmanager
def connection(url=URL):
    LOCK.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)   # one Studio edit at a time; uploads are already one at a time
        if not available(url):
            # The Chrome container may have restarted; restore its loopback relay.
            subprocess.run(["docker", "exec", "-d", "--user", f"{os.getuid()}:{os.getgid()}", CONTAINER,
                            "python3", "/config/cdp-proxy.py"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            for _ in range(5):
                if available(url):
                    break
                time.sleep(1)
            else:
                raise Unavailable(f"YouTube Studio Chrome is not reachable: {SIGN_IN}")
        with sync_playwright() as playwright:
            page = playwright.chromium.connect_over_cdp(url, timeout=15000).contexts[0].new_page()
            try:
                page.set_viewport_size({"width": 1600, "height": 1000})
                page.set_default_timeout(30000)
                try:
                    yield Studio(page)
                except Exception:
                    failure(page)
                    raise
            finally:
                page.close()
    except BrowserTimeout as error:
        raise Unavailable(f"YouTube Studio did not show an expected control: {error.message.splitlines()[0]}") from error
    except Error as error:
        raise Unavailable("YouTube Studio's interface is unavailable or has changed") from error
    finally:
        os.close(lock)


def failure(page):
    """Keep what Studio showed when a step failed: logs/studio/<time>.png."""
    folder = ROOT / "logs" / "studio"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / time.strftime("%Y%m%d-%H%M%S.png", time.gmtime())))
    except Error:
        pass


class Studio:
    def __init__(self, page):
        self.page = page

    def shown(self, pattern):
        return self.page.get_by_text(pattern).filter(visible=True).first

    def open(self, video_id):
        """The video's edit page, or Unavailable when the signed-in account cannot edit it."""
        self.page.goto(f"https://studio.youtube.com/video/{video_id}/edit", wait_until="domcontentloaded",
                       timeout=60000)
        ready, refused = self.shown(THUMBNAIL), self.shown(NO_ACCESS)
        ready.or_(refused).wait_for(timeout=60000)
        if not ready.is_visible():
            raise Unavailable(f"The Studio browser's account cannot edit video {video_id}: {SIGN_IN}")

    def playlist_title(self, playlist_id):
        """A playlist's title, read from its page with the channel's sign-in (private playlists too)."""
        self.page.goto(f"https://www.youtube.com/playlist?list={playlist_id}", wait_until="domcontentloaded",
                       timeout=60000)
        meta = self.page.locator('meta[property="og:title"]').first
        meta.wait_for(state="attached", timeout=30000)
        title = (meta.get_attribute("content") or "").strip()
        if not title:
            raise Unavailable(f"Playlist {playlist_id} was not found: {SIGN_IN}")
        return title

    def details(self, video_id, thumbnail=None, playlist=None, remove_playlist=None):
        """Upload a thumbnail, tick a playlist and untick another (by their titles) on the edit page, then save."""
        if not thumbnail and not playlist and not remove_playlist:
            return
        page = self.page
        self.open(video_id)
        if thumbnail:
            # The uploader's file input is there with or without a custom thumbnail; its tile is not.
            page.locator("ytcp-thumbnail-uploader input#file-loader").set_input_files(str(thumbnail))
            page.wait_for_timeout(3000)
        if playlist or remove_playlist:
            trigger = page.locator("ytcp-video-metadata-playlists ytcp-dropdown-trigger").first
            trigger.scroll_into_view_if_needed()
            trigger.click()
            if remove_playlist:   # a video moving from the shared books playlist to its story's own
                box = page.get_by_role("checkbox", name=remove_playlist, exact=True).filter(visible=True).first
                box.wait_for(timeout=15000)
                if box.get_attribute("aria-checked") == "true":
                    box.click(timeout=5000)
                    if box.get_attribute("aria-checked") == "true":
                        raise Unavailable(f"Studio did not untick the playlist {remove_playlist!r}")
        if playlist:
            item = page.get_by_role("checkbox", name=playlist, exact=True).filter(visible=True).first
            item.wait_for(timeout=15000)
            if item.get_attribute("aria-checked") != "true":
                try:
                    item.click(timeout=5000)
                except Exception:   # 1586: the box was found but its click never landed; click its label, then force
                    dialog_label = page.locator("ytcp-checkbox-group, tp-yt-paper-dialog").get_by_text(playlist, exact=True)
                    try:
                        dialog_label.filter(visible=True).first.click(timeout=5000)
                    except Exception:
                        item.click(force=True, timeout=5000)
                if item.get_attribute("aria-checked") != "true":
                    raise Unavailable(f"Studio did not tick the playlist {playlist!r}")
        if playlist or remove_playlist:
            page.get_by_role("button", name=label("Xong", "Done")).filter(visible=True).first.click()
            page.wait_for_timeout(1000)
            if playlist and playlist not in trigger.inner_text():
                raise Unavailable(f"Studio did not take the playlist {playlist!r}")
        save = page.locator("#save").first
        if save.get_attribute("aria-disabled") == "true":
            return   # nothing changed: already so on YouTube
        save.click()
        self.shown(SAVED).wait_for(timeout=60000)

    def subtitles(self, video_id, srt):
        """Upload a timed .srt as the video's subtitles in its own language, replacing any draft, and publish."""
        page = self.page
        self.open(video_id)
        self.page.locator("#subtitles-editor-link").first.click()
        upload, editor = self.shown(UPLOAD), self.shown(EDIT_AS_TEXT)
        upload.or_(editor).wait_for(timeout=60000)
        if not upload.is_visible():
            # A track with a draft opens its editor: upload through its ⋮; the page behind has its own ⋮.
            page.locator("ytcp-icon-button[aria-label='Tùy chọn']:not(#overflow-menu-button), "
                         "ytcp-icon-button[aria-label='Options']:not(#overflow-menu-button)").filter(
                visible=True).first.click()
            upload.wait_for(timeout=15000)
        upload.click()
        timed = page.get_by_text(TIMED).filter(visible=True)
        timed.first.wait_for(timeout=15000)
        timed.first.click()
        with page.expect_file_chooser(timeout=15000) as chooser:
            page.get_by_role("button", name=CONTINUE).filter(visible=True).first.click()
        chooser.value.set_files(str(srt))
        editor.wait_for(timeout=60000)
        page.wait_for_timeout(3000)
        done = page.get_by_role("button", name=DONE).filter(visible=True).first
        done.click()
        editor.wait_for(state="hidden", timeout=60000)
