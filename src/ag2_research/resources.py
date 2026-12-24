"""Accounting for the additional 200 Colab units of the AG2 distributed project.

This module records readings that the caller has already taken from the Colab usage
screen. It never contacts Colab, starts a job or removes a runtime.

Every reading is compared with the last recorded balance of that account. A
difference must be attributed to one of three groups.

  new       spending of this project, counted against the 200 units
  old       spending of the earlier project on account2, counted against its 100 units
  external  any other spending, or a negative amount when units were added

The amounts given with a reading are increments since the previous reading. The
account2 baseline is the one exception and covers everything since the original
405.66 units. The account2 floor is 105.66 plus whatever the earlier project has
not yet spent.

Example with made-up balances, run from distributed_agent/ with PYTHONPATH=src

  ROOT=../research/ag2_output_discover_dist
  python -B -m ag2_research.resources --root "$ROOT" status
  python -B -m ag2_research.resources --root "$ROOT" baseline --account account1 \\
      --balance 12.20 --rate 0 --assignments 0 --evidence "Colab usage screen"
  python -B -m ag2_research.resources --root "$ROOT" baseline --account account2 \\
      --balance 371.20 --rate 0 --assignments 0 --old 34.46 \\
      --evidence "Colab usage screen and the earlier project's job log"
  python -B -m ag2_research.resources --root "$ROOT" admit --job embed-01 \\
      --account account1 --session ag2-embed --ready --max-rate 6 --hard-minutes 60 \\
      --balance 12.20 --rate 0 --assignments 0
  python -B -m ag2_research.resources --root "$ROOT" close --job embed-01 \\
      --outcome completed --removal-confirmed \\
      --evidence "Colab usage screen shows no active runtime" \\
      --balance 7.95 --rate 0 --assignments 0

If the client is lost, use "interrupt --job embed-01 --reason TEXT". The job keeps
its lease until "close" records that the runtime has been removed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path

from .policy import checked_root

# Amounts are held as whole hundredths of a unit, the precision Colab displays.
NEW_ALLOWANCE = 200_00
OLD_ALLOWANCE = 100_00
ACCOUNT2_START = 405_66
COMBINED_FLOOR = ACCOUNT2_START - OLD_ALLOWANCE - NEW_ALLOWANCE  # 105.66

ACCOUNTS = ("account1", "account2")
OUTCOMES = ("completed", "failed", "interrupted")
DEFAULT_CLEANUP_MINUTES = 10
CLOCK_SKEW = timedelta(minutes=1)
SCHEMA_VERSION = 1

SCHEMA = (
    """
    CREATE TABLE ledger (
        entry INTEGER PRIMARY KEY,
        recorded_at TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('baseline', 'reconcile', 'admit', 'close')),
        account TEXT NOT NULL CHECK (account IN ('account1', 'account2')),
        job_id TEXT,
        balance INTEGER NOT NULL CHECK (balance >= 0),
        rate INTEGER NOT NULL CHECK (rate >= 0),
        assignments INTEGER NOT NULL CHECK (assignments >= 0),
        new_units INTEGER NOT NULL,
        old_units INTEGER NOT NULL,
        external_units INTEGER NOT NULL,
        evidence TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX one_baseline ON ledger (account) WHERE kind = 'baseline'",
    """
    CREATE TRIGGER ledger_keeps_values BEFORE UPDATE ON ledger
    BEGIN SELECT RAISE(ABORT, 'ledger entries cannot be changed'); END
    """,
    """
    CREATE TRIGGER ledger_keeps_rows BEFORE DELETE ON ledger
    BEGIN SELECT RAISE(ABORT, 'ledger entries cannot be deleted'); END
    """,
    # An unfinished job has lease = 1. The UNIQUE constraint allows only one.
    """
    CREATE TABLE jobs (
        job_id TEXT PRIMARY KEY,
        account TEXT NOT NULL,
        session TEXT NOT NULL,
        reused INTEGER NOT NULL,
        max_rate INTEGER NOT NULL,
        reserved INTEGER NOT NULL,
        admitted_at TEXT NOT NULL,
        hard_deadline TEXT NOT NULL,
        cleanup_deadline TEXT NOT NULL,
        interrupted_at TEXT,
        interrupted_reason TEXT,
        closed_at TEXT,
        outcome TEXT,
        lease INTEGER UNIQUE CHECK (lease = 1),
        CHECK ((lease IS NULL) = (closed_at IS NOT NULL))
    )
    """,
)


