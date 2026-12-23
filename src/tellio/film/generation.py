"""Build pinned ComfyUI prompts, checkpoint submissions and publish verified output."""

import hashlib
import math
import re
from pathlib import Path

from PIL import Image

from tellio.adapters import comfyui, flow_browser, gpu
from tellio.adapters.config import ROOT, load_config
from tellio.adapters.ffmpeg import duration, part
from tellio.film.project import digest, object_hash, read, review_assets, save, with_chinese, with_audio_line
from tellio.film import upscale
from tellio.film.review import reference_bindings, reference_images


def replace(value, values):
    if isinstance(value, dict):
        return {key: replace(item, values) for key, item in value.items()}
    if isinstance(value, list):
        return [replace(item, values) for item in value]
    return values[value[1:]] if isinstance(value, str) and value.startswith("$") else value


def workflow(name, values, references=()):
    graph = replace(read(ROOT / "workflows" / "film" / name), values)
    if references:
        guider = graph["10"]["inputs"]
        for index, image in enumerate(references):
            n = 20 + index * 5
            graph[str(n)] = {"class_type": "LoadImage", "inputs": {"image": image}}
            graph[str(n + 1)] = {"class_type": "ImageScaleToTotalPixels", "inputs": {
                "image": [str(n), 0], "upscale_method": "area", "megapixels": 0.5, "resolution_steps": 1}}
            graph[str(n + 2)] = {"class_type": "VAEEncode", "inputs": {"pixels": [str(n + 1), 0], "vae": ["3", 0]}}
            for offset, role in [(3, "positive"), (4, "negative")]:
                graph[str(n + offset)] = {"class_type": "ReferenceLatent", "inputs": {
                    "conditioning": guider[role], "latent": [str(n + 2), 0]}}
                guider[role] = [str(n + offset), 0]
    return graph


def settings(job):
    cfg = load_config("film.json")
    values = {k: cfg[k] for k in ("width", "height", "fps")}
    values["seed"] = int(hashlib.sha256(job.key.encode()).hexdigest()[:15], 16)
    values["prefix"] = f"tellio/{job.id}/{values['seed']}"
    return cfg, values


class LocalFallback(RuntimeError):
    """Retry using the existing ComfyUI worker and GPU admission checks."""


def provider(cfg, progress, video=False):
    if progress.get("provider"):
        return progress["provider"]
    if progress.get("input_hash"):
        return "local"
    return cfg.get("video_provider" if video else "image_provider", "local")


def generation_routes(job, cfg):
    """Providers needed by the candidate's unfinished image or video generation phases."""
    if job.kind == "film_reference":
        if job.payload.get("visual_source"):
            return set()
        names = ("front", "profile", "body") if "voice" in job.payload else ("front",)
        phases = (job.checkpoint.get(name, {}) for name in names)
        return {provider(cfg, phase) for phase in phases if phase.get("stage") not in ("copied", "reused")}
    return {provider(cfg, job.checkpoint, job.kind == "film_clip")}


def uses_local(job, cfg):
    return "local" in generation_routes(job, cfg)


