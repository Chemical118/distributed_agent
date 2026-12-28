"""One audited resumption pass over previously stopped individual assignments."""

from collections import Counter, defaultdict
import json

from . import access, orders
from .policy import DATA_REQUEST, encode, inside


def installed(db):
    return db.execute("""SELECT 1 FROM sqlite_master
        WHERE type='table' AND name='refusal_resumptions'""").fetchone() is not None


def plans(db):
    if not installed(db):
        return {}
    return {key: dict(steps=json.loads(steps), prior_number=number, queued_at=at)
            for key, steps, number, at in db.execute(
                "SELECT task,steps,prior_number,queued_at FROM refusal_resumptions ORDER BY rowid")}


def _history(db, job, role, receipts, ledger, actual, requests):
    """Check the complete route and collapse only recorded pauses and service retries."""
    task = job["id"]
    if not receipts or job["attempts"] != len(receipts):
        return None
    initial = orders.route_for(db, ledger, task, role)
    used, by_step = set(), {}
    for expected, item in enumerate(receipts, 1):
        if (item["number"] != expected or item["ended"] is None
                or item["outcome"] not in ("refused", "failed", "invalid", "timeout", DATA_REQUEST)):
            return None
        if item["outcome"] == DATA_REQUEST:
            if requests.get((task, expected), {}).get("decision") != "granted":
                return None
        elif not item["agent"]:
            return None
        step = orders.route_number(db, task, expected)
        logged = [item["model"], item["effort"]]
        if not all(logged) or step < 1:
            return None
        # Orders after the original reservation cannot change its recorded prefix.
        # Older manually dispatched calls are reconciled by ticket below.
        if initial is not None and (step > len(initial) or initial[step - 1] != logged):
            return None
        model = actual.get(item["ticket"], item["model"])
        if step in by_step:
            if by_step[step] != (logged, model):
                return None
        else:
            if model in used or step != len(by_step) + 1:
                return None
            by_step[step] = (logged, model)
        used.add(model)
    if receipts[-1]["outcome"] == DATA_REQUEST:
        return None
    offset = orders.route_number(db, task, len(receipts) + 1) - 1
    if offset != len(by_step):
        return None
    return used, offset


def exact_inputs(spec, pinned_ids, members):
    """Require every original dependency and reject unrelated additions."""
    named = set(spec["after"])
    if spec["role"] == "verification":
        return pinned_ids == named
    return {members.get(key, key) for key in named} == {members.get(key, key) for key in pinned_ids}


def _check_inputs(queue, db, spec, rows, states, blocked, count, members):
    """Preflight the same evidence which a subsequent claim will pin again."""
    choices = []
    if spec["after"]:
        pinned = queue._prior_reports(db, spec["id"], count, spec["after"])
        if not pinned:
            return False
        pinned_ids = {source for source, _, _ in pinned}
        if not exact_inputs(spec, pinned_ids, members):
            return False
        for source, number, digest in pinned:
            if (source in blocked or states.get(source) not in ("done", "negative")
                    or rows[source]["attempts"] != number or rows[source]["report_hash"] != digest):
                return False
            choices.append([source])
    queue._inputs(spec, choices, rows)
    target = inside(queue.root, f"experiments/{spec['id']}/{count + 1}")
    return not target.exists() or (target.is_dir() and not any(target.iterdir()))


def _decisions(db):
    tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    decisions = (dict(db.execute("SELECT task,decision FROM review_decisions"))
                 if "review_decisions" in tables else {})
    archived = ({r[0] for r in db.execute("SELECT task FROM hold_reviews")}
                if "hold_reviews" in tables else set())
    return decisions, archived


