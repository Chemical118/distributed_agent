"""Durable native-agent handoffs. No implicit retry, hidden model call or job stealing."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

from . import access, directions, resume, terminal
from . import orders as model_orders
from .application import plan_application
from .evidence import validate_candidate
from .policy import (
    CONTEXT_FIELDS,
    DATA_REQUEST,
    DATA_TYPES,
    HEAD_SET,
    JOB_METADATA,
    LIMIT,
    REPORT_HOURS,
    ROLES,
    SUBDIRS,
    TRACK_LABELS,
    TRACKS,
    checked_root,
    digest,
    encode,
    identity,
    inside,
    packet,
    profile,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL,
 created INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 result TEXT, report TEXT, report_hash TEXT, candidate TEXT UNIQUE, score REAL, eligible INTEGER
);
CREATE TABLE IF NOT EXISTS attempts(
 ticket TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
 number INTEGER NOT NULL, agent TEXT UNIQUE, model TEXT, effort TEXT,
 started INTEGER NOT NULL, ended INTEGER, outcome TEXT, detail TEXT,
 UNIQUE(task,number)
);
CREATE INDEX IF NOT EXISTS by_state ON tasks(state);
"""
RETRYABLE = {"refused", "failed", "invalid", "interrupted", "timeout"}
# These pre-existing restrictions are read-only history, not valid failure inputs.
RESTRICTIONS = {"safety", "access"}
DENIED = "data_denied"
# Pre-existing blocked receipts remain terminal. New access waits can be resolved.
TERMINAL = RESTRICTIONS | {"blocked"}
REPORTED = {"done", "negative"}


class OutputIssue(ValueError):
    """Missing or malformed delivery that a normally completed worker can correct."""


def _text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"nonempty {label} required")
    return value.strip()


def _path(root: Path) -> Path:
    name = "database/jobs.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        path = inside(root, name + suffix)
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise ValueError("unsafe database link")
    return root / name


def _now():
    return int(time.time())


def _meta(db, key: str):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if not row:
        raise ValueError(f"missing metadata: {key}")
    return row[0]


def _input(root: Path, relative: str) -> Path:
    path = inside(root, relative)
    if not Path(relative).parts or Path(relative).parts[0] not in {
        "literature",
        "data",
        "experiments",
        "reviews",
        "findings",
        "hypotheses",
    }:
        raise ValueError("input must be a staged research artifact")
    if not path.is_file():
        raise ValueError(f"missing input {relative}")
    return path


def _normalize(root: Path, spec: dict) -> dict:
    if not isinstance(spec, dict) or spec.keys() - {
        "id",
        "role",
        "heads",
        "question",
        "track",
        "after",
        "inputs",
        *JOB_METADATA,
    }:
        raise ValueError("invalid job fields")
    job = identity(spec.get("id"))
    role = _text(spec.get("role"), "role")
    if role not in ROLES:
        raise ValueError("unknown role")
    heads, after, inputs = (spec.get(name, []) for name in ("heads", "after", "inputs"))
    for values in (heads, after, inputs):
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ValueError("heads, after, inputs must be string lists")
        if len(set(values)) != len(values):
            raise ValueError("duplicate list entry")
    if (not heads and role not in directions.PLANNING) or set(heads) - HEAD_SET:
        raise ValueError("unrecognized or missing output head")
    if "track" in spec and spec["track"] not in TRACKS:
        raise ValueError("unrecognized contribution track")
    metadata = {name: _text(spec[name], name) for name in CONTEXT_FIELDS if name in spec}
    metadata.update(directions.normalize(spec))
    if "data_type" in spec:
        if spec["data_type"] not in DATA_TYPES:
            raise ValueError("unrecognized data_type")
        metadata["data_type"] = spec["data_type"]
    if "data_sources" in spec:
        if not isinstance(spec["data_sources"], list):
            raise ValueError("data_sources must be a list of strings")
        sources = [_text(value, "data_sources entry") for value in spec["data_sources"]]
        if len(sources) != len(set(sources)):
            raise ValueError("duplicate data_sources entry")
        metadata["data_sources"] = sources
    return dict(
        id=job,
        role=role,
        question=_text(spec.get("question"), "question"),
        heads=sorted(heads),
        after=sorted(identity(x) for x in after),
        inputs={p: digest(_input(root, p)) for p in inputs},
        **({"track": spec["track"]} if "track" in spec else {}),
        **metadata,
    )


def initialize(root: Path, revision: str) -> dict:
    root = checked_root(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in SUBDIRS:
        (root / name).mkdir(mode=0o700, exist_ok=True)
    guide = inside(root, "AGENTS.md")
    if guide.exists() and (not guide.is_file() or guide.stat().st_nlink != 1):
        raise ValueError("expected a regular project guide")
    if not guide.exists():
        template = files("ag2_research").joinpath("coordinator.md").read_bytes()
        with guide.open("xb") as out:
            out.write(template)
    cfg = inside(root, "config/profile.json")
    if cfg.exists() and json.loads(cfg.read_text()) != profile():
        raise ValueError("project profile has changed; refusing silent migration")
    if not cfg.exists():
        with cfg.open("x") as handle:
            handle.write(json.dumps(profile(), ensure_ascii=False, indent=2) + "\n")
    db = sqlite3.connect(_path(root), timeout=15)
    try:
        db.executescript(SCHEMA)
        with db:
            if not db.execute("SELECT 1 FROM meta WHERE key='revision'").fetchone():
                access.install(db)
            for key, value in {
                "revision": revision,
                "profile": digest(cfg),
                "created": str(_now()),
            }.items():
                db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (key, value))
                if key != "created" and _meta(db, key) != value:
                    raise ValueError(f"project {key} mismatch")
    finally:
        db.close()
    return {"root": str(root), "revision": revision}


