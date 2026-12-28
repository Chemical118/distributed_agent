"""Read the whole distributed queue and summarize possible follow-up work locally.

No agent calls, task mutations or replay. Never copy prompts, error text or private
agent identifiers to the output. The main reconciles only independent, eligible
work against the original decision, holds, inputs and any newer analysis.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from usage_ledger import group_sources

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ag2_research.queue import _restricted

CLOSED = {"done", "negative"}
RESTRICTION = re.compile(
    r"\b(?:bio(?:logy|logical)?|safety|access denied|content[ -]?policy|restricted|unassigned|"
    r"unauthorized|outside scope|no reissue)\b|안전|접근 제한|동의 필요|범위 밖", re.I)
TECHNICAL = re.compile(
    r"\b(?:[45]29|50[0234]|overloaded|quota|timeout|timed out|transport|disconnect|"
    r"interrupted|no (?:complete |required )?(?:report|files?)|missing|without report|"
    r"rate limit|closed)\b|중단|통신|파일 누락", re.I)
LINKED = re.compile(r"^(?:closed on |main stopped|related |linked |paired |shutdown |"
                    r"stopped for related|confirmed shutdown|동일 주제|연결된)", re.I)


def verify(root, job):
    directory = root / "experiments" / job["id"] / str(job["attempts"])
    report, result = directory / "report.md", directory / "result.json"
    try:
        return (job["state"] in CLOSED and report.resolve() == report and result.resolve() == result
                and hashlib.sha256(report.read_bytes()).hexdigest() == job["report_hash"]
                and json.loads(result.read_bytes()) == json.loads(job["result"]))
    except (OSError, TypeError, ValueError):
        return False


def inventory(db, root):
    """One entry per original task, including successful fallback and partial panels."""
    jobs = {x["id"]: x for x in db.execute(
        "SELECT id,state,attempts,report_hash,result,json_extract(spec,'$.role') role FROM tasks")}
    groups = defaultdict(list)
    mapping = group_sources(db)
    for key in jobs:
        groups[mapping.get(key, key)].append(key)
    holds = set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_holds'").fetchone():
        holds.update(x[0] for x in db.execute("SELECT task FROM task_holds"))
    # Distinguish a missing panelist from a research decision that is
    # still waiting. Completion of the downstream job is independent evidence.
    consumed = {dep for dep, in db.execute("""
        SELECT DISTINCT d.value FROM tasks t, json_each(t.spec, '$.after') d
        WHERE t.state IN ('done', 'negative')""")}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dependency_reports'").fetchone():
        consumed.update(row[0] for row in db.execute("""SELECT r.source FROM dependency_reports r
            JOIN attempts a ON a.ticket=r.ticket JOIN tasks t ON t.id=a.task
            WHERE t.state IN ('done','negative') AND t.attempts=a.number"""))
    outcomes = Counter()
    attempts = defaultdict(list)
    blocks = Counter()
    last = 0
    for row in db.execute("SELECT rowid AS seq,task,outcome,detail,agent IS NOT NULL AS sent FROM attempts ORDER BY rowid"):
        last = row["seq"]
        attempts[row["task"]].append(row)
        outcomes[row["outcome"] or "open"] += 1
        if row["outcome"] == "blocked":
            reason = row["detail"] or ""
            if not row["sent"]:
                blocks["unissued"] += 1
            elif LINKED.search(reason):
                blocks["linked"] += 1
            elif RESTRICTION.search(reason) and re.search(r"refus|safety stop|거절|제공자", reason, re.I):
                blocks["provider"] += 1
            else:
                blocks["other"] += 1
    counts, history, prior = Counter(), [], Counter()
    for key, members in sorted(groups.items()):
        events = [r for m in members for r in attempts[m]]
        states = {jobs[m]["state"] for m in members}
        missing = [m for m in members if jobs[m]["state"] not in CLOSED]
        for m in members:
            if any(e["outcome"] == "refused" for e in attempts[m]):
                prior[jobs[m]["state"]] += 1
        problem = any(e["outcome"] not in ("report", "negative", None) for e in events)
        if states <= CLOSED:
            action = "settled_after_failure" if problem else "settled"
        elif "blocked" in states or any(e["outcome"] == "blocked" for e in events):
            action = "blocked"
        elif "held" in states or holds.intersection(members):
            action = "held"
        elif {"queued", "active"} & states:
            action = "in_progress"
        elif len(members) > len(missing) and any(
                m in consumed and verify(root, jobs[m]) for m in members if m not in missing):
            action = "partial_already_used"
        elif any(e["outcome"] == "refused" or _restricted(e["detail"]) or RESTRICTION.search(e["detail"] or "")
                 for m in missing for e in attempts[m]):
            action = "restricted_or_unresolved"
        elif len(members) > len(missing):
            action = "partial" if any(verify(root, jobs[m]) for m in members) else "missing_evidence"
        elif events and all(e["outcome"] in ("invalid", "failed", "interrupted", "timeout") for e in events):
            action = "technical_review" if any(TECHNICAL.search(e["detail"] or "") for e in events) else "unclassified"
        else:
            action = "unclassified"
        counts[action] += 1
        if problem or action not in ("settled", "in_progress"):
            record = {"original": key, "role": jobs[key]["role"], "disposition": action,
                      "members": len(members), "attempts": len(events)}
            if action == "partial":
                record["available"] = [m for m in members if verify(root, jobs[m])]
            history.append(record)
    return {"through_attempt": last, "attempts": sum(outcomes.values()), "tasks": len(jobs),
            "originals": len(groups), "outcomes": dict(outcomes), "blocked_detail": dict(blocks),
            "previously_refused_tasks": dict(prior), "by_original": dict(counts), "review": history}


def scan(root):
    root = Path(root).absolute()
    path = root / "database/jobs.sqlite3"
    if root.name != "ag2_output_discover_dist" or path.resolve() != path:
        raise ValueError("expected the unlinked distributed project")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        return inventory(db, root)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--save", action="store_true", help="save a private snapshot in the local ledger")
    args = parser.parse_args()
    result = scan(args.root)
    if args.save:
        folder = args.root.absolute() / "checkpoints/ag2-ledger"
        if folder.resolve() != folder or folder.stat().st_mode & 0o077 or folder.stat().st_uid != os.getuid():
            raise ValueError("expected a private ledger")
        body = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        name = f"history-{result['through_attempt']}-{hashlib.sha256(body.encode()).hexdigest()[:12]}.json"
        target = folder / name
        if not target.exists():
            with tempfile.NamedTemporaryFile(mode="w", dir=folder, encoding="utf8") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
                os.link(f.name, target)
        if target.is_symlink() or target.read_text() != body:
            raise ValueError("snapshot does not match")
        result["snapshot"] = name
    result.pop("review")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
