"""Compact, inclusive line intervals and a private request/return/ack ledger."""

from __future__ import annotations

from bisect import bisect_right
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

if __package__:
    from .reading_source import PART, fingerprint
else:
    from reading_source import PART, fingerprint


WORKSPACE = Path(__file__).resolve().parents[1]
if WORKSPACE.parent.name == "scripts":
    WORKSPACE = WORKSPACE.parent.parent
DATABASE = "reading-v1.sqlite3"


def add(ranges, part, first, last=None):
    """Append in ascending order, joining adjacent or overlapping intervals."""
    last = first if last is None else last
    if last < first:
        return
    spans = ranges.setdefault(part, [])
    if spans and first <= spans[-1][1] + 1:
        spans[-1][1] = max(last, spans[-1][1])
    else:
        spans.append([first, last])


def union(*groups):
    result = {}
    for part, first, last in sorted(
        (part, a, b) for group in groups for part, spans in group.items() for a, b in spans
    ):
        add(result, part, first, last)
    return result


def contains(ranges, part, n):
    spans = ranges.get(part)
    if not spans:
        return False
    pos = bisect_right(spans, [n, float("inf")])
    return pos > 0 and n <= spans[pos - 1][1]


def subtract(left, right):
    result = {}
    for part, spans in left.items():
        other = right.get(part, [])
        i = 0
        for first, last in spans:
            while i < len(other) and other[i][1] < first:
                i += 1
            while i < len(other) and other[i][0] <= last:
                a, b = other[i]
                add(result, part, first, min(a - 1, last))
                first = max(first, b + 1)
                if b >= last:
                    break
                i += 1
            add(result, part, first, last)
    return result


def size(ranges):
    return sum(b - a + 1 for spans in ranges.values() for a, b in spans)


def label(part, first, last):
    return f"{part}:{first}" + (f"-{last}" if last != first else "")


def labels(ranges):
    return [
        label(part, a, b)
        for part, spans in ranges.items() for a, b in spans
    ]


def parse_labels(values):
    result = {}
    for value in values:
        match = re.fullmatch(rf"({PART}):([1-9][0-9]*)(?:-([1-9][0-9]*))?", value)
        if not match:
            raise ValueError("Use exact returned line ranges such as body:3-7 sheet-1:8")
        part, start, end = match.groups()
        a, b = int(start), int(end or start)
        if a > b:
            raise ValueError("Reversed receipt range")
        result.setdefault(part, []).append([a, b])
    return union(result)


def managed_session(path):
    """The host coordinator and each distributed attempt have different write scopes."""
    if not path.is_relative_to(WORKSPACE):
        return False
    name = path.relative_to(WORKSPACE).as_posix()
    label = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}"
    study = "research/ag2_output_discover_dist"
    return bool(re.fullmatch(
        rf"(?:\.codex/ag2-ledger/ag_toy/readers/{label}|"
        rf"{study}/checkpoints/ag2-ledger/readers/{label}|"
        rf"{study}/experiments/{label}/[1-9][0-9]*/readers)", name))


