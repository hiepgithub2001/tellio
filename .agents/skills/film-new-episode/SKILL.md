---
name: film-new-episode
description: Start the AI film of a new chapter in Tellio - write the episode screenplay JSON from the chapter text, reuse the series cast, check it against every plan rule, submit it and build it for review. Use when the user asks to make, start or plan the film (phim AI) of a chapter or episode, e.g. "make the film for chapter 2 of Quan Khi". Not for revising an episode that already has a screenplay (use the review page's revisions).
---

# Start a new AI film episode

Works in the Tellio checkout (`/mnt/ssd/tellio`). The result is a submitted screenplay, built and waiting on
the film review page, with the candidate pictures and voices of the new cast and places being made for review.
No shot picture or video is made until the user approves the screenplay and the cast.

## 1. Find the episode

- `STORY` is the story folder (`quan-khi`); `NNNN` is the chapter, four digits (`0002`).
- The source must exist: `stories/STORY/chapters/NNNN/clean.txt`.
- If only `raw.txt` exists, run `.venv/bin/tellio clean STORY --chapters N` first.
- Stop if `ai-films/STORY/episodes/NNNN/episode.json` exists: the episode already has a screenplay; revise it
  on the review page instead.

## 2. Read before writing

Read all of these, in full:

1. `workflows/film/screenplay-prompt.md`, the rules for the screenplay. Follow every rule; `AGENTS.md` adds the
   voice rules.
2. The chapter: `stories/STORY/chapters/NNNN/clean.txt`.
3. The series cast and places: the highest `ai-films/STORY/series/vNNN/series.json`.
4. `ai-films/STORY/context.json` (country, language, setting). For a new film, write it first:
   `{"Country": …, "Language": …, "Setting": …}`; it opens every picture and video prompt.
5. The previous episode's approved plan, for continuity and style (none for a film's first episode: write a
   `style` line in the same form, e.g. "Realistic live-action … drama, cinematic natural light, …, 16:9, no text or watermark"): in
   `ai-films/STORY/episodes/<previous>/episode.json` take `version`, then read
   `ai-films/STORY/episodes/<previous>/plans/<version>/episode.json`. Use the same `style` text.
   Read the previous episode's `episode.json` review entries (`screenplay-feedback:<scene>/<shot>` and
   `screenplay-edit:<scene>/<shot>`) and its current shot selections and specs. Carry forward relevant reviewer feedback
   and direct edits for character continuity, storytelling and voice.

## 3. Write the draft

Write `ai-films/STORY/episodes/NNNN/codex-draft.json` with `title` ("Chương N — <Vietnamese title>"), `style`,
`summary`, `summary_vi`, `assets` and `scenes`, as screenplay-prompt.md describes.

- Copy every series character or place that appears exactly as it is in series.json: same `id`, every field
  unchanged. A changed copy is rejected. A new person or place, or a new look, gets a new `id` and a full
  structured description.
- Give every new character a signature look (screenplay-prompt.md): at least three big, at-a-glance
  differences (hair shape and colour, body and face weight, glasses / beard / scar / mole, a clothing palette
  no one else wears) from every cast member of a similar age and sex, named in the prompt's first sentence.
  Before writing, look with Read at the approved `front.png` of each such series character
  (`ai-films/STORY/assets/characters/<id>/vNNN/front.png`, the version series.json names) and write against
  what the pictures show, not only their text: Lý Khai Lâm (quan-than 0005) was described with a hooked nose
  and uneven brows, yet came out as a twin of Lý Đinh Sơn because both were dark-suited bosses with red ties
  and slicked dark hair.
- Write every `still` as screenplay-prompt.md shows: the shortest text that pins down the frame, as labelled
  lines, one per item that matters (`Light:`, `Camera:`, a `- <Person>:` line for each person with position,
  furniture, facing, their part (speaking, thinking, listening, silent) and hands, a `- <Object>:` line for each object that matters with its place and count,
  `- Background:`, and `- Must:` for what is between the people and what is not there). It is the main text Flow
  draws from, and Flow invents whatever it leaves out; drop lines a shot does not need. Give every new location a
  fixed layout in its `prompt`, and keep each shot in that place consistent with it. Two people talking across a
  desk: over the listener's shoulder with the desk between them, or side-on with both in profile eye to eye across
  its middle; always say the desk is between them.
