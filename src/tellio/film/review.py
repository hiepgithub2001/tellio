"""Human approvals and deterministic scheduling through the existing JobStore."""

import time
from pathlib import Path

from tellio.adapters.config import ROOT, load_config
from tellio.film.previews import preview_path
from tellio.film.project import (DELIVERY, immutable, is_narration, next_id, object_hash, read, review_assets, save,
                                 with_audio_line, with_chinese)


def key(kind, payload):
    parts = [payload[name] for name in ("story", "episode", "scene", "shot", "asset", "version", "keyframe", "take",
                                        "audio_revision") if name in payload]
    return ":".join([kind, *parts])


def enqueue(store, kind, payload, depends=(), priority=1):
    job_id, _ = store.add(kind, payload, depends_on=depends, key=key(kind, payload), priority=priority)
    if store.get(job_id).payload != payload:
        raise ValueError(f"Job input changed for {key(kind, payload)}")
    return job_id


def base(project):
    return {"story": project.story, "episode": project.episode}


def shot_payload(project, scene, shot, sel):
    return {**base(project), "scene": scene, "shot": shot, "version": sel["version"]}


def asset_kind(asset):
    return "film_voice" if asset["category"] == "narration" else "film_reference"


def asset_payload(project, asset, selected):
    payload = {**base(project), "asset": asset["id"], "version": selected["version"], "feedback": selected["feedback"]}
    if asset["category"] in ("characters", "narration"):
        if selected.get("visual_source"):
            payload["visual_source"] = selected["visual_source"]
        # candidate_voice: the voice this candidate was made with, when a different one was approved from its sample.
        payload["voice"] = (selected.get("candidate_voice") or selected.get("voice") or asset.get("voice")
                            or load_config("film.json")["voice"])
        payload["voice_sample"] = selected.get("voice_sample") or asset.get("voice_sample") or (
            "Tôi muốn biết chuyện gì đã xảy ra. Chúng ta sẽ từ từ tìm cách giải quyết."
        )
    return payload


def voice_options():
    config = load_config("voice.json")
    cloned = [path.stem for path in sorted((ROOT / "voices").glob("*.wav")) if path.is_file()]
    return list(dict.fromkeys([config["voice"], *cloned, *config.get("candidates", []),
                              *(voice for voices in config.get("groups", {}).values() for voice in voices)]))


SAMPLE_SECONDS = 6


def voice_sample(name):
    """A six-second sample of a listed voice, cut once from its saved recording (the voice test, where every
    voice reads the same text, else its clone recording) and kept in voices/samples."""
    if name not in voice_options():
        return None
    clip = ROOT / "voices" / "samples" / f"{name}.wav"
    if clip.is_file():
        return clip
    source = next((path for path in (ROOT / "voice_test" / f"{name}.wav", ROOT / "voices" / f"{name}.wav")
                   if path.is_file()), None)
    if source is None:
        return None
    clip.parent.mkdir(parents=True, exist_ok=True)
    cut_sample(source, clip)
    return clip


