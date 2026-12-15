#!/usr/bin/env python3
"""Fetch a story's chapters from a listing URL into per-chapter files.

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
    python fetch_story.py <listing_url> <slug> [--max N] [--delay SECONDS]
    python fetch_story.py <listing_url> <slug> --inspect   # show page structure
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# --- fix these if the text comes out wrong (run with --inspect to see) ---
CONFIG = {
    "chapter_link_selector": "a[href*='chuong-']",
    "content_selector": "#chapter-c, .chapter-c, div.chapter-content",
    # tried in order for the per-chapter title; book <h1> is the last resort
    "title_selector": "a.chapter-title, h2.chapter-title, .chapter-title, h2",
}

HEADERS = {"User-Agent": "Tellio/0.1 (local story fetcher)"}
ROOT = Path(__file__).resolve().parent.parent  # /mnt/ssd/tellio


def get(url, session):
    r = session.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or "utf-8"
    return r.text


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
    html = get(url, session)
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


def main():
    p = argparse.ArgumentParser()
    p.add_argument("url")
    p.add_argument("slug")
    p.add_argument("--max", type=int, default=0, help="stop after N chapters (0 = all on page)")
    p.add_argument("--delay", type=float, default=1.5, help="seconds between requests")
    p.add_argument("--inspect", action="store_true", help="show page structure and exit")
    args = p.parse_args()

    if not re.fullmatch(r"[a-z0-9-]+", args.slug):
        sys.exit("slug must be lowercase letters, numbers and hyphens, e.g. quan-khi")

    session = requests.Session()
    if args.inspect:
        inspect(args.url, session)
        return

    print(f"Listing: {args.url}")
    links = find_chapter_links(get(args.url, session), args.url)
    if not links:
        sys.exit("No chapter links found. Run with --inspect and fix "
                 "chapter_link_selector in CONFIG.")
    if args.max:
        links = links[: args.max]
    print(f"{len(links)} chapters to fetch, {args.delay}s apart.")

    story_dir = ROOT / "stories" / args.slug
    chapters_dir = story_dir / "chapters"
    chapters_dir.mkdir(parents=True, exist_ok=True)

    book = {"slug": args.slug, "title": "", "source": args.url, "chapters": []}
    for i, link in enumerate(links, 1):
        try:
            title, body = extract_content(get(link, session))
        except requests.HTTPError as e:
            print(f"  [{i}] HTTP error, stopping: {e}")
            break
        if not body:
            print(f"  [{i}] empty — fix content_selector (--inspect). Skipping.")
            continue
        ch_dir = chapters_dir / f"{i:04d}"
        ch_dir.mkdir(exist_ok=True)
        chapter_title = title or f"Chương {i}"
        (ch_dir / "raw.txt").write_text(f"{chapter_title}\n\n{body}\n", encoding="utf-8")
        book["chapters"].append({"n": i, "title": chapter_title, "url": link, "status": "fetched"})
        print(f"  [{i}/{len(links)}] {chapter_title[:60]}")
        time.sleep(args.delay)

    # book title = site <h1> on the listing page, if any
    listing_soup = BeautifulSoup(get(args.url, session), "html.parser")
    h1 = listing_soup.select_one("h1")
    book["title"] = h1.get_text(" ", strip=True) if h1 else args.slug
    (story_dir / "book.json").write_text(
        json.dumps(book, ensure_ascii=False, indent=2), encoding="utf-8")
    (story_dir / "source.txt").write_text(
        f"source_url: {args.url}\n"
        f"host: {urlparse(args.url).netloc}\n"
        f"fetched: {time.strftime('%Y-%m-%d %H:%M')}\n"
        f"note: confirm you hold audio rights before publishing narrated output.\n",
        encoding="utf-8",
    )
    print(f"\nSaved {len(book['chapters'])} chapter(s) under {chapters_dir}")
    print(f"Index: {story_dir / 'book.json'}")


if __name__ == "__main__":
    main()
