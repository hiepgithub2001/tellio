"""FastAPI review API. Bind to loopback behind Tailscale Serve."""

import hashlib
import logging
import os
import subprocess
import sys
import tempfile
import time
from collections import OrderedDict
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from threading import Lock

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.middleware.gzip import GZipMiddleware
from PIL import Image
from pydantic import BaseModel, Field

from tellio.adapters.config import ROOT, load_config
from tellio.film import generation, review
from tellio.film.previews import encode_preview, prepared_preview
from tellio.film.project import Project, identifier, object_hash, read, review_assets
from tellio.film.web import system
from tellio.kernel.paths import DATABASE, DISPATCH_LOG
from tellio.kernel.store import JobStore


@lru_cache(maxsize=128)
def image_preview(path, _version, size=768):
    """Keep small review images in memory, keyed by the source file version."""
    with Image.open(path) as image:
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.convert("RGB").save(buffer, format="WEBP", quality=82)
        return buffer.getvalue()


def video_preview(path, cache, fingerprint):
    """Create a small, seekable 480p copy for review playback."""
    ready = prepared_preview(path)
    if ready:
        return ready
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
        encode_preview(path, temporary)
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


UPLOADS = ("ytb_clip_upload", "ytb_metadata_upload")


def studio_job(job):
    return (job.kind.startswith("film_") or (job.kind in UPLOADS and job.payload.get("film") is True)) and all(
        isinstance(job.payload.get(field), str) for field in ("story", "episode"))


def job_summary(job, all_jobs, superseded, config, manifest=None):
    return {"id": job.id, "kind": job.kind, "status": job.status, "priority": job.priority,
            "payload": job.payload, "superseded": superseded,
            "error": job.last_error, "blocked": job.blocked_reason, "depends_on": job.depends_on,
            "waiting_on": [dep for dep in job.depends_on if dep not in all_jobs or all_jobs[dep].status != "done"],
            "attempts": job.attempts, "started_at": job.started_at, "updated_at": job.updated_at,
            "run_after": job.run_after, "stage": job.checkpoint.get("stage"),
            "provider": job_provider(job, manifest, config),
            **({"playback": {field: job.checkpoint.get(field) for field in
                             ("youtube_id", "duration", "startup_seconds", "seeks_checked", "stalls")}}
               if job.kind == "ytb_playback_check" else {})}


def jobs_for_studio(root, store):
    """Read shared production history without loading generation media or full prompts."""
    all_jobs = store.all()
    config = load_config("film.json")
    groups = {}
    for job in all_jobs.values():
        if studio_job(job):
            groups.setdefault((job.payload["story"], job.payload["episode"]), []).append(job)
    result = []
    for (story, episode), jobs in groups.items():
        try:
            p = Project(story, episode, root)
        except ValueError:
            continue
        state, shots = None, {}
        chapter_available = (p.folder / "episode.json").is_file()
        if chapter_available and any(job.status in ("pending", "failed") for job in jobs):
            with p.lock():
                state = p.state()
                plan = read(p.plan_dir(state["version"]) / "episode.json")
                shots = {f"{scene['id']}/{shot['id']}": p.selection(scene["id"], shot["id"])
                         for scene in plan["scenes"] for shot in scene["shots"]}
        for job in jobs:
            superseded = False
            if job.status in ("pending", "failed"):
                if job.kind == "film_plan":
                    superseded = (not (p.plan_dir(job.payload["version"]) / "draft.json").is_file()
                                  or bool(state and job.payload["version"] < state["version"]))
                elif state is None:
                    superseded = True
                else:
                    superseded = review.job_is_superseded(job, state, shots)
            item = job_summary(job, all_jobs, superseded, config)
            item["payload"] = {field: job.payload[field] for field in
                               ("story", "episode", "scene", "shot", "asset", "version", "keyframe", "take", "audio_revision")
                               if field in job.payload}
            item["retryable"] = job.kind.startswith("film_") and not superseded and job.status in ("pending", "failed")
            item["chapter_available"] = chapter_available
            result.append(item)
    return sorted(result, key=lambda item: item["id"])