def cut_sample(source, target, seconds=SAMPLE_SECONDS):
    """The first `seconds` of a recording, ending in the quietest moment near there (a pause, not mid-word)."""
    import numpy as np
    import soundfile as sf
    audio, rate = sf.read(source, always_2d=True)
    frame = rate // 50                                     # 20 ms
    lo, hi = int((seconds - 1.5) * rate), int((seconds + 0.5) * rate)
    end = len(audio)
    if end > hi:
        window = audio[lo:hi].mean(axis=1)
        energy = [np.sqrt(np.mean(window[i:i + frame] ** 2)) for i in range(0, len(window) - frame, frame)]
        end = lo + int(np.argmin(energy)) * frame + frame // 2
    clip = audio[:end].copy()
    fade = min(len(clip), rate // 10)
    clip[len(clip) - fade:] *= np.linspace(1, 0, fade)[:, None]
    temporary = target.with_suffix(".part.wav")
    sf.write(temporary, clip, rate)
    temporary.replace(target)


def asset_media(project, asset, manifest):
    items = [manifest["artifact"], *manifest.get("extras", [])]
    for item in items:
        project.verify(item)
    if asset["category"] == "characters":
        required = {"front.png", "profile.png", "body.png"}
        if not required <= {Path(item["path"]).name for item in items}:
            raise ValueError("Character review requires a face, profile and full-body image")
    if asset["category"] == "narration" and (Path(manifest["artifact"]["path"]).name != "voice.wav" or not manifest.get("voice")):
        raise ValueError("Narrator review requires a voice sample")
    return items


def reference_images(spec, assets, reference_ids=None):
    ids = reference_ids if reference_ids is not None else spec["assets"]
    refs = [assets[aid]["approved"] for aid in ids]
    if any(word in spec["still"].lower() for word in ("wide", "full-body", "full body", "full-length")):
        bodies = [item for aid in ids for item in assets[aid].get("approved_media", [])
                  if Path(item["path"]).name == "body.png"]
        refs.extend(bodies[:max(0, 4 - len(refs))])
    return refs


def reference_bindings(project, references, definitions=None):
    if definitions is None:
        definitions = {asset["id"]: asset for asset in project.plan()["assets"]}
    bindings = []
    for index, item in enumerate(references, 1):
        path = Path(item["path"])
        asset = definitions[path.parts[-3]]
        bindings.append({"index": index, "asset": asset["id"], "name": asset.get("name", asset["id"]),
                         "category": asset["category"], "description": asset["prompt"], "view": path.stem,
                         "artifact": item})
    return bindings


def candidate(project, scene, shot, sel):
    return {**shot_payload(project, scene, shot, sel), "keyframe": sel["keyframe"]}


def take_payload(project, scene, shot, sel):
    return {**candidate(project, scene, shot, sel), "take": sel["take"]}


def audio_payload(payload, sel):
    if sel.get("audio_revision"):
        # A voice-only revision (a new voice for the same line) carries no line of its own.
        line = ({"thought": sel["thought"], "thought_zh": sel["thought_zh"]} if sel.get("thought")
                else {"narration": sel["narration"]} if sel.get("narration") else {})
        return {**payload, "audio_revision": sel["audio_revision"], **line}
    return payload


def job_is_superseded(job, state, shots):
    payload = job.payload
    if "scene" in payload and "shot" in payload:
        selection = shots.get(f"{payload['scene']}/{payload['shot']}")
        return (selection is None or any(payload[field] != selection.get(field)
                for field in ("version", "keyframe", "take") if field in payload)
                or (job.kind in ("film_voice", "film_check") and payload.get("audio_revision") != selection.get("audio_revision"))
                or ("approval" in payload and payload["approval"] != selection.get("still_approved")))
    if "asset" in payload:
        selection = state["assets"].get(payload["asset"])
        return selection is None or payload["version"] != selection["version"]
    if job.kind == "film_merge":
        export = state.get("export") or {}
        return payload["version"] != export.get("version") or payload["input_hash"] != export.get("input_hash")
    return False


def current_job_is_superseded(project, job):
    scene, shot = job.payload.get("scene"), job.payload.get("shot")
    shots = {}
    if scene and shot and any(s == scene and item["id"] == shot for s, item in project.shots()):
        shots[f"{scene}/{shot}"] = project.selection(scene, shot)
    return job_is_superseded(job, project.state(), shots)


def completed(store, kind, payload):
    wanted = key(kind, payload)
    return next((j for j in store.all().values() if j.key == wanted and j.status == "done"), None)


def result(store, kind, payload, project):
    job = completed(store, kind, payload)
    if not job or "manifest" not in job.checkpoint:
        raise ValueError(f"{kind} has not finished")
    manifest = read(project.path(job.checkpoint["manifest"]))
    project.verify(manifest["artifact"])
    return manifest, job.id


def replay(state, expected, verdict, feedback):
    for record in state["reviews"]:
        if record["expected_revision"] == expected:
            if (record["verdict"], record["feedback"]) == (verdict, feedback):
                return True
            raise ValueError("Review revision already used")
    if state["revision"] != expected:
        raise ValueError("Stale review. Refresh the page before approving.")
    return False


def materialize_reviews(path, state):
    for event in state["reviews"]:
        immutable(path.parent / "reviews" / f"{event['expected_revision'] + 1:04d}.json", event)


def record(path, state, verdict, feedback, target=None):
    event = {"expected_revision": state["revision"], "verdict": verdict, "feedback": feedback, "at": time.time(),
             "target": target or {"version": state["version"]}}
    state["revision"] += 1
    state["reviews"].append(event)
    save(path, state)
    materialize_reviews(path, state)
    return event


def sync(project, store):
    """Run with the episode lock. Replaying a saved review repairs interrupted submissions."""
    state = project.state()
    materialize_reviews(project.folder / "episode.json", state)
    plan = project.current_plan()
    assets = state["assets"]
    asset_jobs = {}
    for asset in review_assets(plan):
        if asset["id"] not in assets:
            with project.series_lock():
                assets[asset["id"]] = {"version": project.reserve_asset(asset), "approved": False, "feedback": ""}
                save(project.folder / "episode.json", state)
        selected = assets[asset["id"]]
        payload = asset_payload(project, asset, selected)
        asset_jobs[asset["id"]] = enqueue(store, asset_kind(asset), payload,
                                          priority=2 if asset["category"] == "narration" else 1)
    if not state["approved"] or not all(a["approved"] for aid, a in assets.items() if aid != "narrator"):
        return
    existing = {j.key: j for j in store.all().values()}
    narrator_ready = assets.get("narrator", {}).get("approved")
    if narrator_ready:
        narrator = assets["narrator"]["voice"]
        for scene, shot in project.shots():
            sid = shot["id"]
            sel = project.selection(scene, sid)
            spec = project.spec(scene, sid, sel["version"])
            previous = existing.get(key("film_voice", audio_payload(shot_payload(project, scene, sid, sel), sel)))
            if sel.get("narration"):
                if previous and previous.payload.get("voice") != narrator:
                    target = audio_payload(take_payload(project, scene, sid, sel), sel)
                    sel.update(audio_revision=next_id(sel["audio_revision"]), take_approved=None)
                    record(project.selection_path(scene, sid), sel, "narrator-voice-change", narrator, target)
                    if state.get("export"):
                        state["export"]["approved"] = False
                        save(project.folder / "episode.json", state)
                continue
            if not is_narration(spec) or not previous:
                continue
            prior_voice = previous.payload.get("voice") or spec.get("voice") or load_config("film.json")["voice"]
            if prior_voice != narrator:
                revoice(project, scene, sid, sel, "narrator-voice-change", narrator)
                if state.get("export") and state["export"]["approved"]:
                    state["export"]["approved"] = False
                    save(project.folder / "episode.json", state)
    # A character's voice changed after its lines were voiced: like the narrator's, only the sound is made again.
    for scene, shot in project.shots():
        sid = shot["id"]
        sel = project.selection(scene, sid)
        spec = project.spec(scene, sid, sel["version"])
        speaker = spec.get("speaker")
        previous = existing.get(key("film_voice", audio_payload(shot_payload(project, scene, sid, sel), sel)))
        if speaker in assets and previous and previous.payload.get("voice") != assets[speaker]["voice"]:
            revoice(project, scene, sid, sel, "character-voice-change", assets[speaker]["voice"])
            if state.get("export") and state["export"]["approved"]:
                state["export"]["approved"] = False
                save(project.folder / "episode.json", state)
    selected = []
    for scene, shot in project.shots():
        sid = shot["id"]
        sel = project.selection(scene, sid)
        materialize_reviews(project.selection_path(scene, sid), sel)
        payload = shot_payload(project, scene, sid, sel)
        spec = with_audio_line(project.spec(scene, sid, sel["version"]), sel)
        speaker = spec.get("speaker")
        voice_payload = audio_payload({**payload, "voice": assets[speaker]["voice"]} if speaker else payload, sel)
        voice_deps = []
        if is_narration(spec) and "narrator" in assets:
            if not narrator_ready:
                continue
            narrator = assets["narrator"]["voice"]
            previous = existing.get(key("film_voice", voice_payload))
            voice_payload = previous.payload if previous else {**voice_payload, "voice": narrator}
            voice_deps = [asset_jobs["narrator"]]
        voice = enqueue(store, "film_voice", voice_payload, voice_deps)
        reference_ids = sel.get("reference_assets", spec["assets"])
        refs = reference_images(spec, assets, reference_ids)
        frame = {**candidate(project, scene, sid, sel), "references": refs, "feedback": sel.get("still_feedback", "")}
        still = enqueue(store, "film_keyframe", frame, [voice, *[asset_jobs[aid] for aid in reference_ids]])
        if sel["still_approved"]:
            take = {**take_payload(project, scene, sid, sel), "approval": sel["still_approved"], "feedback": sel["feedback"]}
            if sel.get("delivery"):   # only when chosen on a retake, so older takes keep their job keys
                take["delivery"] = sel["delivery"]
            clip = enqueue(store, "film_clip", take, [still, voice])
            check_payload = audio_payload(take, sel)
            check = enqueue(store, "film_check", check_payload, [clip, voice] if sel.get("audio_revision") else [clip])
            if sel["take_approved"]:
                manifest = read(project.path(store.get(check).checkpoint["manifest"]))
                selected.append({"scene": scene, "shot": sid, "take": sel["take_approved"], "check_job": check,
                                 "seconds": spec["seconds"], "voice_seconds": manifest.get("voice_duration", spec["seconds"]),
                                 "voice_offset": manifest.get("voice_offset", 0),
                                 "dialogue": spec.get("dialogue", "")})
    if len(selected) != sum(1 for _ in project.shots()):
        return
    freeze_export(project, store, state, selected)


def revoice(project, scene, shot, selection, action, voice):
    """A new voice for the same line: an audio-only revision. The approved still and Flow video stay; only the
    voice and the reviewed clip (film_voice, film_check) are made again, and the clip needs approving again."""
    target = audio_payload(take_payload(project, scene, shot, selection), selection)
    selection.update(audio_revision=next_id(selection["audio_revision"]) if selection.get("audio_revision") else "v001",
                     take_approved=None)
    record(project.selection_path(scene, shot), selection, action, voice, target)


def freeze_export(project, store, state, selected):
    fingerprint = object_hash(selected)
    current = state.get("export")
    if current and current["input_hash"] == fingerprint:
        rev = current["version"]
    else:
        rev = next_id(current["version"]) if current else "v001"
        state["export"] = {"version": rev, "input_hash": fingerprint, "approved": False}
        save(project.folder / "episode.json", state)
    manifest = {"shots": selected, "input_hash": fingerprint}
    immutable(project.export_dir(rev) / "selection.json", manifest)
    enqueue(store, "film_merge", {**base(project), "version": rev, "input_hash": fingerprint}, [s["check_job"] for s in selected])


def approve_plan(project, store, expected):
    with project.lock():
        state = project.state()
        if not replay(state, expected, "approve-plan", ""):
            if state["approved"]:
                raise ValueError("Plan already approved")
            pending = project.folder / "pending_plan.json"
            if pending.exists() and read(pending)["version"] != state["version"]:
                raise ValueError("A new screenplay revision is being prepared. Refresh after planning finishes.")
            if not completed(store, "film_plan", {**base(project), "version": state["version"]}):
                raise ValueError("Planning job has not finished")
            state["approved"] = True
            record(project.folder / "episode.json", state, "approve-plan", "")
        sync(project, store)


def screenplay_feedback(project, store, scene, shot, expected, shot_revision, feedback):
    feedback = feedback.strip()
    if not feedback:
        raise ValueError("Enter screenplay feedback")
    with project.lock():
        state = project.state()
        action = f"screenplay-feedback:{scene}/{shot}"
        if not replay(state, expected, action, feedback):
            if not any(s == scene and item["id"] == shot for s, item in project.shots()):
                raise ValueError("Shot is not in this screenplay")
            sel = project.selection(scene, shot)
            if sel["revision"] != shot_revision:
                raise ValueError("Shot changed. Refresh before leaving feedback.")
            target = {**shot_payload(project, scene, shot, sel), "shot_revision": shot_revision}
            record(project.folder / "episode.json", state, action, feedback, target)


def edit_screenplay_shot(project, store, scene, shot, expected, changes):
    from tellio.film.planning import validate_shot

    fields = {"still", "motion", "seconds", "dialogue", "dialogue_zh", "speaker", "delivery", "continues_from", "assets"}
    if not changes or set(changes) - fields:
        raise ValueError("Unsupported screenplay edit")
    feedback = "\n".join(f"{field}: {value}" for field, value in sorted(changes.items()))
    with project.lock():
        sel, state = project.selection(scene, shot), project.state()
        if not replay(sel, expected, "edit-screenplay", feedback):
            if (project.folder / "pending_plan.json").exists():
                raise ValueError("A new screenplay revision is being prepared. Refresh after planning finishes.")
            plan = project.plan()
            order = [f"{s}/{item['id']}" for s, item in project.shots()]
            index = order.index(f"{scene}/{shot}")
            spec = with_audio_line(with_chinese(project.spec(scene, shot, sel["version"]), sel), sel)
            spec.setdefault("speaker", "")
            spec.setdefault("dialogue_zh", "")
            if "continues_from" in sel:   # a link chosen on a still change is the shot's current continuity
                spec["continues_from"] = sel["continues_from"] or None
            if "continues_from" not in spec:
                spec["continues_from"] = order[index - 1] if index and order[index - 1].startswith(scene + "/") else None
            if spec["speaker"]:
                spec["delivery"] = sel.get("delivery") or spec.get("delivery", "speech")
            updated = {**spec, **changes}
            updated["continues_from"] = updated.get("continues_from") or None
            if not spec["speaker"]:
                spec.pop("delivery", None)
            if not updated.get("speaker"):
                updated.update(speaker="", dialogue_zh="")
                updated.pop("delivery", None)
            ids = {a["id"] for a in plan["assets"]}
            characters = {a["id"]: a.get("name", "") for a in plan["assets"] if a["category"] == "characters"}
            validate_shot(updated, scene, ids, characters, set(order[:index]))
            changed = {field for field in fields if spec.get(field) != updated.get(field)}
            if not changed:
                return
            audio_only = (changed <= {"dialogue", "dialogue_zh"} and (not spec["speaker"] or spec.get("delivery") == "thought")
                          and sel["still_approved"] and completed(store, "film_voice", shot_payload(project, scene, shot, sel)))
            if audio_only:
                thought_zh = updated["dialogue_zh"] if spec["speaker"] else None
                save_audio_revision(project, store, scene, shot, sel, state, updated["dialogue"], thought_zh,
                                    "edit-screenplay", feedback)
            else:
                target = take_payload(project, scene, shot, sel)
                rev = next_id(sel["version"])
                updated["version"] = rev
                immutable(project.shot_dir(scene, shot) / "specs" / f"{rev}.json", updated)
                sel.update(version=rev, keyframe="k001", take="t001", still_approved=None, take_approved=None,
                           feedback="", still_feedback="")
                for field in ("delivery", "audio_revision", "narration", "thought", "thought_zh", "dialogue_zh", "upscale",
                              "continues_from"):
                    sel.pop(field, None)
                if "assets" in changed:
                    sel.pop("reference_assets", None)
                record(project.selection_path(scene, shot), sel, "edit-screenplay", feedback, target)
            if state.get("export"):
                state["export"]["approved"] = False
            record(project.folder / "episode.json", state, f"screenplay-edit:{scene}/{shot}", feedback,
                   {**shot_payload(project, scene, shot, sel), "shot_revision": expected + 1})
        sync(project, store)


def review_asset(project, store, asset_id, expected, verdict, feedback="", voice=None):
    with project.lock():
        state = project.state()
        asset = next(a for a in review_assets(project.current_plan()) if a["id"] == asset_id)
        action = f"asset:{asset_id}:{verdict}" + (f":{voice}" if voice else "")
        if not replay(state, expected, action, feedback):
            selected = state["assets"][asset_id]
            if selected["approved"] and verdict == "approve":
                raise ValueError("Asset already approved for this episode")
            item, _ = result(store, asset_kind(asset), asset_payload(project, asset, selected), project)
            if verdict == "approve":
                selected["approved_media"] = asset_media(project, asset, item)
                selected["approved"] = item["artifact"]
                if asset["category"] in ("characters", "narration"):
                    approve_voice(selected, voice, item)
                with project.series_lock():
                    save(project.asset_dir(asset, selected["version"]).parent / "approved.json",
                         {"asset_hash": object_hash(asset), "selection": selected})
            elif verdict == "reject" and (feedback.strip() or (voice and voice != item.get("voice"))):
                if selected["approved"]:
                    # A new candidate for an approved reference: it needs approving again, and shot work that
                    # waits for every reference waits again. Forget the saved approval so a plan rebuild does too.
                    selected.update(approved=False)
                    selected.pop("approved_media", None)
                    with project.series_lock():
                        (project.asset_dir(asset, selected["version"]).parent / "approved.json").unlink(missing_ok=True)
                if voice:
                    if asset["category"] not in ("characters", "narration") or voice not in voice_options():
                        raise ValueError("Invalid character voice")
                    selected["voice"] = voice
                selected.pop("candidate_voice", None)
                with project.series_lock():
                    if feedback.strip():
                        selected.pop("visual_source", None)
                    elif asset["category"] == "characters":
                        selected["visual_source"] = selected["version"]
                    selected.update(version=project.reserve_asset(asset), feedback=feedback)
            else:
                raise ValueError("Choose approve or reject with feedback")
            record(project.folder / "episode.json", state, action, feedback, {"asset": asset_id, "artifact": item["artifact"]})
        sync(project, store)


def approve_voice(selected, voice, manifest):
    """Approve a reference with the voice picked on the page (heard as its saved sample), else the one already
    chosen, else the candidate's. The shots are voiced by this name."""
    voice = voice or selected.get("voice")
    made_with = manifest.get("voice") or selected.get("candidate_voice") or voice
    selected["voice"] = made_with
    selected.pop("candidate_voice", None)
    if voice and voice != made_with:
        if voice not in voice_options():
            raise ValueError("Invalid character voice")
        selected.update(voice=voice, candidate_voice=made_with)


def set_voice(project, store, asset_id, voice):
    """Use a voice for a character or the narrator at once, heard on the page as its saved sample: no new
    candidate and no approval. An approved reference keeps its approval; sync re-voices its shots."""
    with project.lock():
        state = project.state()
        asset = next(a for a in review_assets(project.current_plan()) if a["id"] == asset_id)
        if asset["category"] not in ("characters", "narration") or voice not in voice_options():
            raise ValueError("Invalid character voice")
        selected = state["assets"][asset_id]
        made_with = asset_payload(project, asset, selected)["voice"]   # the job's input stays as it was
        if voice != selected.get("voice", made_with):
            selected["voice"] = voice
            selected.pop("candidate_voice", None)
            if voice != made_with:
                selected["candidate_voice"] = made_with
            if selected["approved"]:
                with project.series_lock():
                    save(project.asset_dir(asset, selected["version"]).parent / "approved.json",
                         {"asset_hash": object_hash(asset), "selection": selected})
            # A voice choice is not a review: it leaves the revision alone, so an open page can still approve.
            save(project.folder / "episode.json", state)
        sync(project, store)


def approve_assets(project, store, expected, asset_ids, voices=None):
    asset_ids = sorted(set(asset_ids))
    if not asset_ids:
        raise ValueError("Select references for approval")
    action = "approve-assets:" + ",".join(asset_ids)
    with project.lock():
        with project.series_lock():
            state = project.state()
            if not replay(state, expected, action, ""):
                assets = {a["id"]: a for a in review_assets(project.current_plan())}
                targets = []
                for asset_id in asset_ids:
                    asset = assets[asset_id]
                    selected = state["assets"][asset_id]
                    if selected["approved"]:
                        raise ValueError("Reference already approved")
                    manifest, _ = result(store, asset_kind(asset), asset_payload(project, asset, selected), project)
                    items = asset_media(project, asset, manifest)
                    targets.append((asset, selected, manifest, items))
                for asset, selected, manifest, items in targets:
                    selected["approved"] = manifest["artifact"]
                    selected["approved_media"] = items
                    if asset["category"] in ("characters", "narration"):
                        approve_voice(selected, (voices or {}).get(asset["id"]), manifest)
                    save(project.asset_dir(asset, selected["version"]).parent / "approved.json",
                         {"asset_hash": object_hash(asset), "selection": selected})
                record(project.folder / "episode.json", state, action, "", {"assets": asset_ids})
        sync(project, store)


def check_continuity(project, scene, shot, value):
    """value: "scene/shot" of an earlier shot, or "" when this shot starts a new moment."""
    earlier = [f"{sc}/{sh['id']}" for sc, sh in project.shots()]
    if value and (value not in earlier or earlier.index(value) >= earlier.index(f"{scene}/{shot}")):
        raise ValueError("continues_from must name an earlier shot")


def prepare_still(project, store, scene, shot, expected, verdict, feedback, reference_ids=None, continues_from=None):
    sel = project.selection(scene, shot)
    action = f"still:{verdict}"
    if replay(sel, expected, action, feedback):
        previous = next(r for r in sel["reviews"] if r["expected_revision"] == expected)
        if previous["target"].get("reference_assets") != reference_ids:
            raise ValueError("Review revision already used with different references")
        return None
    if sel["still_approved"] and verdict != "redo":
        raise ValueError("Use storyboard revision to change an approved shot")
    if verdict == "redo" and not sel["still_approved"]:
        raise ValueError("Only an approved still is redone; reject the still instead")
    payload = candidate(project, scene, shot, sel)
    item, _ = result(store, "film_keyframe", payload, project)
    if verdict == "approve":
        if reference_ids is not None or continues_from is not None:
            raise ValueError("Regenerate with the updated references before approving")
        audio, _ = result(store, "film_voice", audio_payload(shot_payload(project, scene, shot, sel), sel), project)
        seconds = project.spec(scene, shot, sel["version"])["seconds"]
        # The voice job fits a line up to 1.25x longer than its planned shot; a longer one is still too long here.
        limit = load_config("film.json").get("max_voice_speedup", 1.25)
        if audio["duration"] > seconds + 0.1:
            raise ValueError(f"The voice is {audio['duration']:.1f} s for a {seconds} s shot: fitting it needs more "
                             f"than {limit}x speed and would rush it. Shorten the line, or lengthen the shot.")
        sel["still_approved"] = {"artifact": item["artifact"], "input_hash": item["input_hash"], "revision": expected + 1}
    elif verdict in ("reject", "redo") and (feedback.strip() or reference_ids is not None or continues_from is not None):
        if continues_from is not None:
            # The linked shot's approved still goes to Flow with this one, for the same place, light and props.
            check_continuity(project, scene, shot, continues_from)
            sel["continues_from"] = continues_from
        if reference_ids is not None:
            assets = project.state()["assets"]
            allowed = {a["id"] for a in project.plan()["assets"] if assets[a["id"]]["approved"]}
            if not reference_ids or len(set(reference_ids)) != len(reference_ids) or set(reference_ids) - allowed:
                raise ValueError("Select unique approved character and location references")
            sel["reference_assets"] = reference_ids
        sel.update(keyframe=next_id(sel["keyframe"]), still_feedback=feedback)
        if verdict == "redo":
            # At the video step: the same version and voice, a new still to review, then a new take from it
            # (a fresh take id, so the earlier videos stay as they were).
            sel.update(still_approved=None, take_approved=None, take=next_id(sel["take"]), feedback="")
            state = project.state()
            if state.get("export") and state["export"]["approved"]:
                state["export"]["approved"] = False
                save(project.folder / "episode.json", state)
    else:
        raise ValueError("Choose approve or reject with feedback")
    target = {**payload, "artifact": item["artifact"]}
    if reference_ids is not None and verdict in ("reject", "redo"):
        target["reference_assets"] = reference_ids
    if continues_from is not None and verdict in ("reject", "redo"):
        target["continues_from"] = continues_from
    return sel, target


def review_stills(project, store, scene, reviews):
    with project.lock():
        pending = []
        for item in reviews:
            shot, expected, verdict, feedback = item["shot"], item["expected_revision"], item["verdict"], item.get("feedback", "")
            prepared = prepare_still(project, store, scene, shot, expected, verdict, feedback, item.get("reference_assets"),
                                     item.get("continues_from"))
            if prepared is not None:
                sel, target = prepared
                pending.append((shot, sel, verdict, feedback, target))
        if len({p[0] for p in pending}) != len(pending):
            raise ValueError("Duplicate shot in scene approval")
        for shot, sel, verdict, feedback, target in pending:
            record(project.selection_path(scene, shot), sel, f"still:{verdict}", feedback, target)
        sync(project, store)


def review_take(project, store, scene, shot, expected, verdict, feedback="", delivery=None):
    if delivery and delivery not in DELIVERY:
        raise ValueError("Delivery must be speech or thought")
    with project.lock():
        sel = project.selection(scene, shot)
        action = f"take:{verdict}"
        if not replay(sel, expected, action, feedback):
            if sel["take_approved"] and verdict == "approve":
                raise ValueError("Take already approved")
            payload = take_payload(project, scene, shot, sel)
            item, _ = result(store, "film_check", audio_payload(payload, sel), project)
            if verdict == "approve":
                sel["take_approved"] = item["artifact"]
            elif verdict == "upscale":
                if sel.get("upscale") == "gpu":
                    raise ValueError("This video is already upscaled on the GPU")
                enqueue(store, "film_upscale", payload, priority=1)
            elif verdict == "reject" and feedback.strip():
                extra = sum(sum(event["verdict"] == "take:reject" for event in project.selection(s, sh["id"])["reviews"])
                            for s, sh in project.shots())
                if extra >= load_config("film.json")["max_extra_takes"]:
                    raise ValueError("Retake budget reached. Increase the approved budget in film.json.")
                # A retake may follow an approval: the new take needs approving again before export.
                sel.update(take=next_id(sel["take"]), feedback=feedback, take_approved=None)
                if delivery:
                    sel["delivery"] = delivery
                state = project.state()
                if state.get("export") and state["export"]["approved"]:
                    state["export"]["approved"] = False
                    save(project.folder / "episode.json", state)
            else:
                raise ValueError("Choose approve or reject with feedback")
            record(project.selection_path(scene, shot), sel, action, feedback,
                   {**audio_payload(payload, sel), "artifact": item["artifact"]})
        sync(project, store)


def revise_narration_audio(project, store, scene, shot, expected, narration):
    revise_audio_line(project, store, scene, shot, expected, narration)


def revise_thought_audio(project, store, scene, shot, expected, thought, thought_zh):
    if not thought_zh.strip():
        raise ValueError("Provide the Mandarin translation of the revised thought")
    revise_audio_line(project, store, scene, shot, expected, thought, thought_zh.strip())


def revise_audio_line(project, store, scene, shot, expected, dialogue, thought_zh=None):
    dialogue = dialogue.strip()
    if not dialogue:
        raise ValueError("Provide a Vietnamese voice line for the shot")
    action = "revise-thought" if thought_zh is not None else "revise-narration"
    feedback = dialogue if thought_zh is None else f"{dialogue}\nMandarin: {thought_zh}"
    with project.lock():
        sel = project.selection(scene, shot)
        if not replay(sel, expected, action, feedback):
            state = project.state()
            save_audio_revision(project, store, scene, shot, sel, state, dialogue, thought_zh, action, feedback)
        sync(project, store)


def save_audio_revision(project, store, scene, shot, sel, state, dialogue, thought_zh, action, feedback):
    spec = project.spec(scene, shot, sel["version"])
    if thought_zh is not None:
        speaker = spec.get("speaker")
        if not speaker or (sel.get("delivery") or spec.get("delivery")) != "thought":
            raise ValueError("Thought-only editing requires an existing inner monologue")
        if not state["assets"].get(speaker, {}).get("approved"):
            raise ValueError("Approve the character voice first")
        new_line = {"thought": dialogue, "thought_zh": thought_zh}
    else:
        if spec.get("speaker") and spec.get("dialogue", "").strip():
            raise ValueError("Narration-only editing is for narration or silent shots")
        if not state["assets"].get("narrator", {}).get("approved"):
            raise ValueError("Approve the narrator voice first")
        new_line = {"narration": dialogue}
    result(store, "film_voice", shot_payload(project, scene, shot, sel), project)
    target = audio_payload(take_payload(project, scene, shot, sel), sel)
    sel.update(**new_line, audio_revision=next_id(sel["audio_revision"]) if sel.get("audio_revision") else "v001",
               take_approved=None)
    record(project.selection_path(scene, shot), sel, action, feedback, target)
    if state.get("export"):
        state["export"]["approved"] = False
        save(project.folder / "episode.json", state)


def revise_still(project, store, scene, shot, expected, feedback, changes=None):
    if not feedback.strip():
        raise ValueError("Describe the storyboard change")
    with project.lock():
        sel = project.selection(scene, shot)
        if not replay(sel, expected, "revise-storyboard", feedback):
            spec = with_audio_line(project.spec(scene, shot, sel["version"]), sel)
            target = take_payload(project, scene, shot, sel)
            rev = next_id(sel["version"])
            spec["version"] = rev
            spec["still"] += "\nRevision: " + feedback
            for field, value in (changes or {}).items():
                if field not in ("seconds", "dialogue", "motion", "speaker", "delivery", "continues_from"):
                    raise ValueError("Unsupported shot revision")
                if field == "seconds" and not 1 <= value <= 10:
                    raise ValueError("Shot must be 1–10 seconds")
                if field == "dialogue" and not value.strip():
                    raise ValueError("Each shot must contain speaking, thinking, or narration")
                if field == "continues_from":
                    check_continuity(project, scene, shot, value)
                    spec["continues_from"] = value or None
                    continue
                if field == "delivery" and value not in DELIVERY:
                    raise ValueError("Delivery must be speech or thought")
                if field == "speaker":
                    # A character speaks on camera; "" makes the line narration (no one speaks on camera).
                    if value and value not in {a["id"] for a in project.plan()["assets"] if a["category"] == "characters"}:
                        raise ValueError("Shot speaker must be a series character")
                    spec.pop("speaker", None)
                    if value:
                        spec["speaker"] = value
                    continue
                spec[field] = value
            immutable(project.shot_dir(scene, shot) / "specs" / f"{rev}.json", spec)
            sel.update(version=rev, keyframe="k001", take="t001", still_approved=None, take_approved=None,
                       feedback="", still_feedback="")
            sel.pop("delivery", None)   # the new spec says it now
            sel.pop("continues_from", None)
            sel.pop("audio_revision", None)
            sel.pop("narration", None)
            if sel.pop("thought", None):
                sel.pop("dialogue_zh", None)
                sel.pop("thought_zh", None)
            if "dialogue" in (changes or {}):
                sel.pop("dialogue_zh", None)   # a Mandarin line added on review translated the old line
            record(project.selection_path(scene, shot), sel, "revise-storyboard", feedback, target)
            state = project.state()
            if state.get("export"):
                state["export"]["approved"] = False
                save(project.folder / "episode.json", state)
        sync(project, store)


def approve_export(project, store, expected, export_version):
    with project.lock():
        state = project.state()
        if not replay(state, expected, f"export:{export_version}", ""):
            export = state.get("export")
            if not export or export["version"] != export_version or not all(
                    project.selection(s, sh["id"])["take_approved"] for s, sh in project.shots()):
                raise ValueError("Export is out of date")
            item, _ = result(store, "film_merge", {**base(project), "version": export_version}, project)
            export.update(approved=True, approved_at=time.time())
            record(project.folder / "episode.json", state, f"export:{export_version}", "", item["artifact"])


def upload_export(project, store, expected, export_version, playlist_id="", playlist_name=""):
    """The final panel's "Upload to YouTube": approve the export and queue its upload.
    A failed upload stays queued; the dispatcher retries it when eligible."""
    playlist_id, playlist_name = playlist_id.strip(), playlist_name.strip()
    if bool(playlist_id) == bool(playlist_name):
        raise ValueError("Pick a playlist or name a new one")
    state = project.state()
    export = state.get("export") or {}
    if not export.get("approved"):
        approve_export(project, store, expected, export_version)
    elif export["version"] != export_version:
        raise ValueError("Export is out of date")
    payload = {"film": True, **base(project), "version": export_version,
               **({"playlist_id": playlist_id} if playlist_id else {"playlist_name": playlist_name})}
    job_id, _ = store.add("ytb_clip_upload", payload, key=key("ytb_clip_upload", payload), priority=1)
    if store.get(job_id).payload != payload:
        raise ValueError("This export is already queued for upload")
    # The video goes up through the API (quota); its thumbnail, playlist and subtitles follow through Studio.
    store.add("ytb_metadata_upload", payload, key=key("ytb_metadata_upload", payload),
              depends_on=[job_id], priority=1)
    with project.lock():
        state = project.state()
        state["export"]["upload_job"] = job_id
        save(project.folder / "episode.json", state)


def job_media(project, job, manifest=None):
    """Expose completed, durable candidate phases while a reference job is still working."""
    if job.status == "done" and job.checkpoint.get("manifest"):
        if manifest is None:
            saved = project.path(job.checkpoint["manifest"])
            if not saved.exists():   # its output was deleted (a shot redone)
                return []
            manifest = read(saved)
        return [manifest["artifact"], *manifest.get("extras", [])]
    if job.kind == "film_reference":
        items = []
        for phase in ("front", "profile", "body"):
            progress = job.checkpoint.get(phase, {})
            if progress.get("stage") == "copied" and progress.get("manifest"):
                items.append(read(project.path(progress["manifest"]))["artifact"])
        return items
    return []


def artifact_paths(project, store):
    """Only media declared in durable film job manifests for this episode may be served."""
    paths = {}
    for job in store.all().values():
        if not job.kind.startswith("film_") or any(job.payload.get(k) != v for k, v in base(project).items()):
            continue
        for item in job_media(project, job):
            paths[object_hash(item["path"])] = item
    return paths


def cleanup(project, store, now=None):
    """14-day retention after final approval; keep current selections and export provenance."""
    now = now or time.time()
    with project.lock():
        export = project.state().get("export")
        if not export or not export.get("approved") or now - export["approved_at"] < load_config("film.json")["retention_days"] * 86400:
            return []
        keep = set()
        for export_manifest in project.folder.glob("out/v*/selection.json"):
            for shot in read(export_manifest)["shots"]:
                keep.add(project.path(shot["take"]["path"]).parent)
        for scene, shot in project.shots():
            sel = project.selection(scene, shot["id"])
            keep.add(project.take_dir(take_payload(project, scene, shot["id"], sel)))
            keep.add(project.check_dir(audio_payload(take_payload(project, scene, shot["id"], sel), sel)))
            keep.add(project.keyframe(candidate(project, scene, shot["id"], sel)))
            for event in sel["reviews"]:
                if event["verdict"] not in ("still:approve", "take:approve") or not event.get("target", {}).get("artifact"):
                    continue
                approved = project.path(event["target"]["artifact"]["path"])
                keep.add(approved.parent if event["verdict"] == "take:approve" else approved)
        for episode_state in project.series.glob("episodes/*/episode.json"):
            for asset in read(episode_state)["assets"].values():
                if asset["approved"]:
                    keep.add(project.path(asset["approved"]["path"]).parent)
        selections = project.state()["assets"]
        for asset in review_assets(project.current_plan()):
            if asset["id"] in selections:
                keep.add(project.asset_dir(asset, selections[asset["id"]]["version"]))
        removed = []
        for job in store.all().values():
            if job.kind not in ("film_clip", "film_check", "film_keyframe", "film_reference", "film_voice") or job.status != "done":
                continue
            if (any(job.payload.get(k) != v for k, v in base(project).items()) or not job.checkpoint.get("manifest")
                    or (job.kind == "film_voice" and job.payload.get("asset") != "narrator")):
                continue
            manifest = read(project.path(job.checkpoint["manifest"]))
            for item in [manifest["artifact"], *manifest.get("extras", [])]:
                path = project.path(item["path"])
                if path not in keep and path.parent not in keep and path.suffix in (".mp4", ".png", ".jpg", ".wav") and path.exists():
                    path.unlink()
                    if path.name == "preview.mp4":
                        preview_path(path).unlink(missing_ok=True)
                    removed.append(str(Path(item["path"])))
        return removed
