"""FastAPI review API. Bind to loopback behind Tailscale Serve."""

import hashlib
import logging
import os
import subprocess
import sys
import tempfile
import time
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from threading import Lock

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, Field

from tellio.adapters.config import ROOT, load_config
from tellio.adapters.ffmpeg import ffmpeg
from tellio.film import generation, review
from tellio.film.project import Project, object_hash, read, review_assets
from tellio.kernel.paths import DATABASE, DISPATCH_LOG
from tellio.kernel.store import JobStore


@lru_cache(maxsize=128)
def image_preview(path, _version):
    """Keep small review images in memory, keyed by the source file version."""
    with Image.open(path) as image:
        image.thumbnail((768, 768), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.convert("RGB").save(buffer, format="WEBP", quality=82)
        return buffer.getvalue()


def video_preview(path, cache, fingerprint):
    """Create a small, seekable 480p copy for review playback."""
    version = path.stat()
    name = object_hash(["480p-v1", fingerprint, version.st_size, version.st_mtime_ns])
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = cache / f"{name}.mp4"
    if target.exists():
        os.utime(target, ns=(time.time_ns(), target.stat().st_mtime_ns))
        return target
    with tempfile.NamedTemporaryFile(dir=cache, suffix=".part", delete=False) as file:
        temporary = Path(file.name)
    try:
        ffmpeg("-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=-2:480",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-maxrate", "1000k",
               "-bufsize", "1600k", "-pix_fmt", "yuv420p", "-threads", "2", "-c:a", "aac",
               "-b:a", "96k", "-movflags", "+faststart", "-f", "mp4", str(temporary))
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    # Bound the cache while leaving recently used playback copies available.
    files = sorted(cache.glob("*.mp4"), key=lambda file: file.stat().st_atime)
    total = sum(file.stat().st_size for file in files)
    for file in files:
        if total <= 512 * 1024 * 1024 or file == target:
            break
        total -= file.stat().st_size
        file.unlink(missing_ok=True)
    return target


def job_provider(job, manifest, config):
    if job.kind == "film_voice":
        return "VieNeu-TTS"
    if job.kind in ("film_check", "film_merge"):
        return "NAS FFmpeg"
    if job.kind == "film_upscale":
        return "local"
    if job.kind not in ("film_reference", "film_keyframe", "film_clip"):
        return None
    if manifest and manifest.get("provider"):
        return manifest["provider"]
    progress = job.checkpoint
    if job.kind == "film_reference":
        progress = progress.get("front", progress)
    return generation.provider(config, progress, job.kind == "film_clip")


def request_dispatch(database, job=None):
    """Run the shared dispatcher after a review response, independently of the web server; with `job`, start
    only that job (Start). Without it nothing runs when jobs.json "auto_start" is false: new jobs stay pending."""
    from tellio.kernel.config import auto_start
    if job is None and not auto_start():
        return
    try:
        DISPATCH_LOG.parent.mkdir(parents=True, exist_ok=True)
        with DISPATCH_LOG.open("a", encoding="utf-8") as log:
            print("after a film review:", file=log, flush=True)
            command = [sys.executable, "-u", "-m", "tellio", "--database", str(database), "dispatch", "--wait", "60",
                       *(["--job", str(job)] if job is not None else [])]
            # The NAS dashboard is a user service. Keep its detached workers out of
            # the dashboard's cgroup so restarting the UI cannot kill a render.
            if os.environ.get("INVOCATION_ID"):
                command = ["systemd-run", "--user", "--scope", "--quiet", *command]
            subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, check=True)
    except (OSError, subprocess.SubprocessError):
        logging.getLogger(__name__).exception("Film review dispatch failed; the scheduled tick will retry")


class Upload(BaseModel):
    expected_revision: int = Field(ge=0)
    version: str
    playlist_id: str = Field(default="", max_length=64)
    playlist_name: str = Field(default="", max_length=150)


class Decision(BaseModel):
    expected_revision: int = Field(ge=0)
    verdict: str = "approve"
    feedback: str = Field(default="", max_length=2000)
    scene: str | None = None
    shot: str | None = None
    asset: str | None = None
    version: str | None = None
    seconds: float | None = Field(default=None, ge=1, le=10)
    dialogue: str | None = None
    dialogue_zh: str | None = None
    motion: str | None = None
    voice: str | None = None
    speaker: str | None = None
    delivery: str | None = None
    continues_from: str | None = None


class VoiceChoice(BaseModel):
    asset: str
    voice: str