class Queue:
    def __init__(self, root: Path):
        self.root = checked_root(root)
        self.path = _path(self.root)
        if not self.path.is_file():
            raise ValueError("initialize the project first")

    @contextmanager
    def _transaction(self, write=False):
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if _meta(db, "profile") != digest(inside(self.root, "config/profile.json")):
                raise ValueError("profile checksum mismatch")
            yield db
            db.commit()
        finally:
            db.close()

    def historic_seed_ids(self) -> set[str]:
        """Never replace an assignment issued under an older policy, including failures."""
        with self._transaction() as db:
            if not db.execute(
                """SELECT 1 FROM meta WHERE key IN
                ('v1_revision','v2_revision','v3_revision','v4_revision','v5_revision','v6_revision',
                 'v7_revision','guide_revision')"""
            ).fetchone():
                return set()
            return {row[0] for row in db.execute("SELECT id FROM tasks")}

    def add(self, specs: list[dict], *, select_reviews=False) -> dict:
        if not isinstance(specs, list) or not specs:
            raise ValueError("expected a nonempty JSON array of tasks in prerequisite order")
        jobs = [_normalize(self.root, spec) for spec in specs]
        added = []
        with self._transaction(write=True) as db:
            for job in jobs:
                old = db.execute("SELECT spec FROM tasks WHERE id=?", (job["id"],)).fetchone()
                if old:
                    if old[0] != encode(job):
                        raise ValueError(f"task ID reused with changed input: {job['id']}")
                    continue
                # The CLI and all jobs with a declared decision use the same
                # check, including when split across files or concurrent adds.
                if select_reviews or job.get("research_question") or job.get("decision_impact"):
                    from .review_selection import check_new
                    check_new(db, job)
                directions.check_new(db, job, explicit_review=select_reviews)
                for dep in job["after"]:
                    if not db.execute("SELECT 1 FROM tasks WHERE id=?", (dep,)).fetchone():
                        raise ValueError(f"unknown or forward dependency: {dep}")
                db.execute(
                    "INSERT INTO tasks(id,spec,state,created) VALUES(?,?,'queued',?)",
                    (job["id"], encode(job), _now()),
                )
                added.append(job["id"])
        return {"added": added, "total_submitted": len(jobs)}

    def hold(self, job_ids: list[str], reason: str) -> dict:
        """Hold a batch under the same write lock as claim, preserving earlier holds."""
        if not isinstance(job_ids, list) or not job_ids:
            raise ValueError("expected a nonempty list of task IDs")
        jobs = dict.fromkeys(identity(job) for job in job_ids)
        reason = _text(reason, "hold reason")
        with self._transaction(write=True) as db:
            return self._hold(db, jobs, reason)

    @staticmethod
    def _hold(db, jobs, reason):
        held, already_held = [], []
        # Install on first use, in the same transaction even for existing queues.
        db.execute("""CREATE TABLE IF NOT EXISTS task_holds(
            task TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
            reason TEXT NOT NULL, held_at INTEGER NOT NULL
        )""")
        now = _now()
        for job in jobs:
            changed = db.execute(
                "UPDATE tasks SET state='held' WHERE id=? AND state='queued'", (job,)
            )
            if changed.rowcount == 1:
                db.execute(
                    "INSERT INTO task_holds(task,reason,held_at) VALUES(?,?,?) ON CONFLICT(task) DO NOTHING",
                    (job, reason, now),
                )
                held.append(job)
                continue
            row = db.execute("SELECT state FROM tasks WHERE id=?", (job,)).fetchone()
            if not row:
                raise ValueError(f"unknown task: {job}")
            if row["state"] != "held":
                raise ValueError(f"cannot hold {job}: state is {row['state']}")
            already_held.append(job)
        return {"held": held, "already_held": already_held}

    def review_holds(self, job_ids: list[str], reason: str):
        """Release an approved list for triage only. This never grants a new attempt."""
        if not isinstance(job_ids, list) or not job_ids:
            raise ValueError("expected a nonempty list of task IDs")
        jobs = dict.fromkeys(identity(key) for key in job_ids)
        reason = _text(reason, "release reason")
        now = _now()
        with self._transaction(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS hold_reviews(
                task TEXT PRIMARY KEY REFERENCES tasks(id), reason TEXT NOT NULL,
                held_at INTEGER NOT NULL, released_at INTEGER NOT NULL, release_reason TEXT NOT NULL
            )""")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='task_holds' AND type='table'").fetchone():
                raise ValueError("no held tasks")
            changed = []
            for key in jobs:
                if db.execute("SELECT 1 FROM hold_reviews WHERE task=?", (key,)).fetchone():
                    continue
                row = db.execute("""SELECT h.reason,h.held_at FROM task_holds h
                    JOIN tasks t ON t.id=h.task WHERE h.task=? AND t.state='held'
                    AND NOT EXISTS(SELECT 1 FROM attempts WHERE task=t.id AND ended IS NULL)""",
                    (key,)).fetchone()
                if not row:
                    raise ValueError(f"not a held task: {key}")
                db.execute("INSERT INTO hold_reviews VALUES(?,?,?,?,?)", (key, *row, now, reason))
                db.execute("DELETE FROM task_holds WHERE task=?", (key,))
                db.execute("UPDATE tasks SET state='review' WHERE id=?", (key,))
                changed.append(key)
            return {"changed": changed, "state": "review"}

    def record_review(self, task: str, decision: str, note: str):
        """Document a review without rewriting past attempts or authorizing a replay."""
        identity(task)
        if decision not in {"covered", "gap", "deferred", "restricted"}:
            raise ValueError("unknown review decision")
        note = _text(note, "review evidence or rationale")
        with self._transaction(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS review_decisions(
                task TEXT PRIMARY KEY REFERENCES tasks(id), decision TEXT NOT NULL,
                note TEXT NOT NULL, recorded_at INTEGER NOT NULL
            )""")
            if not db.execute("""UPDATE tasks SET state='reviewed' WHERE id=? AND state='review'
                                  AND NOT EXISTS(SELECT 1 FROM attempts WHERE task=? AND ended IS NULL)""",
                              (task, task)).rowcount:
                raise ValueError("expected a pending review")
            if model_orders.resumption(db, task):
                # Preserve the pre-resumption review verbatim if a new turn needs its own review.
                db.execute("""CREATE TABLE IF NOT EXISTS resumption_decisions(
                    task TEXT PRIMARY KEY REFERENCES refusal_resumptions(task), decision TEXT NOT NULL,
                    note TEXT NOT NULL, recorded_at INTEGER NOT NULL
                )""")
                db.execute("INSERT INTO resumption_decisions VALUES (?,?,?,?)", (task, decision, note, _now()))
            else:
                db.execute("INSERT INTO review_decisions VALUES (?,?,?,?)", (task, decision, note, _now()))
            return {"id": task, "state": "reviewed", "decision": decision}

    def record_order(self, order: dict) -> dict:
        with self._transaction(write=True) as db:
            was_grouped = bool(model_orders.group_routes(model_orders.overrides(model_orders.load(db))))
            result = model_orders.record(db, order)
            if (result["changed"] and not was_grouped
                    and model_orders.group_routes(model_orders.overrides(model_orders.load(db)))):
                # A half-issued v5 pair cannot be upgraded to an independent
                # trio. Keep the existing attempt and expose the omitted half.
                rows = {r["id"]: r for r in db.execute(
                    "SELECT id,state,attempts,json_extract(spec,'$.role') role FROM tasks")}
                halves = set()
                for key, row in rows.items():
                    if row["role"] not in model_orders.TRIOS or model_orders.is_peer(key):
                        continue
                    peer = rows.get(model_orders.peer_id(key))
                    if not peer:
                        continue
                    for a, b in ((row, peer), (peer, row)):
                        if (a["state"] == "queued" and not a["attempts"]
                                and (b["attempts"] or b["state"] != "queued")):
                            halves.add(a["id"])
                if halves:
                    result["held_at_cutover"] = self._hold(
                        db, sorted(halves), "Incomplete legacy pair at group cutover. Preserve prior work."
                    )["held"]
                # Preserve original receipts but make ineligible prior retries visible.
                old = list(db.execute("""SELECT t.id,a.outcome,a.detail FROM tasks t
                    JOIN attempts a ON a.task=t.id AND a.number=t.attempts
                    WHERE t.state='queued' AND a.ended IS NOT NULL"""))
                restricted = [r["id"] for r in old if r["outcome"] in RESTRICTIONS]
                if restricted:
                    db.executemany("UPDATE tasks SET state='failed' WHERE id=?",
                                   [(key,) for key in restricted])
                    result["restricted_at_cutover"] = restricted
            return result

    def orders(self) -> dict:
        with self._transaction() as db:
            return model_orders.describe(db)

    def resume_refusals(self, *, apply=False):
        """Preview, or atomically queue the authorized historical fallback routes once."""
        with self._transaction(write=apply) as db:
            return resume.run(self, db, apply=apply, now=_now())

    def claim(self, count=1, job_id=None) -> list[dict]:
        """Claim individual tasks and legacy retries. New groups use claim_group."""
        if type(count) is not int or not 1 <= count <= LIMIT:
            raise ValueError(f"select 1..{LIMIT} assignments")
        return self._claim(count, identity(job_id) if job_id is not None else None, group=False)

    def claim_group(self, job_id: str) -> list[dict]:
        """Reserve every independent member in one transaction, once."""
        if model_orders.is_peer(identity(job_id)):
            raise ValueError("claim-group requires the original task ID")
        return self._claim(LIMIT, job_id, group=True)

    @staticmethod
    def _memberships(db) -> dict[str, str]:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_groups'"
        ).fetchone():
            return {}
        return dict(db.execute("SELECT task,source FROM task_groups"))

    @staticmethod
    def _access_requests(db):
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_access_requests'"
        ).fetchone():
            return {}
        scopes = dict(db.execute("SELECT request_id,scope FROM access_questions")) if access.enabled(db) else {}
        return {(r["task"], r["number"]): dict(r, scope=scopes.get(r["request_id"])) for r in db.execute("""
            SELECT a.task,a.number,a.model,a.effort,r.request_id,r.dataset_id,r.decision,r.decided_at
            FROM data_access_requests r JOIN attempts a ON a.ticket=r.ticket
            WHERE a.outcome=? AND a.ended IS NOT NULL ORDER BY a.rowid""", (DATA_REQUEST,))}

    @staticmethod
    def _recoveries(db):
        """One-shot decisions stay attached to the original receipt."""
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempt_recovery'"
        ).fetchone():
            return {}
        records = {}
        for row in db.execute("""SELECT a.task,a.number,a.model,a.effort,a.outcome,
                r.action,r.turn_id,r.ready_at,r.http_code FROM attempt_recovery r
                JOIN attempts a ON a.ticket=r.ticket"""):
            records.setdefault((row["task"], row["number"]), {})[row["action"]] = dict(row)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repair_delivery'").fetchone():
            for task, number, sent in db.execute("""SELECT a.task, a.number, d.submitted_at
                    FROM attempts a JOIN repair_delivery d ON d.ticket=a.ticket"""):
                records[task, number]["send_input"]["submitted_at"] = sent
        return records

    @staticmethod
    def _dependency_states(db, jobs, history, requests):
        """Honor receipts even if a partial restore left a stale task state."""
        states = {job["id"]: job["state"] for job in jobs}
        for attempt in history:
            key, outcome = attempt["task"], attempt["outcome"]
            if outcome == DATA_REQUEST:
                decision = requests.get((key, attempt["number"]), {}).get("decision")
                if decision == "denied":
                    states[key] = DENIED
                elif decision is None and states.get(key) not in RESTRICTIONS:
                    states[key] = DATA_REQUEST
            elif outcome in TERMINAL:
                states[key] = outcome
            elif attempt["ended"] is None and states.get(key) in REPORTED:
                states[key] = "active"
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_holds'"
        ).fetchone():
            for (key,) in db.execute("SELECT task FROM task_holds"):
                states[key] = "held"
        return states

    @staticmethod
    def _dependency_blocks(db, states, members):
        """Trace restrictions through actual report handoffs and pinned experiment files."""
        pending = [(key, key) for key, state in states.items() if state in TERMINAL or state in ("held", DATA_REQUEST, DENIED, "review", "reviewed")]
        if not pending:
            return {}
        children = {}
        recorded = set()
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dependency_reports'"
        ).fetchone():
            for source, child in db.execute("""SELECT d.source,a.task FROM dependency_reports d
                    JOIN attempts a ON a.ticket=d.ticket"""):
                children.setdefault(source, set()).add(child)
                recorded.add(child)
        for child, attempts, deps, inputs in db.execute("""SELECT id,attempts,
                json_extract(spec,'$.after'),json_extract(spec,'$.inputs') FROM tasks"""):
            # Before report receipts, issued jobs required the exact named inputs.
            if attempts and child not in recorded:
                for source in json.loads(deps or "[]"):
                    children.setdefault(source, set()).add(child)
            for relative in json.loads(inputs or "{}"):
                parts = Path(relative).parts
                if len(parts) > 1 and parts[0] == "experiments":
                    children.setdefault(parts[1], set()).add(child)
        peers = {}
        for key, source in members.items():
            peers.setdefault(key, set()).add(source)
            peers.setdefault(source, set()).add(key)

        # Keep the original reason visible even across several downstream groups.
        blocks = {}
        while pending:
            key, origin = pending.pop()
            reasons = blocks.setdefault(key, {})
            if origin in reasons:
                continue
            reasons[origin] = "access" if states[origin] == DENIED else states[origin]
            pending.extend((child, origin) for child in children.get(key, ()))
            # A dataset decision follows actual inputs only, never an unrelated peer.
            if states[origin] not in {DATA_REQUEST, DENIED, "review", "reviewed"}:
                pending.extend((peer, origin) for peer in peers.get(key, ()))
        return blocks

    @staticmethod
    def _dependencies(spec, members, states, restricted, available):
        """List choices for each required report, or None if this child must wait."""
        # A named member awaiting data can be replaced by a valid group report
        # under the same rules as a missing report. Pinned files stay unavailable.
        if any(key in restricted and states.get(key) != DATA_REQUEST for key in spec["after"]):
            return None
        for relative in spec["inputs"]:
            parts = Path(relative).parts
            if len(parts) > 1 and parts[0] == "experiments" and parts[1] in restricted:
                return None

        # A named report takes precedence over an unnamed sibling, even if
        # a missing member sorts first. Keep all available named reports.
        covered = {members[key] for key in spec["after"]
                   if key in members and states.get(key) in REPORTED}
        choices = []
        for key in spec["after"]:
            if states.get(key) in REPORTED:
                choices.append([key])
                continue
            source = members.get(key)
            if spec["role"] == "verification" or source not in available:
                return None
            if source not in covered:
                choices.append(available[source])
                covered.add(source)
        return choices

    @staticmethod
    def _group_specs(db, spec, rows, unavailable):
        """Reuse an unstarted, identical v5 peer. Never repair a partial run by dispatch."""
        source = spec["id"]
        specs = [spec]
        for route_name in model_orders.GROUPS[spec["role"]]:
            peer = model_orders.peer_id(source, route_name)
            existing = rows.get(peer)
            if peer in unavailable:
                return []
            if existing and (existing["state"] != "queued" or existing["attempts"]):
                return []
            expected = dict(spec, id=peer)
            if existing and json.loads(existing["spec"]) != expected:
                raise ValueError(f"parallel assignment mismatched: {peer}")
            specs.append(expected)

        db.execute("""CREATE TABLE IF NOT EXISTS task_groups(
            task TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
            source TEXT NOT NULL REFERENCES tasks(id)
        )""")
        for member in specs:
            key = member["id"]
            if key not in rows:
                db.execute(
                    "INSERT INTO tasks(id,spec,state,created) VALUES(?,?,'queued',?)",
                    (key, encode(member), _now()),
                )
            db.execute("INSERT INTO task_groups(task,source) VALUES(?,?)", (key, source))
        return specs

    @staticmethod
    def _retry_ready(db, ledger, row, role):
        last = db.execute(
            "SELECT * FROM attempts WHERE task=? ORDER BY number DESC LIMIT 1", (row["id"],)
        ).fetchone()
        return (
            last is not None
            and last["number"] == row["attempts"]
            and last["outcome"] in RETRYABLE
            and model_orders.can_retry(db, role, last, ledger=ledger)
        )

    def _claim(self, count, job_id, *, group):
        with self._transaction(write=True) as db:
            if json.loads((self.root / "config/profile.json").read_text()) != profile():
                raise ValueError("migrate project policy before claiming tasks")
            ledger = model_orders.load(db)
            groups = model_orders.group_routes(model_orders.overrides(ledger))
            if group and not groups:
                raise ValueError("claim-group requires a parallel group order")
            rows = {
                r["id"]: r for r in db.execute(
                    "SELECT id,spec,state,attempts,report_hash FROM tasks ORDER BY attempts DESC,rowid"
                )
            }
            active = {key for key, r in rows.items() if r["state"] == "active"}
            # Open receipts and prior holds remain binding even after a partial restore.
            issued, open_attempts = Counter(), set()
            history = list(db.execute(
                "SELECT task,number,ended,outcome,detail FROM attempts ORDER BY ended,rowid"
            ))
            for attempt in history:
                task = attempt["task"]
                issued[task] += 1
                if attempt["ended"] is None:
                    if task in open_attempts:
                        raise ValueError(f"multiple open attempts for {task}")
                    open_attempts.add(task)
            active.update(open_attempts)
            remaining = min(count, LIMIT - len(active))
            if remaining <= 0:
                return []
            members = self._memberships(db)
            requests = self._access_requests(db)
            states = self._dependency_states(db, rows.values(), history, requests)
            restricted = set(self._dependency_blocks(db, states, members))
            usable = REPORTED | {"active", "queued", "failed", DATA_REQUEST, DENIED, "review", "reviewed"}
            stopped = {src for key, src in members.items() if states.get(key) not in usable}
            restricted.update(key for key, src in members.items() if src in stopped)
            # Claim order breaks ties between reports completed in the same second.
            available = {}
            for attempt in history:
                key = attempt["task"]
                if (key in members and key not in restricted and states[key] in REPORTED
                        and rows[key]["attempts"] == attempt["number"]):
                    available.setdefault(members[key], []).append(key)
            resumes = {key for (key, n), request in requests.items()
                       if request["decision"] == "granted" and rows[key]["attempts"] == n}
            recovery = {key: actions for (key, n), actions in self._recoveries(db).items()
                        if rows[key]["attempts"] == n}
            repeats = {key: actions["retry_same"] for key, actions in recovery.items()
                       if "retry_same" in actions and actions["retry_same"]["outcome"] == "failed"}
            now = _now()
            delayed = {key for key, actions in recovery.items()
                       if any(r["ready_at"] > now for r in actions.values())}
            resumes.update(repeats)
            resumed_history = resume.plans(db)
            unavailable = active | restricted | delayed | (members.keys() - resumes)

            def ready(key, spec):
                if key in unavailable or issued[key] or (groups and (
                        spec["role"] in groups or model_orders.is_peer(key))):
                    return False
                return self._dependencies(spec, members, states, restricted, available) is not None

            candidates = rows.items() if job_id is not None else directions.interleave(rows, active, ready)
            result, receipts = [], []
            for key, row in candidates:
                if job_id is not None and key != job_id:
                    continue
                if row["state"] != "queued" or key in unavailable:
                    continue
                if row["attempts"] != issued[key]:
                    continue
                spec = json.loads(row["spec"])
                if spec["id"] != key:
                    raise ValueError(f"mismatched task ID: {key}")
                role, prior = spec["role"], row["attempts"]
                if group and role not in groups:
                    raise ValueError(f"no parallel group for {role}")
                if prior:
                    if group:
                        return []
                    if key not in resumes and not self._retry_ready(db, ledger, row, role):
                        continue
                elif not group and groups and (role in groups or model_orders.is_peer(key)):
                    if job_id is not None:
                        raise ValueError("use claim-group --id with the original task ID")
                    continue
                if (key in resumes or key in resumed_history) and spec["after"]:
                    # A panel may have returned new opinions during the wait.
                    # Continue from the exact reports the paused worker received.
                    pinned = self._prior_reports(db, key, prior, spec["after"])
                    if key in resumed_history and not resume.exact_inputs(spec, {r[0] for r in pinned}, members):
                        raise ValueError(f"resumed task's input receipts changed: {key}")
                    if not pinned or any(
                        rows[source]["attempts"] != n or rows[source]["report_hash"] != expected_hash
                        for source, n, expected_hash in pinned
                    ):
                        raise ValueError(f"paused task's inputs changed: {key}")
                    if any(source in restricted or states.get(source) not in REPORTED for source, _, _ in pinned):
                        continue
                    choices = [[source] for source, _, _ in pinned]
                else:
                    choices = self._dependencies(spec, members, states, restricted, available)
                    if choices is None:
                        continue
                if group and len(groups[role]) > remaining:
                    return []
                specs = [spec]
                if group:
                    specs = self._group_specs(db, spec, rows, unavailable | issued.keys())
                    if not specs:
                        return []
                files, dependencies = self._inputs(spec, choices, rows)
                for member in specs:
                    item = self._reserve(db, ledger, member, prior + 1, files, requests)
                    repeat = repeats.get(member["id"])
                    if repeat and (item["spawn"]["model"], item["spawn"]["reasoning_effort"]) != (
                        repeat["model"], repeat["effort"]
                    ):
                        raise ValueError("service retry changed the assigned model or effort")
                    result.append(item)
                    receipts.extend(
                        (item["ticket"], dep, rows[dep]["attempts"], rows[dep]["report_hash"])
                        for dep in dependencies
                    )
                if job_id is not None or len(result) == remaining:
                    break
            if receipts:
                # Older tickets predate this record. Never infer their inputs
                # from reports that may have arrived after the original claim.
                db.execute("""CREATE TABLE IF NOT EXISTS dependency_reports(
                    ticket TEXT NOT NULL REFERENCES attempts(ticket),
                    source TEXT NOT NULL, source_attempt INTEGER NOT NULL, report_hash TEXT NOT NULL,
                    PRIMARY KEY(ticket, source),
                    FOREIGN KEY(source, source_attempt) REFERENCES attempts(task, number)
                )""")
                db.executemany("INSERT INTO dependency_reports VALUES(?,?,?,?)", receipts)
            # Preflight all paths and receipts before touching any output directories.
            for item in result:
                folder = Path(item["directory"])
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                if any(folder.iterdir()):
                    raise ValueError(f"refusing to overwrite nonempty {folder}")
            return result

    @staticmethod
    def _prior_reports(db, key, prior, names):
        """Resume a pre-receipt ticket only with its original, already finished inputs."""
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dependency_reports'").fetchone():
            pinned = list(db.execute("""SELECT d.source,d.source_attempt,d.report_hash
                FROM dependency_reports d JOIN attempts a ON a.ticket=d.ticket
                WHERE a.task=? AND a.number=? ORDER BY d.rowid""", (key, prior)))
            if pinned:
                return pinned
        # v6 and older required all exact named dependencies. Do not infer
        # substitutions after that cutover, even when the table is missing.
        legacy = db.execute("""SELECT started FROM attempts WHERE task=? AND number=? AND
            rowid <= (SELECT max(CAST(value AS INTEGER)) FROM meta
                WHERE key GLOB 'v[1-6]_last_attempt_rowid')""", (key, prior)).fetchone()
        if not legacy:
            return []
        pinned = []
        for source in names:
            report = db.execute("""SELECT t.id,t.attempts,t.report_hash FROM tasks t
                JOIN attempts a ON t.id=a.task AND a.number=t.attempts WHERE t.id=?
                AND a.ended<=? AND a.outcome IN ('report','candidate','negative')
                AND t.report_hash IS NOT NULL""", (source, legacy[0])).fetchone()
            if not report:
                return []
            pinned.append(report)
        return pinned

    def _inputs(self, spec, choices, rows):
        files, selected = [], []
        for relative, hashed in spec["inputs"].items():
            file = _input(self.root, relative)
            if digest(file) != hashed:
                raise ValueError(f"staged input changed: {relative}")
            files.append(file)
        # Only an unnamed substitute has alternatives. A changed named
        # report or staged file always invalidates the claim.
        for candidates in choices:
            for dep in candidates:
                old = rows[dep]
                parent = inside(self.root, f"experiments/{dep}/{old['attempts']}/report.md")
                if parent.is_file() and digest(parent) == old["report_hash"]:
                    files.append(parent)
                    selected.append(dep)
                    break
            else:
                raise ValueError(f"dependency changed: {', '.join(candidates)}")
        return list(dict.fromkeys(files)), selected

    def _reserve(self, db, ledger, spec, number, files, requests):
        job = spec["id"]
        folder = inside(self.root, f"experiments/{job}/{number}")
        if folder.exists() and any(folder.iterdir()):
            raise ValueError(f"refusing to overwrite nonempty {folder}")
        ticket = secrets.token_hex(16)
        step, steps = model_orders.dispatch_route(db, ledger, job, spec["role"], number, first_claim=number == 1)
        if steps is None:
            assignment = packet(spec, folder, step, files)
        else:
            if not 1 <= step <= len(steps):
                raise ValueError(f"no model step {step} for {job}")
            assignment = packet(spec, folder, 1, files)
            assignment["model"], assignment["reasoning_effort"] = steps[step - 1]
        if access.enabled(db):
            assignment["message"] += access.WORKER_GUIDE
            if access.vm_checks_enabled(db):
                assignment["message"] += access.VM_GUIDE
        if step != number:
            approved = [({"dataset_id": r["dataset_id"], "scope": r["scope"]} if r["scope"] else r["dataset_id"])
                        for (key, _), r in requests.items()
                        if key == job and r["decision"] == "granted"]
            if approved:
                assignment["message"] += (
                    f"\nAccess confirmed for {encode(approved)}. Use only the approved scope. "
                    "Keep credentials and restricted data out of model inputs."
                )
            previous = requests.get((job, number - 1))
            if previous:
                if (assignment["model"], assignment["reasoning_effort"]) != (
                    previous["model"], previous["effort"]
                ):
                    raise ValueError("resumed assignment does not match the paused model")
            # A retry after an access grant still needs the original progress.
            progress = [inside(self.root, f"experiments/{job}/{n}") for (task, n), req in requests.items()
                        if task == job and req["decision"] == "granted"
                        and (req["model"], req["effort"]) == (assignment["model"], assignment["reasoning_effort"])]
            if progress:
                assignment["message"] += (
                    " Resume the pending step. Review your prior progress read-only in "
                    + ", ".join(map(str, progress))
                    + ". Verify partial work before use. Write new outputs only to the new directory."
                )
        db.execute("UPDATE tasks SET state='active', attempts=? WHERE id=?", (number, job))
        db.execute(
            "INSERT INTO attempts(ticket,task,number,model,effort,started) VALUES(?,?,?,?,?,?)",
            (ticket, job, number, assignment["model"], assignment["reasoning_effort"], _now()),
        )
        return dict(id=job, ticket=ticket, directory=str(folder), spawn=assignment)

    @staticmethod
    def _active(db, ticket):
        row = db.execute(
            """SELECT a.* FROM attempts a JOIN tasks t ON t.id=a.task
               WHERE a.ticket=? AND a.ended IS NULL AND t.state='active' AND t.attempts=a.number""",
            (ticket,),
        ).fetchone()
        if not row:
            raise ValueError("unknown or closed attempt")
        return row

    def bind(self, ticket, agent):
        with self._transaction(write=True) as db:
            row = self._active(db, ticket)
            if row["agent"] and row["agent"] != agent:
                raise ValueError("agent already bound")
            db.execute("UPDATE attempts SET agent=? WHERE ticket=?", (identity(agent), ticket))
        return {"id": row["task"], "agent": agent}

    def fail(self, ticket: str, cause: str, detail: str):
        if cause not in RETRYABLE:
            raise ValueError("unknown failure category")
        detail = _text(detail, "failure without credentials")
        return self._process(ticket, cause, detail)

    def complete(self, ticket: str):
        return self._process(ticket, "complete")

    def settle(self, ticket: str):
        """Inspect a native completion before closing its agent or consuming a route step."""
        return self._process(ticket, "settle")

    def _process(self, ticket, command, detail=None):
        with self._transaction() as db:
            row = self._active(db, ticket)
            prior = self._recoveries(db).get((row["task"], row["number"]), {})
            has_handoffs = access.enabled(db)
            question = access.pending_worker(db, ticket) if has_handoffs else None
        if question and access.via_vm(question):
            with self._transaction(write=True) as db:
                row = self._active(db, ticket)
                current = access.pending_worker(db, ticket)
                if not current or current["request_id"] != question["request_id"]:
                    return dict(id=row["task"], state="active", action="review", reason="handoff changed, settle again")
                result = self._check_vm_worker(db, row, current)
                if result:
                    self._reserve_vm_workers(db, current["request_id"], [result])
                    return result
        elif question:
            if question["asked_at"] is None and question["decision"] == "denied":
                with self._transaction(write=True) as db:
                    return self._denied_vm_worker(db, self._active(db, ticket))
            if question["asked_at"] is None:
                return dict(access.prompt(question, new=False), id=row["task"], state="active")
            with self._transaction(write=True) as db:
                return self._sync_worker_access(db, ticket, access.question(db, question["request_id"]))
        event = terminal.read_terminal(self.root, row["agent"]) if row["agent"] else terminal.Terminal("unknown")
        pending = {"id": row["task"], "state": "active"}
        repair = prior.get("send_input")
        if event.kind == "running":
            return dict(pending, action="wait")
        if repair and repair["turn_id"] == event.turn_id:
            # A reservation precedes native delivery. A lost acknowledgement
            # requires reconciliation, never an automatic second send.
            if "submitted_at" not in repair and _now() - repair["ready_at"] >= 120:
                return dict(pending, action="review", reason="check unconfirmed repair delivery")
            return dict(pending, action="wait_for_repair", sent="submitted_at" in repair)
        if has_handoffs and event.kind != "refused":
            try:
                marker = access.marker(self.root, row)
            except (ValueError, OSError, RecursionError):
                return dict(pending, action="review", reason="check invalid access.json")
            if marker:
                if event.kind not in ("returned", "service"):
                    return dict(pending, action="review", reason="verify access handoff and worker stop")
                if marker["kind"] == "application":
                    return dict(pending, action="check_application", **marker)
                with self._transaction(write=True) as db:
                    if (marker["kind"] == "captcha" and access.vm_checks_enabled(db)
                            and access.repeated_vm_step(db, ticket, marker["dataset_id"], marker["scope"])):
                        return dict(pending, action="review",
                                    reason="check repeated CAPTCHA marker and delivery of the verified VM material")
                    return self._register_access(db, step=None, ticket=ticket, **marker)
        if event.kind == "service":
            return self._recover(ticket, event, "retry_same")
        if event.kind == "refused":
            return self._failure(ticket, "refused", "Native stop_reason=refusal", action=True)
        if event.kind == "aborted" and (command == "interrupted" or repair):
            return self._failure(ticket, "interrupted", "Native turn aborted", action=True)
        if event.kind == "unknown" and event.turn_id:
            # A native task_complete contains an error, but its type is uncertain.
            # Preserve the receipt and free this slot without guessing a new route.
            with self._transaction(write=True) as db:
                row = self._active(db, ticket)
                if terminal.read_terminal(self.root, row["agent"]) != event:
                    return dict(pending, action="review", reason="worker state changed")
                detail = f"HTTP {event.code}" if event.code else "Unknown native terminal error"
                result = self._close_attempt(db, row, "unclassified", detail, "review")
                return dict(result, action="review", http_code=event.code, reason=detail)
        if event.kind != "returned":
            # Missing evidence cannot establish a service outage or a refusal.
            # Keep the explicit offline API for legacy or unbound assignments.
            if command == "settle" or repair or event.turn_id:
                return dict(pending, action="review", http_code=event.code)
            if command == "complete":
                return self._complete(ticket)
            return self._failure(ticket, command, detail)
        if command in RETRYABLE:
            if command == "invalid":
                return self._recover(ticket, event, "send_input")
            return dict(pending, action="review", reason="worker returned a reply, verify the reported issue")
        try:
            result = self._complete(ticket)
        except OutputIssue as exc:
            return self._recover(ticket, event, "send_input", str(exc))
        return dict(result, action="completed")

    def _failure(self, ticket, cause, detail, *, action=False):
        with self._transaction(write=True) as db:
            row = self._active(db, ticket)
            return self._finish_failure(db, row, cause, detail, action=action)

    def _finish_failure(self, db, row, cause, detail, *, action=True):
        role = db.execute(
            "SELECT json_extract(spec,'$.role') FROM tasks WHERE id=?", (row["task"],)
        ).fetchone()[0]
        retry = (cause in RETRYABLE and row["task"] not in self._memberships(db)
                 and model_orders.can_retry(db, role, row))
        result = self._close_attempt(db, row, cause, detail, "queued" if retry else "failed")
        if action:
            result.update(action="fallback" if retry else "stop", outcome=cause)
        return result

    def _blocked_tasks(self, db):
        states = self._dependency_states(
            db, db.execute("SELECT id,state,attempts FROM tasks"),
            db.execute("SELECT task,number,outcome,detail,ended FROM attempts"),
            self._access_requests(db),
        )
        return self._dependency_blocks(db, states, self._memberships(db))

    def _recover(self, ticket, event, action, issue="Check the required report and JSON fields."):
        """Reserve a single recovery per model step, even across restarts or concurrent checks."""
        with self._transaction(write=True) as db:
            row = self._active(db, ticket)
            job = row["task"]
            if access.pending_worker(db, ticket):
                return dict(id=job, state="active", action="review", reason="access handoff already in progress")
            db.execute("""CREATE TABLE IF NOT EXISTS attempt_recovery(
                ticket TEXT NOT NULL REFERENCES attempts(ticket),
                action TEXT NOT NULL CHECK(action IN ('retry_same','send_input','defer_fallback')),
                turn_id TEXT NOT NULL, ready_at INTEGER NOT NULL, http_code INTEGER,
                PRIMARY KEY(ticket, action)
            )""")
            previous = db.execute("""SELECT r.turn_id,r.ticket FROM attempt_recovery r
                JOIN attempts a ON a.ticket=r.ticket
                WHERE a.task=? AND a.model=? AND r.action IN ('retry_same','send_input')""",
                (job, row["model"])).fetchone()
            delay = event.retry_after
            if delay is None:
                delay = (120 if previous else 60) if event.code == 429 else 0
            ready = _now() + delay
            if previous:
                if previous["ticket"] == ticket and previous["turn_id"] == event.turn_id:
                    return {"id": job, "state": "active", "action": "wait_for_repair"}
                if action == "send_input":
                    return self._finish_failure(db, row, "invalid", "Invalid outputs after recovery")
                result = self._finish_failure(db, row, "failed", "Execution service error after recovery")
                if delay and result["state"] == "queued":
                    db.execute("INSERT INTO attempt_recovery VALUES(?,?,?,?,?)",
                               (ticket, "defer_fallback", event.turn_id, ready, event.code))
                    result["retry_at"] = ready
                return result
            if job in self._blocked_tasks(db):
                return {"id": job, "state": "active", "action": "review", "interrupt_required": True}
            db.execute("INSERT INTO attempt_recovery VALUES(?,?,?,?,?)",
                       (ticket, action, event.turn_id, ready, event.code))
            if action == "retry_same":
                reason = "Execution service failure" + (f" HTTP {event.code}" if event.code else "")
                result = self._close_attempt(db, row, "failed", reason, "queued")
                return dict(result, action=action, retry_at=ready, model=row["model"], effort=row["effort"])
            folder = inside(self.root, f"experiments/{job}/{row['number']}")
            message = (
                f"Finish the existing assignment in {folder}. Delivery check: {issue} "
                "Use only the work and evidence already gathered. No new search, data access, or analysis. "
                "Write the Korean report.md and result.json in this directory. Include a nonempty summary, "
                "the original disposition, and sources as a nonempty list of precise, verified locators. "
                "Keep unverified material and missing evidence explicit. Never invent findings or citations. "
                "If a requirement cannot be met, report the gap. Verify both files and JSON before replying."
            )
            return {"id": job, "state": "active", "action": action,
                    "send_input": {"target": row["agent"], "interrupt": False, "message": message}}

    def repair_sent(self, ticket: str, submission: str):
        """Acknowledge a successful send_input without resending on restart."""
        submission = identity(submission)
        with self._transaction(write=True) as db:
            row = self._active(db, ticket)
            repair = self._recoveries(db).get((row["task"], row["number"]), {}).get("send_input")
            if not repair:
                raise ValueError("no pending repair")
            db.execute("""CREATE TABLE IF NOT EXISTS repair_delivery(
                ticket TEXT PRIMARY KEY REFERENCES attempts(ticket), submission TEXT UNIQUE NOT NULL,
                submitted_at INTEGER NOT NULL
            )""")
            sent = db.execute("SELECT submission FROM repair_delivery WHERE ticket=?", (ticket,)).fetchone()
            if sent and sent[0] != submission:
                raise ValueError("repair already submitted")
            if not sent:
                db.execute("INSERT INTO repair_delivery VALUES(?,?,?)", (ticket, submission, _now()))
            return {"id": row["task"], "state": "active", "sent": True}

    def repair_undeliverable(self, ticket):
        """Close an unsent repair only after its original completion is reconfirmed."""
        with self._transaction(write=True) as db:
            row = self._active(db, ticket)
            repair = self._recoveries(db).get((row["task"], row["number"]), {}).get("send_input")
            if not repair:
                raise ValueError("no pending repair")
            if "submitted_at" in repair:
                raise ValueError("repair already submitted")
            latest = terminal.read_terminal(self.root, row["agent"])
            if latest.kind != "returned" or latest.turn_id != repair["turn_id"]:
                raise ValueError("worker state changed, use settle")
            return self._finish_failure(db, row, "invalid", "Correction could not be delivered")

    def request_data_access(self, *, dataset_id, scope, kind, step=None, ticket=None):
        with self._transaction(write=True) as db:
            return self._register_access(db, dataset_id, scope, kind, step, ticket)

    def _stopped_access_worker(self, db, ticket, dataset_id, scope, kind):
        row = self._active(db, ticket)
        event = terminal.read_terminal(self.root, row["agent"]) if row["agent"] else None
        if not event or event.kind not in ("returned", "service"):
            raise ValueError("worker must report the human step and stop")
        if self._repair_pending(db, row, event):
            raise ValueError("settle the existing worker correction first")
        marker = access.marker(self.root, row)
        if marker and ((marker["dataset_id"], marker["scope"]) != (dataset_id, scope)
                       or marker["kind"] not in (kind, "application")):
            raise ValueError("worker access scope changed")
        return row, event, marker

    def _repair_pending(self, db, row, event):
        repair = self._recoveries(db).get((row["task"], row["number"]), {}).get("send_input")
        return bool(repair and repair["turn_id"] == event.turn_id)

    def _denied_vm_worker(self, db, row):
        event = terminal.read_terminal(self.root, row["agent"])
        if event.kind in ("returned", "service", "aborted"):
            result = self._close_attempt(db, row, "unclassified", "Access denied for this scope", "review")
            return dict(result, action="review")
        return dict(id=row["task"], state="active", action="review", interrupt_required=True)

    def _register_access(self, db, dataset_id, scope, kind, step, ticket, *, application=False):
        vm_checks = kind == "captcha" and access.vm_checks_enabled(db)
        if ticket is not None:
            row, event, marker = self._stopped_access_worker(db, ticket, dataset_id, scope, kind)
            prior = access.pending_worker(db, ticket)
            if prior and (prior["dataset_id"], prior["scope"], prior["kind"]) != (dataset_id, scope, kind):
                raise ValueError("worker already has an access handoff")
            if vm_checks and db.execute("""SELECT 1 FROM vm_worker_turns WHERE ticket=?
                    AND turn_id=? AND handoff='application'""", (ticket, event.turn_id)).fetchone():
                application = True
            if application and (not marker or marker["kind"] != "application"):
                raise ValueError("application handoff changed")
        if vm_checks and db.execute("""SELECT 1 FROM access_questions WHERE dataset_id=? AND scope=?
                AND decision='denied'""", (dataset_id, scope)).fetchone():
            if ticket is not None:
                return self._denied_vm_worker(db, row)
            raise ValueError("access denied for this scope")
        question, new = access.register(db, dataset_id=dataset_id, scope=scope, kind=kind,
                                        now=_now(), step=step, ticket=ticket)
        result = access.prompt(question, new=new, vm_checks=vm_checks)
        if ticket is not None:
            if vm_checks:
                handoff = marker["kind"] if marker else "direct"
                key = question["request_id"]
                pinned = access.vm_turn(db, ticket, key)
                if prior is None and not pinned:
                    # Only a new attachment establishes the worker's identity and handoff.
                    db.execute("""INSERT INTO vm_worker_turns(ticket,request_id,turn_id,handoff)
                                  VALUES(?,?,?,?)""", (ticket, key, event.turn_id, handoff))
                elif not pinned or (pinned["turn_id"], pinned["handoff"]) != (event.turn_id, handoff):
                    raise ValueError("verify the original handoff before continuing")
            result["id"] = row["task"]
            if question["asked_at"] is not None:
                return self._sync_worker_access(db, ticket, question)
        return result

    def application_plan(self, facts, *, dataset_id, scope, step=None, ticket=None):
        """Evaluate independently checked facts. The coordinator owns external actions."""
        dataset_id, scope = identity(dataset_id), identity(scope)
        if (step is None) == (ticket is None):
            raise ValueError("one main step or worker required")
        if step is not None:
            identity(step)
        plan = plan_application(facts)
        with self._transaction(write=True) as db:
            access.require_enabled(db)
            if ticket is not None:
                row = self._active(db, ticket)
                if not row["agent"] or terminal.read_terminal(self.root, row["agent"]).kind not in ("returned", "service"):
                    raise ValueError("worker must stop before a handoff")
                handoff = access.marker(self.root, row)
                if not handoff or (handoff["dataset_id"], handoff["scope"], handoff["kind"]) != (
                        dataset_id, scope, "application"):
                    raise ValueError("application does not match worker handoff")
            if facts["receipt"] != "not_submitted":
                receipt = access.reserve_application(db, dataset_id, scope, facts["procedure"], _now(), facts["receipt"])
                if plan["action"] == "check_status":
                    return receipt
            if plan["action"] == "human_required":
                return self._register_access(db, dataset_id, scope, plan["kind"], step, ticket, application=True)
            if plan["action"] == "submit_application":
                if db.execute("""SELECT 1 FROM access_questions
                        WHERE dataset_id=? AND scope=? AND (decision IS NULL OR decision='denied')""",
                        (dataset_id, scope)).fetchone():
                    raise ValueError("an unresolved or denied human step prevents submission")
                plan = access.reserve_application(db, dataset_id, scope, facts["procedure"], _now())
            return plan

    def application_receipt(self, submission_id, receipt):
        if receipt not in ("received", "not_submitted"):
            raise ValueError("verify the receipt first")
        with self._transaction(write=True) as db:
            access.require_enabled(db)
            if not db.execute("""UPDATE application_submissions SET receipt=?, checked_at=?
                    WHERE submission_id=? AND receipt IS NULL""", (receipt, _now(), identity(submission_id))).rowcount:
                raise ValueError("unknown or settled submission")
            return {"receipt": receipt}

    def access_prompt(self, key, vm_tab=None, unavailable=False, confirmed_unsent=False):
        with self._transaction(write=True) as db:
            return access.prepare(db, key, vm_tab, unavailable, confirmed_unsent)

    def verify_vm_access(self, key, *, dataset_id, scope, vm_tab, verified=False):
        """Continue in place. A usable page consumes neither a model step nor a repair."""
        with self._transaction(write=True) as db:
            q = access.verify_vm(db, key, dataset_id=dataset_id, scope=scope, vm_tab=vm_tab,
                                 verified=verified, now=_now())
            steps = [r[0] for r in db.execute(
                "SELECT step FROM access_main_steps WHERE request_id=? ORDER BY rowid", (key,))]
            tickets = list(db.execute("""SELECT ticket FROM access_workers JOIN attempts USING(ticket)
                                         WHERE request_id=? AND ended IS NULL""", (key,)))
            workers = []
            for (ticket,) in tickets:
                row = self._active(db, ticket)
                result = self._check_vm_worker(db, row, q)
                # A newer turn must go through normal settlement, never another send.
                workers.append(result or dict(id=row["task"], ticket=ticket, action="settle_worker"))
            self._reserve_vm_workers(db, key, workers)
            return dict(access.describe(q), action="continue_in_vm", main_steps=steps, workers=workers)

    def _reserve_vm_workers(self, db, key, workers):
        """Check the full dependency graph after all changed handoffs have been isolated."""
        ready = [w for w in workers if w["action"] in ("resume_vm_worker", "check_application")]
        if not ready:
            return
        blocks = self._blocked_tasks(db)
        for worker in ready:
            ticket = worker["ticket"]
            if worker["id"] in blocks:
                row = self._active(db, ticket)
                reason = "VM continuation stopped by a dependency restriction"
                result = self._close_attempt(db, row, "unclassified", reason, "review")
                worker.clear()
                worker.update(result, ticket=ticket, action="review", reason=reason)
            elif worker["action"] == "resume_vm_worker":
                db.execute("UPDATE vm_worker_turns SET reserved_at=? WHERE ticket=? AND request_id=?",
                           (_now(), ticket, key))

    def _check_vm_worker(self, db, row, q):
        """Verify the original turn and handoff under the queue lock."""
        ticket, key = row["ticket"], q["request_id"]
        info = dict(access.describe(q), id=row["task"], ticket=ticket, state="active")
        pinned = access.vm_turn(db, ticket, key)
        event = terminal.read_terminal(self.root, row["agent"])

        def detach():
            db.execute("DELETE FROM access_workers WHERE ticket=? AND request_id=?", (ticket, key))

        def review(reason):
            # A stopped worker with missing evidence must not retain a slot forever.
            result = self._close_attempt(db, row, "unclassified", reason, "review")
            return dict(result, ticket=ticket, action="review", reason=reason)

        if not event.turn_id:
            return dict(info, action="check_vm_worker", reason="worker log unavailable")
        if pinned and pinned["turn_id"] != event.turn_id:
            detach()
            return None
        if event.kind not in ("returned", "service"):
            if event.kind == "running":
                return dict(info, action="wait")
            detach()
            return None
        if not pinned:
            # A pre-upgrade question has no original turn proof. Never invent it on verification.
            return review("no original CAPTCHA turn receipt")
        if pinned["reserved_at"] is not None:
            return dict(info, action="check_vm_worker", sent=pinned["submission"] is not None)
        if self._repair_pending(db, row, event):
            detach()
            return dict(info, action="wait_for_repair")
        if access.conflicting_step(db, q):
            return review("another pending or denied step prevents VM continuation")
        if not access.matches_handoff(self.root, row, q, pinned):
            return review("worker handoff changed after registration")
        if pinned["handoff"] == "application":
            detach()
            return dict(info, action="check_application", kind="application")
        message = (
            f"Continue the original assignment in the same folder from {q['dataset_id']} ({q['scope']}). "
            "Remove the obsolete access.json if present. Use only the permitted public material "
            "supplied by the coordinator for this step. Do not retry the challenged web tool, "
            "control the VM or assume any new permission. Report any remaining gap."
        )
        return dict(info, action="resume_vm_worker",
                    send_input=dict(target=row["agent"], interrupt=False, message=message))

    def vm_delivery(self, key, ticket, *, submission=None, undeliverable=False):
        """Record the send receipt or release the slot after confirmed non-delivery."""
        if (submission is None) != undeliverable:
            raise ValueError("supply either a submission or confirmed non-delivery")
        with self._transaction(write=True) as db:
            q = access.question(db, key)
            pinned = access.vm_turn(db, ticket, key) if access.via_vm(q) else None
            if not pinned or pinned["reserved_at"] is None or pinned["undeliverable_at"] is not None:
                raise ValueError("no matching VM continuation")
            if submission is not None:
                submission = identity(submission)
                if pinned["submission"] not in (None, submission):
                    raise ValueError("VM continuation already submitted")
                db.execute("UPDATE vm_worker_turns SET submission=? WHERE ticket=? AND request_id=?",
                           (submission, ticket, key))
                return dict(request_id=key, ticket=ticket, sent=True)
            row = self._active(db, ticket)
            latest = terminal.read_terminal(self.root, row["agent"])
            if (pinned["submission"] is not None or latest.kind not in ("returned", "service")
                    or latest.turn_id != pinned["turn_id"]):
                raise ValueError("VM continuation submitted or worker state changed, use settle")
            db.execute("UPDATE vm_worker_turns SET undeliverable_at=? WHERE ticket=? AND request_id=?",
                       (_now(), ticket, key))
            result = self._close_attempt(db, row, "unclassified", "VM continuation not delivered", "review")
            return dict(result, action="review")

    def access_asked(self, key):
        """Preserve delivery even if a stopped worker's log becomes unavailable."""
        with self._transaction(write=True) as db:
            q = access.question(db, key)
            if access.needs_vm(q):
                raise ValueError("record the VM handoff or its unavailability first")
            if q["decision"] is not None:
                raise ValueError("access question already closed")
            if q["asked_at"] is None:
                db.execute("UPDATE access_questions SET asked_at=? WHERE request_id=?", (_now(), key))
        with self._transaction(write=True) as db:
            q = access.question(db, key)
            tickets = list(db.execute("""SELECT ticket FROM access_workers JOIN attempts USING(ticket)
                WHERE request_id=? AND ended IS NULL""", (key,)))
            workers = [self._sync_worker_access(db, ticket, q) for (ticket,) in tickets]
            result = access.prompt(q)
            if workers:
                result["workers"] = workers
            return result

    def _sync_worker_access(self, db, ticket, q):
        row = self._active(db, ticket)
        event = terminal.read_terminal(self.root, row["agent"])
        pinned = access.vm_turn(db, ticket, q["request_id"]) if access.vm_checks_enabled(db) else None
        if pinned and event.turn_id and pinned["turn_id"] != event.turn_id:
            db.execute("DELETE FROM access_workers WHERE ticket=? AND request_id=?", (ticket, q["request_id"]))
            return dict(access.describe(q), id=row["task"], ticket=ticket, state="active", action="settle_worker")
        if event.kind not in ("returned", "service", "aborted"):
            return dict(access.describe(q), id=row["task"], state="active", action="check_access_worker")
        if pinned and not access.matches_handoff(self.root, row, q, pinned):
            reason = "worker handoff changed before question acknowledgement"
            result = self._close_attempt(db, row, "unclassified", reason, "review")
            return dict(result, ticket=ticket, action="review", reason=reason)
        # The user's response may have arrived during an outage of the terminal log.
        decision = q["decision"]
        result = self._pause_for_access(db, ticket, q["dataset_id"], q["request_id"], confirmed=q)
        action = {None: "wait_for_access", "granted": "resume_worker", "denied": "stop"}[decision]
        return dict(access.describe(q), **result, action=action)

    def resume_main_access(self, key, step):
        with self._transaction(write=True) as db:
            q = access.question(db, key)
            if q["decision"] != "granted" or (access.via_vm(q) and access.conflicting_step(db, q)):
                raise ValueError("access not verified")
            if not db.execute("""UPDATE access_main_steps SET resumed_at=? WHERE request_id=?
                    AND step=? AND resumed_at IS NULL""", (_now(), key, identity(step))).rowcount:
                raise ValueError("unknown or resumed main step")
            return dict(access.describe(q), task=step, action="resume_main")

    def await_data_access(self, ticket: str, *, dataset_id: str, request_id: str):
        """Compatibility for tickets with an already delivered native question."""
        dataset_id, request_id = identity(dataset_id), identity(request_id)
        with self._transaction(write=True) as db:
            if access.enabled(db) and (access.pending_worker(db, ticket)
                    or access.marker(self.root, self._active(db, ticket))
                    or db.execute("SELECT 1 FROM access_questions WHERE request_id=?", (request_id,)).fetchone()):
                raise ValueError("use access-asked for a registered question")
            return self._pause_for_access(db, ticket, dataset_id, request_id)

    def _pause_for_access(self, db, ticket, dataset_id, request_id, *, confirmed=None):
        row = self._active(db, ticket)
        if confirmed is None and row["agent"]:
            if terminal.read_terminal(self.root, row["agent"]).kind not in {"returned", "aborted"}:
                raise ValueError("confirm the worker stopped before requesting access")
        db.execute("""CREATE TABLE IF NOT EXISTS data_access_requests(
            ticket TEXT PRIMARY KEY NOT NULL REFERENCES attempts(ticket),
            dataset_id TEXT NOT NULL, request_id TEXT NOT NULL,
            decision TEXT CHECK(decision IN ('granted','denied')), decided_at INTEGER
        )""")
        if confirmed is None and db.execute("""SELECT 1 FROM data_access_requests WHERE request_id=?
                AND (dataset_id<>? OR decision IS NOT NULL)""", (request_id, dataset_id)).fetchone():
            raise ValueError("request ID already resolved or assigned to different data")
        decision = confirmed["decision"] if confirmed else None
        db.execute("""INSERT INTO data_access_requests(ticket,dataset_id,request_id,decision,decided_at)
                      VALUES(?,?,?,?,?)""", (ticket, dataset_id, request_id, decision,
                                            confirmed["decided_at"] if decision else None))
        state = {None: "blocked", "granted": "queued", "denied": "failed"}[decision]
        return self._close_attempt(db, row, DATA_REQUEST, dataset_id, state)

    def resolve_data_access(self, request_id: str, dataset_id: str, decision: str, *, verified=False):
        """Atomically resume only the tickets waiting on this exact user request."""
        request_id, dataset_id = identity(request_id), identity(dataset_id)
        if decision not in ("granted", "denied", "later"):
            raise ValueError("expected granted, denied or later")
        with self._transaction(write=True) as db:
            q = None
            if access.enabled(db):
                q = db.execute("SELECT * FROM access_questions WHERE request_id=?", (request_id,)).fetchone()
            matches = [r for r in self._access_requests(db).values()
                       if r["request_id"] == request_id and r["dataset_id"] == dataset_id]
            if (q is None and not matches) or (q and q["dataset_id"] != dataset_id):
                raise ValueError("no matching data access request")
            if q and q["asked_at"] is None:
                raise ValueError("send and acknowledge the question first")
            previous = {r["decision"] for r in matches}
            if q:
                previous.add(q["decision"])
            if previous == {decision}:
                return {"decision": decision, "changed": []}
            if previous != {None}:
                raise ValueError("data access request already resolved")
            if decision == "later":
                return {"decision": "later", "changed": [], "state": "blocked"}
            result = {"decision": decision, "changed": [r["task"] for r in matches]}
            now = _now()
            if q:
                if decision == "granted" and verified is not True:
                    raise ValueError("verify actual access and permitted use before resuming")
                db.execute("UPDATE access_questions SET decision=?, decided_at=? WHERE request_id=?",
                           (decision, now, request_id))
                if decision == "denied" and access.vm_checks_enabled(db):
                    # An unprepared browser check for the same denied scope needs no second question.
                    waiting = db.execute("""SELECT request_id FROM access_questions WHERE dataset_id=?
                        AND scope=? AND kind='captcha' AND vm_tab IS NULL AND asked_at IS NULL
                        AND decision IS NULL""", (dataset_id, q["scope"])).fetchone()
                    if waiting:
                        db.execute("UPDATE access_questions SET decision='denied',decided_at=? WHERE request_id=?",
                                   (now, waiting[0]))
                        result["workers"] = [self._denied_vm_worker(db, self._active(db, ticket))
                            for (ticket,) in db.execute("""SELECT ticket FROM access_workers
                                JOIN attempts USING(ticket) WHERE request_id=? AND ended IS NULL""", (waiting[0],))]
                if decision == "granted":
                    result["main_steps"] = [r[0] for r in db.execute(
                        "SELECT step FROM access_main_steps WHERE request_id=? ORDER BY rowid", (request_id,))]
            state = "queued" if decision == "granted" else "failed"
            for request in matches:
                updated = db.execute("""UPDATE tasks SET state=?
                    WHERE id=? AND state='blocked' AND attempts=?""",
                    (state, request["task"], request["number"]))
                if updated.rowcount != 1:
                    raise ValueError("stale data access request")
            if matches:
                db.execute("""UPDATE data_access_requests SET decision=?,decided_at=?
                    WHERE request_id=? AND dataset_id=? AND decision IS NULL""",
                    (decision, now, request_id, dataset_id))
            return result

    @staticmethod
    def _close_attempt(db, row, cause, detail, state):
        db.execute(
            "UPDATE attempts SET ended=?,outcome=?,detail=? WHERE ticket=?",
            (_now(), cause, detail, row["ticket"]),
        )
        db.execute("UPDATE tasks SET state=? WHERE id=?", (state, row["task"]))
        return {"id": row["task"], "state": state}

    def _complete(self, ticket: str):
        with self._transaction() as db:
            row = self._active(db, ticket)
            declared, options = db.execute(
                """SELECT json_extract(spec,'$.track'),json_extract(spec,'$.alternatives')
                   FROM tasks WHERE id=?""", (row["task"],)
            ).fetchone()
        if not row["agent"]:
            raise ValueError("record the actual agent ID first")
        job = row["task"]
        relative = f"experiments/{job}/{row['number']}/"
        report = inside(self.root, relative + "report.md")
        raw = inside(self.root, relative + "result.json")
        if not all(p.is_file() and p.stat().st_size <= 4_194_304 for p in (report, raw)):
            raise OutputIssue("expected report.md and result.json, max 4 MiB each")
        try:
            report_bytes = report.read_bytes()
            _text(report_bytes.decode(), "report")
            data = json.loads(raw.read_text(encoding="utf-8"))
            encode(data).encode("utf-8")  # reject NaN, overflow and invalid surrogate escapes
        except (ValueError, RecursionError) as exc:
            raise OutputIssue("expected a nonempty UTF-8 report and valid JSON") from exc
        if type(data) is not dict:
            raise OutputIssue("result must be an object")
        disposition = data.get("disposition")
        if disposition not in ("candidate", "report", "negative"):
            raise OutputIssue("expected report, negative or candidate disposition")
        if not isinstance(data.get("summary"), str) or not data["summary"].strip():
            raise OutputIssue("nonempty summary required")
        sources = data.get("sources")
        if (
            not isinstance(sources, list)
            or not sources
            or any(not isinstance(s, str) or not s.strip() for s in sources)
        ):
            raise OutputIssue("source locators are required")
        if ("candidate" in data) != (disposition == "candidate"):
            raise OutputIssue("candidate payload must match disposition")
        if options:
            try:
                directions.check_assessments(json.loads(options), data.get("assessments"))
            except ValueError as exc:
                raise OutputIssue(str(exc)) from exc
        state = "negative" if disposition == "negative" else "done"
        grade, label = {}, None
        if disposition == "candidate":
            if (declared not in TRACKS or not isinstance(data["candidate"], dict)
                    or data["candidate"].get("track") != declared):
                raise OutputIssue("candidate track must match the predeclared task track")
            try:
                grade = validate_candidate(data["candidate"], self.root)
            except (ValueError, TypeError, OverflowError) as exc:
                # Keep validator exceptions and untrusted evidence strings out of the prompt.
                raise OutputIssue("candidate schema or evidence is invalid; preserve original evidence") from exc
            label = data["candidate"]["id"]
        with self._transaction(write=True) as db:
            self._active(db, ticket)
            if grade.get("eligible"):
                # A separate verifier must have returned the actual review, not just a citation.
                record = data["candidate"]
                ref = record["checks"]["independent_review"]
                review = next(e for e in record["evidence"] if e["id"] == ref)
                verified = db.execute(
                    """SELECT 1 FROM tasks t JOIN attempts a ON t.id=a.task
                    WHERE t.state='done' AND a.outcome='report' AND a.agent<>?
                    AND json_extract(t.spec,'$.role')='verification' AND t.report_hash=?
                    AND json_extract(t.spec,'$.track')=?
                    AND json_extract(t.result,'$.verified_candidate_id')=?""",
                    (row["agent"], review["sha256"].lower(), declared, label),
                ).fetchone()
                if not verified:
                    raise ValueError("need an independent verification report on record")
            db.execute(
                """UPDATE tasks SET state=?, result=?,report=?,report_hash=?,candidate=?,score=?,eligible=?
                       WHERE id=?""",
                (
                    state,
                    encode(data),
                    report_bytes.decode(),
                    hashlib.sha256(report_bytes).hexdigest(),
                    label,
                    grade.get("score"),
                    grade.get("eligible"),
                    job,
                ),
            )
            db.execute(
                "UPDATE attempts SET ended=?,outcome=? WHERE ticket=?",
                (_now(), disposition, ticket),
            )
        return {"id": job, "state": state, "evaluation": grade}

    def portfolio(self, hours=24) -> dict:
        with self._transaction() as db:
            return directions.summary(self.root, db, self._memberships(db), _now(), hours)

    def status(self) -> dict:
        with self._transaction() as db:
            jobs = [
                dict(r)
                for r in db.execute("""SELECT id, state, attempts, candidate,score,eligible,
                json_extract(spec,'$.role') role, json_extract(spec,'$.track') track,
                json_extract(spec,'$.line_id') line_id, json_extract(result,'$.summary') summary FROM tasks ORDER BY rowid""")
            ]
            members = self._memberships(db)
            by_id = {job["id"]: job for job in jobs}
            history = [dict(r) for r in db.execute("SELECT * FROM attempts ORDER BY rowid")]
            requests = self._access_requests(db)
            recoveries = self._recoveries(db)
            states = self._dependency_states(db, jobs, history, requests)
            blocks = self._dependency_blocks(db, states, members)
            problems = {}
            for key, source in members.items():
                if states.get(key) not in REPORTED:
                    problems.setdefault(source, {})[key] = ("access" if states.get(key) == DENIED else states.get(key, "missing"))
            for job in jobs:
                source = members.get(job["id"])
                if source:
                    job["group_id"] = source
                    if source in problems:
                        job["group_gaps"] = problems[source]
            for key, deps in db.execute("SELECT id,json_extract(spec,'$.after') FROM tasks"):
                job = by_id[key]
                missing = {origin: reason for origin, reason in blocks.get(key, {}).items()
                           if members.get(origin, origin) != members.get(key, key)}
                for dep in json.loads(deps or "[]"):
                    missing.update(problems.get(members.get(dep), {}))
                    if dep in members or dep not in blocks.get(dep, {}) or states.get(dep) in {DATA_REQUEST, DENIED}:
                        missing.update(blocks.get(dep, {}))
                if missing:
                    job["dependency_gaps"] = missing
                if job["state"] == "queued" and job["attempts"] and key in blocks:
                    job["retry_blocked"] = blocks[key]
            for attempt in history:
                key = attempt["task"]
                recovery = recoveries.get((key, attempt["number"]), {})
                if recovery:
                    attempt["recovery"] = list(recovery)
                    if "send_input" in recovery and attempt["ended"] is None:
                        by_id[key]["repair_requested"] = True
                        sent = "submitted_at" in recovery["send_input"]
                        by_id[key]["repair_sent"] = sent
                        if not sent and _now() - recovery["send_input"]["ready_at"] >= 120:
                            by_id[key]["check_delivery"] = True
                    if by_id[key]["state"] == "queued" and by_id[key]["attempts"] == attempt["number"]:
                        for mode in ("retry_same", "defer_fallback"):
                            if mode in recovery:
                                by_id[key]["retry_at"] = recovery[mode]["ready_at"]
                if attempt["outcome"] == DATA_REQUEST:
                    request = requests.get((key, attempt["number"]))
                    if request:
                        attempt["data_access"] = {field: request[field] for field in
                                                 ("request_id", "dataset_id", "decision", "decided_at")}
                        if request["decision"] is None and by_id[key]["state"] == "blocked":
                            by_id[key][DATA_REQUEST] = attempt["data_access"]
                if attempt["ended"] is None and key in blocks:
                    by_id[key]["interrupt_required"] = True
                    attempt["interrupt_required"] = True
                    attempt["dependency_blocks"] = blocks[key]
            # Keep old receipts intact without presenting them as questions for the user.
            for job in jobs:
                if job["state"] == "blocked" and DATA_REQUEST not in job:
                    job["state"] = "legacy_blocked"
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dependency_reports'"
            ).fetchone():
                for row in db.execute("""SELECT a.task, a.number AS attempt,
                        d.source, d.source_attempt, d.report_hash
                        FROM dependency_reports d JOIN attempts a ON a.ticket=d.ticket
                        ORDER BY a.rowid,d.rowid"""):
                    receipt = dict(row)
                    child = by_id[receipt.pop("task")]
                    child.setdefault("dependency_reports", []).append(receipt)
            held = {j["id"]: j for j in jobs if j["state"] == "held"}
            if held and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_holds'"
            ).fetchone():
                for task, reason, held_at in db.execute("SELECT task,reason,held_at FROM task_holds"):
                    if task in held:
                        held[task].update(hold_reason=reason, held_at=held_at)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hold_reviews'").fetchone():
                for row in db.execute("SELECT * FROM hold_reviews"):
                    by_id[row["task"]]["former_hold"] = dict(row)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_decisions'").fetchone():
                for row in db.execute("SELECT * FROM review_decisions"):
                    by_id[row["task"]]["review_decision"] = dict(row)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resumption_decisions'").fetchone():
                for row in db.execute("SELECT * FROM resumption_decisions"):
                    by_id[row["task"]]["resumption_decision"] = dict(row)
            access_info = {}
            main_waits = []
            if access.enabled(db):
                actions, main_waits, resumes, applications = access.pending(db)
                access_info = {"access_actions": actions, "pending_main_resumes": resumes,
                               "pending_application_receipts": applications}
            recovery_info = {}
            scheduled = resume.plans(db)
            if scheduled:
                for task, plan in scheduled.items():
                    by_id[task]["refusal_resumption"] = plan
                recovery_info["pending_refusal_resumptions"] = [
                    key for key in scheduled if by_id[key]["state"] == "queued"
                ]
            last = db.execute("SELECT value FROM meta WHERE key='last_report'").fetchone()
            return {
                **access_info,
                **recovery_info,
                "portfolio": directions.summary(self.root, db, members, _now(), REPORT_HOURS),
                "revision": _meta(db, "revision"),
                "counts": dict(Counter(j["state"] for j in jobs)),
                "pending_data_access": main_waits + [
                    {"task": j["id"], "dataset_id": j[DATA_REQUEST]["dataset_id"],
                     "request_id": j[DATA_REQUEST]["request_id"]}
                    for j in jobs if DATA_REQUEST in j
                ],
                "jobs": jobs,
                "active": [a for a in history if a["ended"] is None],
                "access_waits": [a for a in history if a["outcome"] == DATA_REQUEST],
                "pending_review": [j["id"] for j in jobs if j["state"] == "review"],
                "failures": [a for a in history if a["outcome"] in RETRYABLE | TERMINAL | {"unclassified"}],
                "next_report_utc_epoch": int(last[0] if last else _meta(db, "created"))
                + REPORT_HOURS * 3600,
            }

    def report(self, force=False) -> dict:
        from .recovery_report import legacy_lines, recovery_lines

        snapshot = self.status()
        now = _now()
        if not force and now < snapshot["next_report_utc_epoch"]:
            return {"due": False, "next_report_utc_epoch": snapshot["next_report_utc_epoch"]}
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
        target = inside(self.root, f"reports/{stamp}.md")
        lines = [
            f"# AG2 분산 연구 · {stamp}",
            "",
            f"기준 커밋 `{snapshot['revision']}`",
            "",
            f"작업 상태 `{encode(snapshot['counts'])}`",
            "",
            *directions.report_lines(snapshot["portfolio"]),
            "## 주된 기여별 누적 현황",
            "",
            "| 기여 유형 | 작업 | 완료 | 음성 | 정식 후보 | 집중 검토 가능 |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for track, label in [*TRACK_LABELS.items(), (None, "미지정·기존 탐색")]:
            rows = [j for j in snapshot["jobs"] if j["track"] == track]
            lines.append(f"| {label} | {len(rows)} | {sum(j['state']=='done' for j in rows)} | "
                         f"{sum(j['state']=='negative' for j in rows)} | "
                         f"{sum(bool(j['candidate']) for j in rows)} | {sum(bool(j['eligible']) for j in rows)} |")
        lines.extend(["", "유형은 사전 등록값이다. 작업 수에는 문헌 조사와 검산이 포함된다.",
                      "메인 요약에 AG2 출력과 비교 대상, 새 독립 근거, 모델 개선 가설 및 다음 진행·보류 근거를 남긴다.",
                      "", "## 작업 내역", ""])
        for job in snapshot["jobs"]:
            track = TRACK_LABELS.get(job["track"], "탐색")
            lines.append(f"- {job['id']} ({job['state']}) [{track}] {job['summary'] or ''}")
        if snapshot.get("pending_application_receipts"):
            lines.extend(["", "## 접수 확인이 필요한 신청", ""])
            for item in snapshot["pending_application_receipts"]:
                lines.append(f"- {item['dataset_id']} · {item['scope']} · {item['submission_id']}")
        actions = snapshot.get("access_actions", [])
        vm_checks = [item for item in actions if item["action"] in ("check_vm_captcha", "check_vm_worker")]
        to_send = [item for item in actions
                   if item["action"] in ("prepare_vm", "request_user_input_async", "check_access_question")]
        to_settle = [item for item in actions if item["action"] == "check_access_worker"]
        if vm_checks:
            lines.extend(["", "## VM 접근 또는 작업자 재개 확인 필요", ""])
            for item in vm_checks:
                lines.append(f"- {item['dataset_id']} · {item['request_id']} · {item['action']}")
        if to_send:
            lines.extend(["", "## 전송 확인이 필요한 사용자 질문", ""])
            for item in to_send:
                lines.append(f"- {item['dataset_id']} · {item['request_id']} · {item['kind']} · {item['action']}")
        if to_settle:
            lines.extend(["", "## 질문 전송 후 작업자 종료 확인 필요", ""])
            for item in to_settle:
                lines.append(f"- {item['task']} · {item['dataset_id']} · {item['request_id']}")
        if snapshot.get("pending_main_resumes"):
            lines.extend(["", "## 접근 확인 후 재개할 메인 조사", ""])
            for item in snapshot["pending_main_resumes"]:
                lines.append(f"- {item['task']} · {item['dataset_id']} · {item['request_id']}")
        if snapshot["pending_data_access"]:
            lines.extend(["", "## 사용자 데이터 접근 확인 대기", ""])
            for pending in snapshot["pending_data_access"]:
                lines.append(f"- {pending['task']} · {pending['dataset_id']} · {pending['request_id']}")
        start = snapshot["next_report_utc_epoch"] - REPORT_HOURS * 3600
        with self._transaction() as db:
            lines.extend(recovery_lines(db, start, now))
        lines.extend(legacy_lines(self.root, snapshot["failures"],
                                  (j for j in snapshot["jobs"] if "former_hold" in j), start, now))
        lines.extend(["", "## 중단 및 대체 호출", ""])
        for attempt in snapshot["failures"]:
            lines.append(
                f"- {attempt['task']} · {attempt['model']} · {attempt['outcome']} · {attempt['detail'] or ''}"
            )
        with self._transaction(write=True) as db:
            with target.open("x") as out:
                out.write("\n".join(lines) + "\n")
            db.execute("INSERT OR REPLACE INTO meta VALUES('last_report',?)", (str(now),))
        return {"path": str(target)}

    def records(self) -> list[dict]:
        with self._transaction() as db:
            return [dict(r) for r in db.execute("SELECT * FROM tasks ORDER BY id")]

    def lookup(self, text: str, limit: int = 12) -> list[dict]:
        """Local search only. Prior work is explicitly staged after hypotheses are frozen."""
        if not 1 <= limit <= 100:
            raise ValueError("expected a limit from 1 to 100")
        with self._transaction() as db:
            rows = db.execute(
                """SELECT id, candidate, score, eligible,
                json_extract(result,'$.summary') summary, json_extract(result,'$.sources') sources,
                json_extract(spec,'$.heads') heads, json_extract(spec,'$.track') track,
                json_extract(spec,'$.line_id') line_id, attempts FROM tasks
                WHERE state IN ('done','negative') AND instr(lower(report||spec||result),lower(?))>0
                ORDER BY eligible DESC, score DESC, id LIMIT ?""",
                (text, limit),
            )
            return [dict(r) for r in rows]
