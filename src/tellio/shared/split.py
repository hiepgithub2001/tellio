#!/usr/bin/env python3
"""Splitter: chapters/NNNN/clean.txt -> script.json (the plan for the chapter)

One block per paragraph, dialogue line or the title. Each block gets the
silence that follows it, from config/pauses.json. "spoken" shows exactly how
VieNeu will read the block (numbers and abbreviations as words), for review.

Usage:  tellio split <slug> [--chapters 1-2]
"""

from tellio.shared import SCENE_MARK

from tellio.adapters.storage import chapter_dir, parse_chapters, save_json, set_status

from tellio.shared.arguments import chapter_parser

from tellio.adapters.config import load_config

try:
    from sea_g2p import Normalizer  # installed with vieneu
    _normalizer = Normalizer(lang="vi")
except Exception:  # the plan still works without the preview
    _normalizer = None


def pause_after(block, nxt, pauses):
    if nxt is None:
        return pauses["end_of_chapter"]
    if block["type"] == "title":
        return pauses["after_title"]
    if nxt.get("scene_break"):
        return pauses["scene_break"]
    if block["type"] == "dialogue" and nxt["type"] == "dialogue":
        return pauses["between_dialogue"]
    if "dialogue" in (block["type"], nxt["type"]):
        return pauses["dialogue_edge"]
    return pauses["between_paragraphs"]


def make_blocks(clean, pauses):
    blocks, scene_next = [], False
    for i, line in enumerate(clean.splitlines()):
        line = line.strip()
        if not line:
            continue
        if line == SCENE_MARK:
            scene_next = True
            continue
        if not blocks:
            block = {"type": "title", "text": line}
        elif line.startswith("— "):
            block = {"type": "dialogue", "text": line[2:].strip()}
        else:
            block = {"type": "paragraph", "text": line}
        prev = blocks[-1] if blocks else None
        # a very short paragraph joins the paragraph before it, so it is not read alone
        if (prev and not scene_next and block["type"] == "paragraph" == prev["type"]
                and len(block["text"].split()) < pauses["merge_under_words"]):
            prev["text"] += " " + block["text"]
            continue
        if scene_next:
            block["scene_break"] = True
            scene_next = False
        blocks.append(block)

    for i, block in enumerate(blocks):
        block["id"] = i + 1
        nxt = blocks[i + 1] if i + 1 < len(blocks) else None
        block["pause_after"] = pause_after(block, nxt, pauses)
        if _normalizer:
            block["spoken"] = _normalizer.normalize(block["text"])
    return [{"id": b.pop("id"), **b} for b in blocks]


def run(slug, chapters):
    pauses = load_config("pauses.json")
    for n in chapters:
        folder = chapter_dir(slug, n)
        clean_path = folder / "clean.txt"
        if not clean_path.exists():
            raise SystemExit(f"{clean_path} missing: run tellio clean first")
        blocks = make_blocks(clean_path.read_text(encoding="utf-8"), pauses)
        save_json(folder / "script.json", {"chapter": n, "title": blocks[0]["text"], "blocks": blocks})
        set_status(slug, n, "split")
        kinds = {t: sum(b["type"] == t for b in blocks) for t in ("paragraph", "dialogue")}
        print(f"  [{n:04d}] script.json: {len(blocks)} blocks "
              f"({kinds['paragraph']} paragraphs, {kinds['dialogue']} dialogue)")


if __name__ == "__main__":
    args = chapter_parser(__doc__.splitlines()[0]).parse_args()
    run(args.slug, parse_chapters(args.chapters, args.slug))