@contextmanager
def session(directory, cache, reader, context, source=None):
    """Require a dedicated, pre-created private directory. Never log in a cache."""
    path = Path(directory).expanduser().absolute()
    resolved = path.resolve(strict=True)
    info = path.stat()
    if (not path.is_dir() or resolved != path or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Use an owned, unlinked 0700 session directory")
    managed = managed_session(path)
    # Plain-text packets can be direct siblings of an attempt's private
    # readers directory. The source files themselves stay read-only.
    sibling = managed and path.name == "readers" and path.parent == source
    if ((path.is_relative_to(WORKSPACE) and not managed) or path.is_relative_to(cache)
            or (source and path.is_relative_to(source) and not sibling)):
        raise ValueError("Use a private session outside the workspace or an approved readers directory, separate from the cache and source")
    if not reader.strip() or not context.strip():
        raise ValueError("Specify an independent reader and context")
    for item in path.iterdir():
        # A rollback journal can appear or disappear during another transaction.
        try:
            entry = item.lstat()
        except FileNotFoundError:
            continue
        if (item.name not in (DATABASE, DATABASE + "-journal")
                or not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
                or entry.st_uid != os.geteuid() or entry.st_mode & 0o077):
            raise ValueError("Use a dedicated, private session directory")
    db_path = path / DATABASE
    fd = os.open(db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    connection = sqlite3.connect(db_path, timeout=15)
    try:
        connection.execute("PRAGMA temp_store = MEMORY")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS requests (
                seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, version TEXT NOT NULL,
                request TEXT NOT NULL, token TEXT UNIQUE, returned TEXT, verified TEXT
            )""")
        connection.execute("CREATE INDEX IF NOT EXISTS lookup ON requests(scope, version)")
        yield Ledger(connection, fingerprint(reader, context), (info.st_dev, info.st_ino))
    finally:
        connection.close()


class Ledger:
    def __init__(self, db, scope, session_id):
        self.db = db
        self.scope = scope
        self.session_id = session_id

    def coverage(self, version):
        rows = self.db.execute(
            "SELECT request, returned, verified FROM requests WHERE scope=? AND version=?",
            (self.scope, version),
        )
        requested, returned, verified = [], [], []
        for req, sent, ack in rows:
            requested.append(json.loads(req)["requested"])
            if sent:
                returned.append(json.loads(sent))
            if ack:
                verified.append(json.loads(ack))
        return union(*requested), union(*returned), union(*verified)

    def begin(self, version, request):
        with self.db:
            row = self.db.execute(
                "INSERT INTO requests(scope, version, request) VALUES (?, ?, ?)",
                (self.scope, version, json.dumps(request)),
            )
        return row.lastrowid

    def finish(self, seq, version, returned, interrupted):
        token = None
        if not interrupted:
            token = fingerprint(self.session_id, self.scope, version, seq, returned)[:24]
        with self.db:
            self.db.execute(
                "UPDATE requests SET returned=?, token=? WHERE seq=? AND scope=?",
                (json.dumps(returned), token, seq, self.scope),
            )
        return token

    def ack(self, token, received, all_returned):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT request, returned, verified FROM requests WHERE scope=? AND token=?",
                (self.scope, token),
            ).fetchone()
            if not row:
                raise ValueError("Unknown receipt in this reader/context")
            req, sent, prior = row
            request = json.loads(req)
            returned = json.loads(sent)
            if all_returned and (request["truncated"] or request["missing"]):
                raise ValueError("Partial output. Confirm only visible --received line ranges.")
            confirmed = returned if all_returned else parse_labels(received or [])
            if subtract(confirmed, returned):
                raise ValueError("Receipt includes lines that were never returned")
            if prior is not None and json.loads(prior) != confirmed:
                raise ValueError("This receipt has already been settled. Request the gaps again.")
            self.db.execute(
                "UPDATE requests SET verified=? WHERE scope=? AND token=?",
                (json.dumps(confirmed), self.scope, token),
            )
        return dict(verified=labels(confirmed), unconfirmed=labels(subtract(returned, confirmed)))

    def stats(self):
        counts = dict(requests=0, interrupted=0, truncated=0, missing=0, requested_lines=0,
                      matched_lines=0, skipped_verified=0, skipped_aliases=0, omitted_lines=0,
                      returned_lines=0, verified_lines=0, unconfirmed_lines=0)
        rows = self.db.execute(
            "SELECT request, token, returned, verified FROM requests WHERE scope=?",
            (self.scope,),
        )
        for req, token, sent, ack in rows:
            request = json.loads(req)
            counts["requests"] += 1
            counts["interrupted"] += token is None
            counts["missing"] += bool(request["missing"])
            counts["truncated"] += request["truncated"]
            counts["requested_lines"] += size(request["requested"])
            for field in ("matched_lines", "skipped_verified", "skipped_aliases", "omitted_lines"):
                counts[field] += request[field]
            counts["returned_lines"] += size(json.loads(sent)) if sent else 0
            counts["verified_lines"] += size(json.loads(ack)) if ack else 0
        counts["unconfirmed_lines"] = counts["returned_lines"] - counts["verified_lines"]
        return counts
