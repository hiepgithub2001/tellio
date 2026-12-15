#!/usr/bin/env python3
"""Tests for the cleaner and splitter. Run: python tests/test_text.py"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from clean import clean_text  # noqa: E402
from package import make_srt, pieces, stamp  # noqa: E402
from split import make_blocks  # noqa: E402

PAUSES = {"after_title": 1.5, "between_paragraphs": 0.7, "dialogue_edge": 0.5,
          "between_dialogue": 0.4, "scene_break": 1.5, "end_of_chapter": 2.0,
          "jitter": 0.1, "merge_under_words": 4}


def test_clean():
    raw = "Quan Khí​\n\nAnh  ấy   đến.\n- Chào anh.\n– Vâng.\n***\nSáng hôm sau, v.v. https://x.vn/a\n---\n"
    out = clean_text(raw, {"v.v.": "vân vân"})
    assert out == "Quan Khí\nAnh ấy đến.\n— Chào anh.\n— Vâng.\n***\nSáng hôm sau, vân vân\n", out


def test_title_never_dialogue():
    assert not clean_text("- Chương 1\nText.", {}).startswith("— ")
    assert clean_text("Chương 1\n- Hi.", {}) == "Chương 1\n— Hi.\n"


def test_abbreviation_whole_word_only():
    assert clean_text("T\nCA đến, CAN không.", {"CA": "công an"}) == "T\ncông an đến, CAN không.\n"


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


if __name__ == "__main__":
    tests = [f for name, f in sorted(globals().items()) if name.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print(f"{len(tests)} tests passed")
