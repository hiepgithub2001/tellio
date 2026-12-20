"""Build pinned ComfyUI prompts, checkpoint submissions and publish verified output."""

import hashlib
import math

from PIL import Image

from tellio.adapters import comfyui, gpu
from tellio.adapters.config import ROOT, load_config
from tellio.film.project import digest, object_hash, read, save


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
        values["seed"] += 1 if phase == "profile" else 0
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
    manifest = {"artifact": project.manifest(target), "input_hash": input_hash, "prompt_id": prompt_id,
                "generation": values, "reference_hashes": ref_hashes, "workflow": mode}
    save(manifest_path, manifest)
    checkpoint(stage="copied", manifest=project.relative(manifest_path), output=project.relative(target), input_hash=input_hash)


def reference(project, job, ctx):
    p = job.payload
    asset = next(a for a in project.plan()["assets"] if a["id"] == p["asset"])
    state = project.state()
    selected = state["assets"][asset["id"]]
    if not state["approved"] or selected["version"] != p["version"]:
        raise ValueError("Reference candidate is unapproved or superseded")
    directory = project.asset_dir(asset, p["version"])
    approved = selected["approved"]
    if approved and (directory / "manifest.json").is_file():
        existing = read(directory / "manifest.json")
        if existing["artifact"] == approved:
            project.verify(existing["artifact"])
            ctx.save(stage="reused", manifest=project.relative(directory / "manifest.json"), output=approved["path"],
                     input_hash=existing["input_hash"])
            return
    prompt = f"{project.plan()['style']}. {asset['prompt']}. {p.get('feedback', '')}"
    front = directory / "front.png"
    render(project, job, ctx, front, directory / "front.json", prompt, phase="front")
    manifest = read(directory / "front.json")
    if asset["category"] == "characters":
        profile_prompt = f"{project.plan()['style']}. Identical person and outfit in the supplied image, clear side-profile portrait."
        render(project, job, ctx, directory / "profile.png", directory / "profile.json", profile_prompt, [front], phase="profile")
        profile = read(directory / "profile.json")
        manifest["extras"] = [profile["artifact"]]
        manifest["profile"] = profile
    path = directory / "manifest.json"
    save(path, manifest)
    ctx.save(stage="copied", manifest=project.relative(path), output=project.relative(front), input_hash=manifest["input_hash"])


def keyframe(project, job, ctx):
    p = job.payload
    spec = project.spec(p["scene"], p["shot"], p["version"])
    selected = project.selection(p["scene"], p["shot"])
    assets = project.state()["assets"]
    approved = [assets[aid]["approved"] for aid in spec["assets"]]
    if (not all(approved) or approved != p["references"] or selected["version"] != p["version"] or
            selected["keyframe"] != p["keyframe"]):
        raise ValueError("Reference approval or storyboard candidate is missing or superseded")
    refs = [project.verify(item) for item in p["references"]]
    prompt = f"{project.plan()['style']}. Match the people and location in the reference images. {spec['still']}. {p.get('feedback', '')}"
    target = project.keyframe(p)
    render(project, job, ctx, target, target.with_suffix(".json"), prompt, refs)


def clip(project, job, ctx):
    p = job.payload
    spec = project.spec(p["scene"], p["shot"], p["version"])
    # The exact approved still, current candidate, and pilot gate are checked again at execution.
    with project.lock():
        selection = project.selection(p["scene"], p["shot"])
        if (selection["still_approved"] != p["approval"] or selection["version"] != p["version"] or
                selection["keyframe"] != p["keyframe"] or selection["take"] != p["take"]):
            raise ValueError("Shot approval is missing or superseded")
        if not spec.get("pilot") and not all(project.selection(s, sh["id"])["take_approved"]
                                             for s, sh in project.shots() if sh.get("pilot")):
            raise ValueError("Three representative video takes must be approved first")
    still = project.verify(p["approval"]["artifact"])
    prompt = f"{project.plan()['style']}. {spec['motion']}. Preserve cast identity and wardrobe. {p.get('feedback', '')}"
    target = project.take_dir(p) / "clip.mp4"
    render(project, job, ctx, target, target.with_name("result.json"), prompt, [still], spec["seconds"])


def voice(project, job, ctx):
    p = job.payload
    spec = project.spec(p["scene"], p["shot"], p["version"])
    selection = project.selection(p["scene"], p["shot"])
    if selection["version"] != p["version"] or not all(a["approved"] for a in project.state()["assets"].values()):
        raise ValueError("Voice inputs are unapproved or superseded")
    audio = project.audio(p)
    voice_id = spec.get("voice") or load_config("film.json")["voice"]
    clone = ROOT / "voices" / f"{voice_id}.wav"
    fingerprint = object_hash({"spec": spec, "voice": voice_id, "config": load_config("voice.json"),
                               "voice_hash": digest(clone) if clone.exists() else None})
    if job.checkpoint.get("input_hash") not in (None, fingerprint):
        raise ValueError("Voice inputs changed during retry")
    ctx.save(input_hash=fingerprint)
    audio.parent.mkdir(parents=True, exist_ok=True)
    if not audio.exists():
        gpu.run_module("tellio.film.voice_worker", [project.story, project.episode, p["scene"], p["shot"], p["version"]],
                       gpu.RENDER_LOCK)
    from tellio.adapters.ffmpeg import duration
    length = duration(audio)
    if length is None or length <= 0:
        raise ValueError("Generated voice file is invalid")
    manifest = {"artifact": project.manifest(audio), "duration": length, "input_hash": fingerprint}
    path = audio.with_suffix(".json")
    save(path, manifest)
    ctx.save(stage="copied", manifest=project.relative(path), output=project.relative(audio), input_hash=manifest["input_hash"])