class ResourceError(ValueError):
    """The request was refused and nothing was recorded."""


@dataclass(frozen=True)
class Reading:
    """One look at an account, as shown on the Colab usage screen."""

    balance: Decimal | float | str
    rate: Decimal | float | str
    assignments: int
    observed_at: datetime | None = None  # None means the reading was taken just now.


@dataclass(frozen=True)
class Split:
    """Attribution of a balance change. The three amounts must add up to the drop."""

    new: Decimal | float | str = 0
    old: Decimal | float | str = 0
    external: Decimal | float | str = 0


def database_path(root: Path) -> Path:
    """Return the database path after checking the root and refusing linked files."""
    try:
        path = checked_root(Path(root)) / "database" / "colab_resources.sqlite3"
    except (ValueError, RuntimeError) as error:
        raise ResourceError(str(error)) from None
    # SQLite also writes to these side files, so a link there would be just as harmful.
    for suffix in ("", "-journal", "-wal", "-shm"):
        file = path.with_name(path.name + suffix)
        try:
            details = file.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise ResourceError(f"{file} must be a regular file without links.")
    return path


def baseline(
    root: Path,
    account: str,
    reading: Reading,
    *,
    evidence: str,
    split: Split | None = None,
    now: datetime | None = None,
) -> dict:
    """Record the first verified balance of an account, once."""
    now = _clock(now)
    with _transaction(root) as connection:
        if _account(connection, _known_account(account)):
            raise ResourceError(f"{account} already has a baseline. Use reconcile instead.")
        if split and _hundredths(split.new, "new"):
            raise ResourceError("New work starts at the baseline, so new must be 0 here.")
        _post(connection, "baseline", account, reading, split, _text(evidence, "evidence"), now)
    return status(root, now=now)


def reconcile(
    root: Path,
    account: str,
    reading: Reading,
    *,
    evidence: str,
    split: Split | None = None,
    now: datetime | None = None,
) -> dict:
    """Attribute a balance change seen between jobs, or correct an earlier attribution.

    A correction uses an unchanged balance with amounts that add up to zero.
    """
    now = _clock(now)
    with _transaction(root) as connection:
        _require_baseline(connection, account)
        job = _open_job(connection)
        if job and job["account"] == account:
            raise ResourceError(f"Close job {job['job_id']} before reconciling {account}.")
        _post(connection, "reconcile", account, reading, split, _text(evidence, "evidence"), now)
    return status(root, now=now)


