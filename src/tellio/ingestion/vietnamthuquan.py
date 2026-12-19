#!/usr/bin/env python3
"""vietnamthuquan_fetcher: a book from vietnamthuquan.eu -> a Tellio story, ready for run.py.

Takes the book's page or any of its chapter pages. Lists the chapters through the site's
own table-of-contents API, saves each one as chapters/NNNN/raw.txt (one paragraph per <p>),
the cover as cover-source.jpg, then runs clean and split. A rerun skips saved chapters.

The home ISP blocks the site, so requests go through the WARP proxy on the NAS
(tmux `warp`, 127.0.0.1:40000). --proxy "" fetches directly.

Some chapters stop mid-sentence on the site itself; they are listed at the end and get
"cut": true in book.json.

Usage:
  python src/vietnamthuquan_fetcher.py https://vietnamthuquan.eu/TacPham/hau-ve-dong-quan-truong-but-ky-33761/ [--slug x] [--max N]
"""

import argparse
import re
import time

import requests
from bs4 import BeautifulSoup

from tellio.text import clean
from tellio.text import split
from tellio.core.storage import load_json, save_json, story_dir
from tellio.ingestion.youtube_video import slugify

SITE = "https://vietnamthuquan.eu"
HEADERS = {"User-Agent": "Mozilla/5.0 (Tellio local story fetcher)"}
ENDS_SENTENCE = re.compile(r"[.!?…:\"”’)»*]\s*$")


def get(session, url, tries=3):
    for i in range(tries):
        try:
            r = session.get(url, headers=HEADERS, timeout=40)
            r.raise_for_status()
            return r
        except requests.RequestException:
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def chapter_list(session, book_id):
    """[(n, title)] from the table-of-contents API, 100 per page."""
    chapters, page = [], 1
    while True:
        res = get(session, f"{SITE}/api/tacpham/get-mucluc?tuaId={book_id}&page={page}&pageSize=100").json()
        got = [(c["chuongId"], c["title"].strip()) for c in res.get("chapters") or []]
        chapters += got
        if len(got) < 100:
            return chapters
        page += 1


def chapter_text(html):
    box = BeautifulSoup(html, "html.parser").select_one("#vntqTextContent")
    if not box:
        return ""
    paras = (p.get_text(" ", strip=True) for p in box.find_all("p")) if box.find("p") else box.get_text("\n").splitlines()
    return "\n".join(t for t in (re.sub(r"\s+", " ", x).strip() for x in paras) if t)


def save_cover(session, soup, folder):
    if (folder / "cover-source.jpg").exists():
        return
    img = soup.select_one("img[src*='hinhbiasach']")
    if img:
        (folder / "cover-source.jpg").write_bytes(get(session, SITE + img["src"]).content)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("url", help="the book's page or one of its chapters")
    p.add_argument("--slug", help="folder under stories/ (default: from the book title)")
    p.add_argument("--max", type=int, default=0, help="only the first N chapters")
    p.add_argument("--delay", type=float, default=1.5, help="seconds between pages")
    p.add_argument("--proxy", default="socks5h://127.0.0.1:40000", help='"" to fetch directly')
    args = p.parse_args()

    m = re.search(r"/TacPham/([a-z0-9-]+-(\d+))", args.url)
    if not m:
        raise SystemExit("expected a link like https://vietnamthuquan.eu/TacPham/<name>-<id>/...")
    book_url, book_id = f"{SITE}/TacPham/{m.group(1)}/", m.group(2)
    session = requests.Session()
    if args.proxy:
        session.proxies = {"http": args.proxy, "https": args.proxy}

    soup = BeautifulSoup(get(session, book_url).text, "html.parser")
    title = soup.select_one("h1, h2").get_text(" ", strip=True)
    slug = args.slug or slugify(title)
    folder = story_dir(slug)
    (folder / "chapters").mkdir(parents=True, exist_ok=True)
    save_cover(session, soup, folder)
    listed = chapter_list(session, book_id)[: args.max or None]
    book = load_json(folder / "book.json", {"slug": slug, "title": title, "source": book_url, "chapters": []})
    known = {c["n"]: c for c in book["chapters"]}
    todo = [(n, t) for n, t in listed if not (folder / "chapters" / f"{n:04d}" / "raw.txt").exists()]
    print(f"{title}  ->  stories/{slug}/  ({len(listed)} chapters, {len(todo)} to fetch)")

    for k, (n, ch_title) in enumerate(todo, 1):
        url = f"{book_url}chuong-{n}"
        body = chapter_text(get(session, url).text)
        if not body:
            print(f"  [{n:04d}] empty page, skipped")
            continue
        d = folder / "chapters" / f"{n:04d}"
        d.mkdir(exist_ok=True)
        (d / "raw.txt").write_text(f"{ch_title}\n\n{body}\n", encoding="utf-8")
        known[n] = {**known.get(n, {}), "n": n, "title": ch_title, "url": url, "status": "fetched",
                    "cut": not ENDS_SENTENCE.search(body)}
        if k % 20 == 0 or k == len(todo):
            book["chapters"] = sorted(known.values(), key=lambda c: c["n"])
            save_json(folder / "book.json", book)
            print(f"  [{k}/{len(todo)}] {ch_title}")
        time.sleep(args.delay)

    book["chapters"] = sorted(known.values(), key=lambda c: c["n"])
    save_json(folder / "book.json", book)
    (folder / "source.txt").write_text(f"source_url: {book_url}\nfetched: {time.strftime('%Y-%m-%d %H:%M')}\n"
                                       "note: confirm you hold audio rights before publishing narrated output.\n",
                                       encoding="utf-8")
    numbers = [c["n"] for c in book["chapters"]]
    clean.run(slug, numbers)
    split.run(slug, numbers)
    cut = [c["n"] for c in book["chapters"] if c.get("cut")]
    if cut:
        print(f"{len(cut)} chapter(s) stop mid-sentence on the site: {cut}")
    print(f"next: python src/run.py {slug} --chapters {numbers[0]}-{numbers[-1]} --video-only   (on the GPU PC)")


if __name__ == "__main__":
    main()
