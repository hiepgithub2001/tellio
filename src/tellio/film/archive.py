"""Archive the approved cut and its provenance to the NAS HDD."""

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from tellio.adapters.config import load_config
from tellio.film.project import digest, read, save


def copy_verified(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    if digest(source) != digest(target):
        raise OSError(f"Archive verification failed: {target.name}")
    return {"sha256": digest(target), "bytes": target.stat().st_size}


def archive(project, archive_root=None):
    cfg = load_config("film.json")
    root = Path(archive_root or cfg["archive_root"])
    # Avoid inadvertently writing to the system disk if the HDD is not mounted.
    mount = Path(cfg["archive_mount"])
    if archive_root is None and not os.path.ismount(mount):
        raise OSError(f"Archive disk unavailable: {mount}")
    with project.lock():
        state = project.state()
        current = state.get("export")
        if not current or not current.get("approved"):
            return None
        directory = project.export_dir(current["version"])
        manifest = read(directory / "manifest.json")
        project.verify(manifest["artifact"])
        target = root / project.story / project.episode / current["version"]
        if target.is_dir():
            for relative, item in read(target / "archive.json")["files"].items():
                if digest(target / relative) != item["sha256"]:
                    raise OSError("Previously archived file is corrupt")
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        files = set(directory.glob("*")) | set(project.folder.glob("*.json")) | set(project.folder.glob("plans/**/*.json"))
        files |= set(project.folder.glob("reviews/*.json")) | set(project.folder.glob("scenes/**/*.json"))
        files |= set(project.series.glob("series/**/*.json"))
        for item in manifest["shots"]:
            preview = project.verify(item["take"])
            files.update(path for path in preview.parent.iterdir() if path.is_file() and ".part" not in path.name)
            if preview.parent.name.startswith("audio-"):
                files.update(path for path in preview.parent.parent.iterdir() if path.is_file() and ".part" not in path.name)
        for scene, shot in project.shots():
            sel = project.selection(scene, shot["id"])
            if sel["still_approved"]:
                files.add(project.verify(sel["still_approved"]["artifact"]))
            audio = project.audio({"scene": scene, "shot": shot["id"], "version": sel["version"],
                                   "audio_revision": sel.get("audio_revision")})
            if audio.exists():
                files.add(audio)
        for selected in state["assets"].values():
            if selected["approved"]:
                front = project.verify(selected["approved"])
                files.update(path for path in front.parent.iterdir() if path.is_file() and ".part" not in path.name)
        with TemporaryDirectory(dir=target.parent, prefix=".archive-") as scratch:
            staging = Path(scratch) / "data"
            staging.mkdir()
            inventory = {}
            for source in sorted(files):
                if source.is_file():
                    relative = project.relative(source)
                    inventory[relative] = copy_verified(source, staging / relative)
            save(staging / "archive.json", {"version": current["version"], "files": inventory})
            staging.rename(target)
        return target
