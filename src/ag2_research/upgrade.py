"""Explicit policy upgrades. Unchanged v2 through v6 projects can migrate live."""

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

from .policy import FABLE, SONNET, checked_root, encode, inside, profile, v5_profile, v6_profile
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


def _v3_profile() -> dict:
    previous = v5_profile()
    previous["schema"] = 3
    del previous["contribution_tracks"]
    previous["priority_percent"] = {"discovery": 50, "atlas": 25, "explanation": 15, "model": 10}
    return previous


def _v2_profile() -> dict:
    previous = _v3_profile()
    previous["schema"] = 2
    for entry in previous["roles"].values():
        if entry["primary"]["model"] == SONNET:
            entry["fallback"] = {"model": FABLE, "reasoning_effort": "medium"}
            del entry["second_fallback"]
    return previous


def _unique_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate profile field")
    return fields


def _source_version(original: bytes, live: bool) -> int:
    prior = json.loads(original, object_pairs_hook=_unique_fields)
    version = prior.get("schema") if isinstance(prior, dict) else None
    if type(version) is not int or version not in (1, 2, 3, 4, 5, 6):
        raise ValueError("unknown project policy")
    # Canonical JSON distinguishes booleans, integers and floats even when
    # Python considers them equal. The database also pins the original bytes.
    policy = encode(prior)
    if version == 6:
        if policy != encode(v6_profile()):
            raise ValueError("expected the unchanged v6 profile")
    elif version == 5:
        if policy != encode(v5_profile()):
            raise ValueError("expected the unchanged v5 profile")
    elif version == 4:
        if policy != encode({**v5_profile(), "schema": 4}):
            raise ValueError("expected the unchanged v4 profile")
    elif version == 3:
        if policy != encode(_v3_profile()):
            raise ValueError("expected the unchanged v3 profile")
    elif live and (version != 2 or policy != encode(_v2_profile())):
        raise ValueError("live migration requires the unchanged v2 through v6 profile")
    return version


def _checkpoint_profile(root: Path, archive: Path, old: str, prior_guide: bytes) -> bytes:
    paths = []
    for name in ("profile.json", "AGENTS.md", "jobs.sqlite3"):
        path = inside(root, str((archive / name).relative_to(root)))
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("incomplete or unsafe prior checkpoint")
        paths.append(path)
    cfg, guide, source = paths
    original = cfg.read_bytes()
    if guide.read_bytes() != prior_guide:
        raise ValueError("unexpected prior checkpoint instructions")
    # An interrupted live upgrade may have been followed by ticket changes.
    # Check the snapshot's policy identity without copying it over the queue.
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if (
            db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
            or _meta(db, "revision") != old
            or _meta(db, "profile") != hashlib.sha256(original).hexdigest()
        ):
            raise ValueError("invalid prior checkpoint")
    return original