class AssetBatch(BaseModel):
    expected_revision: int = Field(ge=0)
    assets: list[str]
    voices: dict[str, str] = {}


class StillDecision(Decision):
    shot: str
    reference_assets: list[str] | None = None


class ScreenplayFeedback(BaseModel):
    expected_revision: int = Field(ge=0)
    shot_revision: int = Field(ge=0)
    scene: str
    shot: str
    feedback: str = Field(min_length=1, max_length=2000)


class ScreenplayEdit(Decision):
    scene: str
    shot: str
    still: str | None = None
    assets: list[str] | None = None


class Batch(BaseModel):
    reviews: list[StillDecision]


def create_app(root=None, database=None, owner=None):
    root = Path(root or ROOT / "ai-films")
    database = Path(database or DATABASE)
    owner = owner or os.environ.get("TELLIO_FILM_OWNER")
    app = FastAPI(title="Tellio Film Review", docs_url=None, redoc_url=None, openapi_url=None)
    artifact_lock = Lock()
    video_lock = Lock()

    @lru_cache(maxsize=16)
    def artifact_index(story, episode, _database_version):
        with JobStore(database) as store:
            return review.artifact_paths(Project(story, episode, root), store)

    def database_version():
        versions = []
        for path in (database, database.with_name(database.name + "-wal")):
            try:
                stat = path.stat()
                versions.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
            except FileNotFoundError:
                versions.append(None)
        return tuple(versions)

    def authenticate(request: Request):
        if not owner or request.headers.get("Tailscale-User-Login") != owner:
            raise HTTPException(403, "Only the configured Tailscale owner can review films")
        if request.method == "POST" and request.headers.get("X-Tellio-Review") != "1":
            raise HTTPException(403, "Missing review request header")

    auth = [Depends(authenticate)]

    def project(story, episode):
        try:
            result = Project(story, episode, root)
            if not (result.folder / "episode.json").is_file():
                raise FileNotFoundError()
            return result
        except (ValueError, FileNotFoundError):
            raise HTTPException(404, "Episode not found") from None

    def execute(operation, *args, background_tasks=None):
        try:
            with JobStore(database) as store:
                operation(args[0], store, *args[1:])
        except (ValueError, KeyError, StopIteration, FileNotFoundError) as error:
            raise HTTPException(409, str(error)) from None
        if background_tasks is not None:
            background_tasks.add_task(request_dispatch, database)
        return {"ok": True}

    @app.get("/api/voices/{name}/sample", dependencies=auth)
    def voice_sample(name: str):
        path = review.voice_sample(name)
        if path is None:
            raise HTTPException(404, "No sample for this voice")
        return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "private, no-cache"})

    @app.get("/", dependencies=auth)
    def home():
        return FileResponse(Path(__file__).with_name("index.html"), media_type="text/html")

    @app.get("/api/episodes", dependencies=auth)
    def episodes():
        return [{"story": path.parents[2].name, "episode": path.parent.name} for path in sorted(root.glob("*/episodes/*/episode.json"))]

    @app.get("/api/episodes/{story}/{episode}", dependencies=auth)
    def overview(story: str, episode: str, request: Request):
        p = project(story, episode)
        with JobStore(database) as store, p.lock():
            state = p.state()
            plan = p.current_plan()
            plan["assets"] = review_assets(plan)
            shots = {f"{scene['id']}/{shot['id']}": p.selection(scene["id"], shot["id"])
                     for scene in plan["scenes"] for shot in scene["shots"]}
            definitions = {asset["id"]: asset for asset in plan["assets"]}
            jobs = []
            all_jobs = store.all()
            config = load_config("film.json")
            for job in all_jobs.values():
                if not (job.kind.startswith("film_") or job.payload.get("film")) or any(
                        job.payload.get(k) != v for k, v in review.base(p).items()):
                    continue
                item = {"id": job.id, "kind": job.kind, "status": job.status, "payload": job.payload,
                        "superseded": job.status in ("pending", "failed") and review.job_is_superseded(job, state, shots),
                        "error": job.last_error, "blocked": job.blocked_reason, "depends_on": job.depends_on,
                        "waiting_on": [dep for dep in job.depends_on if dep not in all_jobs or all_jobs[dep].status != "done"],
                        "attempts": job.attempts, "started_at": job.started_at, "updated_at": job.updated_at,
                        "run_after": job.run_after, "stage": job.checkpoint.get("stage")}
                manifest = read(p.path(job.checkpoint["manifest"])) if job.status == "done" and job.checkpoint.get("manifest") else None
                item["provider"] = job_provider(job, manifest, config)
                item["media"] = [{"id": object_hash(m["path"]), "name": Path(m["path"]).name, "available": p.path(m["path"]).exists()}
                                 for m in review.job_media(p, job, manifest)]
                if job.kind == "film_keyframe":
                    item["references"] = [{**binding, "id": object_hash(binding["artifact"]["path"])}
                                          for binding in review.reference_bindings(p, job.payload["references"], definitions)]
                    item["generation_prompt"] = job.checkpoint.get("prompt")
                if manifest is not None:
                    item["duration"] = manifest.get("duration")
                    item["warnings"] = manifest.get("warnings", [])
                    if job.kind == "film_keyframe":
                        item["generation_prompt"] = manifest.get("generation", {}).get("prompt")
                jobs.append(item)
            content = {"plan": plan, "state": state, "shots": shots, "jobs": jobs, "voice_options": review.voice_options()}
        response = JSONResponse(content)
        etag = '"' + hashlib.sha256(response.body).hexdigest() + '"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if request.headers.get("If-None-Match") == etag:
            return Response(status_code=304, headers=headers)
        response.headers.update(headers)
        return response

    @app.get("/api/episodes/{story}/{episode}/artifacts/{artifact_id}", dependencies=auth)
    def artifact(story: str, episode: str, artifact_id: str, thumbnail: bool = False, quality: str = "original"):
        p = project(story, episode)
        with artifact_lock:
            version = database_version()
            item = artifact_index(story, episode, version).get(artifact_id)
            if item is None:
                # A worker may have committed a manifest while the index was being built.
                artifact_index.cache_clear()
                item = artifact_index(story, episode, database_version()).get(artifact_id)
        if not item:
            raise HTTPException(404, "Artifact not found")
        path = p.path(item["path"])
        if not path.is_file():
            raise HTTPException(404, "Artifact was removed")
        headers = {"Cache-Control": "private, max-age=300"}
        if thumbnail and path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            stat = path.stat()
            try:
                content = image_preview(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
            except OSError:
                raise HTTPException(404, "Image preview unavailable") from None
            return Response(content, media_type="image/webp", headers=headers)
        if quality == "480p" and path.name in ("preview.mp4", "episode.mp4"):
            try:
                with video_lock:
                    preview = video_preview(path, database.parent / "film-review-cache", item["sha256"])
                return FileResponse(preview, media_type="video/mp4", headers=headers)
            except (OSError, subprocess.SubprocessError):
                raise HTTPException(503, "480p preview unavailable. Select original quality.") from None
        return FileResponse(path, headers=headers)

    @app.post("/api/episodes/{story}/{episode}/plan", dependencies=auth)
    def approve_plan(story: str, episode: str, action: Decision, background_tasks: BackgroundTasks):
        return execute(review.approve_plan, project(story, episode), action.expected_revision, background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/plan/feedback", dependencies=auth)
    def plan_feedback(story: str, episode: str, action: ScreenplayFeedback):
        return execute(review.screenplay_feedback, project(story, episode), action.scene, action.shot, action.expected_revision,
                       action.shot_revision, action.feedback)

    @app.post("/api/episodes/{story}/{episode}/plan/shot", dependencies=auth)
    def plan_shot(story: str, episode: str, action: ScreenplayEdit, background_tasks: BackgroundTasks):
        changes = action.model_dump(include={"still", "motion", "seconds", "dialogue", "dialogue_zh", "speaker", "delivery",
                                             "continues_from", "assets"}, exclude_none=True)
        return execute(review.edit_screenplay_shot, project(story, episode), action.scene, action.shot, action.expected_revision,
                       changes, background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/assets/voice", dependencies=auth)
    def asset_voice(story: str, episode: str, choice: VoiceChoice, background_tasks: BackgroundTasks):
        return execute(review.set_voice, project(story, episode), choice.asset, choice.voice,
                       background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/assets", dependencies=auth)
    def asset_review(story: str, episode: str, action: Decision, background_tasks: BackgroundTasks):
        return execute(review.review_asset, project(story, episode), action.asset, action.expected_revision,
                       action.verdict, action.feedback, action.voice, background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/assets/approve", dependencies=auth)
    def asset_batch(story: str, episode: str, action: AssetBatch, background_tasks: BackgroundTasks):
        return execute(review.approve_assets, project(story, episode), action.expected_revision, action.assets, action.voices,
                       background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/scenes/{scene}/approve-stills", dependencies=auth)
    def stills(story: str, episode: str, scene: str, batch: Batch, background_tasks: BackgroundTasks):
        return execute(review.review_stills, project(story, episode), scene, [item.model_dump() for item in batch.reviews],
                       background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/takes", dependencies=auth)
    def take(story: str, episode: str, action: Decision, background_tasks: BackgroundTasks):
        return execute(review.review_take, project(story, episode), action.scene, action.shot, action.expected_revision,
                       action.verdict, action.feedback, action.delivery, background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/revise", dependencies=auth)
    def revise(story: str, episode: str, action: Decision, background_tasks: BackgroundTasks):
        changes = {field: getattr(action, field) for field in ("seconds", "dialogue", "motion", "speaker", "delivery",
                                                               "continues_from")
                   if getattr(action, field) is not None}
        return execute(review.revise_still, project(story, episode), action.scene, action.shot, action.expected_revision,
                       action.feedback, changes, background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/narration", dependencies=auth)
    def narration(story: str, episode: str, action: Decision, background_tasks: BackgroundTasks):
        return execute(review.revise_narration_audio, project(story, episode), action.scene, action.shot,
                       action.expected_revision, action.dialogue or "", background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/thought", dependencies=auth)
    def thought(story: str, episode: str, action: Decision, background_tasks: BackgroundTasks):
        return execute(review.revise_thought_audio, project(story, episode), action.scene, action.shot,
                       action.expected_revision, action.dialogue or "", action.dialogue_zh or "", background_tasks=background_tasks)

    @app.post("/api/episodes/{story}/{episode}/export", dependencies=auth)
    def export(story: str, episode: str, action: Decision):
        return execute(review.approve_export, project(story, episode), action.expected_revision, action.version)

    @app.post("/api/episodes/{story}/{episode}/upload", dependencies=auth)
    def upload(story: str, episode: str, action: Upload, background_tasks: BackgroundTasks):
        return execute(review.upload_export, project(story, episode), action.expected_revision, action.version,
                       action.playlist_id, action.playlist_name, background_tasks=background_tasks)

    @app.get("/api/youtube/playlists", dependencies=auth)
    def playlists():
        from tellio.adapters import youtube
        from tellio.kinds.youtube_upload import film
        try:
            return {"playlists": film.playlists(youtube.login(interactive=False))}
        except Exception as error:   # quota or sign-in: the page still offers a new playlist by name
            return {"playlists": [], "error": str(error)[:300]}

    @app.post("/api/episodes/{story}/{episode}/jobs/{job_id}/retry", dependencies=auth)
    def retry(story: str, episode: str, job_id: int, background_tasks: BackgroundTasks):
        p = project(story, episode)
        with JobStore(database) as store, p.lock():
            job = store.get(job_id)
            if not job or not job.kind.startswith("film_") or any(job.payload.get(k) != v for k, v in review.base(p).items()):
                raise HTTPException(404, "Job not found")
            try:
                if review.current_job_is_superseded(p, job):
                    raise ValueError("Job belongs to a superseded revision or approval. Review the current shot instead.")
                store.retry(job_id)
            except ValueError as error:
                raise HTTPException(409, str(error)) from None
        background_tasks.add_task(request_dispatch, database, job_id)
        return {"ok": True}

    @app.post("/api/episodes/{story}/{episode}/jobs/{job_id}/start", dependencies=auth)
    def start(story: str, episode: str, job_id: int, background_tasks: BackgroundTasks):
        """Start one pending job now, if nothing it needs is missing (jobs.json "auto_start": false keeps
        new jobs pending until this)."""
        p = project(story, episode)
        with JobStore(database) as store:
            job = store.get(job_id)
            if not job or not job.kind.startswith("film_") or any(job.payload.get(k) != v for k, v in review.base(p).items()):
                raise HTTPException(404, "Job not found")
            if job.status != "pending":
                raise HTTPException(409, f"Job #{job_id} is {job.status}, not pending")
            if review.current_job_is_superseded(p, job):
                raise HTTPException(409, "Job belongs to a superseded revision or approval. Review the current shot instead.")
            if job.run_after > time.time():     # a retry not yet due: due now
                store.retry(job_id)
        background_tasks.add_task(request_dispatch, database, job_id)
        return {"ok": True}

    @app.post("/api/episodes/{story}/{episode}/sync", dependencies=auth)
    def reconcile(story: str, episode: str, background_tasks: BackgroundTasks):
        p = project(story, episode)
        with JobStore(database) as store, p.lock():
            review.sync(p, store)
        background_tasks.add_task(request_dispatch, database)
        return {"ok": True}

    return app


app = create_app()
