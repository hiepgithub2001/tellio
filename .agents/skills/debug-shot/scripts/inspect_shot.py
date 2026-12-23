"""Collect everything about one film shot: spec versions, reviews, the prompts Flow got, jobs, and a frame sheet.

Usage: .venv/bin/python .agents/skills/debug-shot/scripts/inspect_shot.py STORY EPISODE SCENE SHOT [--out DIR]
"""
import argparse
import glob
import json
import sqlite3
import subprocess
from pathlib import Path

ROOT = Path("/mnt/ssd/tellio")


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def prompt_of(manifest):
    try:
        return load(manifest).get("generation", {}).get("prompt", "")
    except (OSError, ValueError):
        return ""


def frame_sheet(video, out):
    import imageio_ffmpeg
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-y", "-i", str(video), "-vf",
                    "fps=1.5,scale=480:-1,tile=3x3", "-frames:v", "1", str(out)], check=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("story"), ap.add_argument("episode"), ap.add_argument("scene"), ap.add_argument("shot")
    ap.add_argument("--out", default="/tmp/debug-shot")
    a = ap.parse_args()
    shot_dir = ROOT / "ai-films" / a.story / "episodes" / a.episode / "scenes" / a.scene / "shots" / a.shot
    sel = load(shot_dir / "selection.json")
    print(f"# {a.story} {a.episode} shot {a.scene}/{a.shot}")
    print(f"selection: revision {sel['revision']} · {sel['version']}/{sel['keyframe']}/{sel['take']} · "
          f"still approved: {bool(sel.get('still_approved'))} · take approved: {bool(sel.get('take_approved'))} · "
          f"continues_from (still change): {sel.get('continues_from')}")
    if sel.get("still_approved"):
        print("stage: VIDEO step — the still is approved; a wrong still is redone with verdict \"redo\"")
    else:
        print("stage: STILL step — the still is not approved yet")
    print("\n## Spec versions (what the shot asks for)")
    for path in sorted((shot_dir / "specs").glob("v*.json")):
        s = load(path)
        print(f"- {path.stem}: seconds={s.get('seconds')} speaker={s.get('speaker') or '-'} "
              f"continues_from={s.get('continues_from')} assets={s.get('assets')}")
        print(f"  still: {s.get('still')}\n  motion: {s.get('motion')}\n  dialogue: {s.get('dialogue')}")
    print("\n## Reviews, oldest first")
    for r in sel.get("reviews", []):
        t = r.get("target", {})
        where = "/".join(t.get(k, "") for k in ("version", "keyframe", "take") if t.get(k))
        print(f"- rev {r['expected_revision']} {r['verdict']} on {where}: {r.get('feedback')!r}")
    print("\n## Prompts Flow received (shot-specific tail)")
    for manifest in sorted(glob.glob(str(shot_dir / "keyframes" / "*" / "k*.json"))):
        p = prompt_of(manifest)
        start = p.find("Shot:")
        print(f"- still {Path(manifest).parent.name}/{Path(manifest).stem}:\n  "
              + (p[start:start + 700] if start >= 0 else p[:300]).replace("\n", " / "))
        tail = p[p.rfind("Review correction"):] if "Review correction" in p else ""
        if tail:
            print(f"  correction sent: {tail[:300]}")
    for result in sorted(glob.glob(str(shot_dir / "takes" / "*" / "t*" / "result.json"))):
        p = prompt_of(result)
        start = p.find("Action:")
        print(f"- video {Path(result).parent.parent.name}/{Path(result).parent.name}:\n  "
              + (p[start:start + 900] if start >= 0 else p[-600:]).replace("\n", " / "))
    print("\n## Jobs for this shot")
    con = sqlite3.connect(ROOT / "state" / "jobs.sqlite3")
    rows = con.execute("select id, kind, status, json_extract(payload,'$.version'), json_extract(payload,'$.keyframe'),"
                       " json_extract(payload,'$.take'), coalesce(blocked_reason, last_error) from jobs where"
                       " json_extract(payload,'$.story')=? and json_extract(payload,'$.episode')=? and"
                       " json_extract(payload,'$.scene')=? and json_extract(payload,'$.shot')=? order by id",
                       (a.story, a.episode, a.scene, a.shot)).fetchall()
    for row in rows[-15:]:
        print("- #{} {} {} {}/{}/{} {}".format(*[x or "" for x in row]))
    print("\n## Media to look at (open these with Read)")
    still = shot_dir / "keyframes" / sel["version"] / f"{sel['keyframe']}.png"
    if not still.exists():   # the next still is not made yet: show the last one
        stills = sorted((shot_dir / "keyframes").glob("*/k*.png"))
        still = stills[-1] if stills else None
    print(f"- latest still: {still}")
    takes = sorted((shot_dir / "takes").glob("*/t*/clip.mp4"))
    if takes:
        sheet = frame_sheet(takes[-1], Path(a.out) / f"{a.episode}-{a.scene}-{a.shot}-{takes[-1].parent.name}.jpg")
        print(f"- latest video {takes[-1].parent.parent.name}/{takes[-1].parent.name}: {takes[-1]}")
        print(f"- its frame sheet (9 frames, left to right, top to bottom): {sheet}")
    if sel.get("continues_from"):
        print(f"- continues from {sel['continues_from']}: read that shot's approved still too")


if __name__ == "__main__":
    main()