def chapter_label(chapters):
    """[402, 403, …, 451] -> "Chapters 402–451"; gaps are listed ("Chapters 1–3, 7")."""
    numbers = sorted({n for n in chapters if isinstance(n, int)})
    runs = []
    for n in numbers:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    text = ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in runs)
    return ("Chapter " if len(numbers) == 1 else "Chapters ") + text if numbers else ""


def other_jobs(store):
    """Queue jobs the film Studio did not create (audiobook uploads, story fetches, …), for Jobs > Other."""
    all_jobs = store.all()
    result = []
    for job in all_jobs.values():
        if studio_job(job):
            continue
        item = job_summary(job, all_jobs, False, None)
        payload = job.payload
        item["payload"] = {key: value for key, value in payload.items()
                           if isinstance(value, (str, int, float, bool)) and len(str(value)) <= 120}
        if isinstance(payload.get("chapters"), list):
            item["payload"]["chapters"] = chapter_label(payload["chapters"])
        item["retryable"] = job.status == "failed"
        item["chapter_available"] = False
        item["other"] = True
        result.append(item)
    return sorted(result, key=lambda item: item["id"])


def job_page(items, story, episode, kind, limit, pages):
    """Return one bounded page per status with counts and filter options."""
    if limit is None:
        return {"jobs": items}
    facets = {
        "stories": sorted({j["payload"].get("story") for j in items if j["payload"].get("story")}),
        "episodes": sorted({j["payload"].get("episode") for j in items if j["payload"].get("episode")
                            and (not story or j["payload"].get("story") == story)}),
        "kinds": sorted({j["kind"] for j in items}),
    }
    filtered = [j for j in items if (not story or j["payload"].get("story") == story)
                and (not episode or j["payload"].get("episode") == episode) and (not kind or j["kind"] == kind)]
    counts, offsets, rows = {}, {}, []
    for status in ("running", "failed", "pending", "done", "superseded"):
        group = [j for j in filtered if ("superseded" if j["superseded"] else j["status"]) == status]
        if status == "pending":
            group.sort(key=lambda j: (-j["priority"], j["id"]))
        counts[status] = len(group)
        offsets[status] = min(max(0, pages.get(status, 0)), max(0, (len(group) - 1) // limit))
        start = offsets[status] * limit
        rows.extend(group[start:start + limit])
    return {"jobs": rows, "counts": counts, "pages": offsets, "facets": facets,
            "total": len(items), "filtered": len(filtered), "limit": limit}


def episode_token(project, store):
    """Fingerprint selections and queue changes without reading generation manifests."""
    rows = store.db.execute(
        "SELECT id,status,updated_at,blocked_reason FROM jobs WHERE "
        "json_extract(payload,'$.story')=? AND json_extract(payload,'$.episode')=? ORDER BY id",
        (project.story, project.episode))
    jobs = [tuple(row) for row in rows]
    dependencies = store.db.execute(
        "SELECT DISTINCT parent.id,parent.status FROM jobs child JOIN json_each(child.depends_on) dep "
        "JOIN jobs parent ON parent.id=dep.value WHERE json_extract(child.payload,'$.story')=? "
        "AND json_extract(child.payload,'$.episode')=? ORDER BY parent.id",
        (project.story, project.episode))
    files = []
    for path in sorted([project.folder / "episode.json", *project.folder.glob("scenes/*/shots/*/selection.json")]):
        stat = path.stat()
        files.append((str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino))
    # Periodically recheck artifact availability and voice options.
    review_token = object_hash([files, int(time.time() // 120)])
    return object_hash([jobs, [tuple(row) for row in dependencies], review_token]), review_token


def conditional_json(content, request):
    response = JSONResponse(content)
    etag = 'W/"' + hashlib.sha256(response.body).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if request.headers.get("If-None-Match") == etag:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


def request_dispatch(database):
    """After a review response the new jobs wait as pending. While any job runs, nothing more is started
    here: the tick after that job ends starts them, so a review never races a running job. An idle queue
    is started at once, independently of the web server."""
    with JobStore(database) as store:
        if any(job.status == "running" for job in store.all().values()):
            return
    try:
        DISPATCH_LOG.parent.mkdir(parents=True, exist_ok=True)
        with DISPATCH_LOG.open("a", encoding="utf-8") as log:
            print("after a film review:", file=log, flush=True)
            command = [sys.executable, "-u", "-m", "tellio", "--database", str(database), "dispatch", "--wait", "60"]
            # The NAS dashboard is a user service. Keep its detached workers out of
            # the dashboard's cgroup so restarting the UI cannot kill a render.
            if os.environ.get("INVOCATION_ID"):
                command = ["systemd-run", "--user", "--scope", "--quiet", *command]
            subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, check=True)
    except (OSError, subprocess.SubprocessError):
        logging.getLogger(__name__).exception("Film review dispatch failed; the scheduled tick will retry")


class PriorityStep(BaseModel):
    step: int = Field(1, ge=-1, le=1)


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
    continues_from: str | None = None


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


class ReviewCompression(GZipMiddleware):
    """Compress JSON documents while keeping range-based media streaming intact."""

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] == "http" and scope["method"] == "GET"
                and ((path.startswith("/api/episodes/") and path.count("/") in (4, 5))
                     or path.startswith("/api/series/") or path in ("/api/jobs", "/api/jobs/other"))):
            await super().__call__(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def series_overview(root, story, store):
    """Chapter summaries and shared asset usage without serializing full job histories."""
    jobs_by_episode = {}
    for job in store.all().values():
        if job.payload.get("story") == story and (job.kind.startswith("film_") or job.payload.get("film")):
            jobs_by_episode.setdefault(job.payload.get("episode"), []).append(job)
    chapters, assets = [], {}
    for path in sorted((root / story / "episodes").glob("*/episode.json")):
        project = Project(story, path.parent.name, root)
        with project.lock():
            state = project.state()
            plan = read(project.plan_dir(state["version"]) / "episode.json")
            shots = {f"{scene['id']}/{shot['id']}": project.selection(scene["id"], shot["id"])
                     for scene in plan["scenes"] for shot in scene["shots"]}
            jobs = jobs_by_episode.get(project.episode, [])
            current = [j for j in jobs if not review.job_is_superseded(j, state, shots)]
            completed = {}
            for job in current:
                if job.status == "done" and job.payload.get("shot"):
                    key = (job.payload["scene"] + "/" + job.payload["shot"], job.kind)
                    completed[key] = job

            def available(shot_id, kind, suffix):
                job = completed.get((shot_id, kind))
                return job is not None and any(m["path"].endswith(suffix) and project.path(m["path"]).is_file()
                                               for m in review.job_media(project, job))

            stills = videos = 0
            for shot_id, selection in shots.items():
                if selection["take_approved"]:
                    continue
                if selection["still_approved"]:
                    videos += available(shot_id, "film_check", ".mp4")
                else:
                    stills += (available(shot_id, "film_keyframe", ".png")
                               and (shot_id, "film_voice") in completed)
            ref_needed = sum(not a["approved"] for a in state["assets"].values())
            ref_ready = any(j.status == "done" and j.payload.get("asset") in state["assets"]
                            and not state["assets"][j.payload["asset"]]["approved"] for j in current)
            approved = sum(bool(s["take_approved"]) for s in shots.values())
            export = state.get("export") or {}
            upload = next((j for j in jobs if j.id == export.get("upload_job")), None)
            # Its follow-up through YouTube Studio: thumbnail, playlist and subtitles.
            details = upload and next((j for j in jobs if j.kind == "ytb_metadata_upload" and upload.id in j.depends_on), None)
            waiting = videos + stills if state["approved"] and not ref_needed else 0
            if not state["approved"]:
                status = "Screenplay review"
            elif ref_needed and ref_ready:
                status = "Reference review"
            elif waiting:
                status = "Video review" if videos else "Storyboard review"
            elif details and details.status != "done":
                status = "Metadata pending" if upload.checkpoint.get("youtube_id") else "Upload pending"
            elif export.get("youtube_id") or (upload and upload.status == "done"):
                status = "Published"
            elif upload:
                status = "Metadata pending" if upload.checkpoint.get("youtube_id") else "Upload pending"
            elif export.get("approved"):
                status = "Completed"
            elif export and approved == len(shots) and any(j.kind == "film_merge" and j.status == "done" for j in current):
                status = "Final review"
            else:
                status = "In production"
            chapters.append({"episode": project.episode, "title": plan["title"], "status": status,
                             "approved": approved, "total": len(shots), "waiting": waiting,
                             "active": sum(j.status in ("pending", "running") for j in current)})
            definitions = {asset["id"]: asset for asset in review_assets(plan)}
            for asset_id, value in state["assets"].items():
                definition = definitions.get(asset_id, {"name": asset_id, "category": "narration"})
                entry = assets.setdefault(asset_id, {"id": asset_id, "name": definition.get("name", asset_id),
                                                     "category": definition["category"], "chapters": []})
                entry["chapters"].append({"episode": project.episode, "version": value["version"],
                                          "approved": bool(value["approved"]), "voice": value.get("voice")})
    return {"chapters": chapters, "assets": list(assets.values())}


def create_app(root=None, database=None, owner=None):
    root = Path(root or ROOT / "ai-films")
    database = Path(database or DATABASE)
    owner = owner or os.environ.get("TELLIO_FILM_OWNER")
    app = FastAPI(title="Tellio Film Review", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(ReviewCompression, minimum_size=2048, compresslevel=3)
    artifact_lock = Lock()
    video_lock = Lock()
    snapshots = OrderedDict()
    review_documents = OrderedDict()
    snapshot_lock = Lock()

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
        return FileResponse(Path(__file__).with_name("index.html"), media_type="text/html",
                            headers={"Cache-Control": "private, no-cache"})

    @app.get("/manifest.webmanifest", dependencies=auth)
    def web_manifest():
        return FileResponse(Path(__file__).with_name("manifest.webmanifest"), media_type="application/manifest+json",
                            headers={"Cache-Control": "private, no-cache"})

    @app.get("/service-worker.js", dependencies=auth)
    def service_worker():
        return FileResponse(Path(__file__).with_name("service-worker.js"), media_type="application/javascript",
                            headers={"Cache-Control": "private, no-cache"})

    @app.get("/icons/{size}.png", dependencies=auth)
    def app_icon(size: int):
        if size not in (180, 192, 512):
            raise HTTPException(404, "Icon not found")
        return FileResponse(Path(__file__).with_name("icons") / f"{size}.png", media_type="image/png",
                            headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/episodes", dependencies=auth)
    def episodes():
        return [{"story": path.parents[2].name, "episode": path.parent.name} for path in sorted(root.glob("*/episodes/*/episode.json"))]

    @app.get("/api/series", dependencies=auth)
    def series_list():
        stories = sorted({path.parents[2].name for path in root.glob("*/episodes/*/episode.json")})
        result = []
        for story in stories:
            book = ROOT / "stories" / story / "book.json"
            title = read(book).get("title") if book.is_file() else None
            result.append({"story": story, "title": title or story.replace("-", " ").title()})
        return result

    @app.get("/api/series/{story}", dependencies=auth)
    def series(story: str):
        try:
            identifier(story)
        except ValueError:
            raise HTTPException(404, "Series not found") from None
        with JobStore(database) as store:
            result = series_overview(root, story, store)
        if not result["chapters"]:
            raise HTTPException(404, "Series not found")
        return result

    @app.get("/api/jobs", dependencies=auth)
    def studio_jobs(request: Request, story: str = "", episode: str = "", kind: str = "",
                    limit: int | None = Query(None, ge=1, le=100),
                    running: int = 0, failed: int = 0, pending: int = 0, done: int = 0, superseded: int = 0):
        pages = dict(running=running, failed=failed, pending=pending, done=done, superseded=superseded)
        with JobStore(database) as store:
            content = job_page(jobs_for_studio(root, store), story, episode, kind, limit, pages)
        return conditional_json(content, request)

    @app.get("/api/jobs/other", dependencies=auth)
    def other_studio_jobs(request: Request, story: str = "", episode: str = "", kind: str = "",
                          limit: int | None = Query(None, ge=1, le=100),
                          running: int = 0, failed: int = 0, pending: int = 0, done: int = 0, superseded: int = 0):
        pages = dict(running=running, failed=failed, pending=pending, done=done, superseded=superseded)
        with JobStore(database) as store:
            content = job_page(other_jobs(store), story, episode, kind, limit, pages)
        return conditional_json(content, request)

    @app.get("/api/jobs/system", dependencies=auth)
    def system_jobs():
        with JobStore(database) as store:
            content = system.overview(store)
        return JSONResponse(content, headers={"Cache-Control": "private, no-store"})

    @app.post("/api/jobs/dispatch", dependencies=auth)
    def dispatch_jobs(background_tasks: BackgroundTasks):
        background_tasks.add_task(request_dispatch, database)
        return {"ok": True}

    def episode_snapshot(story, episode):
        p = project(story, episode)
        with JobStore(database) as store, p.lock():
            token, review_token = episode_token(p, store)
            cache_key = (story, episode, token)
            document_key = (story, episode, review_token)
            with snapshot_lock:
                if cache_key in snapshots:
                    snapshots.move_to_end(cache_key)
                    return snapshots[cache_key]
                document = review_documents.get(document_key)
            if document is None:
                state = p.state()
                plan = read(p.plan_dir(state["version"]) / "episode.json")
                shots = {f"{scene['id']}/{shot['id']}": p.selection(scene["id"], shot["id"])
                         for scene in plan["scenes"] for shot in scene["shots"]}
                plan = p.current_plan(plan=plan, selections=shots)
                plan["assets"] = review_assets(plan)
                document = {"plan": plan, "state": state, "shots": shots, "voice_options": review.voice_options()}
                with snapshot_lock:
                    review_documents[document_key] = document
                    while len(review_documents) > 8:
                        review_documents.popitem(last=False)
            plan, state, shots = document["plan"], document["state"], document["shots"]
            definitions = {asset["id"]: asset for asset in plan["assets"]}
            jobs = []
            all_jobs = store.all()
            config = load_config("film.json")
            for job in all_jobs.values():
                if not (job.kind.startswith("film_") or job.payload.get("film")) or any(
                        job.payload.get(k) != v for k, v in review.base(p).items()):
                    continue
                # A done job's output may have been deleted since (a shot redone); its record still lists.
                saved = p.path(job.checkpoint["manifest"]) if job.status == "done" and job.checkpoint.get("manifest") else None
                manifest = read(saved) if saved and saved.exists() else None
                item = job_summary(job, all_jobs,
                                   job.status in ("pending", "failed") and review.job_is_superseded(job, state, shots),
                                   config, manifest)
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
            content = {**document, "token": token, "jobs": jobs}
            with snapshot_lock:
                snapshots[cache_key] = content
                while len(snapshots) > 16:
                    snapshots.popitem(last=False)
        return content

    @app.get("/api/episodes/{story}/{episode}", dependencies=auth)
    def overview(story: str, episode: str, request: Request):
        return conditional_json(episode_snapshot(story, episode), request)

    @app.get("/api/episodes/{story}/{episode}/updates", dependencies=auth)
    def overview_updates(story: str, episode: str, since: str):
        with snapshot_lock:
            previous = snapshots.get((story, episode, since))
        current = episode_snapshot(story, episode)
        if current["token"] == since:
            return Response(status_code=304)
        if previous is None:
            return {"snapshot": current}
        before = {job["id"]: job for job in previous["jobs"]}
        after = {job["id"]: job for job in current["jobs"]}
        return {"token": current["token"],
                "changes": {key: value for key, value in current.items()
                            if key not in ("jobs", "token") and value != previous[key]},
                "jobs": [job for key, job in after.items() if job != before.get(key)],
                "removed_jobs": sorted(before.keys() - after.keys())}

    @app.get("/api/episodes/{story}/{episode}/artifacts/{artifact_id}", dependencies=auth)
    def artifact(story: str, episode: str, artifact_id: str, thumbnail: bool = False,
                 quality: str = "original", size: int = Query(768, ge=160, le=768)):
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
                content = image_preview(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size), size)
            except OSError:
                raise HTTPException(404, "Image preview unavailable") from None
            return Response(content, media_type="image/webp", headers=headers)
        if quality == "480p" and path.name in ("preview.mp4", "episode.mp4"):
            try:
                preview = prepared_preview(path)
                if not preview:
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
        from tellio.kinds.ytb_clip_upload import film
        try:
            return {"playlists": film.playlists(youtube.login(interactive=False))}
        except Exception as error:   # quota or sign-in: the page still offers a new playlist by name
            return {"playlists": [], "error": str(error)[:300]}

    def retry_film_job(store, p, job):
        with p.lock():
            try:
                if job.kind == "film_plan":
                    if not (p.plan_dir(job.payload["version"]) / "draft.json").is_file():
                        raise ValueError("Screenplay draft is missing")
                    if (p.folder / "episode.json").is_file() and job.payload["version"] < p.state()["version"]:
                        raise ValueError("Job belongs to a superseded revision or approval. Review the current shot instead.")
                elif review.current_job_is_superseded(p, job):
                    raise ValueError("Job belongs to a superseded revision or approval. Review the current shot instead.")
                store.retry(job.id)
            except (ValueError, FileNotFoundError) as error:
                raise HTTPException(409, str(error)) from None

    @app.post("/api/jobs/{job_id}/retry", dependencies=auth)
    def retry_studio_job(job_id: int, background_tasks: BackgroundTasks):
        with JobStore(database) as store:
            job = store.get(job_id)
            if job and not studio_job(job):   # Jobs > Other: a failed job runs again from its checkpoint
                if job.status != "failed":
                    raise HTTPException(409, "Only a failed job can be retried")
                store.retry(job.id)
                background_tasks.add_task(request_dispatch, database)
                return {"ok": True}
            if not job or not studio_job(job) or not job.kind.startswith("film_"):
                raise HTTPException(404, "Job not found")
            try:
                p = Project.from_payload(job.payload, root)
            except ValueError:
                raise HTTPException(404, "Job not found") from None
            if not p.folder.is_dir():
                raise HTTPException(404, "Episode not found")
            retry_film_job(store, p, job)
        background_tasks.add_task(request_dispatch, database)
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/priority", dependencies=auth)
    def change_job_priority(job_id: int, action: PriorityStep = PriorityStep()):
        """Jobs page "Priority +1" / "−1": higher starts first among jobs that can run."""
        with JobStore(database) as store:
            if not store.get(job_id):
                raise HTTPException(404, "Job not found")
            try:
                return {"priority": store.change_priority(job_id, action.step)}
            except ValueError as error:
                raise HTTPException(409, str(error)) from None

    @app.post("/api/episodes/{story}/{episode}/jobs/{job_id}/retry", dependencies=auth)
    def retry(story: str, episode: str, job_id: int, background_tasks: BackgroundTasks):
        p = project(story, episode)
        with JobStore(database) as store:
            job = store.get(job_id)
            if not job or not job.kind.startswith("film_") or any(job.payload.get(k) != v for k, v in review.base(p).items()):
                raise HTTPException(404, "Job not found")
            retry_film_job(store, p, job)
        background_tasks.add_task(request_dispatch, database)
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
