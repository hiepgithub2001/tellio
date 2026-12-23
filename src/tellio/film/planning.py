"""Import a Codex-authored creative plan and freeze the source and shot contracts."""

import re

from tellio.adapters.config import ROOT
from tellio.film.project import (DELIVERY, Project, digest, identifier, immutable, next_id, number, object_hash, read,
                                 review_assets, save, version)


CHINESE = re.compile(r"[\u4e00-\u9fff]")
# What Google Flow is given must not speak of the Party or the state: on 22 Dec it deleted 002/002's video four times
# ("Secretary-General of the provincial Party committee", "我是省委的") and made it at once without them. Names are fine.
# The screenplay author rewrites these fields; the Vietnamese dialogue, voice and subtitles keep the story as it is.
POLITICAL = re.compile(r"党|省委|市委|县委|地委|常委|纪委|政委|中央|书记|秘书长|政府|总理|省长|市长|县长|部长|厅长|局长|处长|乡长|镇长")
POLITICAL_EN = re.compile(r"\bCommunist\b|\bParty\s+(?:committee|secretary|school|cadre|chief|member|official|headquarters)|"
                          r"\b(?:provincial|municipal|city|county|district|prefectural|central|township)\s+(?:Party\s+)?"
                          r"(?:committee|government)\b|\bSecretary-General\b|\bPolitburo\b|\bcadres?\b", re.I)

# Flow also refuses sexual insults and shown violence: on 22 Dec it deleted a slap and refused "流氓，偷看我睡觉！".
# The Vietnamese line keeps the insult for the dubbing; Flow gets the same anger, and a blow by its sound and reaction.
SENSITIVE = re.compile(r"流氓|色狼|偷看|下流|变态|非礼|强奸|裸|脱光|勾引|婊|贱人|骚货")
SENSITIVE_EN = re.compile(r"\b(?:slap|punch|stab|strangl|chok|grop|rap(?:e|ed|ing)\b|undress|naked|nude|peep|molest)\w*", re.I)


MAX_CAST_IN_FRAME = 4
HEDGES = re.compile(r"\b(maybe|perhaps|might|possibly|or alternatively)\b", re.I)
BEAT = re.compile(r"(\d+(?:\.\d+)?)\s*[–-]\s*(\d+(?:\.\d+)?)\s*s\b")


def check_motion(where, motion, seconds):
    """A shot's motion is one definite instruction: no alternatives, and timed beats in whole seconds
    that run from 0 to the shot's length without gaps ("0–3 s: …; 3–6 s: …")."""
    hedge = HEDGES.search(motion)
    if hedge:
        raise ValueError(f"{where}: motion must be definite; remove \"{hedge.group(0)}\" and choose one action")
    beats = BEAT.findall(motion)
    if not beats:
        return
    edges = [(float(a), float(b)) for a, b in beats]
    if any(not a.is_integer() or not b.is_integer() for a, b in edges) or edges[0][0] != 0 or edges[-1][1] != seconds or any(
            b <= a for a, b in edges) or any(edges[i][1] != edges[i + 1][0] for i in range(len(edges) - 1)):
        raise ValueError(f"{where}: timed beats must be whole seconds from 0 to {seconds} s without gaps, "
                         "e.g. \"0–3 s: …; 3–6 s: …\"")


def check_cast_lines(where, shot, names):
    """Every character the shot lists is named in its still, where Flow reads who is in frame and where: one only in
    `assets` was left out (Lý Đinh Sơn, quan-than 0005 005/002-004, added to assets but never placed). A
    "two-shot" with three people in it also drops the third."""
    cast = [re.sub(r"\s*\(.*\)\s*$", "", names[a]) for a in shot["assets"] if names.get(a)]   # "Hạ Tưởng (2010)"
    missing = [name for name in cast if name not in shot["still"]]
    if missing:
        raise ValueError(f"{where}: the still never names {', '.join(missing)}; give each character in assets "
                         "a \"- Name:\" line with position, facing and part, or take them out of assets")
    if len(cast) >= 3 and re.search(r"\btwo[- ]shot\b", shot["still"], re.IGNORECASE):
        raise ValueError(f"{where}: {len(cast)} characters in a \"two-shot\"; frame them as a three-shot or "
                         "group shot, or take someone out of assets")


