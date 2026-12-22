#!/usr/bin/env python3
"""truyen_full_live_fetcher: a story's chapters from truyenfull.live (listing URL) into per-chapter files.

Layout written:
    stories/<slug>/
        source.txt
        book.json
        chapters/0001/raw.txt
        chapters/0002/raw.txt

Intended for pulling text from a site you operate, for local Tellio testing.
Owning the server is not the same as owning audio rights to the work: get the
author's or translator's permission before you publish narrated audio.

Usage:
    tellio fetch-truyenfull <listing_url> <slug> [--all] [--max N] [--delay SECONDS]
    (--all follows every page of the chapter list; saved chapters are skipped, so a rerun resumes)
    tellio fetch-truyenfull <listing_url> <slug> --inspect   # show page structure
"""

import argparse
import json
import re
import sys
import threading
import time
from collections import deque
from itertools import islice
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from tellio.adapters import web
from tellio.adapters.config import ROOT

# --- fix these if the text comes out wrong (run with --inspect to see) ---
CONFIG = {
    "chapter_link_selector": "a[href*='chuong-']",
    "content_selector": "#chapter-c, .chapter-c, div.chapter-content",
    # tried in order for the per-chapter title; book <h1> is the last resort
    "title_selector": "a.chapter-title, h2.chapter-title, .chapter-title, h2",
}


def clean_block(node):
    for bad in node.select("script, style, .ads, .ad, ins, iframe"):
        bad.decompose()
    lines = [ln.strip() for ln in node.get_text("\n").splitlines()]
    return "\n".join(ln for ln in lines if ln)


