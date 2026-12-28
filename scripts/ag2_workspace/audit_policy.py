"""Verify current and archived inputs independently. The default audit is read-only."""
import argparse
from contextlib import closing
from pathlib import Path
import hashlib
import os
import tempfile
import json
import re
import sqlite3

from ag2_research.policy import checked_root, digest, inside, profile
from ag2_research.queue import Queue


VERSIONS = "checkpoints/input-versions-v5.json"
PIN = "input_versions_v5_sha256"
EXTERNAL = "../../AGENTS.md"


POLICY = "checkpoints/policy-v8.sha256"
POLICY_PIN = "policy_v8_sha256"
PRIOR_POLICIES = {
    1: "inputs.sha256", 2: "policy72.sha256", 3: "policy-v3.sha256", 4: "policy-v4.sha256",
    5: "policy-v5.sha256", 6: "policy-v6.sha256", 7: "policy-v7.sha256",
}


def check_live(root, meta):
    cfg = inside(root, "config/profile.json")
    if digest(cfg) != meta["profile"] or json.loads(cfg.read_bytes()) != profile():
        raise ValueError("profile checksum mismatch")
    if not inside(root, "AGENTS.md").is_file():
        raise ValueError("missing session instructions")


def init_policy(root):
    """Pin the managed policy once, including the audited script and predecessor manifest."""
    root = checked_root(root)
    queue = Queue(root)
    path = inside(root, POLICY)
    with queue._transaction(write=True) as db:
        meta = dict(db.execute("SELECT key,value FROM meta"))
        check_live(root, meta)
        script = "checkpoints/audit-policy-v8.py"
        if inside(root, script).read_bytes() != Path(__file__).read_bytes():
            raise ValueError("installed audit script differs")
        # The editable coordinator guide is tracked in the decision history.
        names = ["config/profile.json", script]
        previous = snapshots(root, meta)
        if previous:
            predecessor = "checkpoints/" + list(previous)[-1]
            if match := re.fullmatch(r"checkpoints/policy-v([567])\.sha256", predecessor):
                key = f"policy_v{match[1]}_sha256"
                if meta.get(key) != digest(inside(root, predecessor)):
                    raise ValueError("prior policy manifest changed")
            names.append(predecessor)
            archive = previous.get("policy-v5.sha256")
            if archive is not None and (archive / "workspace-refs.json").is_file():
                names.extend(str((archive / file).relative_to(root))
                             for file in ("workspace.md", "workspace-refs.json"))
        contents = "".join(f"{digest(inside(root, name))}  {name}\n" for name in names).encode()
        if (root.parents[1] / "AGENTS.md").exists():
            host = root.parents[1] / "AGENTS.md"
            if host.is_symlink():
                raise ValueError("linked workspace instructions")
            contents += f"{digest(host)}  {EXTERNAL}\n".encode()
        pin = hashlib.sha256(contents).hexdigest()
        if meta.get(POLICY_PIN, pin) != pin:
            raise ValueError("existing policy seal differs")
        if not path.exists():
            with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
                tmp.write(contents)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.link(tmp.name, path)
        if path.read_bytes() != contents:
            raise ValueError("existing policy manifest differs")
        db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (POLICY_PIN, pin))
    return pin


def snapshots(root, meta):
    revisions = [(i, meta[f"v{i}_revision"]) for i in PRIOR_POLICIES if f"v{i}_revision" in meta]
    following = [rev for _, rev in revisions[1:]] + [meta.get("guide_revision", meta["revision"])]
    return {PRIOR_POLICIES[i]: root / "checkpoints" / f"policy-{old[:12]}-{new[:12]}"
            for (i, old), new in zip(revisions, following)}


def versions(root, pin):
    """Only the reviewed references in a pinned ledger may refer to earlier bytes."""
    path = inside(root, VERSIONS)
    if pin is None and not path.exists():
        return {}
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError("unregistered or altered input versions")
    items = json.loads(raw)
    if not isinstance(items, list) or not items:
        raise ValueError("empty input versions")
    rules = {}
    for entry in items:
        fields = {"references", "input", "snapshot", "registered", "current", "reason"}
        if not isinstance(entry, dict) or entry.keys() != fields:
            raise ValueError("invalid version entry")
        refs, rel = entry["references"], entry["input"]
        if not isinstance(refs, list) or not refs or not str(entry["reason"]).strip():
            raise ValueError("missing references or reason")
        if rel != EXTERNAL:
            inside(root, rel)
        inside(root, entry["snapshot"])
        if entry["snapshot"] == rel or entry["registered"] == entry["current"]:
            raise ValueError("expected distinct input versions")
        for field in ("current", "registered"):
            if not re.fullmatch("[0-9a-f]{64}", entry[field]):
                raise ValueError("invalid checksum")
        for ref in refs:
            if not isinstance(ref, str) or not ref or (ref, rel) in rules:
                raise ValueError("missing or duplicate reference")
            rules[ref, rel] = entry
    return rules


def matches(path, expected):
    try:
        return path.resolve() == path and path.is_file() and digest(path) == expected
    except (OSError, RuntimeError):
        return False