def render_flow(project, target, manifest_path, cfg, values, refs, seconds, progress, checkpoint):
    video = seconds is not None
    model = cfg["flow_video_model" if video else "flow_image_model"]
    resolution = cfg["flow_video_resolution" if video else "flow_image_resolution"]
    aspect = "9:16" if values["height"] > values["width"] else "16:9"
    duration = None
    prompt = values["prompt"]
    if video:
        duration = max(3, math.ceil(seconds))
        if "Veo" in model:
            duration = next((n for n in (4, 6, 8) if n >= seconds), 0)
            if not duration:
                raise flow_browser.Unavailable("Veo Lite cannot render the planned duration")
        prompt += " Use the approved image as the exact first frame. One continuous shot. No added speech or music."
    generation = {"prompt": prompt, "model": model, "aspect": aspect, "resolution": resolution, "seconds": duration}
    ref_hashes = [digest(path) for path in refs]
    fingerprint = object_hash({"generation": generation, "references": ref_hashes})
    if manifest_path.exists():
        existing = read(manifest_path)
        if existing["input_hash"] != fingerprint:
            raise ValueError("Flow generation inputs changed")
        project.verify(existing["artifact"])
    else:
        if progress.get("input_hash") not in (None, fingerprint):
            raise ValueError("Flow generation inputs changed during retry")
        target.parent.mkdir(parents=True, exist_ok=True)
        # One shared Flow project (flow_project_url, e.g. TellioProject); each job is a new chat in it.
        project_url = progress.get("flow_project_url") or cfg.get("flow_project_url")
        asset = progress.get("flow_asset")
        sized = progress.get("upscale")
        if not target.exists():
            with flow_browser.connection(cfg["flow_cdp_url"]) as client:
                project_url = client.open_project(project_url)
                checkpoint(provider="flow", input_hash=fingerprint, flow_project_url=project_url)
                if not asset:
                    before, submitted = progress.get("flow_before"), False
                    if before is None:
                        before = client.prepare(prompt, refs, video=video, model=model, aspect=aspect,
                                                resolution=resolution, seconds=duration)
                        # Capture the exact visible project baseline before clicking
                        # Generate. An interrupted click is reconciled, never repeated.
                        checkpoint(stage="submitting", flow_before=before)
                        client.submit()
                        submitted = True
                    asset = client.wait(before, video=video, timeout=cfg["flow_timeout_seconds"], submitted=submitted)
                    checkpoint(stage="downloading", flow_asset=asset)
                if video and "/edit/" not in asset:   # a permanent link: the 1080p can be fetched again later
                    asset = client.media_link(asset)
                    checkpoint(flow_asset=asset)
                temporary = part(target)
                if video:   # kept at 1080p: Flow's free upscale, or the GPU when Flow charges for it
                    sized = upscale.download_1080(client, asset, temporary, cfg, values["prefix"],
                                                  target.with_name(target.stem + "-720p.mp4"))
                    checkpoint(upscale=sized)
                else:
                    client.download(asset, temporary, resolution)
            if video:
                from tellio.adapters.ffmpeg import duration as media_duration, info
                if not media_duration(temporary) or "Video:" not in info(temporary) or media_duration(temporary) < seconds - 0.15:
                    raise flow_browser.Unavailable("Flow returned a video shorter than the approved shot")
            else:
                with Image.open(temporary) as image:
                    if image.format != "PNG":
                        image.load()
                        image.save(temporary, format="PNG")
                    else:
                        image.verify()
            temporary.replace(target)
        save(manifest_path, {"artifact": project.manifest(target), "input_hash": fingerprint, "provider": "flow",
                             "generation": generation, "reference_hashes": ref_hashes, "flow_project_url": project_url,
                             "flow_asset": asset, **({"upscale": sized} if video else {})})
    checkpoint(stage="copied", provider="flow", manifest=project.relative(manifest_path), output=project.relative(target),
               input_hash=fingerprint)