def _archive_workspace(root, stage, db):
    external = "../../AGENTS.md"
    corrections = []
    if db.execute("SELECT 1 FROM meta WHERE key='input_versions_v5_sha256'").fetchone():
        ledger = inside(root, "checkpoints/input-versions-v5.json").read_bytes()
        if hashlib.sha256(ledger).hexdigest() != _meta(db, "input_versions_v5_sha256"):
            raise ValueError("altered version history")
        corrections = [item for item in json.loads(ledger) if item["input"] == external]
    previous = {}
    for folder in ("checkpoints", "hypotheses"):
        for file in sorted((root / folder).glob("*.sha256")):
            ref = str(file.relative_to(root))
            for line in inside(root, ref).read_text().splitlines():
                expected, sep, rel = line.partition("  ")
                if sep and rel == external:
                    previous[ref] = expected
    if not corrections and not previous:
        return
    host = root.parents[1] / "AGENTS.md"
    if host.is_symlink():
        raise ValueError("linked workspace instructions")
    saved = host.read_bytes()
    digest = hashlib.sha256(saved).hexdigest()
    if any(item["current"] != digest for item in corrections):
        raise ValueError("unreviewed change to former workspace instructions")
    for ref, expected in previous.items():
        if expected != digest and not any(ref in item.get("references", [])
                and item["registered"] == expected for item in corrections):
            raise ValueError("unreviewed workspace reference in " + ref)
    (stage / "workspace.md").write_bytes(saved)
    (stage / "workspace-refs.json").write_text(encode(previous))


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
    target_digest = hashlib.sha256(data).hexdigest()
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
        # A live host retains its coordinator lock. All ticket changes and
        # migrations serialize on the SQLite write transaction below.
        db.execute("BEGIN IMMEDIATE")
        current = _meta(db, "revision")
        if (
            current == new
            and cfg.read_bytes() == data
            and guide.read_bytes() == instructions
            and _meta(db, "profile") == target_digest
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
        recovering = archive.exists()
        original = (
            _checkpoint_profile(root, archive, old, prior_guide) if recovering else cfg.read_bytes()
        )
        version = _source_version(original, live)
        if (
            _meta(db, "profile") != hashlib.sha256(original).hexdigest()
            or cfg.read_bytes() not in (original, data)
            or guide.read_bytes() not in (prior_guide, instructions)
        ):
            raise ValueError("unknown or locally modified project policy")
        if version == 6:
            # A v7 rollout changes only the distributed guide. Validate the
            # previous seal and leave the persistent workspace guide in place.
            seal = db.execute("SELECT value FROM meta WHERE key='policy_v6_sha256'").fetchone()
            manifest = inside(root, "checkpoints/policy-v6.sha256")
            if seal or manifest.exists():
                if not seal or hashlib.sha256(manifest.read_bytes()).hexdigest() != seal[0]:
                    raise ValueError("altered v6 policy seal")
                for line in manifest.read_text().splitlines():
                    expected, path = line.split("  ", 1)
                    if path == "AGENTS.md":
                        data_to_check = prior_guide
                    elif path == "config/profile.json":
                        data_to_check = original
                    elif path == "../../AGENTS.md":
                        host = root.parents[1] / "AGENTS.md"
                        if host.resolve() != host:
                            raise ValueError("linked workspace guide")
                        data_to_check = host.read_bytes()
                    else:
                        data_to_check = inside(root, path).read_bytes()
                    if hashlib.sha256(data_to_check).hexdigest() != expected:
                        raise ValueError(f"altered v6 policy file {path}")
        if not recovering:
            if guide.read_bytes() != prior_guide:
                raise ValueError("unexpected project instructions")
            with tempfile.TemporaryDirectory(dir=archive.parent) as tmp:
                stage = Path(tmp)
                _snapshot(source, stage)
                # Remember exactly which pre-existing manifests referenced
                # the workspace guide, even on a v5 host with no corrections.
                if version == 5:
                    _archive_workspace(root, stage, db)
                (stage / "profile.json").write_bytes(original)
                (stage / "AGENTS.md").write_bytes(prior_guide)
                stage.rename(archive)
        last_attempt = db.execute("SELECT COALESCE(MAX(rowid),0) FROM attempts").fetchone()[0]
        try:
            db.execute("UPDATE meta SET value=? WHERE key='profile'", (target_digest,))
            db.execute("UPDATE meta SET value=? WHERE key='revision'", (new,))
            db.executemany(
                "INSERT INTO meta VALUES(?, ?)",
                (
                    (f"v{version}_revision", old),
                    (f"v{version}_last_attempt_rowid", str(last_attempt)),
                ),
            )
            _replace(guide, instructions)
            _replace(cfg, data)
            if cfg.read_bytes() != data or guide.read_bytes() != instructions:
                raise ValueError("policy changed during upgrade")
            db.commit()
        except BaseException:
            # An interrupt can arrive as commit returns. If SQLite has ended
            # the transaction, check which revision won under a fresh lock.
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
                if _meta(db, "revision") != old:
                    raise
            # Keep queue writers excluded until the files match the old metadata.
            if cfg.read_bytes() != original:
                _replace(cfg, original)
            if guide.read_bytes() != prior_guide:
                _replace(guide, prior_guide)
            db.rollback()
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