def admit(
    root: Path,
    job_id: str,
    account: str,
    session: str,
    reading: Reading,
    *,
    ready: bool,
    max_rate: Decimal | float | str,
    hard_minutes: int,
    cleanup_minutes: int = DEFAULT_CLEANUP_MINUTES,
    reuse: bool = False,
    split: Split | None = None,
    evidence: str = "",
    now: datetime | None = None,
) -> dict:
    """Take the single lease and reserve the cost of the full time limit and cleanup.

    Both deadlines count from admission, so call this immediately before allocation.
    """
    now = _clock(now)
    job_id, session = _text(job_id, "job"), _text(session, "session")
    limit = _hundredths(max_rate, "max rate", ROUND_CEILING)
    if limit <= 0:
        raise ResourceError("The maximum hourly rate must be above 0.")
    if _whole(hard_minutes, "hard minutes") < 1:
        raise ResourceError("The hard time limit must be at least 1 minute.")
    if _whole(cleanup_minutes, "cleanup minutes") < 1:
        raise ResourceError("The cleanup margin must be at least 1 minute.")
    if not ready:
        raise ResourceError("Prepare the job on CPU first and then confirm that it is ready.")
    if split:
        _text(evidence, "evidence")
    minutes = hard_minutes + cleanup_minutes
    reserved = _cost(limit, minutes * 60)

    with _transaction(root) as connection:
        job = _open_job(connection)
        if job:
            raise ResourceError(f"Job {job['job_id']} still holds the only lease.")
        if connection.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone():
            raise ResourceError(f"Job {job_id} is already recorded. Use a new job name.")
        _require_baseline(connection, account)
        _, rate, active, _ = _normalize(reading, now)
        if active > 1:
            raise ResourceError(
                f"{account} has {active} active runtimes, so costs cannot be separated."
            )
        if active and not reuse:
            raise ResourceError(
                f"{account} has an active runtime. Reuse it if it belongs to this project."
            )
        if reuse and not active:
            raise ResourceError(f"{account} has no active runtime to reuse.")
        if rate and not active:
            raise ResourceError(
                f"{account} reports a usage rate without an active runtime. Read it again."
            )
        if rate > limit:
            raise ResourceError("The runtime already costs more per hour than the maximum rate.")

        _post(connection, "admit", account, reading, split, evidence.strip(), now, job_id)
        state = _account(connection, account)
        if account == "account2":
            first = _require_baseline(connection, "account1")
            if first["balance"] >= reserved:
                raise ResourceError(
                    f"account1 comes first and its last balance of {_units(first['balance']):.2f} "
                    f"covers this job ({_units(reserved):.2f}). Reconcile account1 if that is outdated."
                )
        remaining = NEW_ALLOWANCE - _new_spent(connection)
        if reserved > remaining:
            raise ResourceError(
                f"The job may need {_units(reserved):.2f} units and the new allowance "
                f"has {_units(remaining):.2f} left."
            )
        if state["balance"] - reserved < state["floor"]:
            raise ResourceError(
                f"The job may need {_units(reserved):.2f} units, which would take {account} from "
                f"{_units(state['balance']):.2f} to below its floor of {_units(state['floor']):.2f}."
            )
        connection.execute(
            "INSERT INTO jobs (job_id, account, session, reused, max_rate, reserved,"
            " admitted_at, hard_deadline, cleanup_deadline, lease)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                job_id,
                account,
                session,
                int(reuse),
                limit,
                reserved,
                now.isoformat(),
                (now + timedelta(minutes=hard_minutes)).isoformat(),
                (now + timedelta(minutes=minutes)).isoformat(),
            ),
        )
    return status(root, now=now)


def interrupt(root: Path, job_id: str, reason: str, *, now: datetime | None = None) -> dict:
    """Mark a job whose runtime state is unknown. Its lease and reservation stay in place."""
    now = _clock(now)
    with _transaction(root) as connection:
        job = _require_open(connection, job_id)
        if job["interrupted_at"]:
            raise ResourceError(f"Job {job_id} is already marked as interrupted.")
        connection.execute(
            "UPDATE jobs SET interrupted_at = ?, interrupted_reason = ? WHERE job_id = ?",
            (now.isoformat(), _text(reason, "reason"), job_id),
        )
    return status(root, now=now)


def close(
    root: Path,
    job_id: str,
    reading: Reading,
    *,
    removal_confirmed: bool,
    outcome: str,
    evidence: str,
    split: Split | None = None,
    now: datetime | None = None,
) -> dict:
    """Record the final reading and release the lease after the runtime is gone.

    A drop within the reservation is charged to this project. A larger drop or an
    increase needs an explicit split.
    """
    now = _clock(now)
    if outcome not in OUTCOMES:
        raise ResourceError(f"The outcome must be one of {', '.join(OUTCOMES)}.")
    evidence = _text(evidence, "evidence")
    with _transaction(root) as connection:
        job = _require_open(connection, job_id)
        _, rate, active, observed = _normalize(reading, now)
        if not removal_confirmed or active or rate:
            raise ResourceError(
                f"Job {job_id} stays open until removal is confirmed and {job['account']} "
                "shows no active runtime and no usage rate."
            )
        if observed < datetime.fromisoformat(job["admitted_at"]):
            raise ResourceError("The final reading was taken before the job was admitted.")
        _post(
            connection,
            "close",
            job["account"],
            reading,
            split,
            evidence,
            now,
            job_id,
            automatic=job["reserved"],
        )
        connection.execute(
            "UPDATE jobs SET closed_at = ?, outcome = ?, lease = NULL WHERE job_id = ?",
            (now.isoformat(), outcome, job_id),
        )
    return status(root, now=now)


def status(root: Path, *, now: datetime | None = None) -> dict:
    """Report the current accounting without creating or changing any record."""
    now = _clock(now)
    path = database_path(root)
    if not path.is_file():
        return _report(None, path, now)
    # Read-write mode lets SQLite finish recovery if an earlier writer crashed.
    connection = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=30, isolation_level=None
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        version = _schema_version(connection)
        return _report(connection if version else None, path, now)
    finally:
        connection.close()