def render(project, job, ctx, target, manifest_path, prompt, refs=(), seconds=None, phase=None):
    progress = job.checkpoint if phase is None else job.checkpoint.get(phase, {})

    def checkpoint(**fields):
        if phase is None:
            ctx.save(**fields)
        else:
            progress.update({key: value for key, value in fields.items() if value is not None})
            for key, value in fields.items():
                if value is None:
                    progress.pop(key, None)
            ctx.save(**{phase: progress})

    cfg, values = settings(job)
    values["prompt"] = prompt
    if phase:
        values["prefix"] += "/" + phase
        values["seed"] += {"profile": 1, "body": 2}.get(phase, 0)
        if phase == "body":
            values["width"], values["height"] = values["height"], values["width"]
    route = provider(cfg, progress, seconds is not None)
    if manifest_path.exists() and not progress.get("provider") and not progress.get("input_hash"):
        route = read(manifest_path).get("provider", "local")
    if route == "flow":
        try:
            render_flow(project, target, manifest_path, cfg, values, refs, seconds, progress, checkpoint)
        except (flow_browser.Unavailable, TimeoutError) as error:
            if isinstance(error, (flow_browser.NotStarted, flow_browser.Lost)):
                # Nothing was made, or Flow refused it: forget the baseline so the next attempt clicks Generate
                # again. A kept baseline made 22 Dec's retries of refused clips wait on a stale project grid and
                # fail at once with "multiple unexpected candidates".
                checkpoint(flow_before=None, stage=None)
            if isinstance(error, (TimeoutError, flow_browser.NotStarted)) and job.attempts < 2:
                raise   # one more try first: Flow sometimes drops or delays a request
            if not cfg.get("gpu_fallback", True):
                # config/film.json "gpu_fallback": false keeps Flow failures failed instead of rendering locally.
                raise ValueError(f"Flow failed and GPU fallback is off: {error}") from error
            checkpoint(provider="local", stage="fallback", input_hash=None, fallback_reason=str(error))
            raise LocalFallback(str(error)) from error
        return
    if route != "local":
        raise ValueError(f"Unknown film generation provider {route!r}")
    mode = "wan-ti2v.api.json" if seconds is not None else "flux-klein.api.json"
    if seconds is not None:
        # Wan requires a frame count of 4n+1. Export trims to the planned duration.
        values["frames"] = 4 * math.ceil(seconds * cfg["fps"] / 4) + 1
    ref_hashes = [digest(path) for path in refs]
    input_hash = object_hash({"values": values, "references": ref_hashes, "workflow": digest(ROOT / "workflows" / "film" / mode)})
    if manifest_path.exists():
        existing = read(manifest_path)
        if existing["input_hash"] != input_hash:
            raise ValueError("Generation inputs changed")
        project.verify(existing["artifact"])
        checkpoint(stage="copied", manifest=project.relative(manifest_path), output=existing["artifact"]["path"], input_hash=input_hash)
        return
    old_hash = progress.get("input_hash")
    if old_hash and old_hash != input_hash:
        raise ValueError("Generation inputs changed during retry")
    target.parent.mkdir(parents=True, exist_ok=True)
    token = f"tellio-{job.id}-{input_hash}-{progress.get('submission', 0)}"
    with comfyui.connection(cfg["comfy_port"]) as client:
        prompt_id = progress.get("prompt_id") or client.find(token)
        if prompt_id is None:
            images = [client.upload(path, f"tellio/{job.id}/{i}") for i, path in enumerate(refs)]
            if seconds is not None:
                values["image"] = images[0]
                graph = workflow(mode, values)
            else:
                graph = workflow(mode, values, images)
            checkpoint(stage="submitting", input_hash=input_hash)
            prompt_id = client.post("prompt", {"prompt": graph, "client_id": token})["prompt_id"]
        checkpoint(stage="rendering", prompt_id=prompt_id, input_hash=input_hash)
        try:
            output = client.wait(prompt_id, cfg["comfy_timeout_seconds"])
        except (LookupError, comfyui.RenderFailed):
            checkpoint(prompt_id=None, stage="retry-render", submission=progress.get("submission", 0) + 1)
            raise
        client.download(output, target)
        client.post("free", {"unload_models": True, "free_memory": True})
    if seconds is None:
        with Image.open(target) as image:
            image.verify()
    manifest = {"artifact": project.manifest(target), "input_hash": input_hash, "prompt_id": prompt_id, "provider": "local",
                "generation": values, "reference_hashes": ref_hashes, "workflow": mode}
    save(manifest_path, manifest)
    checkpoint(stage="copied", manifest=project.relative(manifest_path), output=project.relative(target), input_hash=input_hash)


