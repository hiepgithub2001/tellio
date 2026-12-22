#!/usr/bin/env python3
"""Tests for the cleaner and splitter. Run: python tests/test_text.py"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tellio.shared.clean import clean_text  # noqa: E402
from tellio.shared.subtitles import make_srt, pieces, stamp, shift_srt  # noqa: E402
from tellio.shared.video import clock  # noqa: E402
from tellio.shared.split import make_blocks  # noqa: E402
from tellio.kinds.fetch_truyenfull.truyenfull import continuous_chapter_title, group_chapter_links  # noqa: E402
from tellio.kinds.ytb_clip_upload.metadata import (  # noqa: E402
    group_metadata, has_books_and_dedicated_target, metadata, pending_playlists,
)
from tellio.kinds.fetch_youtube.playlist import book_title, chapter_titles  # noqa: E402
from tellio.kinds.fetch_youtube.video import slugify  # noqa: E402
from tellio.kinds.fetch_youtube.video import find_chapters, paragraphs, subtitle_text, without_loops  # noqa: E402

PAUSES = {"after_title": 1.5, "between_paragraphs": 0.7, "dialogue_edge": 0.5,
          "between_dialogue": 0.4, "scene_break": 1.5, "end_of_chapter": 2.0,
          "jitter": 0.1, "merge_under_words": 4}


def test_clean():
    raw = "Quan Khí​\n\nAnh  ấy   đến.\n- Chào anh.\n– Vâng.\n***\nSáng hôm sau, v.v. https://x.vn/a\n---\n"
    out = clean_text(raw, {"v.v.": "vân vân"})
    assert out == "Quan Khí\nAnh ấy đến.\n— Chào anh.\n— Vâng.\n***\nSáng hôm sau, vân vân\n", out


def test_site_watermark_removed():
    raw = ("Chương 1\nTrời mưa to. Bạn đang đọc truyện tại\nTruyện FULL\n"
           "- Uống đi! Bạn đang đọc truyện được copy tại\nT.r.u.y.e.n.y.y\nHết.\n")
    assert clean_text(raw, {}) == "Chương 1\nTrời mưa to.\n— Uống đi!\nHết.\n"


def test_title_never_dialogue():
    assert not clean_text("- Chương 1\nText.", {}).startswith("— ")
    assert clean_text("Chương 1\n- Hi.", {}) == "Chương 1\n— Hi.\n"


def test_abbreviation_whole_word_only():
    assert clean_text("T\nCA đến, CAN không.", {"CA": "công an"}) == "T\ncông an đến, CAN không.\n"


def test_pdf_footnotes_keep_main_reading():
    main = "Lời mở đầu\nDòng tweet[^1] duy nhất bà đăng.\n"
    raw = main + "\n<!-- footnotes -->\n[^1]: Giải thích của biên tập viên.\n"
    assert clean_text(raw, {}) == "Lời mở đầu\nDòng tweet duy nhất bà đăng.\n"
    assert clean_text(main, {}) == main


def test_split_pauses():
    blocks = make_blocks("Chương 1\nĐoạn một dài đủ chữ.\n— Chào anh nhé bạn.\n— Vâng, chào em nhé.\n"
                         "Đoạn hai dài đủ chữ.\n***\nCảnh mới bắt đầu ở đây.\n", PAUSES)
    got = [(b["type"], b["pause_after"]) for b in blocks]
    assert got == [("title", 1.5), ("paragraph", 0.5), ("dialogue", 0.4), ("dialogue", 0.5),
                   ("paragraph", 1.5), ("paragraph", 2.0)], got
    assert blocks[-1].get("scene_break") is True
    assert [b["id"] for b in blocks] == [1, 2, 3, 4, 5, 6]


def test_short_paragraph_merges():
    blocks = make_blocks("T\nĐoạn văn dài đủ nhiều chữ.\nỒ.\n", PAUSES)
    assert blocks[1]["text"] == "Đoạn văn dài đủ nhiều chữ. Ồ." and len(blocks) == 2


def test_srt():
    assert stamp(3725.5) == "01:02:05,500"
    long = "Câu một rất ngắn. " + "chữ " * 40
    assert all(len(p) <= 84 for p in pieces(long))
    srt = make_srt([{"type": "dialogue", "text": "Chào. Bạn khỏe không?", "start": 0, "end": 2}])
    assert "— Chào." in srt and "00:00:02,000" in srt


def test_youtube_metadata():
    cfg = {"title": "{book} - {chapter_title}", "description": "{chapter_title} #{book_tag}",
           "tags": [], "category": "24"}
    meta = metadata({"title": "Quan Khí"}, {"n": 1, "title": "Chương 1: <Gạch>"}, cfg, "private")
    assert meta["snippet"]["title"] == "Quan Khí - Chương 1: Gạch", meta
    assert meta["snippet"]["description"] == "Chương 1: <Gạch> #QuanKhí"
    assert meta["status"]["containsSyntheticMedia"] is True
    long = metadata({"title": "B" * 90}, {"n": 2, "title": "C" * 90}, cfg, "unlisted")
    assert len(long["snippet"]["title"]) == 100


def test_group_upload():
    srt = "1\n00:00:01,000 --> 00:00:02,500\nA\n\n2\n00:00:03,000 --> 00:00:04,000\nB\n"
    assert shift_srt(srt, 600.25, 7) == ["7\n00:10:01,250 --> 00:10:02,750\nA", "8\n00:10:03,250 --> 00:10:04,250\nB"]
    assert clock(65) == "01:05" and clock(3725) == "1:02:05"
    cfg = {"title": "", "description": "", "tags": [], "category": "24",
           "group_title": "{book} - Chương {first}-{last}", "group_description": "{chapters}"}
    chs = [{"n": 4, "title": "Chương 4: A"}, {"n": 5}]
    meta = group_metadata({"title": "Quan Khí"}, chs, [0, 523.4], cfg, "public")
    assert meta["snippet"]["title"] == "Quan Khí - Chương 4-5"
    assert meta["snippet"]["description"] == "00:00 Chương 4: A\n08:43 Chương 5"


def test_books_playlist_is_a_fallback():
    fallback = {"books_playlist_id": "books"}
    dedicated = {**fallback, "playlist_id": "story"}
    assert pending_playlists([{}], fallback) == ["books"]
    assert pending_playlists([{}], dedicated) == ["story"]
    assert pending_playlists([{"youtube_playlist_ids": ["manual"]}], fallback) == []
    assert pending_playlists([{"youtube_playlist_ids": ["story"]}], dedicated) == []
    assert has_books_and_dedicated_target([{"youtube_playlist_ids": ["books", "story"]}], dedicated)
    assert not has_books_and_dedicated_target([{"youtube_playlist_ids": ["books"]}], fallback)


def test_truyenfull_chapters_across_volumes():
    base = "https://example.test/story/"
    plain = [base + suffix for suffix in ("chuong-1/", "chuong-2-1/", "chuong-2-2/")]
    assert group_chapter_links(plain) == {1: plain[:1], 2: plain[1:]}
    volumes = [base + suffix for suffix in (
        "chuong-1/", "quyen-1-chuong-1-1/", "quyen-1-chuong-1-2/",
        "quyen-1-chuong-2-3/", "quyen-2-chuong-1/",
    )]
    assert group_chapter_links(volumes) == {
        1: volumes[:1], 2: volumes[1:3], 3: volumes[3:4], 4: volumes[4:],
    }

    mixed = [base + suffix for suffix in (
        "chuong-299/", "chuong-301/", "chuong-302/", "chuong-303/", "chuong-304/",
        "quyen-8-chuong-1/", "quyen-8-chuong-2/", "quyen-9-chuong-1/",
    )]
    assert group_chapter_links(mixed, continuous_volume_numbering=True) == {
        number: [url] for number, url in zip((299, 301, 302, 303, 304, 305, 306, 307), mixed)
    }
    assert continuous_chapter_title("Quyển 8 - Chương 1: Tên", 305) == "Chương 305: Tên"
    assert continuous_chapter_title("Chương 304: Tên", 304) == "Chương 304: Tên"


def test_group_short_divider_label():
    cfg = {"title": "{book} - {chapter_title}", "description": "", "tags": [], "category": "24",
           "group_title": "{book}", "group_description": "{chapters}"}
    chapters = [
        {"n": 1, "title": "Lời mở đầu"},
        {"n": 2, "title": "Phần 1"},
        {"n": 3, "title": "Chương một"},
        {"n": 4, "title": "Chương hai"},
    ]
    metadata = group_metadata({"title": "Deep Work"}, chapters, [0, 75, 78, 150], cfg, "unlisted")
    assert metadata["snippet"]["description"].splitlines() == [
        "00:00 Lời mở đầu", "01:15 Phần 1 – Chương một", "02:30 Chương hai",
    ]


def test_channel_plugs_dropped():
    from tellio.kinds.fetch_youtube.video import paragraphs
    text = ("Anh đi viết đơn đi. Hết chương 279. Chuyện được đọc trên kênh youtube Galaxy Audio và website "
            "truyệnaudio.store. Ghé thăm website truyệnaudio.store để nghe nhiều chuyện hơn nhé. Cái vẻ văn nhân nặng quá.")
    out = " ".join(paragraphs(text, 45))
    assert "Galaxy" not in out and "website" not in out, out
    assert "Hết chương 279." in out and "Cái vẻ văn nhân nặng quá." in out, out


def test_subtitles_to_chapters():
    import tempfile
    vtt = ("WEBVTT\nKind: captions\n\n00:00:00.120 --> 00:00:07.560 align:start position:19%\n"
           "Xin chào. Hãy đăng ký kênh nhé. Bài hốc 1, Không ai điên.\nMọi người khác nhau.\n\n"
           "00:00:07.560 --> 00:00:09.000\nMọi người khác nhau.\nĐọc trong bài học 3 sau. Bài học hai: May mắn.\n"
           "Có S&amp;P 500.\n")
    with tempfile.NamedTemporaryFile("w", suffix=".vtt", delete=False, encoding="utf-8") as f:
        f.write(vtt)
    text = subtitle_text(f.name)
    assert text.count("Mọi người khác nhau.") == 1 and "S&P" in text, text
    chs = find_chapters(text)
    assert [t for t, _ in chs] == ["Mở đầu", "Bài học 1: Không ai điên", "Bài học 2: May mắn"], chs
    assert paragraphs(chs[0][1], 45) == ["Xin chào."]  # the channel's own talk is dropped
    assert chs[1][1].startswith("Mọi người") and "bài học 3" in chs[1][1]


def test_looped_upload_kept_once():
    book = " ".join(f"Câu số {i} của sách." for i in range(300))
    looped = book[:2000] + " " + book + " " + book  # cut short, then played in full twice
    assert without_loops(looped) == book
    assert without_loops(book) == book
    last = {}
    assert [t for t, _ in find_chapters("Chương 1. A b c d e f g h i j k l m n o.", last)] == ["Chương 1"]
    assert [t for t, _ in find_chapters("Chương 2. Tên. Nội dung.", last)][0] == "Chương 2: Tên"  # numbering carries on


def test_playlist_titles():
    book = book_title("Hầu Vệ Đông Quan Trường Bút Ký - Tiểu Kiều Lão Thụ - Truyện Audio")
    assert book == "Hầu Vệ Đông Quan Trường Bút Ký" and slugify(book) == "hau-ve-dong-quan-truong-but-ky"
    titles = [f"{book} Tập {i}: Chương {i} Tới {i + 1} - Quan Trường" for i in (1, 2)]
    assert chapter_titles(titles, book) == ["Tập 1: Chương 1 Tới 2", "Tập 2: Chương 2 Tới 3"]
    dw = ["[Audio Book] Deep Work - Làm ra làm chơi ra chơi |  Phần 2 | Sách Nói Hay | Cal Newport",
          "[Audio Book] Deep Work - Làm ra làm chơi ra chơi |  Phần Mở Đầu | Sách Nói Hay | Cal Newport"]
    assert chapter_titles(dw, "Deep Work") == ["Phần 2", "Phần Mở Đầu"]


if __name__ == "__main__":
    tests = [f for name, f in sorted(globals().items()) if name.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print(f"{len(tests)} tests passed")
