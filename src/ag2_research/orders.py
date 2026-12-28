"""Append-only model orders. A task's first claim fixes its entire route."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime

from .policy import (
    ASTRA,
    DATA_REQUEST,
    FABLE,
    OPUS,
    ROLES,
    ROUTES,
    SONNET,
    SONNET_55,
    encode,
    has_next,
    identity,
)

_MODELS = {ASTRA, FABLE, OPUS, SONNET, SONNET_55}
_EFFORTS = {"medium", "high", "xhigh", "max"}
OPUS_PEER = "parallel-opus"
FABLE_PEER = "parallel-fable"
PEERS = (OPUS_PEER, FABLE_PEER)
TRIOS = ("hypothesis", "synthesis", "challenge")
GROUPS = {role: PEERS for role in TRIOS} | {
    "direction": (OPUS_PEER,),
    "methods": (OPUS_PEER,),
}
_ORDER_ROLES = ROLES.keys() | set(PEERS)
_PREFIXES = tuple(peer + "-" for peer in PEERS)


def is_peer(task: str) -> bool:
    return task.startswith(_PREFIXES)


def peer_id(source: str, peer: str = OPUS_PEER) -> str:
    """Keep the v5 Opus ID, including its long-ID hash, across upgrades."""
    if peer not in PEERS or is_peer(identity(source)):
        raise ValueError("invalid peer or nested parallel assignment")
    prefix = peer + "-"
    if len(prefix + source) > 96:
        source = hashlib.sha256(source.encode("ascii")).hexdigest()
    return prefix + source


def group_routes(routes: dict) -> dict:
    """The new companion key enables atomic groups. An Opus-only v5 replay stays manual."""
    if FABLE_PEER not in routes:
        return {}
    groups = {}
    for role, peers in GROUPS.items():
        names = (role, *peers)
        if any(len(routes.get(key, ())) != 1 for key in names):
            raise ValueError(f"expected complete single-step parallel routes for {role}")
        members = [routes[key][0] for key in names]
        if len({model for model, _ in members}) != len(members):
            raise ValueError(f"expected distinct parallel models for {role}")
        groups[role] = members
    return groups


def _validate(order: dict) -> None:
    if not isinstance(order, dict) or order.keys() != {"id", "effective_kst", "routes"}:
        raise ValueError("expected exactly id, effective_kst and routes")
    identity(order["id"])
    stamp = order["effective_kst"]
    # Require fixed-width local times so chronological and SQLite text order agree.
    if (
        not isinstance(stamp, str)
        or not stamp.endswith("+09:00")
        or datetime.fromisoformat(stamp).isoformat(timespec="seconds") != stamp
    ):
        raise ValueError("expected effective_kst as YYYY-MM-DDTHH:MM:SS+09:00")
    routes = order["routes"]
    if not isinstance(routes, dict) or not routes or routes.keys() - _ORDER_ROLES:
        raise ValueError("expected a nonempty map of known roles")
    if order["id"] == "user-20261228-0109" and not (GROUPS.keys() | set(PEERS)) <= routes.keys():
        raise ValueError("missing parallel routes in the v6 order")
    for role, steps in routes.items():
        if not isinstance(steps, list) or not 1 <= len(steps) <= 3:
            raise ValueError(f"expected one to three steps for {role}")
        seen = set()
        for step in steps:
            if (
                not isinstance(step, list)
                or len(step) != 2
                or not all(isinstance(s, str) for s in step)
            ):
                raise ValueError(f"expected [model, effort] for {role}")
            model, effort = step
            if model not in _MODELS or effort not in _EFFORTS:
                raise ValueError(f"unknown model or effort for {role}")
            if model in seen:
                raise ValueError(f"repeated model for {role}")
            seen.add(model)


def _ensure_table(db: sqlite3.Connection) -> None:
    # Individual statements keep the queue's BEGIN IMMEDIATE transaction intact.
    db.execute("""CREATE TABLE IF NOT EXISTS model_orders(
        id TEXT PRIMARY KEY NOT NULL, effective_kst TEXT NOT NULL UNIQUE,
        routes TEXT NOT NULL, after_attempt_rowid INTEGER NOT NULL
    ) WITHOUT ROWID""")
    for action in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS model_orders_no_{action}
            BEFORE {action} ON model_orders
            BEGIN SELECT RAISE(ABORT, 'model orders are append-only'); END""")
    # INSERT OR REPLACE can otherwise bypass a DELETE trigger.
    db.execute("""CREATE TRIGGER IF NOT EXISTS model_orders_append
        BEFORE INSERT ON model_orders
        WHEN NEW.effective_kst <= (SELECT MAX(effective_kst) FROM model_orders)
             OR EXISTS (SELECT 1 FROM model_orders WHERE id=NEW.id)
        BEGIN SELECT RAISE(ABORT, 'expected a new order ID and increasing effective_kst'); END""")