def find_chapter_links(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    seen, links = set(), []
    for a in soup.select(CONFIG["chapter_link_selector"]):
        href = a.get("href")
        if href:
            full = urljoin(base_url, href)
            if full not in seen:
                seen.add(full)
                links.append(full)
    return links


def extract_content(html):
    soup = BeautifulSoup(html, "html.parser")
    node = soup.select_one(CONFIG["content_selector"])
    title_el = soup.select_one(CONFIG["title_selector"])
    title = title_el.get_text(" ", strip=True) if title_el else ""
    body = clean_block(node) if node else ""
    return title, body


def inspect(url, session):
    html = web.page(url, session)
    soup = BeautifulSoup(html, "html.parser")
    print(f"Title guesses: {[h.get_text(' ', strip=True)[:60] for h in soup.select('h1, h2')][:5]}")
    print(f"Chapter links found: {len(find_chapter_links(html, url))}")
    print("Largest text blocks (id / class -> length):")
    blocks = []
    for div in soup.find_all(["div", "article"]):
        t = div.get_text(strip=True)
        if len(t) > 200:
            ident = div.get("id") or ".".join(div.get("class", [])) or "?"
            blocks.append((len(t), ident))
    for length, ident in sorted(blocks, reverse=True)[:8]:
        print(f"  {length:>7}  {ident}")


CHAPTER_NUMBER = re.compile(r"chuong-(\d+)")
VOLUME_CHAPTER = re.compile(r"quyen-(\d+)-chuong-(\d+)")
VOLUME_TITLE = re.compile(r"^Quyển\s+\d+\s*[-–—]\s*Chương\s+\d+\b")
GARBLED = re.compile("∆∞|·∫|·ªù|ƒë")  # Vietnamese UTF-8 shown as Mac Roman


def repair(text):
    """Undo Vietnamese UTF-8 that was decoded as Mac Roman ("Ch∆∞∆°ng" -> "Chương").
    The site's variant writes byte A0 as "Ý" instead of "†"."""
    try:
        return unicodedata.normalize("NFC", text.replace("Ý", "†").encode("mac_roman").decode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def total_pages(html):
    soup = BeautifulSoup(html, "html.parser")
    field = soup.select_one("input#total-page")
    if field and field.get("value", "").isdigit():
        return int(field["value"])
    numbers = [int(m) for a in soup.select(".pagination a")
               for m in re.findall(r"trang-(\d+)", a.get("href", ""))]
    return max(numbers, default=1)


def all_chapter_links(url, session, delay, all_pages):
    first = web.page(url, session, tries=3)
    links = find_chapter_links(first, url)
    pages = total_pages(first) if all_pages else 1
    base = url if url.endswith("/") else url + "/"
    for page in range(2, pages + 1):
        time.sleep(delay)
        links += find_chapter_links(web.page(f"{base}trang-{page}/", session, tries=3), url)
        print(f"  chapter list page {page}/{pages}: {len(links)} links")
    seen, unique = set(), []
    for link in links:
        if link not in seen:
            seen.add(link)
            unique.append(link)
    return first, unique


def chapter_number(link, fallback):
    m = CHAPTER_NUMBER.search(link)
    return int(m.group(1)) if m else fallback


def group_chapter_links(links, continuous_volume_numbering=False):
    """Keep multipart chapters together and number volume-based stories in reading order."""
    if not any(VOLUME_CHAPTER.search(urlparse(link).path) for link in links):
        parts = {}
        for i, link in enumerate(links, 1):
            parts.setdefault(chapter_number(link, i), []).append(link)
        return parts

    groups = {}
    for link in links:
        path = urlparse(link).path
        volume = VOLUME_CHAPTER.search(path)
        chapter = CHAPTER_NUMBER.search(path)
        # A new volume can begin at chapter 1 again. Plain chapters before or
        # between volumes and unnumbered entries also retain their listing order.
        if volume:
            key = (int(volume.group(1)), int(volume.group(2)))
        elif chapter:
            key = (None, int(chapter.group(1)))
        else:
            key = link
        groups.setdefault(key, []).append(link)
    if not continuous_volume_numbering:
        return dict(enumerate(groups.values(), 1))

    # Respect printed chapter numbers before the first volume, including gaps.
    parts = {}
    next_number = 1
    volume_started = False
    for key, urls in groups.items():
        if isinstance(key, tuple):
            if key[0] is not None:
                volume_started = True
            elif not volume_started:
                next_number = max(next_number, key[1])
        parts[next_number] = urls
        next_number += 1
    return parts


def continuous_chapter_title(title, number):
    return VOLUME_TITLE.sub(f"Chương {number}", title, count=1)


def in_order(pool, work, items, ahead):
    """work(item) for each item, `ahead` at a time, results in the items' order. The next item starts only
    after a result is taken, so a caller that stops leaves at most `ahead - 1` more running."""
    items, running = iter(items), deque()
    running.extend(pool.submit(work, item) for item in islice(items, ahead))
    while running:
        yield running.popleft().result()
        running.extend(pool.submit(work, item) for item in islice(items, 1))


def save_book(story_dir, book):
    book["chapters"].sort(key=lambda c: c["n"])
    tmp = story_dir / "book.json.tmp"
    tmp.write_text(json.dumps(book, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(story_dir / "book.json")


def save_cover(listing_html, listing_url, story_dir, session):
    """Save the site's cover (og:image) once as cover-source.jpg; tellio package builds
    the story's one thumbnail, cover.jpg, from it."""
    if any(story_dir.glob("cover-source.*")):
        return
    tag = BeautifulSoup(listing_html, "html.parser").find("meta", property="og:image")
    if not tag or not tag.get("content"):
        print("No cover image on the listing page; the thumbnail will use the title only.")
        return
    try:
        from PIL import Image
        data = web.file(urljoin(listing_url, tag["content"]), session,
                        referer=listing_url)  # the image host checks the referer
        import io
        Image.open(io.BytesIO(data)).convert("RGB").save(story_dir / "cover-source.jpg", quality=95)
        print(f"Cover saved: {story_dir / 'cover-source.jpg'}")
    except Exception as e:  # a missing cover never stops the fetch
        print(f"Cover not saved ({e}); the thumbnail will use the title only.")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("url")
    p.add_argument("slug")
    p.add_argument("--all", action="store_true", help="follow every page of the chapter list")
    p.add_argument("--max", type=int, default=0, help="stop after N chapters (0 = no limit)")
    p.add_argument("--delay", type=float, default=1.5, help="seconds between requests")
    p.add_argument("--workers", type=int, default=1, help="chapters downloaded at the same time")
    p.add_argument("--refetch", action="store_true", help="fetch chapters again even if saved")
    p.add_argument("--inspect", action="store_true", help="show page structure and exit")
    args = p.parse_args()

    if not re.fullmatch(r"[a-z0-9-]+", args.slug):
        sys.exit("slug must be lowercase letters, numbers and hyphens, e.g. quan-khi")

    session = web.session()
    if args.inspect:
        inspect(args.url, session)
        return

    print(f"Listing: {args.url}")
    listing_html, links = all_chapter_links(args.url, session, args.delay, args.all)
    if not links:
        sys.exit("No chapter links found. Run with --inspect and fix "
                 "chapter_link_selector in CONFIG.")
    if args.max:
        links = links[: args.max]

    story_dir = ROOT / "stories" / args.slug
    chapters_dir = story_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    book_path = story_dir / "book.json"
    book = (json.loads(book_path.read_text(encoding="utf-8")) if book_path.exists()
            else {"slug": args.slug, "title": "", "source": args.url, "chapters": []})
    h1 = BeautifulSoup(listing_html, "html.parser").select_one("h1")
    book["title"] = re.sub("[\u200b-\u200f\ufeff]", "", h1.get_text(" ", strip=True)) if h1 else args.slug
    known = {c["n"]: c for c in book["chapters"]}
    save_cover(listing_html, args.url, story_dir, session)

    # a long chapter can be split into parts on the site (chuong-87-1, chuong-87-2, …):
    # the parts are joined into one chapter folder
    continuous_numbering = book.get("continuous_volume_numbering", False)
    parts = group_chapter_links(links, continuous_numbering)
    if args.all and not args.max:
        book["source_chapter_count"] = len(parts)
        book["source_chapter_pages"] = len(links)
        save_book(story_dir, book)
    todo = [(n, urls) for n, urls in parts.items()
            if args.refetch or n not in known or not (chapters_dir / f"{n:04d}" / "raw.txt").exists()]
    print(f"{len(parts)} chapters listed ({len(links)} pages), {len(parts) - len(todo)} already saved, "
          f"{len(todo)} to fetch, {args.delay}s apart, {args.workers} at a time.")

    local = threading.local()

    def download(item):
        """One chapter's title and text (its parts joined), or the web.Error. Each worker keeps its own
        connection and waits `delay` after each page, so N workers make about N requests per delay."""
        n, urls = item
        local.session = getattr(local, "session", None) or web.session()
        try:
            title, bodies = "", []
            for u in urls:
                t, b = extract_content(web.page(u, local.session, tries=3))
                if GARBLED.search(t + b):  # stored garbled on the site: undo it
                    t, b = repair(t), repair(b)
                    if GARBLED.search(t + b):
                        print(f"  [{n}] text looks garbled (wrong character set), check raw.txt")
                title = title or t
                bodies.append(b)
                time.sleep(args.delay)
            body = "\n".join(b for b in bodies if b)
            if len(urls) > 1:  # "Chương 87-1: Tên (1)" -> "Chương 87: Tên"
                title = re.sub(r"\s*\(1\)\s*$", "", re.sub(r"^(Chương \d+)-1\b", r"\1", title))
            return title, body
        except web.Error as e:
            return e

    failures = 0
    pool = ThreadPoolExecutor(max(1, args.workers))
    for k, ((n, urls), result) in enumerate(zip(todo, in_order(pool, download, todo, max(1, args.workers))), 1):
        if isinstance(result, web.Error):
            failures += 1
            print(f"  [{n}] failed after retries: {result}")
            if failures >= 5:
                print("  5 failures in a row, stopping. Run again to resume.")
                pool.shutdown(cancel_futures=True)
                break
            continue
        failures = 0
        title, body = result
        link = urls[0]
        if not body:
            print(f"  [{n}] empty page, skipped (check content_selector with --inspect)")
            continue
        ch_dir = chapters_dir / f"{n:04d}"
        ch_dir.mkdir(exist_ok=True)
        chapter_title = title or f"Chương {n}"
        if continuous_numbering:
            chapter_title = continuous_chapter_title(chapter_title, n)
        raw_path = ch_dir / "raw.txt"
        tmp = raw_path.with_suffix(".txt.tmp")
        tmp.write_text(f"{chapter_title}\n\n{body}\n", encoding="utf-8")
        tmp.replace(raw_path)
        entry = known.setdefault(n, {"n": n})
        entry.update({"title": chapter_title, "url": link, **({"parts": urls} if len(urls) > 1 else {})})
        if continuous_numbering and title and title != chapter_title:
            entry["source_title"] = title
        if args.refetch or "status" not in entry:
            entry["status"] = "fetched"
        if n not in {c["n"] for c in book["chapters"]}:
            book["chapters"].append(entry)
        if k % 20 == 0 or k == len(todo):
            save_book(story_dir, book)
            print(f"  [{k}/{len(todo)}] chương {n}: {chapter_title[:50]}")
    pool.shutdown()

    save_book(story_dir, book)
    (story_dir / "source.txt").write_text(
        f"source_url: {args.url}\n"
        f"host: {urlparse(args.url).netloc}\n"
        f"fetched: {time.strftime('%Y-%m-%d %H:%M')}\n"
        f"note: confirm you hold audio rights before publishing narrated output.\n",
        encoding="utf-8",
    )
    print(f"\nbook.json now lists {len(book['chapters'])} chapter(s) under {chapters_dir}")
    missing = [n for n in parts if n not in known or not (chapters_dir / f"{n:04d}" / "raw.txt").is_file()]
    if missing:
        print(f"{len(missing)} listed chapter(s) still missing: {missing[:20]}. Run again to resume.")
        sys.exit(1)


if __name__ == "__main__":
    main()
