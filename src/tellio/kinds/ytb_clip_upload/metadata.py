"""Video titles, chapter markers and target playlists."""

from tellio.shared.upload import (  # noqa: F401  (its callers import them from here)
    has_books_and_dedicated_target, pending_playlists, youtube_config)
from tellio.shared.video import clock

MIN_CHAPTER_SECONDS = 10


def metadata(book, ch, cfg, privacy):
    fields = {"book": book["title"], "chapter_title": ch.get("title") or f"Chương {ch['n']}",
              "n": ch["n"], "book_tag": book["title"].replace(" ", "")}
    title = cfg["title"].format(**fields).replace("<", "").replace(">", "")  # YouTube refuses < >
    return {
        "snippet": {"title": title[:100], "description": cfg["description"].format(**fields)[:5000],
                    "tags": cfg["tags"], "categoryId": cfg["category"],
                    "defaultLanguage": "vi", "defaultAudioLanguage": "vi"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": True},
    }


def group_metadata(book, chs, starts, cfg, privacy):
    """One video for several chapters: 'time title' lines become YouTube chapter markers."""
    markers = []
    for ch, start in zip(chs, starts):
        title = ch.get("title") or f"Chương {ch['n']}"
        if markers and int(start) - int(markers[-1][0]) < MIN_CHAPTER_SECONDS:
            # Keep short part dividers in the video and label the following chapter with them.
            previous_start, previous_title = markers[-1]
            markers[-1] = (previous_start, f"{previous_title} – {title}")
        else:
            markers.append((start, title))
    lines = "\n".join(f"{clock(start)} {title}" for start, title in markers)
    fields = {"book": book["title"], "first": chs[0]["n"], "last": chs[-1]["n"],
              "book_tag": book["title"].replace(" ", ""), "chapters": lines}
    meta = metadata(book, chs[0], cfg, privacy)
    chapter_range = f"{fields['first']}-{fields['last']}"
    group_title = cfg.get("group_titles", {}).get(chapter_range, cfg["group_title"])
    meta["snippet"]["title"] = group_title.format(**fields).replace("<", "").replace(">", "")[:100]
    meta["snippet"]["description"] = cfg["group_description"].format(**fields)[:5000]
    return meta


def clip_complete(chapters, cfg):
    """The ytb_clip_upload job's part: the video exists. Its playlists, thumbnail and subtitles are the
    ytb_metadata_upload job's, through YouTube Studio (no API quota)."""
    return all(c.get("youtube_id") for c in chapters)


def metadata_complete(chapters, cfg):
    """The video has its subtitles, thumbnail and every playlist it belongs in."""
    return (all(c.get("youtube_id") and c.get("youtube_captions") and c.get("youtube_thumbnail")
                for c in chapters)
            and not pending_playlists(chapters, cfg)
            and not has_books_and_dedicated_target(chapters, cfg))