def record(db: sqlite3.Connection, order: dict) -> dict:
    """Install one patch under the same writer lock as claims and failures."""
    _validate(order)
    key, stamp, routes = order["id"], order["effective_kst"], encode(order["routes"])
    _ensure_table(db)
    prior = db.execute(
        "SELECT effective_kst, routes FROM model_orders WHERE id=?", (key,)
    ).fetchone()
    if prior:
        if tuple(prior) != (stamp, routes):
            raise ValueError("order ID reused with changed contents")
        return {"id": key, "changed": False}
    # Check the merged assignment before exposing a new order to any claimant.
    group_routes(overrides(load(db)) | order["routes"])
    try:
        db.execute(
            """INSERT INTO model_orders(id, effective_kst, routes, after_attempt_rowid)
               SELECT ?, ?, ?, COALESCE(MAX(rowid), 0) FROM attempts""",
            (key, stamp, routes),
        )
    except sqlite3.IntegrityError as error:
        raise ValueError(str(error)) from error
    return {"id": key, "changed": True}


def load(db: sqlite3.Connection) -> list[tuple[int, dict]]:
    """Read once per transaction, leaving projects without orders untouched."""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_orders'"
    ).fetchone():
        return []
    return [
        (boundary, {"id": key, "effective_kst": stamp, "routes": json.loads(routes)})
        for key, stamp, routes, boundary in db.execute(
            """SELECT id, effective_kst, routes, after_attempt_rowid
               FROM model_orders ORDER BY effective_kst"""
        )
    ]


def overrides(ledger, first_rowid: int | None = None) -> dict:
    routes = {}
    for boundary, order in ledger:
        # An order only governs tasks whose first attempt was inserted after it.
        if first_rowid is not None and boundary >= first_rowid:
            break
        routes.update(order["routes"])
    return routes


def describe(db: sqlite3.Connection) -> dict:
    ledger = load(db)
    effective = {role: [list(step) for step in steps] for role, steps in ROUTES.items()}
    patched = overrides(ledger)
    effective.update(patched)
    result = {"history": [order for _, order in ledger], "effective_routes": effective}
    if groups := group_routes(patched):
        result["effective_groups"] = groups
    return result


def route_for(db, ledger, task: str, role: str, *, first_claim=False) -> list | None:
    """None delegates historical and unpatched tasks to the base policy."""
    if not ledger:
        return None
    first = None
    if not first_claim:
        row = db.execute("SELECT rowid FROM attempts WHERE task=? AND number=1", (task,)).fetchone()
        if not row:
            return None
        first = row[0]
    routes = overrides(ledger, first)
    # Resolve prefix semantics at the same boundary as the model order. Older
    # direction/methods tasks never used a companion, even with a matching ID.
    peers = GROUPS.get(role, ()) if FABLE_PEER in routes else ((OPUS_PEER,) if role in TRIOS else ())
    for peer in peers:
        if task.startswith(peer + "-") and peer in routes:
            return routes[peer]
    return routes.get(role)


def route_number(db, task: str, number: int) -> int:
    """Only a change of model advances the route, even over a process restart."""
    if number == 1:
        return 1
    pauses = db.execute(
        "SELECT count(*) FROM attempts WHERE task=? AND number<? AND outcome=?",
        (task, number, DATA_REQUEST),
    ).fetchone()[0]
    repeats = 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempt_recovery'").fetchone():
        repeats = db.execute("""SELECT count(*) FROM attempts a
            JOIN attempt_recovery r ON r.ticket=a.ticket
            WHERE a.task=? AND a.number<? AND r.action='retry_same' AND a.outcome='failed'""",
            (task, number)).fetchone()[0]
    return number - pauses - repeats


def resumption(db, task):
    """The one historical transition owns a frozen suffix, not a new global order."""
    if not db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                         AND name='refusal_resumptions'""").fetchone():
        return None
    return db.execute("""SELECT prior_ticket,prior_number,step_offset,steps
                         FROM refusal_resumptions WHERE task=?""", (task,)).fetchone()


def dispatch_route(db, ledger, task: str, role: str, number: int, *, first_claim=False):
    step = route_number(db, task, number)
    plan = resumption(db, task) if number > 1 else None
    if plan and number > plan[1]:
        return step - plan[2], json.loads(plan[3])
    return step, route_for(db, ledger, task, role, first_claim=first_claim)


def can_retry(db, role: str, attempt: sqlite3.Row, *, ledger=None) -> bool:
    if ledger is None:
        ledger = load(db)
    plan = resumption(db, attempt["task"])
    if plan and attempt["number"] <= plan[1]:
        return (attempt["ticket"] == plan[0] and attempt["number"] == plan[1]
                and route_number(db, attempt["task"], attempt["number"]) == plan[2])
    number, steps = dispatch_route(db, ledger, attempt["task"], role, attempt["number"])
    model, effort = attempt["model"], attempt["effort"]
    if steps is None:
        return has_next(role, number, model, effort)
    return 1 <= number < len(steps) and steps[number - 1] == [model, effort]
