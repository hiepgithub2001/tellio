"""Subtitle generation and concatenation."""

import re

MAX_LINE = 84  # about two subtitle lines


def pieces(text):
    """Cut a block into subtitle-sized pieces: sentence ends first, then commas."""
    out = []
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        while len(sentence) > MAX_LINE:
            cut = sentence.rfind(", ", 0, MAX_LINE)
            cut = cut + 1 if cut > 20 else sentence.rfind(" ", 0, MAX_LINE)
            if cut <= 0:
                break
            out.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if sentence:
            out.append(sentence)
    return out


def stamp(seconds):
    ms = int(round(seconds * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def make_srt(blocks):
    lines, k = [], 0
    for b in blocks:
        parts = pieces(b["text"])
        total = sum(len(p) for p in parts) or 1
        t = b["start"]
        for p in parts:
            end = t + (b["end"] - b["start"]) * len(p) / total
            k += 1
            prefix = "— " if b["type"] == "dialogue" else ""
            lines += [str(k), f"{stamp(t)} --> {stamp(end)}", prefix + p, ""]
            t = end
    return "\n".join(lines)


def shift_srt(text, offset, first_index):
    """Move every cue of an srt by offset seconds and renumber from first_index."""
    def moved(m):
        h, mi, sec, ms = map(int, m.groups())
        return stamp(h * 3600 + mi * 60 + sec + ms / 1000 + offset)
    cues = [c for c in text.strip().split("\n\n") if c.strip()]
    out = []
    for i, cue in enumerate(cues):
        lines = cue.split("\n")
        lines[0] = str(first_index + i)
        lines[1] = re.sub(r"(\d+):(\d+):(\d+),(\d+)", moved, lines[1])
        out.append("\n".join(lines))
    return out
