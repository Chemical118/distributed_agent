"""Legacy manual v5 pairs only. New orders use the atomic claim-group CLI."""

import json
import sqlite3
import sys
from pathlib import Path

from ag2_research import orders
from ag2_research.policy import checked_root, digest, inside

peer_id = orders.peer_id


def save_same(path, obj):
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(obj, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    except FileExistsError:
        if json.loads(path.read_text(encoding="utf-8")) != obj:
            raise ValueError("parallel input changed")


def prepare(root, db, source, extra):
    peer = peer_id(source)
    if orders.group_routes(orders.overrides(orders.load(db))):
        raise ValueError(f"use claim-group --id {source} for the entire group")
    row = db.execute("SELECT spec, state, attempts FROM tasks WHERE id=?", (source,)).fetchone()
    if not row or row[1:] != ("queued", 0):
        return {"ready": False}
    spec = json.loads(row[0])
    if spec["id"] != source or spec["role"] not in orders.TRIOS:
        raise ValueError("unsupported parallel role")
    if not isinstance(extra, str) or len(extra) < 300:
        raise ValueError("missing instructions")
    for dep in spec["after"]:
        state = db.execute("SELECT state FROM tasks WHERE id=?", (dep,)).fetchone()
        if not state or state[0] not in {"done", "negative"}:
            return {"ready": False}
    pair = dict(spec, id=peer)
    old = db.execute("SELECT spec, state, attempts FROM tasks WHERE id=?", (peer,)).fetchone()
    if old and (old[1:] != ("queued", 0) or json.loads(old[0]) != pair):
        raise ValueError("parallel assignment already started or mismatched")
    for name, expected in spec["inputs"].items():
        if digest(inside(root, name)) != expected:
            raise ValueError("staged input changed")
    batch = "config/" + peer + ".json"
    save_same(inside(root, batch), [dict(pair, inputs=list(pair["inputs"]))])
    base = inside(root, "checkpoints/parallel-opus")
    base.mkdir(mode=0o700, exist_ok=True)
    receipt = "checkpoints/parallel-opus/" + peer + ".json"
    save_same(inside(root, receipt), dict(source=source, peer=peer, extra=extra))
    return {"ready": True, "id": peer, "batch": batch}


if __name__ == "__main__":
    root = checked_root(Path.cwd())
    database = inside(root, "database/jobs.sqlite3")
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        if orders.group_routes(orders.overrides(orders.load(db))):
            raise SystemExit("use claim-group --id with the original task ID")
        print(json.dumps(prepare(root, db, sys.argv[1], json.load(sys.stdin))))
