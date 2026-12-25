"""Explicit policy updates. Only the v2 to v3 routing change may run online."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from importlib.resources import files
from pathlib import Path

from .policy import FABLE, SONNET, checked_root, digest, inside, profile
from .queue import _meta, _path


def _replace(path: Path, contents: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        output.write(contents)
        output.flush()
        os.fsync(output.fileno())
    os.replace(output.name, path)


def _snapshot(db_path: Path, checkpoint: Path) -> None:
    # The caller holds BEGIN IMMEDIATE on a separate connection.
    with (
        closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(checkpoint / "jobs.sqlite3")) as dst,
    ):
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("queue backup failed integrity check")


def _v2_profile() -> dict:
    previous = profile()
    previous["schema"] = 2
    for entry in previous["roles"].values():
        if entry["primary"]["model"] == SONNET:
            entry["fallback"] = {"model": FABLE, "reasoning_effort": "medium"}
            del entry["second_fallback"]
    return previous


def upgrade(root: Path, old: str, new: str, prior_guide: bytes, *, live: bool = False) -> dict:
    """Change only version metadata and managed files, preserving all attempt receipts."""
    root = checked_root(root)
    if not all(re.fullmatch("[0-9a-f]{40}", r) for r in (old, new)) or old == new:
        raise ValueError("expected two distinct full revisions")
    source = _path(root)
    lock_path = inside(root, ".coordinator.lock")
    guide = inside(root, "AGENTS.md")
    cfg = inside(root, "config/profile.json")
    data = (json.dumps(profile(), ensure_ascii=False, indent=2) + "\n").encode()
    instructions = files("ag2_research").joinpath("session.md").read_bytes()
    for path in (cfg, guide, lock_path):
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise ValueError("unsafe linked file")
    with (
        lock_path.open("a") as lock,
        closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True, timeout=10)) as db,
    ):
        if not live:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("coordinator is still running") from None
        # A live v2 host retains its coordinator lock. All ticket changes and
        # migrations serialize on the SQLite write transaction below.
        db.execute("BEGIN IMMEDIATE")
        current = _meta(db, "revision")
        if (
            current == new
            and cfg.read_bytes() == data
            and guide.read_bytes() == instructions
            and _meta(db, "profile") == digest(cfg)
        ):
            return {"revision": new, "changed": False}
        if current != old:
            raise ValueError("source revision mismatch")
        if not live and (
            db.execute("SELECT 1 FROM attempts WHERE ended IS NULL").fetchone()
            or db.execute("SELECT 1 FROM tasks WHERE state='active'").fetchone()
        ):
            raise ValueError("drain running jobs before migrating")
        archive = inside(root, f"checkpoints/policy-{old[:12]}-{new[:12]}")
        # Recover from a process exit between the file renames and SQLite commit.
        # Accept only our exact old/new bytes and the original database digest.
        if archive.exists():
            original = inside(root, str((archive / "profile.json").relative_to(root))).read_bytes()
            if (
                not (archive / "jobs.sqlite3").is_file()
                or (archive / "AGENTS.md").read_bytes() != prior_guide
            ):
                raise ValueError("incomplete prior checkpoint")
        else:
            original = cfg.read_bytes()
        prior = json.loads(original)
        if live and prior != _v2_profile():
            raise ValueError("live migration requires the unchanged v2 routing profile")
        version = prior.get("schema")
        if (
            _meta(db, "profile") != hashlib.sha256(original).hexdigest()
            or version not in (1, 2)
            or cfg.read_bytes() not in (original, data)
            or guide.read_bytes() not in (prior_guide, instructions)
        ):
            raise ValueError("unknown or locally modified project policy")
        if not archive.exists():
            if guide.read_bytes() != prior_guide:
                raise ValueError("unexpected project instructions")
            with tempfile.TemporaryDirectory(dir=archive.parent) as tmp:
                stage = Path(tmp)
                _snapshot(source, stage)
                (stage / "profile.json").write_bytes(original)
                (stage / "AGENTS.md").write_bytes(prior_guide)
                stage.rename(archive)
        last_attempt = db.execute("SELECT COALESCE(MAX(rowid),0) FROM attempts").fetchone()[0]
        try:
            _replace(guide, instructions)
            _replace(cfg, data)
            db.execute("UPDATE meta SET value=? WHERE key='profile'", (digest(cfg),))
            db.execute("UPDATE meta SET value=? WHERE key='revision'", (new,))
            db.executemany(
                "INSERT INTO meta VALUES(?, ?)",
                (
                    (f"v{version}_revision", old),
                    (f"v{version}_last_attempt_rowid", str(last_attempt)),
                ),
            )
            db.commit()
        except BaseException:
            db.rollback()
            _replace(cfg, original)
            _replace(guide, prior_guide)
            raise
    return {
        "changed": True,
        "revision": new,
        "backup": str(archive),
        "previous_attempts_through": last_attempt,
    }


def upgrade_checkout(root: Path, old: str, *, live: bool = False) -> dict:
    if not re.fullmatch("[0-9a-f]{40}", old):
        raise ValueError("use the full original commit SHA")
    repo = Path(__file__).resolve().parents[2]

    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", "-C", str(repo), *args])

    if git("status", "--porcelain").strip():
        raise ValueError("commit changes before upgrading a project")
    new = git("rev-parse", "HEAD").decode().strip()
    git("merge-base", "--is-ancestor", old, new)
    return upgrade(root, old, new, git("show", f"{old}:src/ag2_research/session.md"), live=live)
