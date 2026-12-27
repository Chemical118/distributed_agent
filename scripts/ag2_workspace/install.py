#!/usr/bin/env python3
"""Install the persistent main and shared exchange. Never launch a model or a timer."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
WORK = Path.home() / "95_genome_research"
SECTION = "## AG2 persistent research (ag_toy)"
NEXT = "## Explaining work to the user"
REV = ("receipts.py", "test_receipts.py", "literature.json", "reviewers.json", "user_orders.py")


def write(path, content):
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError("unexpected link in installation path")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as dst:
        dst.write(content)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(dst.name, path)


def install(check=False):
    os.umask(0o077)
    review = WORK / ".codex/review"
    dist = WORK / "research/ag2_output_discover_dist/checkpoints"
    for path in (review, WORK / "tools", dist / "ag2-exchange"):
        if path.resolve() != path:
            raise ValueError("linked install directory")
        if check:
            if not path.is_dir():
                raise ValueError(f"missing directory {path.name}")
        else:
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
    guide = WORK / "AGENTS.md"
    template = (HERE / guide.name).read_text()
    section = SECTION + template.split(SECTION, 1)[1].split(NEXT, 1)[0]
    if guide.is_symlink():
        raise ValueError("unexpected guide symlink")
    if not guide.exists():
        if check:
            raise ValueError("missing persistent guide")
        write(guide, template.encode())
    else:
        existing = guide.read_text()
        if section not in existing:
            if check or SECTION in existing:
                raise ValueError("review the existing AG2 section before updating")
            # Keep host-specific account limits, VM paths and other projects' instructions.
            if NEXT in existing:
                existing = existing.replace(NEXT, section + NEXT, 1)
            else:
                existing = existing.rstrip() + "\n\n" + section
            write(guide, existing.encode())

    files = [(HERE / "review" / name, review / name) for name in REV]
    files += [(src, WORK / "tools" / src.name) for src in sorted((HERE / "tools").iterdir())
              if src.suffix in {".py", ".md"}]
    files += [(HERE / "attach_reporter.py", dist / "attach_reporter.py")]
    files += [(HERE / "audit_policy.py", dist / "audit-policy-v5.py")]
    for src, dst in files:
        if dst.is_symlink():
            raise ValueError(f"linked target {dst.name}")
        if not dst.exists():
            if check:
                raise ValueError(f"missing {dst.name}")
            write(dst, src.read_bytes())
        elif dst.read_bytes() != src.read_bytes():
            if dst.parent == WORK / "tools":
                print("Preserved existing project utility", dst.name)
            elif dst.name not in {"literature.json", "reviewers.json"} or not (review / "user-model-orders.json").exists():
                raise ValueError(f"review local changes in {dst.name}")
    persistent = HERE / "model-orders/persistent-20261226-1855.json"
    if check:
        sys.path.insert(0, str(review))
        from user_orders import FILES, materialize, validate
        history = json.loads((review / "user-model-orders.json").read_text())
        if not history or history[0] != json.loads(persistent.read_text()):
            raise ValueError("missing persistent model order")
        expected = [json.loads((HERE / "review" / f).read_text()) for f in FILES]
        for change in history:
            validate(change)
            materialize(expected, change)
        if expected != [json.loads((review / f).read_text()) for f in FILES]:
            raise ValueError("persistent routing does not match the ledger")
    else:
        subprocess.run([sys.executable, "-I", "-B", str(review / "user_orders.py"), str(persistent)], check=True)
    subprocess.run([str(HERE.parent / "ag2_exchange/install.sh"), "--check" if check else "install"], check=True)
    print("Verified persistent policy, communication files and report attachment helper.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    install(parser.parse_args().check)
