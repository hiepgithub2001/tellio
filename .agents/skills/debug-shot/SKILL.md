---
name: debug-shot
description: Find out why a Tellio AI-film shot's still or video keeps coming out wrong after several retries, fix the cause (shot text, motion text, references, continuity link, retry note) and submit the new still or video job directly. Use when the user says a still or video "keeps generating wrongly", "always fails", rejects the same shot again and again, or asks how to make a shot's action or framing right, e.g. "/debug-shot quan-than 0003 009/001".
---

# Debug a shot that keeps failing

Works in the Tellio checkout (`/mnt/ssd/tellio`). The user wants the shot fixed and a new job submitted, not
just advice: diagnose, change what Flow receives, submit, watch the job, and look at the result.

## 1. Find the shot

From the request or a review-page screenshot: `STORY`, `EPISODE` (four digits), `SCENE/SHOT` (e.g. `009/001`).
The screenshot header reads `STORYBOARD REVIEW · V002/K004/T001` (version/still/take) or `VIDEO REVIEW · …`.
If the shot text is shown but not the ids, find it:
`grep -l "<words from the still text>" ai-films/STORY/episodes/*/scenes/*/shots/*/specs/*.json`.

## 2. Collect everything

```
.venv/bin/python .agents/skills/debug-shot/scripts/inspect_shot.py STORY EPISODE SCENE SHOT --out <scratchpad>/debug-shot
```

It prints every spec version (still, motion, dialogue, assets, continues_from), every review with its note, the
shot part of the prompt each still and video received, the shot's jobs, and paths of the latest still and a 3×3
frame sheet of the latest video. Then **look** with Read at: the latest still, the frame sheet, earlier rejected
stills if the fault repeats, and the approved still of the shot it continues from.

## 3. Diagnose — the usual causes

Compare what the user wanted (their review notes) with what Flow was told (the prompts) and what it drew.

1. **The shot text itself asks for the wrong thing.** Flow follows the main `Shot:` (still) or `Action:` (video)
   line. A retry note only adds `Review correction: …` at the end and cannot overrule it. If the user's notes
   contradict the shot text (e.g. text says "behind him in soft focus, the boss…" while the user wants the boss
   in front of him), no number of retries will fix it: the text must change.
2. **Vague notes.** "More elegant", "more real", "more properly", "opposite side" give Flow nothing to draw.
   Flow needs concrete layout and action: who is on screen left/right, which way each faces (screen left/right,
   toward whom), what is between them, camera position and framing, and per-second physical actions.
3. **Lost notes.** Each retry sends only the newest note. Earlier fixes are forgotten, so faults come back.
4. **Too much action for the duration.** Two or more actions in 6 s (put down + pull chair + sit) make Flow rush,
   roam or invent. One clear action per 2–3 s, or cut the motion to one action.
5. **Flow invents objects or people.** Say what exists ("the wooden chair already in front of the desk") and
   forbid the invention ("no other chair moves or appears", "he does not walk around the room").
6. **Continuity link pulls the wrong layout.** The `continues_from` shot's still is attached; Flow may copy its
   framing. Check that link and the direction each character faced there (keep the 180° line: a man facing
   screen left in the previous shot is answered by someone facing screen right).
7. **Wrong references.** A missing or wrong character/location reference gives the wrong face, clothes or room.
8. **Video starts from a bad still.** A video always starts from the approved still. When the user is at the
   video step and the fault is in the still (wrong layout, facing, missing prop, a pose the motion cannot start
   from), no retake fixes it: **redo the still** (step 5) — the shot text stays, a new still is made, and the video
   follows once it is approved. Check this first whenever a video keeps failing.