def guide_editions(archives, expected, current):
    # Only search checkpoints recorded by a committed upgrade. A directory
    # left by a rollback (or an unrelated file with the right bytes) cannot qualify.
    if re.fullmatch("[0-9a-f]{64}", expected):
        for archive in archives:
            for name in ("AGENTS.md", "installed-guide.md", f"installed-guide-{expected}.md"):
                path = archive / name
                if matches(path, expected) and path.stat().st_nlink == 1:
                    return path
    return current


def inspect_inputs(root, rules, archived, records, *, guide_archives=()):
    bad, verified = [], []
    guides = (*archived.values(), *guide_archives)
    remaining = set(rules)
    former = archived.get("policy-v5.sha256")
    external_refs = {}
    if former is not None and (former / "workspace-refs.json").is_file():
        external_refs = json.loads((former / "workspace-refs.json").read_text())

    def check(ref, rel, expected, path):
        item = rules.get((ref, rel))
        if item is None:
            if not matches(path, expected):
                bad.append([ref, rel])
            return
        remaining.discard((ref, rel))
        original = inside(root, item["snapshot"])
        registered_ok = expected == item["registered"] and matches(original, expected)
        current_ok = matches(path, item["current"])
        if not registered_ok:
            bad.append([ref, rel, "registered input"])
        if not current_ok:
            bad.append([ref, rel, "current input"])
        if registered_ok and current_ok:
            verified.append([ref, rel])

    checked = 0
    for row in records:
        if row["state"] not in {"done", "negative"}:
            continue
        checked += 1
        key = row["id"]
        folder = root / "experiments" / key / str(row["attempts"])
        try:
            if (not matches(folder / "report.md", row["report_hash"])
                    or json.loads((folder / "result.json").read_text()) != json.loads(row["result"])):
                bad.append([key, "output"])
        except (OSError, ValueError):
            bad.append([key, "output"])
        for rel, expected in json.loads(row["spec"])["inputs"].items():
            check(key, rel, expected, root / rel)
    for sub in ("checkpoints", "hypotheses"):
        for manifest in sorted((root / sub).glob("*.sha256")):
            ref = str(manifest.relative_to(root))
            policy = sub == "checkpoints" and (manifest.name in PRIOR_POLICIES.values() or ref == POLICY)
            for line in inside(root, ref).read_text().splitlines():
                expected, rel = line.split("  ", 1)
                path = root.parents[1] / "AGENTS.md" if rel == EXTERNAL else root / rel
                if policy and manifest.name in archived and rel in ("AGENTS.md", "config/profile.json"):
                    path = archived[manifest.name] / path.name
                elif not policy and rel == "AGENTS.md":
                    target = rules.get((ref, rel), {}).get("current", expected)
                    path = guide_editions(guides, target, path)
                if rel == EXTERNAL and ref in external_refs:
                    if external_refs.pop(ref) != expected:
                        bad.append([ref, rel, "altered historical reference"])
                    path = former / "workspace.md"
                check(ref, rel, expected, path)
    bad.extend([ref, EXTERNAL, "missing historical reference"] for ref in sorted(external_refs))
    bad.extend([ref, rel, "missing reference"] for ref, rel in sorted(remaining))
    return checked, bad, verified


def audit(root, *, pin=None):
    root = checked_root(root)
    queue = Queue(root)
    with closing(sqlite3.connect(queue.path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        meta = dict(db.execute("SELECT key,value FROM meta"))
        check_live(root, meta)
        if not matches(inside(root, POLICY), meta.get(POLICY_PIN)):
            raise ValueError(f"missing or changed {POLICY}")
        registered = meta.get(PIN)
        if pin is not None and registered not in (None, pin):
            raise ValueError("existing history cannot be replaced")
        rules = versions(root, registered if pin is None else pin)
        rows = db.execute("SELECT id,state,attempts,spec,report_hash,result FROM tasks ORDER BY rowid").fetchall()
    guide_archives = [
        root / "checkpoints" / f"policy-{key.removeprefix('guide_archive_')[:12]}-{new[:12]}"
        for key, new in meta.items() if key.startswith("guide_archive_")
    ]
    result = inspect_inputs(root, rules, snapshots(root, meta), rows, guide_archives=guide_archives)
    if pin is not None and not result[1]:
        # Hold the writer lock only to commit the exact reviewed digest, never during the file scan.
        with queue._transaction(write=True) as db:
            if versions(root, pin) != rules:
                raise ValueError("input versions changed during registration")
            db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (PIN, pin))
            if db.execute("SELECT value FROM meta WHERE key=?", (PIN,)).fetchone()[0] != pin:
                raise ValueError("conflicting input versions")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init-policy", action="store_true", help="seal the profile and verified inputs")
    mode.add_argument("--pin-reviewed", metavar="SHA256", help="one-time registration of reviewed historical inputs")
    args = parser.parse_args()
    if args.init_policy:
        print("policy sealed", init_policy(Path.cwd()))
        raise SystemExit(0)
    checked, bad, verified = audit(Path.cwd(), pin=args.pin_reviewed)
    print("completed", checked, "issues", bad)
    print("verified historical references", len(verified), verified)
    raise SystemExit(int(bool(bad)))
