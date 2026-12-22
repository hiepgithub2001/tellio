"""Film plan submission, NAS review server and retention management."""

import argparse
import json
from pathlib import Path

from tellio.adapters.config import ROOT, load_config
from tellio.film import archive, planning, review
from tellio.film.project import Project
from tellio.kernel.paths import DATABASE
from tellio.kernel.store import JobStore


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tellio film")
    parser.add_argument("--database", type=Path, default=DATABASE)
    commands = parser.add_subparsers(dest="action", required=True)
    plan = commands.add_parser("plan", help="submit a Codex-authored episode JSON")
    plan.add_argument("story")
    plan.add_argument("episode")
    plan.add_argument("draft", type=Path)
    plan.add_argument("--revision", default="v001", help="next plan revision before screenplay approval")
    check = commands.add_parser("check", help="test an episode JSON draft against every plan rule, without submitting")
    check.add_argument("story")
    check.add_argument("episode")
    check.add_argument("draft", type=Path)
    for action in ("sync", "cleanup", "status"):
        command = commands.add_parser(action)
        command.add_argument("story")
        command.add_argument("episode")
    import_take = commands.add_parser("import-take", help="use an externally rendered alternative for a waiting approved take")
    import_take.add_argument("story")
    import_take.add_argument("episode")
    import_take.add_argument("scene")
    import_take.add_argument("shot")
    import_take.add_argument("video", type=Path)
    import_take.add_argument("--provider", required=True)
    commands.add_parser("maintain", help="archive approved episodes and clean rejected media after retention")
    commands.add_parser("serve", help="start the NAS owner-only review UI on loopback")
    args = parser.parse_args(argv)
    if args.action == "serve":
        import uvicorn
        from tellio.film.web.app import create_app
        uvicorn.run(create_app(database=args.database), host="127.0.0.1", port=load_config("film.json")["review_port"])
        return
    with JobStore(args.database) as store:
        if args.action == "maintain":
            for path in sorted((ROOT / "ai-films").glob("*/episodes/*/episode.json")):
                project = Project(path.parents[2].name, path.parent.name)
                archived = archive.archive(project)
                if archived:
                    print(f"Archived {archived}; removed {len(review.cleanup(project, store))} unreferenced media files")
            return
        if args.action == "check":
            try:
                plan = planning.check(Project(args.story, args.episode), json.loads(args.draft.read_text(encoding="utf-8")))
            except (ValueError, KeyError, TypeError) as error:
                raise SystemExit(f"Not valid: {error}" if isinstance(error, ValueError) else f"Not valid: missing or wrong field {error!r}")
            shots = sum(len(scene["shots"]) for scene in plan["scenes"])
            print(f"Valid: {len(plan['scenes'])} scenes, {shots} shots, "
                  f"{sum(shot['seconds'] for scene in plan['scenes'] for shot in scene['shots'])} s")
            return
        if args.action == "plan":
            job_id = planning.submit(store, args.story, args.episode, json.loads(args.draft.read_text(encoding="utf-8")),
                                     revision=args.revision)
            print(f"Plan job {job_id}")
            return
        project = Project(args.story, args.episode)
        if args.action == "import-take":
            from tellio.film.import_take import adopt
            print(f"Imported video for job {adopt(project, store, args.scene, args.shot, args.video, args.provider)}")
        elif args.action == "sync":
            with project.lock():
                review.sync(project, store)
        elif args.action == "cleanup":
            print(json.dumps(review.cleanup(project, store), ensure_ascii=False, indent=2))
        else:
            print(json.dumps(project.state(), ensure_ascii=False, indent=2))
            for job in store.all().values():
                if job.kind.startswith("film_") and all(job.payload.get(k) == v for k, v in review.base(project).items()):
                    print(job.id, job.kind, job.status, job.blocked_reason or job.last_error or "")
