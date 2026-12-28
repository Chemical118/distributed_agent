"""Durable native-agent handoffs. No implicit retry, hidden model call or job stealing."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

from . import orders as model_orders
from .evidence import validate_candidate
from .policy import (
    CONTEXT_FIELDS,
    DATA_TYPES,
    HEAD_SET,
    JOB_METADATA,
    LIMIT,
    REPORT_HOURS,
    ROLES,
    SUBDIRS,
    TRACKS,
    TRACK_LABELS,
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
BLOCKED = {"blocked", "safety", "access"}
REPORTED = {"done", "negative"}
# Prefer explicit blocked/safety/access outcomes. Catch unambiguous legacy
# descriptions too, including Korean reports from both coordinators.
_RESTRICTION = re.compile(
    r"\b(?:safety|bio[ _-]?(?:safety|security)|bio(?:logical)?[ _-](?:policy|restrictions?)"
    r"|bio(?:logical)?[ _-]risk[ _-](?:policy|restrictions?|refusal|block(?:ed)?)"
    r"|(?:refused|blocked|denied) (?:due to|for) bio(?:logical)?[ _-]risk"
    r"|content[ _-](?:policy|filter)|(?:access|permission|authori[sz]ation)"
    r"[ _-](?:denied|blocked|required|restricted|restrictions?|policy)|forbidden|unauthori[sz]ed)\b"
    r"|(?:생물(?:학적)?|바이오)\s*(?:안전|보안|위해|위험|제한|정책)"
    r"|(?:안전|보안)상|(?:안전|보안|접근|권한|동의|이용)(?:이|가)?\s*"
    r"(?:정책|제한|통제|거부|거절|불가|필요|위반|차단|없음|부족|금지)",
    re.IGNORECASE,
)
# Strip only the outage phrase. A status number cannot override another
# restriction in the message or turn a data usage limit into a rate limit.
_SERVICE = r"(?:서버|모델|서비스|API)"
_UNAVAILABLE = _SERVICE + r"\s*(?:접근|이용)\s*불가"
_OUTAGE = re.compile(
    rf"(?<!\w){_UNAVAILABLE}"
    r"(?=\s*[:,(\[]?\s*(?:HTTP\s*)?(?:429|5\d\d)\b)"
    rf"|(?:^|(?<=[,:\n])|(?<!\w){_SERVICE})\s*이용\s*제한"
    r"(?=\s*[:,(\[]?\s*(?:HTTP\s*)?429\b)"
    rf"|\b(?:429|5\d\d)\s*[:-]?\s*{_UNAVAILABLE}"
    rf"|\b429\s*[:-]?\s*(?:{_SERVICE}\s*)?이용\s*제한",
    re.IGNORECASE,
)


def _restricted(detail):
    # Local filesystem failures and negated diagnostics are not restrictions.
    # Explicit blocked / safety / access codes always win, as do other
    # unambiguous restrictions in the same message.
    message = re.sub(
        r"\bpermission denied (?:while )?(?:writing|creating|opening) (?:local )?"
        r"(?:cache/|/tmp/|temporary file\b)|"
        r"\b(?:not (?:a |an )?|no )(?:bio[ _-]?)?safety (?:refusal|restriction|violation)\b",
        "", detail or "", flags=re.IGNORECASE,
    )
    return bool(_RESTRICTION.search(_OUTAGE.sub("", message)))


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
    if not heads or set(heads) - HEAD_SET:
        raise ValueError("unrecognized or missing output head")
    if "track" in spec and spec["track"] not in TRACKS:
        raise ValueError("unrecognized contribution track")
    metadata = {name: _text(spec[name], name) for name in CONTEXT_FIELDS if name in spec}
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
    template = files("ag2_research").joinpath("session.md").read_bytes()
    if guide.exists() and guide.read_bytes() != template:
        raise ValueError("local project instructions differ; preserving them")
    if not guide.exists():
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
                ('v1_revision','v2_revision','v3_revision','v4_revision','v5_revision','v6_revision')"""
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
                old = list(db.execute("""SELECT t.id,a.detail FROM tasks t
                    JOIN attempts a ON a.task=t.id AND a.number=t.attempts
                    WHERE t.state='queued' AND a.ended IS NOT NULL"""))
                restricted = [r["id"] for r in old if _restricted(r["detail"])]
                if restricted:
                    db.executemany("UPDATE tasks SET state='blocked' WHERE id=?",
                                   [(key,) for key in restricted])
                    result["blocked_at_cutover"] = restricted
            return result

    def orders(self) -> dict:
        with self._transaction() as db:
            return model_orders.describe(db)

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
    def _dependency_states(db, jobs, history):
        """Honor receipts even if a partial restore left a stale task state."""
        current = {job["id"]: job for job in jobs}
        states = {key: job["state"] for key, job in current.items()}
        for attempt in history:
            key, outcome = attempt["task"], attempt["outcome"]
            # Free text only describes the current unresolved failure. A
            # completed fallback retains its decision under the original rules.
            if outcome in BLOCKED or (
                states.get(key) in {"queued", "failed"} and outcome in RETRYABLE
                and attempt["number"] == current[key]["attempts"] and _restricted(attempt["detail"])
            ):
                states[key] = "blocked"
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
        pending = [(key, key) for key, state in states.items() if state in BLOCKED or state == "held"]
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
        for key, source in members.items():
            children.setdefault(key, set()).add(source)
            children.setdefault(source, set()).add(key)

        # Keep the original reason visible even across several downstream groups.
        blocks = {}
        while pending:
            key, origin = pending.pop()
            reasons = blocks.setdefault(key, {})
            if origin in reasons:
                continue
            reasons[origin] = states[origin]
            pending.extend((child, origin) for child in children.get(key, ()))
        return blocks

    @staticmethod
    def _dependencies(spec, members, states, restricted, available):
        """List choices for each required report, or None if this child must wait."""
        if restricted.intersection(spec["after"]):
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
            and not _restricted(last["detail"])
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
            states = self._dependency_states(db, rows.values(), history)
            restricted = set(self._dependency_blocks(db, states, members))
            usable = REPORTED | {"active", "queued", "failed"}
            stopped = {src for key, src in members.items() if states.get(key) not in usable}
            restricted.update(key for key, src in members.items() if src in stopped)
            # Claim order breaks ties between reports completed in the same second.
            available = {}
            for attempt in history:
                key = attempt["task"]
                if (key in members and key not in restricted and states[key] in REPORTED
                        and rows[key]["attempts"] == attempt["number"]):
                    available.setdefault(members[key], []).append(key)
            unavailable = active | restricted | members.keys()
            result, receipts = [], []
            for key, row in rows.items():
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
                    if not self._retry_ready(db, ledger, row, role):
                        continue
                elif not group and groups and (role in groups or model_orders.is_peer(key)):
                    if job_id is not None:
                        raise ValueError("use claim-group --id with the original task ID")
                    continue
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
                    item = self._reserve(db, ledger, member, prior + 1, files)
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

    def _reserve(self, db, ledger, spec, number, files):
        job = spec["id"]
        folder = inside(self.root, f"experiments/{job}/{number}")
        if folder.exists() and any(folder.iterdir()):
            raise ValueError(f"refusing to overwrite nonempty {folder}")
        ticket = secrets.token_hex(16)
        steps = model_orders.route_for(db, ledger, job, spec["role"], first_claim=number == 1)
        if steps is None:
            assignment = packet(spec, folder, number, files)
        else:
            if not 1 <= number <= len(steps):
                raise ValueError(f"no attempt {number} for {job}")
            assignment = packet(spec, folder, 1, files)
            assignment["model"], assignment["reasoning_effort"] = steps[number - 1]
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
        if cause not in RETRYABLE | BLOCKED:
            raise ValueError("unknown failure category")
        detail = _text(detail, "failure without credentials")
        if cause in BLOCKED or _restricted(detail):
            cause = "blocked"
        with self._transaction(write=True) as db:
            row = self._active(db, ticket)
            role = db.execute(
                "SELECT json_extract(spec,'$.role') FROM tasks WHERE id=?", (row["task"],)
            ).fetchone()[0]
            if cause == "blocked":
                state = "blocked"
            elif row["task"] in self._memberships(db):
                state = "failed"
            elif model_orders.can_retry(db, role, row):
                state = "queued"
            else:
                state = "failed"
            db.execute(
                "UPDATE attempts SET ended=?,outcome=?,detail=? WHERE ticket=?",
                (_now(), cause, detail, ticket),
            )
            db.execute("UPDATE tasks SET state=? WHERE id=?", (state, row["task"]))
        return {"id": row["task"], "state": state}

    def complete(self, ticket: str):
        with self._transaction() as db:
            row = self._active(db, ticket)
            declared = db.execute(
                "SELECT json_extract(spec,'$.track') FROM tasks WHERE id=?", (row["task"],)
            ).fetchone()[0]
        if not row["agent"]:
            raise ValueError("record the actual agent ID first")
        job = row["task"]
        relative = f"experiments/{job}/{row['number']}/"
        report = inside(self.root, relative + "report.md")
        raw = inside(self.root, relative + "result.json")
        if not all(p.is_file() and p.stat().st_size <= 4_194_304 for p in (report, raw)):
            raise ValueError("expected report.md and result.json, max 4 MiB each")
        report_bytes = report.read_bytes()
        _text(report_bytes.decode(), "report")
        data = json.loads(raw.read_text())
        if type(data) is not dict:
            raise ValueError("result must be an object")
        disposition = data.get("disposition")
        _text(data.get("summary"), "summary")
        sources = data.get("sources")
        if (
            not isinstance(sources, list)
            or (disposition != "blocked" and not sources)
            or any(not isinstance(s, str) or not s.strip() for s in sources)
        ):
            raise ValueError("source locators are required except for blocked work")
        if disposition not in ("candidate", "report", "negative", "blocked"):
            raise ValueError("unknown disposition")
        if ("candidate" in data) != (disposition == "candidate"):
            raise ValueError("candidate payload must match disposition")
        state = {"blocked": "blocked", "negative": "negative"}.get(disposition, "done")
        grade, label = {}, None
        if disposition == "candidate":
            if (declared not in TRACKS or not isinstance(data["candidate"], dict)
                    or data["candidate"].get("track") != declared):
                raise ValueError("candidate track must match the predeclared task track")
            grade = validate_candidate(data["candidate"], self.root)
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

    def status(self) -> dict:
        with self._transaction() as db:
            jobs = [
                dict(r)
                for r in db.execute("""SELECT id, state, attempts, candidate,score,eligible,
                json_extract(spec,'$.role') role, json_extract(spec,'$.track') track,
                json_extract(result,'$.summary') summary FROM tasks ORDER BY rowid""")
            ]
            members = self._memberships(db)
            by_id = {job["id"]: job for job in jobs}
            history = [dict(r) for r in db.execute("SELECT * FROM attempts ORDER BY rowid")]
            states = self._dependency_states(db, jobs, history)
            blocks = self._dependency_blocks(db, states, members)
            problems = {}
            for key, source in members.items():
                if states.get(key) not in REPORTED:
                    problems.setdefault(source, {})[key] = states.get(key, "missing")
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
                    if dep in members or dep not in blocks.get(dep, {}):
                        missing.update(blocks.get(dep, {}))
                if missing:
                    job["dependency_gaps"] = missing
                if job["state"] == "queued" and job["attempts"] and key in blocks:
                    job["retry_blocked"] = blocks[key]
            for attempt in history:
                key = attempt["task"]
                if attempt["ended"] is None and key in blocks:
                    by_id[key]["interrupt_required"] = True
                    attempt["interrupt_required"] = True
                    attempt["dependency_blocks"] = blocks[key]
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
            last = db.execute("SELECT value FROM meta WHERE key='last_report'").fetchone()
            return {
                "revision": _meta(db, "revision"),
                "counts": dict(Counter(j["state"] for j in jobs)),
                "jobs": jobs,
                "active": [a for a in history if a["ended"] is None],
                "failures": [a for a in history if a["outcome"] in RETRYABLE | {"blocked"}],
                "next_report_utc_epoch": int(last[0] if last else _meta(db, "created"))
                + REPORT_HOURS * 3600,
            }

    def report(self, force=False) -> dict:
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
                json_extract(spec,'$.heads') heads, json_extract(spec,'$.track') track, attempts FROM tasks
                WHERE state IN ('done','negative') AND instr(lower(report||spec||result),lower(?))>0
                ORDER BY eligible DESC, score DESC, id LIMIT ?""",
                (text, limit),
            )
            return [dict(r) for r in rows]