def reference_image(project, job, ctx, asset, directory, phase, prompt, refs=()):
    target = directory / f"{phase}.png"
    manifest_path = target.with_suffix(".json")
    source_version = job.payload.get("visual_source")
    if not source_version:
        render(project, job, ctx, target, manifest_path, prompt, refs, phase=phase)
        return read(manifest_path)

    # A voice-only candidate keeps the earlier pictures: it points at the same files, so shots that already use
    # them see no change in their image job's input.
    source = read(project.asset_dir(asset, source_version) / f"{phase}.json")
    project.verify(source["artifact"])
    save(manifest_path, source)
    ctx.save(**{phase: {"stage": "reused", "manifest": project.relative(manifest_path),
                        "output": source["artifact"]["path"], "input_hash": source["input_hash"]}})
    return source


def approved_reference(project, payload):
    """The approved reference this job's version already holds (a series character reused by a new episode):
    the job only records it, without Flow or the GPU. None when there is something to generate."""
    asset = next(a for a in project.plan()["assets"] if a["id"] == payload["asset"])
    selected = project.state()["assets"][asset["id"]]
    manifest = project.asset_dir(asset, payload["version"]) / "manifest.json"
    if selected["version"] != payload["version"] or not selected["approved"] or not manifest.is_file():
        return None
    existing = read(manifest)
    return (manifest, existing) if existing["artifact"] == selected["approved"] else None


def reference(project, job, ctx):
    p = job.payload
    asset = next(a for a in project.plan()["assets"] if a["id"] == p["asset"])
    state = project.state()
    selected = state["assets"][asset["id"]]
    if selected["version"] != p["version"]:
        raise ValueError("Reference candidate is superseded")
    directory = project.asset_dir(asset, p["version"])
    reused = approved_reference(project, p)
    if reused:
        manifest, existing = reused
        project.verify(existing["artifact"])
        ctx.save(stage="reused", manifest=project.relative(manifest), output=existing["artifact"]["path"],
                 input_hash=existing["input_hash"])
        return
    prompt = job.checkpoint.get("reference_prompt")
    if prompt is None:
        style = project.plan()["style"] if job.checkpoint.get("front", {}).get("input_hash") else film_style(project)
        prompt = sentences(style, asset["prompt"], p.get("feedback", ""))
        if asset["category"] == "characters":
            prompt = (sentences("Realistic live-action Chinese drama casting reference", asset["prompt"], p.get("feedback", ""))
                      + " Give this exact person the individual facial features described, not a generic idealised face. "
                      f"{REALISM} "
                      "Straight-on head and shoulders, clearly visible face, neutral studio background, "
                      "natural light, no supernatural effects.")
        ctx.save(reference_prompt=prompt)
    front = directory / "front.png"
    manifest = reference_image(project, job, ctx, asset, directory, "front", prompt)
    if asset["category"] == "characters":
        profile_prompt = ("Realistic live-action casting photograph of the identical person and outfit in the supplied image, "
                          "clear side-profile portrait, neutral studio background and natural light, no supernatural effects.")
        profile = reference_image(project, job, ctx, asset, directory, "profile", profile_prompt, [front])
        body_prompt = ("Realistic live-action casting photograph. Identical person, face, hair and outfit from supplied portrait. "
                       "Full-length standing casting reference, head to shoes fully visible, "
                       "neutral studio background, natural body proportions, no supernatural effects.")
        body = reference_image(project, job, ctx, asset, directory, "body", body_prompt, [front])
        # Pictures only: the voice is picked on the review page from each voice's saved sample.
        manifest["extras"] = [profile["artifact"], body["artifact"]]
        manifest.update(profile=profile, body=body, voice=p["voice"], voice_sample=p["voice_sample"])
    path = directory / "manifest.json"
    save(path, manifest)
    ctx.save(stage="copied", manifest=project.relative(path), output=project.relative(front), input_hash=manifest["input_hash"])


def film_style(project):
    # Legacy screenplays sometimes put a story-specific visual effect into the series style.
    # The shot specification controls whether that effect is visible.
    return ", ".join(part for part in project.plan()["style"].split(", ") if not re.search(r"\baura\b", part, re.I))


