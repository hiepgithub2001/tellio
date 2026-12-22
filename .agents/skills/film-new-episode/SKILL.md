---
name: film-new-episode
description: Start the AI film of a new chapter in Tellio - write the episode screenplay JSON from the chapter text, reuse the series cast, check it against every plan rule, submit it and build it for review. Use when the user asks to make, start or plan the film (phim AI) of a chapter or episode, e.g. "make the film for chapter 2 of Quan Khi". Not for revising an episode that already has a screenplay (use the review page's revisions).
---

# Start a new AI film episode

Works in the Tellio checkout (`/mnt/ssd/tellio`). The result is a submitted screenplay, built and waiting on
the film review page. Nothing here generates pictures or videos: those jobs start from the user's review actions.

## 1. Find the episode

- `STORY` is the story folder (`quan-khi`); `NNNN` is the chapter, four digits (`0002`).
- The source must exist: `stories/STORY/chapters/NNNN/clean.txt`.
- Stop if `ai-films/STORY/episodes/NNNN/episode.json` exists: the episode already has a screenplay; revise it
  on the review page instead.

## 2. Read before writing

Read all of these, in full:

1. `workflows/film/screenplay-prompt.md`, the rules for the screenplay. Follow every rule; `AGENTS.md` adds the
   voice rules.
2. The chapter: `stories/STORY/chapters/NNNN/clean.txt`.
3. The series cast and places: the highest `ai-films/STORY/series/series/vNNN/series.json`.
4. `ai-films/STORY/context.json` (country, language, era).
5. The previous episode's approved plan, for continuity and style: in
   `ai-films/STORY/episodes/<previous>/episode.json` take `version`, then read
   `ai-films/STORY/episodes/<previous>/plans/<version>/episode.json`. Use the same `style` text.

## 3. Write the draft

Write `ai-films/STORY/episodes/NNNN/codex-draft.json` with `title` ("Chương N — <Vietnamese title>"), `style`,
`summary`, `summary_vi`, `assets` and `scenes`, as screenplay-prompt.md describes.

- Copy every series character or place that appears exactly as it is in series.json: same `id`, every field
  unchanged. A changed copy is rejected. A new person or place, or a new look, gets a new `id` and a full
  structured description.
- Keep the source story. Do not invent plot.
- Read every Vietnamese line aloud in your head; rewrite any that sounds written rather than spoken.

## 4. Check, then review as a continuity editor

```bash
.venv/bin/tellio film check STORY NNNN ai-films/STORY/episodes/NNNN/codex-draft.json
```

It prints `Valid: …` or the first broken rule with its shot. Fix and run it again until valid. Then do the
continuity-editor pass from screenplay-prompt.md over the whole draft and fix what it finds; check again.

## 5. Submit and build

```bash
.venv/bin/tellio film plan STORY NNNN ai-films/STORY/episodes/NNNN/codex-draft.json
.venv/bin/tellio dispatch --kind film_plan --wait 60
.venv/bin/tellio film status STORY NNNN
```

`film plan` queues the plan job; `dispatch --kind film_plan` runs only that job, which builds the screenplay and
lists the new cast and places for review. It starts no picture, voice or video job. If status shows the plan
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