@contextmanager
def _transaction(root: Path) -> Iterator[sqlite3.Connection]:
    """Hold SQLite's write lock from the first check to the last change."""
    path = database_path(root)
    if not path.parent.parent.is_dir():
        raise ResourceError(f"The project root {path.parent.parent} does not exist.")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
        if not _schema_version(connection):
            for statement in SCHEMA:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        yield connection
        connection.execute("COMMIT")
    finally:
        connection.close()  # Closing without COMMIT discards every change.


def _schema_version(connection: sqlite3.Connection) -> int:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION):
        raise ResourceError(f"The database uses unsupported schema version {version}.")
    return version


def _post(
    connection: sqlite3.Connection,
    kind: str,
    account: str,
    reading: Reading,
    split: Split | None,
    evidence: str,
    now: datetime,
    job_id: str | None = None,
    automatic: int = 0,
) -> None:
    """Add one reading. A drop of up to "automatic" is charged to this project."""
    balance, rate, active, observed = _normalize(reading, now)
    state = _account(connection, account)
    if state:
        previous = state["balance"]
        if observed < datetime.fromisoformat(state["observed_at"]):
            raise ResourceError(f"This reading is older than the last one for {account}.")
    else:
        previous = ACCOUNT2_START if account == "account2" else balance
        state = {"new": 0, "old": 0}
    drop = previous - balance

    if split is None:
        if not 0 <= drop <= automatic:
            raise ResourceError(
                f"{account} went from {_units(previous):.2f} to {_units(balance):.2f}. "
                f"Attribute the drop of {_units(drop):.2f} with new, old and external."
            )
        new, old, external = drop, 0, 0
    else:
        new = _hundredths(split.new, "new")
        old = _hundredths(split.old, "old")
        external = _hundredths(split.external, "external")
        if new + old + external != drop:
            raise ResourceError(
                f"new, old and external add up to {_units(new + old + external):.2f}, "
                f"but {account} dropped by {_units(drop):.2f}."
            )
        if kind != "reconcile" and min(new, old) < 0:
            raise ResourceError("Negative new or old amounts are only for reconcile corrections.")
        if old and account != "account2":
            raise ResourceError("The earlier allowance is on account2. Use external for account1.")
        if state["new"] + new < 0 or not 0 <= state["old"] + old <= OLD_ALLOWANCE:
            raise ResourceError(
                "Total new spending cannot be negative and total old spending must stay "
                "between 0 and 100. Record anything above 100 as external."
            )
    connection.execute(
        "INSERT INTO ledger (recorded_at, observed_at, kind, account, job_id, balance, rate,"
        " assignments, new_units, old_units, external_units, evidence)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now.isoformat(),
            observed.isoformat(),
            kind,
            account,
            job_id,
            balance,
            rate,
            active,
            new,
            old,
            external,
            evidence,
        ),
    )


def _account(connection: sqlite3.Connection, account: str) -> dict | None:
    last = connection.execute(
        "SELECT balance, observed_at FROM ledger WHERE account = ? ORDER BY entry DESC LIMIT 1",
        (account,),
    ).fetchone()
    if last is None:
        return None
    new, old, external = connection.execute(
        "SELECT SUM(new_units), SUM(old_units), SUM(external_units) FROM ledger WHERE account = ?",
        (account,),
    ).fetchone()
    floor = COMBINED_FLOOR + OLD_ALLOWANCE - old if account == "account2" else 0
    return {**dict(last), "new": new, "old": old, "external": external, "floor": floor}


def _known_account(account: str) -> str:
    if account not in ACCOUNTS:
        raise ResourceError(f"The account must be one of {', '.join(ACCOUNTS)}.")
    return account


def _require_baseline(connection: sqlite3.Connection, account: str) -> dict:
    state = _account(connection, _known_account(account))
    if state is None:
        raise ResourceError(f"Record a verified baseline for {account} first.")
    return state