def validate_shot(shot, scene, ids, characters, earlier, require_voice=True):
    """characters: id -> name of the series characters (a set of ids skips the name check, for old plans)."""
    where = f"Shot {scene}/{shot['id']}"
    if not 1 <= shot["seconds"] <= 10:
        raise ValueError("Duplicate shot or unsupported duration")
    if require_voice and not shot.get("dialogue", "").strip():
        raise ValueError(f"{where}: each shot must contain speaking, thinking, or narration")
    if shot.get("continues_from") and shot["continues_from"] not in earlier:
        raise ValueError(f"{where}: continues_from must name an earlier shot as \"scene/shot\", "
                         "or be null when the shot starts a new moment")
    if not shot["still"].strip() or not shot["motion"].strip() or not shot["assets"] or set(shot["assets"]) - ids:
        raise ValueError("Shot needs still, motion and valid asset references")
    if len(set(shot["assets"]) & set(characters)) > MAX_CAST_IN_FRAME:
        raise ValueError(f"{where}: at most {MAX_CAST_IN_FRAME} named characters in one frame; faces blend "
                         "beyond that. Split the shot or leave someone out of frame")
    check_motion(where, shot["motion"], shot["seconds"])
    if require_voice and isinstance(characters, dict):
        check_cast_lines(where, shot, characters)
    if shot.get("speaker") and shot["speaker"] not in characters:
        raise ValueError("Shot speaker must be a series character")
    if shot.get("speaker") and shot.get("dialogue", "").strip():
        if shot.get("delivery") not in DELIVERY:
            raise ValueError(f"{where}: set delivery to \"speech\" (said aloud on camera) "
                             "or \"thought\" (inner voice in the speaker's own voice, mouth closed)")
        if not CHINESE.search(shot.get("dialogue_zh", "")):
            raise ValueError(f"{where}: a character's line needs dialogue_zh, the same line in Mandarin "
                             "Chinese, which Flow says (aloud, or as the thought's voice-over) under our "
                             "Vietnamese voice")
    identifier(shot.get("voice", "cdwhy"), r"[\w -]{1,80}")


def validate(plan, *, require_voice=True, known=()):
    """known: the series' existing asset ids; their descriptions are reused word for word, so the newer
    description rules apply to new assets only."""
    assets = plan["assets"]
    ids = set()
    for asset in assets:
        identifier(asset["id"])
        if (asset["category"] not in ("characters", "locations") or asset["id"] in ids or asset["id"] == "narrator"
                or not asset["prompt"].strip()):
            raise ValueError("Invalid or duplicate series asset")
        ids.add(asset["id"])
    characters = {asset["id"]: asset.get("name", "") for asset in assets if asset["category"] == "characters"}
    for asset in assets:
        missing = [label for label in ("Face:", "Clothing:") if label not in asset["prompt"]]
        if require_voice and asset["category"] == "characters" and missing and asset["id"] not in known:
            raise ValueError(f"Character {asset['id']}: describe the person in labelled sections; missing "
                             f"{', '.join(missing)} (see the character rule in screenplay-prompt.md)")
    scenes = set()
    earlier = set()
    for scene in plan["scenes"]:
        sid = number(scene["id"])
        if sid in scenes or not scene["shots"]:
            raise ValueError("Duplicate or empty scene")
        scenes.add(sid)
        shots = set()
        for shot in scene["shots"]:
            shot_id = number(shot["id"])
            if shot_id in shots:
                raise ValueError("Duplicate shot or unsupported duration")
            shots.add(shot_id)
            validate_shot(shot, sid, ids, characters, earlier, require_voice)
            earlier.add(f"{scene['id']}/{shot['id']}")
    return plan


