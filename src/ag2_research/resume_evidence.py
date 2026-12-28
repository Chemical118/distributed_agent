"""Read historical review vetoes and model substitutions without changing the queue."""

import csv
import hashlib
import io
import json
import math
import os
import re
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .access import _fields as _unique_fields
from .assets import _dirs, _regular, _stat
from .policy import identity

_ORIGINALS = ("original role declared_track history refused_attempts state verified_files "
              "later_declared receipt_links explicit_mentions handed_review evidence basis reason output").split()
_EVENTS = ("seq started_kst ended_kst original member number recorded native refusal "
           "member_state judgment source").split()
_TEXT_FIELDS = {"id", "ticket", "role", "actual_model", "actual_effort", "ledger_model", "ledger_effort", "basis"}
_OVERRIDE = _TEXT_FIELDS | {"attempt", "t"}
_MEMBER_STATE = {"refused": "failed", "technical_review": "failed", "pending_review": "reviewed"}


@contextmanager
def _checkpoints(root, *parts):
    """Only the checkpoint subtree is optional. Pin every directory without following links."""
    with ExitStack() as stack:
        try:
            if ".." in root.parts:
                raise ValueError
            project = _dirs(stack, None, *root.absolute().parts)
            try:
                folder = _dirs(stack, project, "checkpoints", *parts)
            except FileNotFoundError:
                folder = None
            yield folder
        except (OSError, ValueError, csv.Error, RecursionError):
            raise ValueError("invalid historical evidence") from None


def _table(folder, prefix, manifest, name, columns):
    with _regular(folder, name) as stream:
        raw = stream.read()
    hashes = [digest.lower() for digest, _, path in manifest if path == prefix + name]
    if hashes != [hashlib.sha256(raw).hexdigest()]:
        raise ValueError
    rows = csv.reader(io.StringIO(raw.decode(), newline=""), delimiter="\t", strict=True)
    if next(rows, None) != columns:
        raise ValueError
    for row in rows:
        yield dict(zip(columns, row, strict=True))


def _snapshot(folder, name):
    with _regular(folder, "manifest.sha256") as stream:
        manifest = [line.partition("  ") for line in stream.read().decode().splitlines()]
    prefix = f"checkpoints/ag2-ledger/{name}/"
    originals, events, seen = {}, defaultdict(list), set()
    for row in _table(folder, prefix, manifest, "originals.tsv", _ORIGINALS):
        key = identity(row["original"])
        if key in originals:
            raise ValueError
        originals[key] = row
    for row in _table(folder, prefix, manifest, "events.tsv", _EVENTS):
        identity(row["member"])
        if row["seq"] in seen:
            raise ValueError
        seen.add(row["seq"])
        events[identity(row["original"])].append(row)
    return originals, events


def _exclusion(original, events, past):
    refused = sum(r["outcome"] == "refused" for r in past)
    if original is None:
        return "review_missing" if refused or events else None
    if original["evidence"] != "미해결":
        return "review_disposition"
    if any(e["member"] != original["original"] for e in events):
        return "review_group"
    state = _MEMBER_STATE.get(original["history"])
    if (not state or original["state"] != f"{state}=1"
            or any(e["member_state"] != state or e["native"] != "-"
                   or e["recorded"] not in {"refused", "failed", "invalid"} for e in events)):
        return "review_status"
    expected = {(str(r["seq"]), str(r["number"]), r["task"], r["outcome"]) for r in past}
    recorded = {(e["seq"], e["number"], e["member"], e["recorded"]) for e in events}
    if (not past or (original["history"] == "refused" and not refused)
            or original["refused_attempts"] != str(refused)
            or len(expected) != len(past) or recorded != expected):
        return "review_mismatch"
    return None


def review_exclusions(root: Path, receipts: dict) -> dict[str, str]:
    """A review covers attempts through its rowid, and a later review cannot erase a veto."""
    excluded = {}
    with _checkpoints(root, "ag2-ledger") as ledger:
        if ledger is None:
            return {}
        for name in sorted(os.listdir(ledger)):
            match = re.fullmatch(r"review-([0-9]+)-v8", name)
            if not match:
                continue
            through = int(match[1])
            with ExitStack() as stack:
                originals, events = _snapshot(_dirs(stack, ledger, name), name)
            for key, rows in receipts.items():
                past = [r for r in rows if r["seq"] <= through]
                reason = _exclusion(originals.get(identity(key)), events.get(key, ()), past)
                if reason:
                    excluded.setdefault(key, reason)
    return excluded


def _actual_model(item, row):
    if (item.keys() != _OVERRIDE or row is None
            or type(item["attempt"]) is not int or item["attempt"] < 1
            or (item["id"], item["attempt"], item["ledger_model"], item["ledger_effort"])
            != (row["task"], row["number"], row["model"], row["effort"])):
        raise ValueError
    if not all(isinstance(item[k], str) and item[k].strip() for k in _TEXT_FIELDS):
        raise ValueError
    stamp = item["t"]
    if not (type(stamp) is int or (type(stamp) is float and math.isfinite(stamp))
            or (isinstance(stamp, str) and stamp.strip())):
        raise ValueError
    for part in item["actual_model"].split("/", 1):
        identity(part)
    return item["actual_model"]


def actual_overrides(root: Path, receipts: dict) -> dict[str, str]:
    """Return only unambiguous substitutions bound to the supplied attempt receipts."""
    models = {}
    name = "fallback-override.jsonl"
    with _checkpoints(root) as folder:
        if folder is None or _stat(folder, name) is None:
            return {}
        tickets = {}
        for key, rows in receipts.items():
            numbers = set()
            for row in rows:
                if row["task"] != identity(key) or row["ticket"] in tickets or row["number"] in numbers:
                    raise ValueError
                tickets[row["ticket"]] = row
                numbers.add(row["number"])
        with _regular(folder, name) as stream:
            for line in stream:
                item = json.loads(line.decode(), object_pairs_hook=_unique_fields)
                if not isinstance(item, dict):
                    raise ValueError
                task, ticket = identity(item.get("id")), item.get("ticket")
                # A different task claiming one of our tickets is still relevant.
                if task not in receipts and not (isinstance(ticket, str) and ticket in tickets):
                    continue
                if identity(ticket) in models:
                    raise ValueError
                models[ticket] = _actual_model(item, tickets.get(ticket))
    return models
