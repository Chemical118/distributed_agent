"""Read the whole distributed queue and summarize possible follow-up work locally.

No agent calls, task mutations or replay. Never copy prompts, error text or private
agent identifiers to the output. Each review entry gives final queue states and
refusal counts keyed by member task ID. A recorded delivery is unverified until
the main checks its report and result against the original receipts.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from usage_ledger import group_sources

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ag2_research import terminal
from ag2_research.queue import DATA_REQUEST, RESTRICTIONS, RETRYABLE

CLOSED = {"done", "negative"}
DELIVERED = {"report", "negative", "candidate"}
KNOWN = DELIVERED | RETRYABLE | RESTRICTIONS | {"blocked", "unclassified", DATA_REQUEST}


def _legacy_kind(root, agent):
    # A native refusal is additional history. It never changes the original
    # restriction or authorizes another attempt. Retain no native identifiers.
    if not agent:
        return "unissued"
    kind = terminal.read_terminal(root, agent).kind
    return kind if kind in {"refused", "service", "aborted", "returned", "running"} else "unknown"


def inventory(db, root):
    """Summarize queue receipts without opening deliverables or replaying tickets."""
    tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    jobs = {x["id"]: x for x in db.execute(
        "SELECT id,state,attempts,report_hash,json_extract(spec,'$.role') role FROM tasks")}
    groups = defaultdict(list)
    mapping = group_sources(db)
    for key in jobs:
        groups[mapping.get(key, key)].append(key)
    # A transferred hold is archived in hold_reviews. Only task_holds is active.
    holds = set()
    if "task_holds" in tables:
        holds.update(x[0] for x in db.execute("SELECT task FROM task_holds"))
    decisions = {}
    if "data_access_requests" in tables:
        decisions = {(task, number): decision for task, number, decision in db.execute("""
            SELECT a.task,a.number,r.decision FROM data_access_requests r
            JOIN attempts a ON a.ticket=r.ticket WHERE a.outcome=?""", (DATA_REQUEST,))}
    consumed = {dep for dep, in db.execute("""
        SELECT DISTINCT d.value FROM tasks t, json_each(t.spec, '$.after') d
        WHERE t.state IN ('done', 'negative')""")}
    if "dependency_reports" in tables:
        consumed.update(row[0] for row in db.execute("""SELECT r.source FROM dependency_reports r
            JOIN attempts a ON a.ticket=r.ticket JOIN tasks t ON t.id=a.task
            WHERE t.state IN ('done','negative') AND t.attempts=a.number"""))

    outcomes, blocks = Counter(), Counter()
    attempts = defaultdict(dict)
    refused = Counter()
    native = defaultdict(Counter)
    last = 0
    for seq, task, number, outcome, agent in db.execute("""
            SELECT rowid,task,number,outcome,
                   CASE WHEN outcome IN ('blocked','safety') THEN agent END
            FROM attempts ORDER BY rowid"""):
        last = seq
        if outcome is None:
            outcome = "open"
        elif outcome not in KNOWN:
            outcome = "unknown"
        attempts[task][number] = outcome
        outcomes[outcome] += 1
        if outcome == "refused":
            refused[task] += 1
        if outcome in {DATA_REQUEST, "blocked", "access", "safety"}:
            blocks[outcome] += 1
        if outcome in {"blocked", "safety"}:
            kind = _legacy_kind(root, agent)
            native[task][kind] += 1
            if kind == "refused":
                refused[task] += 1

    counts, history = Counter(), []
    prior = Counter(jobs[m]["state"] for m in refused)
    for key, members in sorted(groups.items()):
        events = [value for m in members for value in attempts[m].values()]
        member_states = {m: jobs[m]["state"] for m in members}
        states = set(member_states.values())
        latest = {m: attempts[m].get(jobs[m]["attempts"]) for m in members}
        # These are identifiers of recorded deliveries. A separate review must
        # verify the artifacts before anyone uses them.
        recorded = [m for m in members if member_states[m] in CLOSED
                    and latest[m] in DELIVERED and jobs[m]["report_hash"]]
        pending = [m for m in members if jobs[m]["state"] == "review"]
        reviewed = [m for m in members if jobs[m]["state"] == "reviewed"]
        requests = {m: decisions.get((m, jobs[m]["attempts"]), "unknown")
                    for m in members if latest[m] == DATA_REQUEST}
        problem = any(e not in DELIVERED | {"open", DATA_REQUEST} for e in events)
        if "held" in states or holds.intersection(members):
            action = "held"
        elif states & RESTRICTIONS or RESTRICTIONS.intersection(events) or "denied" in requests.values():
            action = "restricted_or_unresolved"
        elif "blocked" in events:
            action = "legacy_blocked"
        elif pending:
            action = "pending_review"
        elif reviewed:
            action = "previously_reviewed"
        elif any(jobs[m]["state"] == "blocked" and d is None for m, d in requests.items()):
            action = "blocked"
        elif "blocked" in states:
            action = "legacy_blocked"
        elif any(d != "granted" or jobs[m]["state"] == "failed" for m, d in requests.items()):
            action = "restricted_or_unresolved"
        elif states <= CLOSED:
            action = "settled_after_failure" if problem else "settled"
        elif {"queued", "active"} & states:
            action = "in_progress"
        elif consumed.intersection(recorded):
            action = "partial_already_used"
        elif states & CLOSED:
            action = "partial" if recorded else "missing_evidence"
        elif "refused" in latest.values():
            action = "refused"
        elif events and all(e in RETRYABLE | {DATA_REQUEST} for e in events):
            action = "technical_review"
        else:
            action = "unclassified"
        counts[action] += 1
        if problem or action not in ("settled", "in_progress"):
            record = {"original": key, "role": jobs[key]["role"], "disposition": action,
                      "members": len(members), "attempts": len(events), "member_states": member_states,
                      "refused_members": {m: refused[m] for m in members if m in refused}}
            if states & CLOSED:
                record["recorded_deliveries"] = recorded
                record["evidence_status"] = "unverified"
            if pending:
                record["pending_review"] = pending
            if reviewed:
                record["previously_reviewed"] = reviewed
            if any(m in native for m in members):
                record["legacy_native"] = {m: dict(native[m]) for m in members if m in native}
            history.append(record)
    return {"through_attempt": last, "attempts": sum(outcomes.values()), "tasks": len(jobs),
            "originals": len(groups), "outcomes": dict(outcomes), "blocked_detail": dict(blocks),
            "legacy_native": dict(sum(native.values(), Counter())),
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
