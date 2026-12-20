"""Film voice-over: subtitle parsing, the speed rule, ducking and placement.
Run: .venv/bin/python tests/test_dub.py"""

import sys
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tellio.kinds.film_dubbing.mix import duck_filter, speech_spans  # noqa: E402
from tellio.kinds.film_dubbing.place import Track, speed_for, speed_up  # noqa: E402
from tellio.kinds.film_dubbing.script import clean_cue, make_blocks, parse_srt  # noqa: E402

CFG = {"duck_db": 14, "duck_attack_s": 0.1, "duck_release_s": 0.2,
       "duck_pad_before_s": 0.0, "duck_pad_after_s": 0.0}

SRT = """﻿1\r
00:00:01,000 --> 00:00:02,500\r
<i>Anh đi đâu?</i>\r
\r
2\r
00:00:04,000 --> 00:00:05,000\r
♪ La la ♪\r
\r
3\r
00:00:06,000 --> 00:00:08,000\r
- Đi làm.\r
- Muộn rồi\r
\r
4\r
00:00:09,000 --> 00:00:10,000\r
Phụ đề: nhóm ABC - subscene.com\r
\r
5\r
00:00:11,000 --> 00:00:12,000\r
[Tiếng súng] Nằm xuống!\r
"""


def test_parse_and_clean():
    cues = parse_srt(SRT)
    assert len(cues) == 5 and cues[0][:2] == (1.0, 2.5)
    assert clean_cue(cues[0][2]) == "Anh đi đâu?"
    assert clean_cue(cues[1][2]) is None                 # music only
    assert clean_cue(cues[2][2]) == "Đi làm. Muộn rồi"   # two speakers, one line
    assert clean_cue(cues[3][2]) is None                 # credit
    assert clean_cue(cues[4][2]) == "Nằm xuống!"         # sound note removed
    assert clean_cue("Mua ở đây\nnhưng đừng mua loa") == "Mua ở đây nhưng đừng mua loa"  # a wrap


def test_slot_runs_to_next_spoken_line():
    b = make_blocks(parse_srt(SRT), film_end=20.0)
    assert [x["text"] for x in b] == ["Anh đi đâu?", "Đi làm. Muộn rồi", "Nằm xuống!"]
    assert b[0]["slot_end"] == 6.0          # the music cue and the credit do not count
    assert b[1]["slot_end"] == 11.0
    assert b[2]["slot_end"] == 20.0         # last line: until the film ends


def test_speed_rule():
    assert speed_for(2.0, 3.0, 1.5) == (1.0, 1.0)            # fits: normal speed
    speed, need = speed_for(3.3, 3.0, 1.5)
    assert abs(speed - 1.1) < 1e-9 and speed == need          # just enough
    assert speed_for(6.0, 3.0, 1.5) == (1.5, 2.0)            # capped, needs a retake


def test_speed_up_keeps_length_ratio():
    sr = 24000
    tone = np.sin(np.arange(sr * 2) * 2 * np.pi * 220 / sr).astype(np.float32)
    out = speed_up(tone, sr, 1.25)
    assert abs(out.size / sr - 2 / 1.25) < 0.05


def test_duck_envelope():
    spans = speech_spans([{"cue_start": 1.0, "end": 2.0}], 0.0, CFG)
    t = np.array([0.0, 0.95, 1.5, 2.1, 3.0])
    g = duck_filter(t, spans, CFG)
    low = 10 ** (-14 / 20)
    assert g[0] == 1.0 and g[-1] == 1.0
    assert abs(g[2] - low) < 1e-9
    assert low < g[1] < 1.0 and low < g[3] < 1.0              # ramps, not jumps


def test_close_lines_stay_ducked():
    spans = speech_spans([{"cue_start": 1.0, "end": 2.0}, {"cue_start": 2.2, "end": 3.0}], 0.0, CFG)
    assert len(spans) == 1                                    # no pumping between them


def test_track_places_and_overlaps():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "v.wav"
        sr = 1000
        t = Track(path, sr, 5.0)
        t.add(1.0, np.full(1500, 0.25, np.float32))   # 1.0–2.5 s
        t.add(2.0, np.full(500, 0.25, np.float32))    # runs into the line before
        t.close()
        a, _ = sf.read(str(path))
        assert a.size == 5000
        assert abs(a[500]) < 1e-3 and abs(a[1200] - 0.25) < 1e-3
        assert abs(a[2200] - 0.5) < 1e-3              # both lines heard together
        assert abs(a[4000]) < 1e-3


if __name__ == "__main__":
    tests = [f for name, f in sorted(globals().items()) if name.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print(f"{len(tests)} tests passed")