9. **Refusal / moderation.** A failed job with a Flow refusal: see the Flow-safety rules (no Party or state
   titles or political places, no sexual insult or hint in `dialogue_zh` or the scene title, no blow shown in `still` or `motion`; names are
   fine). Never auto-retry a refusal without the user. A video deleted after generation ("Đã xoá video") of
   one person thinking alone breaks none of these rules: rewrite it to the silent-face precaution in
   screenplay-prompt.md (medium close-up with the room, mild feeling words, no sigh or breathing sound, no "cut to
   black", nobody off frame) with `edit_screenplay_shot`, keeping the Vietnamese line, and tell the user the cause is
   a guess.
10. **Thin still.** The `still` is the main text Flow draws from. If it does not say where the camera is, where
    each person is and which way they face, what each hand holds, and what is behind them, Flow guesses and
    every retry guesses again. A side view of two people across a desk ("X at left facing right, Y at right
    facing left") is the usual case: the user wanted the camera behind one of them.
11. **Room drawn differently from earlier shots.** Compare with the approved stills of the same place: where
    the desk, windows, door and chairs stand. Write that layout into the still, and link `continues_from` to a
    shot in the same room, never to another place.

## 4. Write the full layout — every object, every position

Flow fills every gap with its own guess: a desk not placed ends up behind someone, a chair not counted is drawn
twice, a shoulder "at right" lands on the wrong side of the table. Never write a still as one framing phrase.
Before writing, build a mental floor plan of the place (look at the location reference and approved stills of
the same place for where the windows, door, desk, sofa and cabinets are) and decide where the camera stands.
Then find the shortest still that pins down the frame the user expects: write only what Flow could get wrong,
as short labelled lines, one line per item that matters (drop lines the shot does not need), in the format
of `workflows/film/screenplay-prompt.md` (keep the shot's time and light words in the `Light:` line):

```
Light: present, 1998, grey rain light through the upstairs window.
Camera: at the desk's short end, seated eye level, side-on medium two-shot, 35 mm.
- Desk: centre, seen end-on, between the men; tea cup and papers on it.
- Hạ Tưởng: left, on the one visitor chair at the middle of the desk, profile facing right to Lý Đinh Sơn; hands tight on knees, jaw set.
- Lý Đinh Sơn: right, in the black leather chair behind the middle of the desk, profile facing left to Hạ Tưởng; leaning back, eyes half closed.
- Background: wall and sofa behind Hạ Tưởng; rainy window and begonia behind Lý Đinh Sơn.
- Must: eye to eye across the middle of the desk, not diagonal; one visitor chair only.
```

- `Camera:` where it stands in the room, its height, framing, lens.
- One `- <Person>:` line per visible character: screen position (left / centre / right; foreground / background),
  the furniture they are on or at, facing (screen left / right / toward camera, and toward whom), their part in the
  beat (speaking: lips parted; thinking: lips closed; listening: eyes on the speaker; silent), posture, hands.
- One `- <Object>:` line per piece of furniture or prop that matters, placed relative to the people, with a count
  when it matters ("the one visitor chair").
- `- Background:` what is behind each person; where the window is and where the light comes from.
- `- Must:` the facts Flow keeps getting wrong: what is *between* the people, who is on which side, what is *not* there.

Spend words on positions and facing, not decor the location picture already shows.

Keep layouts consistent across the shots of one scene (the same room plan, the 180° line: if A faces screen
right, B faces screen left). For motion, do the same per beat: who moves, from where to where, relative to which
object, and what stays still. A retry note that corrects layout follows the same template, not one sentence.

## 5. Fix and submit — pick the smallest change that removes the cause

Write all Flow-facing text in English, concrete and visual. Write a new `still` in full, in the order
screenplay-prompt.md gives: light and time; camera (where it stands, height, framing); each person (position in
the frame, body facing, gaze, speaking / thinking / listening / silent, posture, what each hand does); each object the shot needs, once, with its place;
the background, following the room's layout in the approved stills. Replace the old text, do not add to it. For
motion, per-second beats in one continuous take that start from that frame. Keep the dialogue (Vietnamese
voice line) unchanged unless the user asks. Run Python from the checkout with `.venv/bin/python` and:

```python
from tellio.film.project import Project
from tellio.film import review
from tellio.kernel.store import JobStore
p = Project.from_payload({"story": STORY, "episode": EPISODE})
sel = p.selection(SCENE, SHOT)            # sel["revision"] is the expected revision for every call below
with JobStore("state/jobs.sqlite3") as s:
    ...
```

| Cause | Call (inside `with JobStore`) | Effect |
|---|---|---|
| Shot text / motion / assets / continuity wrong (causes 1, 4, 6, 7, 8) | `review.edit_screenplay_shot(p, s, SCENE, SHOT, sel["revision"], {"still": …, "motion": …})` — fields: still, motion, seconds, assets, continues_from (dialogue too, only if asked) | New spec version, fresh still (and voice) jobs; replaces the text, does not append |
| Still layout fine in text, needs one precise correction (causes 2, 3, 5) | `review.review_stills(p, s, SCENE, [{"shot": SHOT, "expected_revision": sel["revision"], "verdict": "reject", "feedback": NOTE}])` — optional `"reference_assets": [...]`, `"continues_from": "SSS/NNN"` or `""` | Next still of the same version |
| At the video step, the still is the problem but the shot text is right (cause 8) | `review.review_stills(p, s, SCENE, [{"shot": SHOT, "expected_revision": sel["revision"], "verdict": "redo", "feedback": NOTE}])` — same optional keys as reject | Un-approves the still, makes the next still of the same version (voice kept), and moves to a fresh take id; the user approves the new still, then the video is made from it |
| Video wrong, still approved and right (causes 2–5) | `review.review_take(p, s, SCENE, SHOT, sel["revision"], "reject", NOTE)` | Next take; NOTE is sent as "Required review correction (takes precedence)" |

- Adding a character to `assets` is not enough: give them their own `- <Person>:` line in the `still` (position,
  furniture, facing, part) in the same edit, and fix the framing word ("three-shot", not "two-shot"). Flow draws
  from the still and leaves out a character named only in `assets`; the edit is refused otherwise.
- Only the newest note is sent, so a still or video retry note must **restate every earlier correction** still
  wanted, not just the latest complaint.
- Prefer `edit_screenplay_shot` whenever the shot text contradicts the wanted result — do not pile up notes.
- A still that is already approved is changed with `"verdict": "redo"` (text right, picture wrong) or
  `edit_screenplay_shot` (text wrong). `"reject"` refuses an approved still.
- After a redo, the video's motion text may need adjusting for the new still: do it with `edit_screenplay_shot`
  only if the motion itself is wrong; otherwise the next video uses the shot's motion as it is.
- `review_take` refuses when the episode's retake budget (`max_extra_takes` in `config/film.json`) is used up:
  tell the user; raise it only if they agree.
- Do not use `review.revise_still` for layout fixes: it appends "Revision: …" to the old still text, so the
  wrong text stays in the prompt.

Then dispatch at once (the cron also runs every 2 minutes):
`PYTHONUNBUFFERED=1 timeout 60 .venv/bin/tellio dispatch >> logs/dispatch.log 2>&1`
and check the new job: `sqlite3 state/jobs.sqlite3 "select id,kind,status,coalesce(blocked_reason,last_error) from jobs where id >= <first new id>"`.
`flow_browser: 1 running, shared cap 1` only means it waits its turn for the single Flow slot.
The user is waiting on this fix, so put it ahead of bulk work (a new episode's first stills can queue 20+ jobs
on the one Flow slot, about 1–2 min each). Higher priority runs first; new jobs get 1:
`sqlite3 state/jobs.sqlite3 "update jobs set priority=2 where id in (<new still/video job ids>) and status='pending'"`.

## 6. Watch and verify

Wait for the job in the background (a polling loop with `run_in_background`, about 30 s per check; a still
takes 1–3 min of Flow time, a video 3–6 min, plus the queue). Then look at the result with Read (still png, or
re-run the script for the video's frame sheet) and judge it against the user's notes:

- Right: tell the user it is ready to approve on the review page (do not approve it for them unless asked).
- Wrong: diagnose again with what changed, improve the text once more and resubmit. After two more failed
  attempts, stop and report what Flow keeps doing and suggest a different framing or a simpler action.

## 7. Report

Tell the user, briefly: why it failed (quote the line Flow received that caused it), what you changed (the new
still/motion text or note), the job ids, and the result you saw. Do not commit anything under `ai-films/`.