def shot_description(spec):
    return re.sub(r"\b(?:no|without) (?:visible )?aura\b", "clear air and ordinary natural lighting", spec["still"], flags=re.I)


def film_context(project):
    """The film's context.json (ai-films/<story>/context.json): facts every Flow prompt states first, in order,
    such as {"Country": "China", "Language": "Mandarin Chinese"}. A film without one states none."""
    path = project.series / "context.json"
    return read(path) if path.is_file() else {}


def context_block(context):
    if not context:
        return ""
    return "Context:\n" + "\n".join(f"{i}. {key}: {value}" for i, (key, value) in enumerate(context.items(), 1)) + "\n"


def sentences(*parts):
    """The non-empty parts as sentences, each ending in one full stop: no ". ." between them."""
    return " ".join(part.strip().rstrip(".") + "." for part in parts if part and part.strip())


# Photographic detail image models leave out unless asked; no "4K, masterpiece" filler.
REALISM = ("Photographic realism: natural skin texture with pores and fine lines, real fabric with seams and creases, "
           "correct hands. No airbrushed or plastic-looking skin.")


def storyboard_prompt(project, spec, references, feedback="", continuity=None):
    lines = [film_style(project), *filter(None, [context_block(film_context(project)).strip()]),
             f"Shot: {shot_description(spec)}.", "Use the attached reference images as follows:"]
    for binding in reference_bindings(project, references):
        role = (f"Keep this person's face exactly as in Image {binding['index']}, with the same hair, age and clothing."
                if binding["category"] == "characters" else "Preserve this location's period, layout and furnishings.")
        lines.append(f"Image {binding['index']} — {binding['name']} ({binding['view']}): {binding['description']} {role}")
    if continuity:
        lines.append(f"Image {len(references) + 1} — the previous shot ({continuity}): this shot continues it. Keep the same "
                     "place, time of day, lighting, clothing, injuries, bandages and props; change only the framing "
                     "and action this shot describes. Do not copy its composition.")
    lines.extend(["Compose one coherent cinematic frame. Each visible named character appears once with their own identity, "
                  "gender, age and wardrobe. Any background extras have distinct faces.",
                  REALISM,
                  "Follow the shot's framing, positions, pose, action, injuries and expression. "
                  "Use only the visual effects explicitly described for this shot."])
    if feedback:
        lines.append(f"Review correction: {feedback}")
    return "\n".join(lines)


def keyframe(project, job, ctx):
    p = job.payload
    spec = project.spec(p["scene"], p["shot"], p["version"])
    selected = project.selection(p["scene"], p["shot"])
    if "continues_from" in selected:   # the reviewer linked an earlier shot on a still change
        spec["continues_from"] = selected["continues_from"] or None
    assets = project.state()["assets"]
    approved = reference_images(spec, assets, selected.get("reference_assets"))
    if (not all(approved) or approved != p["references"] or selected["version"] != p["version"] or
            selected["keyframe"] != p["keyframe"]):
        raise ValueError("Reference approval or storyboard candidate is missing or superseded")
    references = list(p["references"])
    prompt = job.checkpoint.get("prompt")
    if prompt is None:
        # A render started before the new wrapper must resume with its original input hash.
        if job.checkpoint.get("input_hash"):
            prompt = (f"{project.plan()['style']}. Match the people and location in the reference images. "
                      f"{spec['still']}. {p.get('feedback', '')}")
        else:
            # The picture of the shot this one continues goes in last, so the scene stays the same across the cut.
            previous = continuity_still(project, p["scene"], {"id": p["shot"], **spec})
            if previous:
                ctx.save(continuity=previous)
            shot = continued_shot(project, p["scene"], {"id": p["shot"], **spec})
            prompt = storyboard_prompt(project, spec, with_room(references, previous), p.get("feedback", ""),
                                       "/".join(shot) if previous else None)
        ctx.save(prompt=prompt)
    previous = job.checkpoint.get("continuity")
    refs = [project.verify(item) for item in [*with_room(references, previous), *([previous] if previous else [])]]
    target = project.keyframe(p)
    render(project, job, ctx, target, target.with_suffix(".json"), prompt, refs)