- Keep the source story. Do not invent plot.
- Read every Vietnamese line aloud in your head; rewrite any that sounds written rather than spoken.
- Write two layers (screenplay-prompt.md, "Two layers"). The Vietnamese `dialogue` is what the audience hears and
  reads: keep the chapter's names, ranks, offices and politics in it as they are. What Google Flow is given (scene
  `title`, `still`, `motion`, `dialogue_zh`, new asset `prompt`s) must be Flow-safe: names are fine, but no Party,
  Party or government body or political title (省委, 书记, 秘书长, "provincial Party committee", "Secretary-General").
  Rewrite those fields so the picture and the Mandarin sound still play the same beat ("我是省委的。李丁山在吗？"
  becomes "喂，你好。李丁山在吗？"), never by cutting the Vietnamese line. Flow-safe also means no sexual insult or
  accusation in `dialogue_zh` ("流氓，偷看我睡觉！" becomes "你干什么！出去！") and no blow shown in `still` or `motion`:
  show its sound and the reaction. The Vietnamese line keeps the insult for our dubbing.
- A shot of one person thinking in silence: medium close-up or wider with the desk or room in view, mild feeling words
  ("worried", not "stricken" or "troubled eyes"), one small action, no sighs or breathing sounds, end on "Hold on him",
  never "Cut to black" or a person off frame (screenplay-prompt.md, "Two layers").

## 4. Check, then review as a continuity editor

```bash
.venv/bin/tellio film check STORY NNNN ai-films/STORY/episodes/NNNN/codex-draft.json
```

It prints `Valid: …` or the first broken rule with its shot. Fix and run it again until valid. A "Party or state
title or place" error names the Flow-facing field to rewrite; fix only that field and keep the Vietnamese line. The
check knows a fixed list of words, so also read every Flow-facing field yourself for anything political it missed
(an office, an organ, a campaign, a slogan), and every scene `title` and `dialogue_zh` for a sexual or violent hint
the words alone do not show (girls or "entertainment" offered in a karaoke room: screenplay-prompt.md, "Two layers").
Then do the continuity-editor pass from screenplay-prompt.md over the
whole draft and fix what it finds; check again. In that pass, read each `still` as if you were Flow seeing it for
the first time: if you cannot say where the camera is, where each person is and which way they face, what is
between them and what is behind them, rewrite it; if a line adds nothing Flow would get wrong, cut it.
Also line up each new character against the cast of a similar age and sex (their approved pictures and the
draft's prompts): if two could be taken for each other at a glance, change hair, weight, a strong feature or the
clothing palette until three big differences show.

## 5. Submit and build

```bash
.venv/bin/tellio film plan STORY NNNN ai-films/STORY/episodes/NNNN/codex-draft.json
.venv/bin/tellio dispatch --kind film_plan --wait 60
.venv/bin/tellio film status STORY NNNN
```

`film plan` queues the plan job; `dispatch --kind film_plan` runs it. It builds the screenplay and queues a
picture job (Flow) for each new character and place, and the narrator's voice sample (GPU). Character voices
are picked on the review page from each voice's saved six-second sample and used at once. When the plan job ends, the
dispatcher starts the waiting jobs that fit, so these candidates start at once, one Flow job at a time. Shot
pictures and videos wait for the user's approvals. If status shows the plan
job failed, read its error, fix the draft, and submit again with `--revision v002` (then v003…).

Commit nothing from `ai-films/` or `stories/`. If you changed Tellio's code or rules, follow AGENTS.md.

## 6. Hand over

Tell the user, briefly:

- the episode title, the number of scenes and shots, and the total length;
- which series characters and places are reused, and which new ones need pictures and a voice;
- any choice you made where the chapter was unclear;
- next: open the film review page, read and approve the screenplay, approve the new cast and places, then
  approve stills scene by scene; each approved still queues its video, and **Upload to YouTube** on the
  final video publishes it.
