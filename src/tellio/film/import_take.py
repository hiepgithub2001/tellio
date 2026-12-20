"""Adopt a manually obtained alternative video for an approved shot."""

import os
import shutil
from pathlib import Path

from tellio.adapters.ffmpeg import duration, info, part
from tellio.film import review
from tellio.film.project import digest, object_hash, save
from tellio.kernel import paths
from tellio.kernel.job import Done, PENDING, FAILED
from tellio.kernel.locks import try_lock


def adopt(project, store, scene, shot, source, provider):
    source = Path(source).resolve()
    if not source.is_file() or not duration(source) or "Video:" not in info(source):
        raise ValueError("The imported file must contain playable video")
    with project.lock():
        selection = project.selection(scene, shot)
        if not selection["still_approved"]:
            raise ValueError("Approve the storyboard before importing a take")
        payload = review.take_payload(project, scene, shot, selection)
        key = review.key("film_clip", payload)
        job = next((job for job in store.all().values() if job.key == key), None)
        if not job or job.status not in (PENDING, FAILED):
            raise ValueError("The current approved take must have a waiting or failed clip job")
        lock_dir = paths.LOCKS if store.path == paths.DATABASE else store.path.parent / "jobs"
        lock_dir.mkdir(parents=True, exist_ok=True)
        fd = try_lock(lock_dir / f"{job.id}.lock")
        if fd is None:
            raise ValueError("The clip worker is running")
        try:
            if store.get(job.id).status not in (PENDING, FAILED):
                raise ValueError("The clip job changed state")
            directory = project.take_dir(payload)
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / "clip.mp4"
            temporary = part(target)
            shutil.copyfile(source, temporary)
            if digest(source) != digest(temporary):
                raise OSError("Imported video checksum mismatch")
            temporary.replace(target)
            manifest = {"artifact": project.manifest(target), "input_hash": object_hash(job.payload),
                        "provider": provider, "route": "manual-import", "approved_still": selection["still_approved"]}
            destination = directory / "result.json"
            save(destination, manifest)
            store.save_checkpoint(job.id, {"stage": "imported", "output": project.relative(target),
                                           "manifest": project.relative(destination), "input_hash": manifest["input_hash"]})
            store.finish(job.id, Done())
            return job.id
        finally:
            os.close(fd)