# Flow's own sound is kept under our Vietnamese voice (thuyết minh), so ask for effects, never music or text.
SOUND = "Natural ambient sound and sound effects that match the scene. No music. No subtitles, captions or any on-screen text."
# Saying a voice "is heard" made Flow invent one: a Vietnamese voice-over in 003/001. Ask for no voice at all.
QUIET = f"The clip has no voice at all: no dialogue, no voice-over, no narration, no inner monologue. {SOUND}"


def speech_direction(spec, names, voice_seconds, delivery=None, language="Mandarin Chinese"):
    """Tell the video model who talks and in which language. Our Vietnamese voice goes on top at assembly
    (thuyết minh), so Flow's own voice is the original under the dub, as in a dubbed film.
    delivery: the retake's choice; otherwise the spec's ("speech" when an older plan has none).
    language: the film's context.json "Language". A voice Flow adds unasked then sounds like the original, not a second dub."""
    line = spec.get("dialogue", "").strip()
    speaker = names.get(spec.get("speaker"))
    chinese = spec.get("dialogue_zh", "").strip()

    accent = f"Any voice in this clip speaks {language}."
    if not line or not speaker:
        return f"No one speaks on camera; mouths stay closed. {QUIET} {accent}"
    # Lines are not quoted unless spoken on camera: Flow drew a quoted thought on screen as a subtitle (005/010).
    if spec["speaker"] not in spec.get("assets", [spec["speaker"]]):
        # A point-of-view or memory shot: the speaker is not in frame. Flow animated the only face it saw.
        if chinese:
            return (f"{speaker} is not in this shot; {speaker}'s voice is heard off camera, once, in {language}: {chinese} "
                    f"Everyone on screen keeps their mouth closed and does not speak. {SOUND}")
        return (f"{speaker} is not in this shot. Everyone on screen keeps their mouth closed and does not speak. "
                f"{QUIET} {accent}")
    if (delivery or spec.get("delivery", "speech")) == "thought":
        # A thought gets no words, even with a Mandarin line: given words as an "inner voice", Flow lip-synced them
        # on the only face in frame (0004 007/004, three takes). Our Vietnamese voice carries the thought; QUIET
        # forbids any voice, so Flow does not invent one either (003/001).
        return (f"{speaker} is silent, lost in thought: his mouth stays closed and his lips do not move at any time. "
                f"The thought shows only in his eyes and expression. No one on screen speaks. {QUIET} {accent}")
    if chinese:
        # Flow speaks the line, so the lips move for real; our Vietnamese voice goes on top at assembly.
        return (f'On camera, {speaker} says this one line aloud in {language}, starting within the first second: '
                f'"{chinese}" Only {speaker} speaks; the line is said once, at a natural pace, then the mouth closes. '
                f"{SOUND}")
    end = "" if line[-1] in ".?!…" else "."   # an older plan with no Chinese line: mime the timing
    return (f'On camera, {speaker} speaks one short line in Vietnamese: "{line}"{end} {speaker}\'s lips and jaw move '
            f"naturally with the words from the first frame, for about {voice_seconds:.1f} s, then the "
            f"mouth closes. No other character speaks. {QUIET}")


def character_look(asset):
    """The casting description, as one phrase: "27-year-old Chinese male county clerk, ... dark trousers"."""
    text = re.sub(r"^(?:an?\s+)?(?:fictional\s+)?", "", asset["prompt"].strip(), flags=re.I)
    return text.split(". ")[0].rstrip(".")


def continued_shot(project, scene_id, spec):
    """The shot this one carries on from, as (scene, shot), or None when it starts a new moment.
    The plan's continues_from says so ("scene/shot", or null); without it, the previous shot in the same scene."""
    if "continues_from" in spec:
        return tuple(spec["continues_from"].split("/")) if spec["continues_from"] else None
    scene = next(s for s in project.plan()["scenes"] if s["id"] == scene_id)
    ids = [shot["id"] for shot in scene["shots"]]
    index = ids.index(spec["id"]) if spec.get("id") in ids else 0
    return (scene_id, ids[index - 1]) if index else None