def series_assets(project):
    """The assets earlier episodes added to the series, by id."""
    versions = sorted((project.series / "series").glob("v[0-9][0-9][0-9]/series.json"))
    return {asset["id"]: asset for asset in read(versions[-1])["assets"]} if versions else {}


def redesignable(project, asset):
    """A series asset this episode may still redesign: never approved, and in no other episode's screenplay.
    A new character can then follow the signature-look rule after its first pictures, keeping its id; once
    approved or shared it is fixed, and a new design needs a new id."""
    if (project.asset_dir(asset, "v001").parent / "approved.json").exists():
        return False
    for plan in project.series.glob("episodes/*/plans/*/episode.json"):
        if plan.parents[2].name != project.episode and any(a["id"] == asset["id"] for a in read(plan)["assets"]):
            return False
    return True


def flow_safe(plan, known=()):
    """What Flow sees holds no Party or state title or place, sexual insult or shown blow: scene titles, stills,
    motion, the Mandarin lines and new cast and place descriptions. Only for a new screenplay: shots Flow already
    accepted can still be edited."""
    def refuse(where, field, found, sensitive=False):
        if sensitive:
            raise ValueError(f"{where}: {field} has \"{found}\", a sexual insult or a shown blow, which Google Flow "
                             "refuses. Keep the anger without it, and show a blow by its sound and the reaction; the "
                             "Vietnamese dialogue keeps it for the voice and subtitles")
        raise ValueError(f"{where}: {field} mentions \"{found}\", a Party or state title or place, which Google Flow "
                         "refuses. Rewrite it without (a name, a look, \"the office\", \"a senior official\"); the "
                         "Vietnamese dialogue keeps it for the voice and subtitles")
    for asset in plan["assets"]:
        found = asset["id"] not in known and POLITICAL_EN.search(asset["prompt"])
        if found:
            refuse(f"Asset {asset['id']}", "prompt", found.group(0))
    for scene in plan["scenes"]:
        found = POLITICAL_EN.search(scene.get("title", ""))
        if found:
            refuse(f"Scene {scene['id']}", "title", found.group(0))
        for shot in scene["shots"]:
            where = f"Shot {scene['id']}/{shot['id']}"
            for field in ("still", "motion"):
                found = POLITICAL_EN.search(shot.get(field, ""))
                if found:
                    refuse(where, field, found.group(0))
                found = SENSITIVE_EN.search(shot.get(field, ""))
                if found:
                    refuse(where, field, found.group(0), sensitive=True)
            found = POLITICAL.search(shot.get("dialogue_zh", ""))
            if found:
                refuse(where, "dialogue_zh", found.group(0))
            found = shot.get("delivery") != "thought" and SENSITIVE.search(shot.get("dialogue_zh", ""))
            if found:
                refuse(where, "dialogue_zh", found.group(0), sensitive=True)


def check(project, plan):
    """Every rule a draft must pass before it is submitted. A series asset is reused word for word."""
    series = series_assets(project)
    validate(plan, known=set(series))
    changed = {asset["id"] for asset in plan["assets"] if asset["id"] in series and asset != series[asset["id"]]}
    for asset in plan["assets"]:
        if asset["id"] in changed and not redesignable(project, asset):
            raise ValueError(f"Series asset {asset['id']} changed: copy it exactly from the series, "
                             "or give a new design a new id")
    flow_safe(plan, known=set(series) - changed)   # a redesign is checked like a new asset
    return plan


def stage(project, plan, rev="v001"):
    check(project, plan)
    with project.lock():
        state_path = project.folder / "episode.json"
        if state_path.exists():
            state = project.state()
            if rev != state["version"] and (state["approved"] or rev != next_id(state["version"])):
                raise ValueError("Only the next revision of an unapproved screenplay can be submitted")
        elif rev != "v001":
            raise ValueError("The first plan must be v001")
        immutable(project.plan_dir(rev) / "draft.json", plan)
        if not state_path.exists() or project.state()["version"] != rev:
            save(project.folder / "pending_plan.json", {"version": rev})


