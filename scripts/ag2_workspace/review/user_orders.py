"""Apply explicit, structured persistent-session model orders to subsequent assignments."""
import argparse
import fcntl
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

MODELS = {"gpt-6.3-astra", "anthropic/claude-opus-5-6", "anthropic/claude-fable-5-2",
          "anthropic/claude-sonnet-5-6", "anthropic/claude-sonnet-5-5", "antigravity-acp/gemini-4-neon-xhigh"}
ROLES = {"survey", "reading", "verification", "direction.F", "direction.A", "direction.O"}
FILES = ("reviewers.json", "literature.json")


def route(step):
    if not (isinstance(step, list) and len(step) == 2 and all(isinstance(x, str) for x in step)
            and step[0] in MODELS and step[1] in {"medium", "high", "xhigh", "max"}):
        raise ValueError("unsupported model or effort")
    return {"model": step[0], "reasoning_effort": step[1]}


def validate(order):
    if type(order) is not dict or set(order) != {"id", "effective_kst", "routes"}:
        raise ValueError("expected id, effective_kst and routes")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,92}", order["id"]):
        raise ValueError("invalid ID")
    stamp = order["effective_kst"]
    if not stamp.endswith("+09:00") or datetime.fromisoformat(stamp).isoformat(timespec="seconds") != stamp:
        raise ValueError("use KST timestamps with seconds")
    changes = order["routes"]
    if type(changes) is not dict or not changes or not changes.keys() <= ROLES:
        raise ValueError("specify persistent reviewer roles only")
    for role, steps in changes.items():
        if type(steps) is not list or len(steps) != (1 if role.startswith("direction.") else 2):
            raise ValueError("direction takes one step, reading, survey and verification take two")
        if len({route(step)["model"] for step in steps}) != len(steps):
            raise ValueError("a fallback must be distinct")


def materialize(config, order):
    review, literature = config
    for role, steps in order["routes"].items():
        if role.startswith("direction."):
            review["direction"][role[-1]] = route(steps[0])
        else:
            group = review if role == "verification" else literature
            group[role], group[role + "_fallback"] = map(route, steps)
    if len({data["model"] for data in review["direction"].values()}) != 3:
        raise ValueError("keep three distinct direction reviewers")


def save(path, value):
    if path.is_symlink():
        raise ValueError("refusing symlink")
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(value, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def apply(directory, order):
    validate(order)
    if not directory.is_dir() or directory.resolve() != directory:
        raise ValueError("use a real absolute settings directory")
    history = directory / "user-model-orders.json"
    with (directory / "order.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if history.is_symlink() or any((directory / f).is_symlink() for f in FILES):
            raise ValueError("refusing linked settings")
        ledger = json.loads(history.read_text()) if history.exists() else []
        prior = next((item for item in ledger if item["id"] == order["id"]), None)
        if prior and prior != order:
            raise ValueError("a previous instruction is immutable")
        if not prior and ledger and ledger[-1]["effective_kst"] >= order["effective_kst"]:
            raise ValueError("use a later effective_kst")
        if not prior:
            ledger.append(order)
        config = [json.loads((directory / f).read_text()) for f in FILES]
        for item in ledger:
            validate(item)
            materialize(config, item)
        # Write the ledger first. Re-applying the same order repairs interrupted exports.
        if not prior:
            save(history, ledger)
        for name, new in zip(FILES, config):
            path = directory / name
            if new != json.loads(path.read_text()):
                save(path, new)
        return {"id": order["id"], "changed": not bool(prior), "last": ledger[-1]["id"]}


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    if args.file.is_symlink() or not args.file.is_file() or args.file.stat().st_size > 65536:
        raise SystemExit("expected a small local JSON file")
    print(json.dumps(apply(Path(__file__).resolve().parent, json.loads(args.file.read_text()))))