def continuity_still(project, scene_id, spec):
    """The approved picture of the shot this one continues, or None. Raises when that picture is not approved yet."""
    previous = continued_shot(project, scene_id, spec)
    if not previous:
        return None
    approved = project.selection(*previous)["still_approved"]
    if not approved:
        raise Waiting(f"waits for the picture of {previous[0]}/{previous[1]} to be approved: this shot continues it")
    return approved["artifact"]


def with_room(references, continuity):
    """Flow takes four reference images: the continuity picture replaces a trailing full-body picture."""
    if continuity and len(references) >= 4 and Path(references[-1]["path"]).name == "body.png":
        return references[:-1]
    return references


class Waiting(Exception):
    """A job that cannot start yet; the dispatcher says why and leaves it pending."""


def shot_context(project, scene_id, spec):
    """What Flow needs beside the picture: where the shot sits, what just happened, and who is who."""
    plan = project.plan()
    scene = next(s for s in plan["scenes"] if s["id"] == scene_id)
    ids = [shot["id"] for shot in scene["shots"]]
    index = ids.index(spec["id"]) if spec.get("id") in ids else None
    lines = [f'Scene "{scene.get("title", scene_id)}"' + (f", shot {index + 1} of {len(ids)}." if index is not None else ".")]
    previous = continued_shot(project, scene_id, spec)
    if previous:
        lines.append(f"It continues straight on from shot {'/'.join(previous)}. "
                     "Preserve the place, time, lighting, clothing, injuries and props shown in the attached frame.")
    else:
        lines.append("It starts a new moment: it does not continue the previous shot.")
    # Google's Veo guide: when animating an image, describe the motion only; the picture already shows the shot.
    lines.append("The first frame is the attached image; do not change its people, place or framing except through "
                 "the action below. Use only the actions and visual effects specified for this shot throughout the clip.")
    people = [a for a in plan["assets"] if a["id"] in spec.get("assets", []) and a["category"] == "characters"]
    if people:
        lines.append("People: " + " ".join(f"{a.get('name', a['id'])} is the {character_look(a)}." for a in people))
    return " ".join(lines)


def clip(project, job, ctx):
    p = job.payload
    spec = project.spec(p["scene"], p["shot"], p["version"])
    # The exact approved still and current candidate are checked again at execution.
    with project.lock():
        selection = project.selection(p["scene"], p["shot"])
        if (selection["still_approved"] != p["approval"] or selection["version"] != p["version"] or
                selection["keyframe"] != p["keyframe"] or selection["take"] != p["take"]):
            raise ValueError("Shot approval is missing or superseded")
    if "continues_from" in selection:
        spec["continues_from"] = selection["continues_from"] or None
    still = project.verify(p["approval"]["artifact"])
    prompt = job.checkpoint.get("prompt")
    if prompt is None:
        style = project.plan()["style"] if job.checkpoint.get("input_hash") else film_style(project)
        names = {asset["id"]: asset["name"] for asset in project.plan()["assets"]}
        audio = project.audio(p)
        facts = film_context(project)
        speech = speech_direction(with_chinese(spec, selection), names, duration(audio) if audio.exists() else 0,
                                  p.get("delivery"), facts.get("Language", "Mandarin Chinese"))
        context = shot_context(project, p["scene"], {"id": p["shot"], **spec})
        correction = p.get("feedback", "").strip()
        prompt = f"{style}.\n{context_block(facts)}{context} Action: {spec['motion']}. {speech} Preserve cast identity and wardrobe."
        if correction:
            prompt += f" Required review correction (takes precedence over other shot instructions): {correction}"
        ctx.save(prompt=prompt)
    target = project.take_dir(p) / "clip.mp4"
    render(project, job, ctx, target, target.with_name("result.json"), prompt, [still], spec["seconds"])