def build(project, rev):
    plan = validate(read(project.plan_dir(rev) / "draft.json"), known=set(series_assets(project)))
    source = ROOT / "stories" / project.story / "chapters" / project.episode / "clean.txt"
    plan = {**plan, "story": project.story, "episode": project.episode, "version": version(rev), "source_sha256": digest(source)}
    with project.lock(), project.series_lock():
        state_path = project.folder / "episode.json"
        old = read(state_path) if state_path.exists() else None
        if old and old["version"] == rev:
            (project.folder / "pending_plan.json").unlink(missing_ok=True)
            return object_hash(project.plan())
        if old and (old["approved"] or rev != next_id(old["version"])):
            raise ValueError("Screenplay revision is no longer eligible")
        immutable(project.plan_dir(rev) / "episode.json", plan)
        library = project.series / "series"
        versions = sorted(library.glob("v[0-9][0-9][0-9]/series.json"))
        previous = read(versions[-1]) if versions else {"assets": [], "style": plan["style"]}
        assets = {asset["id"]: asset for asset in previous["assets"]}
        redesigned = set()
        for asset in plan["assets"]:
            if asset["id"] in assets and asset != assets[asset["id"]]:
                if not redesignable(project, asset):
                    raise ValueError(f"Series asset {asset['id']} changed. Use a new asset ID for a new design.")
                redesigned.add(asset["id"])
            assets[asset["id"]] = asset
        current = {"assets": list(assets.values()), "style": plan["style"]}
        if not versions or current != previous:
            library_version = next_id(versions[-1].parent.name) if versions else "v001"
            immutable(library / library_version / "series.json", current)
        for scene in plan["scenes"]:
            for shot in scene["shots"]:
                folder = project.shot_dir(scene["id"], shot["id"])
                previous_specs = sorted((folder / "specs").glob("v[0-9][0-9][0-9].json"))
                shot_rev = max(rev, previous_specs[-1].stem) if previous_specs else rev
                spec = {**shot, "scene": scene["id"], "version": shot_rev}
                if (folder / "specs" / f"{shot_rev}.json").exists() and read(folder / "specs" / f"{shot_rev}.json") != spec:
                    shot_rev = next_id(shot_rev)
                    spec["version"] = shot_rev
                immutable(folder / "specs" / f"{shot_rev}.json", spec)
                path = folder / "selection.json"
                save(path, {"revision": 0, "version": shot_rev, "keyframe": "k001", "take": "t001", "reviews": [],
                            "still_approved": None, "take_approved": None, "feedback": ""})
        selections = {}
        for asset in review_assets(plan):
            pointer = project.asset_dir(asset, "v001").parent / "approved.json"
            known = read(pointer) if pointer.exists() else None
            if known and known["asset_hash"] == object_hash(asset):
                project.verify(known["selection"]["approved"])
                selections[asset["id"]] = known["selection"]
            elif old and asset["id"] in old["assets"] and asset["id"] not in redesigned:
                selections[asset["id"]] = old["assets"][asset["id"]]
            else:
                selections[asset["id"]] = {"version": project.reserve_asset(asset), "approved": False, "feedback": ""}
        revision = old["revision"] + 1 if old else 0
        save(state_path, {"revision": revision, "version": rev, "approved": False, "assets": selections,
                          "reviews": old["reviews"] if old else [], "export": None})
        (project.folder / "pending_plan.json").unlink(missing_ok=True)
    return object_hash(plan)


def submit(store, story, episode, draft, root=None, revision="v001"):
    project = Project(story, episode, root)
    stage(project, draft, revision)
    payload = {"story": story, "episode": episode, "version": revision}
    return store.add("film_plan", payload, key=f"film_plan:{story}:{episode}:{revision}")[0]
