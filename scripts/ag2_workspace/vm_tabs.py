#!/usr/bin/env python3
"""Keep only explicitly tracked research tabs. Never interact with page contents."""
import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
WORK = HERE.parents[2]
SESSIONS = {
    "ag_toy": ".codex/ag2-exchange/ag_toy",
    "ag_toy_dist_run": "research/ag2_output_discover_dist/checkpoints/ag2-exchange",
}
WINDOW = 30 * 60


def desktop(request):
    template = (HERE / "vm_tabs.ps1").read_text(encoding="utf-8")
    params = base64.b64encode(json.dumps(request).encode()).decode()
    task = template.replace("REQUEST_JSON", params)
    if len(task.encode("utf-16le")) > 23000:
        raise ValueError("too many tabs for a safe operation")
    launcher = (HERE / "vm_desktop.ps1").read_text(encoding="utf-8")
    command = "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + base64.b64encode(
        launcher.encode("utf-16le")).decode()
    result = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "Web",
         "ssh -T -o BatchMode=yes -o ConnectTimeout=8 win11-vm " + command],
        input=base64.b64encode(task.encode()) + b"\n", capture_output=True, timeout=48)
    if result.returncode:
        raise RuntimeError("desktop unavailable, leave the tab alone")
    answer = json.loads(result.stdout.decode("utf-8-sig"))
    if "error" in answer:
        raise RuntimeError(f"check VM manually (desktop check {answer['line']})")
    return answer


def run(folder, key, action, host=None, confirmed=False):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,75}", key):
        raise ValueError("use a public short task label")
    if action not in ("before", "done", "wait", "resolve", "forget"):
        raise ValueError("unknown action")
    if action in ("done", "wait", "resolve") and not re.fullmatch(
            r"(?=.{3,249}$)(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}", host or ""):
        raise ValueError("expected a public hostname, without URL path or credentials")
    if folder.resolve() != folder:
        raise ValueError("unexpected folder link")
    folder.mkdir(exist_ok=True, mode=0o700)
    receipt = folder / (key+".json")
    if receipt.is_symlink():
        raise ValueError("invalid receipt")
    if action == "before":
        if receipt.exists():
            raise ValueError("this label already has a receipt")
        res = desktop({"action": action})
        record = {"stamp": res["stamp"], "ids": res["ids"], "ts": time.time()}
    elif action == "forget":
        if not confirmed:
            raise ValueError("only forget a receipt after manual verification")
        receipt.unlink()
        return "receipt removed, no browser action"
    else:
        record = json.loads(receipt.read_text())
        if action == "resolve":
            if not confirmed or "target" not in record:
                raise ValueError("requires a waiting tab and a verified handoff")
        elif "target" in record or not 0 <= time.time() - record["ts"] <= WINDOW:
            raise ValueError("expired or already grouped, check manually")
        res = desktop({**record, "action": action, "host": host})
        if action in ("done", "resolve"):
            if not res.get("closed"):
                raise RuntimeError("close not verified")
            receipt.unlink()
            return "verified closed"
        if not res.get("grouped") or res.get("stamp") != record["stamp"]:
            raise RuntimeError("grouping not verified")
        record = {"stamp": res["stamp"], "target": res["target"], "ts": time.time()}
    with tempfile.NamedTemporaryFile("w", dir=folder, delete=False) as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, receipt)
    return "AG2 사용자 확인" if action == "wait" else "tab snapshot saved"


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("session", choices=SESSIONS)
    cli.add_argument("action", choices=["before", "wait", "done", "resolve", "forget"])
    cli.add_argument("label")
    cli.add_argument("--host")
    cli.add_argument("--confirmed", action="store_true")
    args = cli.parse_args()
    folder = WORK / SESSIONS[args.session] / "vm-tabs"
    mutex = WORK / "shared_data/locks/vm-chrome"
    fd = os.open(mutex, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        print(run(folder, args.label, args.action, args.host, args.confirmed))
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except subprocess.TimeoutExpired:
        sys.exit("desktop timeout, check state manually before any retry")
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        sys.exit(str(exc))
