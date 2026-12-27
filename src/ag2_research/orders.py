"""Append-only model orders. A task's first claim fixes its entire route."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from .policy import (
    ASTRA,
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
_PARALLEL = "parallel-opus"
_COMPANION_ROLES = {"hypothesis", "synthesis", "challenge"}
_ORDER_ROLES = ROLES.keys() | {_PARALLEL}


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


def _overrides(ledger, first_rowid: int | None = None) -> dict:
    routes = {}
    for boundary, order in ledger:
        # An order only governs tasks whose first attempt was inserted after it.
        if first_rowid is not None and boundary >= first_rowid:
            break
        routes.update(order["routes"])
    return routes


def describe(db: sqlite3.Connection) -> dict:
    ledger = load(db)
    effective = {role: [list(step) for step in ROUTES[info[1]]] for role, info in ROLES.items()}
    effective.update(_overrides(ledger))
    return {"history": [order for _, order in ledger], "effective_routes": effective}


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
    routes = _overrides(ledger, first)
    if role in _COMPANION_ROLES and task.startswith(_PARALLEL + "-") and _PARALLEL in routes:
        return routes[_PARALLEL]
    return routes.get(role)


def can_retry(db, role: str, attempt: sqlite3.Row) -> bool:
    steps = route_for(db, load(db), attempt["task"], role)
    number, model, effort = attempt["number"], attempt["model"], attempt["effort"]
    if steps is None:
        return has_next(role, number, model, effort)
    return 1 <= number < len(steps) and steps[number - 1] == [model, effort]