def _new_spent(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT COALESCE(SUM(new_units), 0) FROM ledger").fetchone()[0]


def _open_job(connection: sqlite3.Connection) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM jobs WHERE lease = 1").fetchone()


def _require_open(connection: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    job = _open_job(connection)
    if job is None or job["job_id"] != job_id:
        raise ResourceError(f"Job {job_id} is not open.")
    return job


def _report(connection: sqlite3.Connection | None, path: Path, now: datetime) -> dict:
    rows = connection.execute("SELECT * FROM jobs ORDER BY rowid").fetchall() if connection else []
    readings = {
        (row["job_id"], row["kind"]): row
        for row in (
            connection.execute("SELECT * FROM ledger WHERE job_id IS NOT NULL")
            if connection
            else ()
        )
    }
    jobs = [_job_report(row, readings, now) for row in rows]
    outstanding = next((job for job in jobs if job["state"] != "closed"), None)
    held = _hundredths(outstanding["worst_case_units"], "held") if outstanding else 0
    spent = _new_spent(connection) if connection else 0
    remaining = NEW_ALLOWANCE - spent - held

    accounts = {}
    for name in ACCOUNTS:
        state = _account(connection, name) if connection else None
        if state is None:
            accounts[name] = {"baseline_recorded": False}
            continue
        held_here = held if outstanding and outstanding["account"] == name else 0
        usable = min(remaining, state["balance"] - held_here - state["floor"])
        accounts[name] = {
            "baseline_recorded": True,
            "last_balance": _units(state["balance"]),
            "last_read_at": state["observed_at"],
            "new_spent": _units(state["new"]),
            "old_spent": _units(state["old"]),
            "external_spent": _units(state["external"]),
            "floor": _units(state["floor"]),
            "usable": _units(max(0, usable)),
        }
    return {
        "database": str(path),
        "initialized": connection is not None,
        "allowance": {
            "limit": _units(NEW_ALLOWANCE),
            "spent": _units(spent),
            "held": _units(held),
            "remaining": _units(remaining),
        },
        "accounts": accounts,
        "outstanding": outstanding,
        "unconfirmed_jobs": [
            job["job_id"] for job in jobs if job["state"] in ("interrupted", "overdue")
        ],
        "jobs": jobs,
    }


def _job_report(row: sqlite3.Row, readings: dict, now: datetime) -> dict:
    before = readings[row["job_id"], "admit"]
    after = readings.get((row["job_id"], "close"))
    if row["closed_at"]:
        state = "closed"
    elif row["interrupted_at"]:
        state = "interrupted"
    elif now >= datetime.fromisoformat(row["cleanup_deadline"]):
        state = "overdue"
    elif now >= datetime.fromisoformat(row["hard_deadline"]):
        state = "cleanup"
    else:
        state = "open"
    report = {
        "job_id": row["job_id"],
        "state": state,
        "outcome": row["outcome"],
        "account": row["account"],
        "session": row["session"],
        "reused": bool(row["reused"]),
        "admitted_at": row["admitted_at"],
        "hard_deadline": row["hard_deadline"],
        "cleanup_deadline": row["cleanup_deadline"],
        "interrupted_at": row["interrupted_at"],
        "interrupted_reason": row["interrupted_reason"],
        "closed_at": row["closed_at"],
        "balance_before": _units(before["balance"]),
        "balance_after": _units(after["balance"]) if after else None,
        "reserved_units": _units(row["reserved"]),
        "charged_units": _units(after["new_units"]) if after else None,
    }
    if state != "closed":
        # A runtime that was never removed may have cost more than its reservation.
        elapsed = (now - datetime.fromisoformat(row["admitted_at"])).total_seconds()
        worst = max(row["reserved"], _cost(row["max_rate"], int(max(0, elapsed)) + 1))
        report["worst_case_units"] = _units(worst)
    return report


def _normalize(reading: Reading, now: datetime) -> tuple[int, int, int, datetime]:
    balance = _hundredths(reading.balance, "balance")
    rate = _hundredths(reading.rate, "rate", ROUND_CEILING)
    active = _whole(reading.assignments, "assignments")
    if min(balance, rate, active) < 0:
        raise ResourceError("Balance, rate and assignments cannot be negative.")
    observed = now if reading.observed_at is None else _clock(reading.observed_at)
    if observed > now + CLOCK_SKEW:
        raise ResourceError("The reading time is in the future.")
    return balance, rate, active, observed


def _hundredths(value: object, name: str, rounding: str = ROUND_HALF_EVEN) -> int:
    try:
        return int((Decimal(str(value)) * 100).to_integral_value(rounding))
    except (InvalidOperation, ValueError, OverflowError):
        raise ResourceError(f"{name} must be a number, but got {value!r}.") from None


def _units(hundredths: int) -> float:
    return hundredths / 100


def _cost(hourly_rate: int, seconds: int) -> int:
    return -(-hourly_rate * seconds // 3600)  # Rounded up.


def _whole(value: object, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ResourceError(f"{name} must be a whole number, but got {value!r}.")
    return value


def _text(value: str, name: str) -> str:
    if not value or not value.strip():
        raise ResourceError(f"A short text is required for {name}.")
    return value.strip()


def _clock(value: datetime | None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ResourceError("Times must include a timezone.")
    return value.astimezone(timezone.utc)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m ag2_research.resources",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", type=Path, required=True, help="project root holding database/")
    commands = parser.add_subparsers(dest="command", required=True)

    reading = argparse.ArgumentParser(add_help=False)
    reading.add_argument("--balance", required=True, help="units on the Colab usage screen")
    reading.add_argument("--rate", required=True, help="current units per hour")
    reading.add_argument("--assignments", type=int, required=True, help="active runtimes")
    reading.add_argument("--observed-at", type=datetime.fromisoformat, help="ISO time, default now")
    reading.add_argument("--new", help="part of the drop spent by this project")
    reading.add_argument("--old", help="part spent by the earlier project on account2")
    reading.add_argument("--external", help="part spent elsewhere, negative if units were added")
    reading.add_argument("--evidence", default="", help="how this was checked, without secrets")

    commands.add_parser("status", help="show balances, allowance and jobs")
    for name, text in (
        ("baseline", "record the first verified balance of an account"),
        ("reconcile", "attribute a balance change seen between jobs"),
    ):
        command = commands.add_parser(name, parents=[reading], help=text)
        command.add_argument("--account", choices=ACCOUNTS, required=True)

    command = commands.add_parser("admit", parents=[reading], help="take the lease for one job")
    command.add_argument("--job", required=True)
    command.add_argument("--account", choices=ACCOUNTS, required=True)
    command.add_argument("--session", required=True, help="runtime name")
    command.add_argument("--reuse", action="store_true", help="use the active project runtime")
    command.add_argument("--ready", action="store_true", help="inputs are prepared on CPU")
    command.add_argument("--max-rate", required=True, help="highest possible units per hour")
    command.add_argument("--hard-minutes", type=int, required=True)
    command.add_argument("--cleanup-minutes", type=int, default=DEFAULT_CLEANUP_MINUTES)

    command = commands.add_parser("interrupt", help="mark a job whose runtime state is unknown")
    command.add_argument("--job", required=True)
    command.add_argument("--reason", required=True)

    command = commands.add_parser("close", parents=[reading], help="finish a job after removal")
    command.add_argument("--job", required=True)
    command.add_argument("--outcome", choices=OUTCOMES, required=True)
    command.add_argument("--removal-confirmed", action="store_true")
    return parser


def _run(arguments: argparse.Namespace) -> dict:
    root, command = arguments.root, arguments.command
    if command == "status":
        return status(root)
    if command == "interrupt":
        return interrupt(root, arguments.job, arguments.reason)

    reading = Reading(
        arguments.balance, arguments.rate, arguments.assignments, arguments.observed_at
    )
    parts = (arguments.new, arguments.old, arguments.external)
    split = None if parts == (None, None, None) else Split(*(part or 0 for part in parts))
    shared = {"split": split, "evidence": arguments.evidence}
    if command == "baseline":
        return baseline(root, arguments.account, reading, **shared)
    if command == "reconcile":
        return reconcile(root, arguments.account, reading, **shared)
    if command == "admit":
        return admit(
            root,
            arguments.job,
            arguments.account,
            arguments.session,
            reading,
            ready=arguments.ready,
            reuse=arguments.reuse,
            max_rate=arguments.max_rate,
            hard_minutes=arguments.hard_minutes,
            cleanup_minutes=arguments.cleanup_minutes,
            **shared,
        )
    return close(
        root,
        arguments.job,
        reading,
        removal_confirmed=arguments.removal_confirmed,
        outcome=arguments.outcome,
        **shared,
    )


def main(argv: list[str] | None = None) -> int:
    """Print the resulting status as JSON. A refused request exits with code 1."""
    arguments = _parser().parse_args(argv)
    try:
        report = _run(arguments)
    except (ResourceError, sqlite3.Error) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
