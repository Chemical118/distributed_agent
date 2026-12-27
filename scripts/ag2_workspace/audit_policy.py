"""Read-only check of completed work and frozen project inputs across policy upgrades."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import sqlite3

from ag2_research.policy import checked_root
from ag2_research.queue import Queue


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def snapshots(root, meta):
    # Only the managed local guide and profile move. Never excuse changed input data.
    names = {1:"inputs.sha256", 2:"policy72.sha256", 3:"policy-v3.sha256"}
    revisions = [(i, meta[f"v{i}_revision"]) for i in names if f"v{i}_revision" in meta]
    following = [rev for _,rev in revisions[1:]] + [meta["revision"]]
    return {names[i]: root / "checkpoints" / f"policy-{old[:12]}-{new[:12]}"
            for (i,old),new in zip(revisions,following)}


def audit(root):
    root = checked_root(root)
    queue = Queue(root)
    with closing(sqlite3.connect(queue.path.as_uri()+"?mode=ro", uri=True)) as db:
        archived = snapshots(root,dict(db.execute("SELECT key,value FROM meta")))
    bad = []
    checked = 0
    for row in queue.records():
        if row["state"] not in {"done","negative"}:
            continue
        checked += 1
        key = row["id"]
        folder = root/"experiments"/key/str(row["attempts"])
        try:
            if (digest(folder/"report.md") != row["report_hash"]
                    or json.loads((folder/"result.json").read_text()) != json.loads(row["result"])):
                bad.append([key,"output"])
        except (OSError,ValueError):
            bad.append([key,"output"])
        for rel,expected in json.loads(row["spec"])["inputs"].items():
            if not (root/rel).is_file() or digest(root/rel) != expected:
                bad.append([key,rel])
    for sub in ("checkpoints","hypotheses"):
        for f in sorted((root/sub).glob("*.sha256")):
            for line in f.read_text().splitlines():
                expected,rel = line.split("  ",1)
                path = root/rel
                if sub=="checkpoints" and f.name in archived and rel in ("AGENTS.md","config/profile.json"):
                    path = archived[f.name]/path.name
                if not path.is_file() or digest(path)!=expected:
                    bad.append([str(f.relative_to(root)),rel])
    return checked,bad


if __name__ == "__main__":
    checked,bad = audit(Path.cwd())
    print("completed",checked,"issues",bad)
    raise SystemExit(int(bool(bad)))
