#!/usr/bin/env python3
"""Install the persistent main and shared exchange. Never launch a model or a timer."""
import argparse
import hashlib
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
OLD_SECTION = "c01ba6d8f0f2c12b819727de459ce24e42cddab70f68cb601966ee5a12555476"
READ_SECTION = "## 독자별 실제 열람 범위"
V6_READER = {
    "read_ranges.py": "bda031d81f6433cc05ab29ef8cb2cb5d25caed23c3e222985d2dbd04541b16bb",
    "reading_log.py": "6c31c82a5489eab366c7db4884eebb9d141f4585060edd0bf9c52dac0bfff139",
    "reading_source.py": "e737507a5dc6b0afbfa0278ab8827c412f897be47902ca139b2f9097f7932d2f",
    "test_read_ranges.py": "cbb1b8068453e20275d80fc093ee40c511f88eed35b6ea13426a9be1b88e7f10"
}
REV = ("receipts.py", "test_receipts.py", "literature.json", "reviewers.json", "user_orders.py")


def write(path, content):
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError("unexpected link in installation path")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as dst:
        dst.write(content)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(dst.name, path)


def install_dist(check=False):
    """Install only the versioned dist audit and its reporter supervisor."""
    os.umask(0o077)
    folder = WORK / "research/ag2_output_discover_dist/checkpoints"
    if folder.resolve() != folder or not folder.is_dir():
        raise ValueError("expected existing distributed checkpoints")
    files = [(folder / name, (HERE / src).read_bytes()) for name, src in (
        ("audit-policy-v8.py", "audit_policy.py"), ("attach_reporter.py", "attach_reporter.py"))]
    for path, content in files:
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.read_bytes() != content)):
            raise ValueError(f"review local changes in {path.name}")
        if check and not path.exists():
            raise ValueError(f"missing {path.name}")
    if not check:
        for path, content in files:
            if not path.exists():
                write(path, content)
    print("Verified distributed audit and report attachment helper.")


def install(check=False):
    os.umask(0o077)
    review = WORK / ".codex/review"
    dist = WORK / "research/ag2_output_discover_dist/checkpoints"
    units = Path.home() / ".config/systemd/user"
    for path in (review, WORK / "tools", dist / "ag2-exchange", units,
                 WORK / ".codex/ag2-ledger/ag_toy", dist / "ag2-ledger"):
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
            if check:
                raise ValueError("stale or missing AG2 section")
            # Upgrade only the exact original release. Never replace unrelated host policy.
            if SECTION in existing:
                before, _, tail = existing.partition(SECTION)
                old, marker, after = tail.partition(NEXT)
                if (existing.count(SECTION) != 1 or
                        hashlib.sha256((SECTION + old).encode()).hexdigest() != OLD_SECTION):
                    raise ValueError("review the existing AG2 section before updating")
                existing = before + section + marker + after
            elif NEXT in existing:
                existing = existing.replace(NEXT, section + NEXT, 1)
            else:
                existing = existing.rstrip() + "\n\n" + section
            write(guide, existing.encode())

    files = [(HERE / "review" / name, review / name) for name in REV]
    files += [(src, WORK / "tools" / src.name) for src in sorted((HERE / "tools").iterdir())
              if src.suffix in {".py", ".md"}]
    files += [(HERE / "attach_reporter.py", dist / "attach_reporter.py")]
    files += [(HERE / "audit_policy.py", dist / "audit-policy-v8.py")]
    files += [(src, units / src.name) for src in sorted((HERE / "systemd").glob("ag2-ledger@.*"))]
    for src, dst in files:
        if dst.is_symlink():
            raise ValueError(f"linked target {dst.name}")
        content = src.read_bytes()
        if dst.parent == units and b"@PYTHON@" in content:
            if any(c in sys.executable for c in '"%$\\\n\r'):
                raise ValueError("unsupported Python executable for systemd")
            content = content.replace(b"@PYTHON@", sys.executable.encode())
        # Host documentation can describe a different cache. Append just the new section.
        if dst == WORK / "tools/README.md" and dst.exists():
            before, marker, tail = dst.read_text().partition(READ_SECTION)
            extra = content.decode().split(READ_SECTION, 1)[1]
            if marker and extra != tail:
                raise ValueError("review the existing reader section before updating")
            content = (before.rstrip() + "\n\n" + READ_SECTION + extra).encode()
            if dst.read_bytes() != content and not check:
                write(dst, content)
        if not dst.exists():
            if check:
                raise ValueError(f"missing {dst.name}")
            write(dst, content)
        elif dst.read_bytes() != content:
            if (not check and dst.parent == WORK / "tools"
                    and V6_READER.get(dst.name) == hashlib.sha256(dst.read_bytes()).hexdigest()):
                write(dst, content)
            elif (dst.parent == WORK / "tools" and dst.name not in
                    {"README.md", "read_ranges.py", "reading_log.py", "reading_source.py", "test_read_ranges.py"}):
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
    parser.add_argument("--dist-only", action="store_true", help="update an existing distributed installation only")
    args = parser.parse_args()
    (install_dist if args.dist_only else install)(args.check)
