"""Check coverage with the upstream deterministic sweep and publish immutable snapshots."""

from __future__ import annotations

import json
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

from .evidence import validate_candidate
from .policy import LIMIT, digest, encode, identity, inside
from .queue import Queue


def _script(name, *args):
    script = files("distributed_agents").joinpath(
        "skills/runtime/exhaustive-corpus-sweep-skill/scripts", name + ".py"
    )
    return subprocess.run(
        [sys.executable, "-B", str(script), *args], capture_output=True, text=True, check=False
    )


def _write_rows(path: Path, rows):
    with path.open("x", encoding="utf-8") as out:
        for record in rows:
            out.write(encode(record) + "\n")


def snapshot(queue: Queue, label: str, parquet=False) -> dict:
    """Atomically publish an audited set. Incomplete work remains diagnostic only."""
    rows = queue.records()
    if not rows:
        raise ValueError("no tasks to reconcile")
    folder = inside(queue.root, "findings/" + identity(label))
    folder.mkdir(mode=0o700)
    units = folder / "universe.jsonl"
    _write_rows(units, (json.loads(r["spec"]) for r in rows))
    out = folder / "coverage"
    planned = _script(
        "plan_sweep",
        "--input",
        units,
        "--id-field",
        "id",
        "--slice-count",
        str(min(len(rows), LIMIT)),
        "--task",
        queue.root / "config/profile.json",
        "--out-dir",
        out,
    )
    if planned.returncode:
        raise ValueError(planned.stderr)
    plan = out / "sweep_plan.json"
    parts = json.loads(plan.read_text())
    by_id = {r["id"]: r for r in rows}
    ledger = []
    for block in parts["slices"]:
        records = []
        for unit in map(json.loads, Path(block["path"]).read_text().splitlines()):
            r = by_id[unit["id"]]
            if r["state"] not in ("done", "negative"):
                continue
            report = f"experiments/{r['id']}/{r['attempts']}/report.md"
            if digest(inside(queue.root, report)) != r["report_hash"]:
                raise ValueError(f"report has changed: {r['id']}")
            for relative, expected in unit["inputs"].items():
                if digest(inside(queue.root, relative)) != expected:
                    raise ValueError(f"source file has changed: {relative}")
            result = json.loads(r["result"])
            sources = result["sources"]
            if "candidate" in result:
                candidate = result["candidate"]
                if candidate.get("track") != unit.get("track"):
                    raise ValueError("changed candidate track")
                evaluation = validate_candidate(candidate, queue.root)
                if evaluation["score"] != r["score"] or evaluation["eligible"] != r["eligible"]:
                    raise ValueError("changed assessment")
                sources = [e["id"] for e in candidate["evidence"]]
            if not sources:
                raise ValueError("evidence is required for every released record")
            item = dict(
                task=r["id"],
                heads=unit["heads"],
                role=unit["role"],
                track=unit.get("track"),
                result=result,
                report=report,
                sha256=r["report_hash"],
                score=r["score"],
                eligible=r["eligible"],
            )
            # Negative results remain first-class records, including their counterevidence.
            ledger.append(item)
            records.append(
                dict(
                    unit_id=r["id"],
                    decision="emit",
                    records=[item],
                    rationale=result["summary"],
                    evidence_ids=sources,
                    uncertainty="high" if not r["eligible"] else "medium",
                )
            )
        worker = out / "workers" / block["slice_id"]
        worker.mkdir(parents=True)
        _write_rows(worker / "slice_results.jsonl", records)
    combined = _script("reconcile_sweep", "--plan", plan, "--out-dir", out)
    if combined.returncode:
        raise ValueError(f"incomplete coverage, no release. See {out / 'sweep_audit.json'}")
    ledger_path = folder / "findings.jsonl"
    _write_rows(ledger_path, ledger)
    artifacts = [ledger_path, units, plan, out / "sweep_audit.json"]
    if parquet:
        import duckdb

        with duckdb.connect(":memory:") as con:
            con.execute("SET threads = 2")
            con.read_json(str(ledger_path), format="newline_delimited", sample_size=-1).to_parquet(
                str(folder / "findings.parquet")
            )
        artifacts.append(folder / "findings.parquet")
    release = {
        "revision": queue.status()["revision"],
        "records": len(ledger),
        "files": {str(p.relative_to(folder)): digest(p) for p in artifacts},
    }
    temporary = folder / "release.tmp"
    temporary.write_text(encode(release) + "\n")
    temporary.rename(folder / "release.json")
    return release