def run(queue, db, *, apply, now):
    """Use the caller's transaction. Never allocate a ticket or launch a worker."""
    from .resume_evidence import actual_overrides, review_exclusions

    result = {"eligible": [], "changed": [], "skipped": {}, "routes": {}}
    if installed(db):
        result["skipped"] = {key: "already_scheduled" for key in plans(db)}
        result["already_applied"] = True
        return result
    if apply:
        access.require_enabled(db)
    history = list(db.execute("""SELECT rowid AS seq,task,ticket,number,agent,model,effort,ended,outcome
                                FROM attempts ORDER BY rowid"""))
    receipts = defaultdict(list)
    for item in history:
        receipts[item["task"]].append(item)
    candidates = [key for key, items in receipts.items() if any(i["outcome"] == "refused" for i in items)]
    rows = {r["id"]: r for r in db.execute("""SELECT id,spec,state,attempts,report_hash,
            (report IS NOT NULL OR result IS NOT NULL OR candidate IS NOT NULL OR report_hash IS NOT NULL)
            AS delivered FROM tasks""")}
    decisions, archived = _decisions(db)
    members = queue._memberships(db)
    requests = queue._access_requests(db)
    states = queue._dependency_states(db, rows.values(), history, requests)
    blocked = queue._dependency_blocks(db, states, members)
    ledger = orders.load(db)
    routes = orders.overrides(ledger)
    try:
        exclusions = review_exclusions(queue.root, receipts)
        actual = actual_overrides(queue.root, receipts)
    except (OSError, ValueError):
        # Leave the pass unapplied. No task may be selected from a partial review.
        result["skipped"] = dict.fromkeys(candidates, "evidence_unavailable")
        result["evidence_unavailable"] = True
        return result

    schedules = []
    for task in candidates:
        job, items = rows.get(task), receipts[task]
        review = decisions.get(task)
        skip = result["skipped"]
        if not job or job["state"] not in {"failed", "reviewed"} or job["delivered"]:
            skip[task] = "closed_or_in_progress"
            continue
        needs_review = job["state"] == "reviewed" or task in archived
        if review not in (None, "gap") or (needs_review and review != "gap"):
            skip[task] = "review_not_open"
            continue
        if task in exclusions:
            skip[task] = exclusions[task]
            continue
        if states[task] != job["state"] or blocked.get(task, {}).keys() - {task}:
            skip[task] = "restriction_or_wait"
            continue
        spec = json.loads(job["spec"])
        role = spec["role"]
        if (role in orders.GROUPS or role == "modeling" or task in members or orders.is_peer(task)
                or orders.peer_id(task) in rows or orders.peer_id(task, orders.FABLE_PEER) in rows):
            skip[task] = "no_single_fallback"
            continue
        if spec["id"] != task or role not in routes:
            skip[task] = "no_current_order"
            continue
        checked = _history(db, job, role, items, ledger, actual, requests)
        if not checked:
            skip[task] = "invalid_or_incomplete_history"
            continue
        used, offset = checked
        steps = [step for step in routes[role] if step[0] not in used]
        if not steps:
            skip[task] = "exhausted"
            continue
        try:
            ready = _check_inputs(queue, db, spec, rows, states, blocked, job["attempts"], members)
        except (ValueError, OSError):
            ready = False
        if not ready:
            skip[task] = "check_inputs"
            continue
        result["eligible"].append(task)
        result["routes"][task] = steps
        schedules.append((task, job["state"], items[-1]["ticket"], job["attempts"], offset, encode(steps), now))

    if apply:
        db.execute("""CREATE TABLE refusal_resumptions(
            task TEXT PRIMARY KEY REFERENCES tasks(id), prior_state TEXT NOT NULL,
            prior_ticket TEXT NOT NULL UNIQUE REFERENCES attempts(ticket),
            prior_number INTEGER NOT NULL, step_offset INTEGER NOT NULL,
            steps TEXT NOT NULL, queued_at INTEGER NOT NULL)""")
        db.executemany("INSERT INTO refusal_resumptions VALUES(?,?,?,?,?,?,?)", schedules)
        for task, state, _, number, *_ in schedules:
            if db.execute("UPDATE tasks SET state='queued' WHERE id=? AND state=? AND attempts=?",
                          (task, state, number)).rowcount != 1:
                raise ValueError("task changed during historical resumption")
            result["changed"].append(task)
    result["skip_counts"] = dict(Counter(result["skipped"].values()))
    return result