def narrator_reference(project, job, ctx):
    payload = job.payload
    asset = next(a for a in review_assets(project.current_plan()) if a["id"] == payload["asset"])
    if project.state()["assets"][asset["id"]]["version"] != payload["version"]:
        raise ValueError("Narration candidate is superseded")
    directory = project.asset_dir(asset, payload["version"])
    audio = directory / "voice.wav"
    path = directory / "manifest.json"
    if path.exists():
        previous = read(path)
        project.verify(previous["artifact"])
        if previous["voice"] != payload["voice"] or previous["voice_sample"] != payload["voice_sample"]:
            raise ValueError("Narration reference inputs changed")
        ctx.save(stage="reused", manifest=project.relative(path), output=project.relative(audio), input_hash=previous["input_hash"])
        return
    if not audio.exists():
        gpu.run_module("tellio.film.voice_worker", ["--reference", project.story, project.episode, asset["id"], payload["version"],
                                                    payload["voice"], payload["voice_sample"]], gpu.RENDER_LOCK)
    from tellio.adapters.ffmpeg import duration
    length = duration(audio)
    if not length:
        raise ValueError("Narration voice sample is invalid")
    manifest = {"artifact": project.manifest(audio), "input_hash": object_hash(payload), "duration": length,
                "voice": payload["voice"], "voice_sample": payload["voice_sample"]}
    save(path, manifest)
    ctx.save(stage="copied", manifest=project.relative(path), output=project.relative(audio), input_hash=manifest["input_hash"])


def voice(project, job, ctx):
    p = job.payload
    if p.get("asset") == "narrator":
        return narrator_reference(project, job, ctx)
    spec = with_audio_line(project.spec(p["scene"], p["shot"], p["version"]), p)
    selection = project.selection(p["scene"], p["shot"])
    if (selection["version"] != p["version"] or selection.get("audio_revision") != p.get("audio_revision")
            or not all(a["approved"] for aid, a in project.state()["assets"].items() if aid != "narrator")):
        raise ValueError("Voice inputs are unapproved or superseded")
    audio = project.audio(p)
    voice_id = p.get("voice") or spec.get("voice") or load_config("film.json")["voice"]
    clone = ROOT / "voices" / f"{voice_id}.wav"
    fingerprint = object_hash({"spec": spec, "voice": voice_id, "config": load_config("voice.json"),
                               "voice_hash": digest(clone) if clone.exists() else None})
    if job.checkpoint.get("input_hash") not in (None, fingerprint):
        raise ValueError("Voice inputs changed during retry")
    ctx.save(input_hash=fingerprint)
    audio.parent.mkdir(parents=True, exist_ok=True)
    if not audio.exists():
        args = [project.story, project.episode, p["scene"], p["shot"], p["version"], voice_id]
        if p.get("audio_revision"):
            args.extend([p["audio_revision"], p.get("narration", ""), p.get("thought", ""), p.get("thought_zh", "")])
        gpu.run_module("tellio.film.voice_worker", args,
                       gpu.RENDER_LOCK)
    from tellio.adapters.ffmpeg import duration
    length = duration(audio)
    if length is None or length <= 0:
        raise ValueError("Generated voice file is invalid")
    # First fit: a line longer than its planned shot (4, 6, 8 s...) is sped up to it, at most 1.25x; a longer one
    # stays raw and still approval asks for a shorter line. film_check fits it again to the video Flow made.
    from tellio.film.assembly import fit_voice
    speed = 1.0
    try:
        fitted, length, speed = fit_voice(audio, length, spec["seconds"], audio.with_name("fitted.wav"))
        if fitted != audio:
            fitted.replace(audio)
    except ValueError:
        pass
    manifest = {"artifact": project.manifest(audio), "duration": length, "speed": speed, "input_hash": fingerprint}
    path = audio.with_suffix(".json")
    save(path, manifest)
    ctx.save(stage="copied", manifest=project.relative(path), output=project.relative(audio), input_hash=manifest["input_hash"])
