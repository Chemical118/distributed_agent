"""CLI shared between the upstream application and a lightweight standalone host."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from .policy import checked_root, encode, inside, profile
from .queue import BLOCKED, RETRYABLE, Queue, initialize
from .start import seed


def configure(parser):
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="private .../research/ag2_output_discover_dist directory",
    )
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("profile", help="show the pinned base policy; use model-orders for live assignments")
    init = commands.add_parser("init", help="initialize private storage only")
    init.add_argument("--revision", help="full fork commit, default current checkout HEAD")
    upgrade = commands.add_parser("upgrade-policy", help="upgrade the pinned role policy")
    upgrade.add_argument("--from-revision", required=True)
    upgrade.add_argument(
        "--live", action="store_true", help="migrate verified v2 through v6 to v7 with active work"
    )
    commands.add_parser("model-orders", help="show recorded user orders and current model routes")
    cmd = commands.add_parser("model-order", help="record one authorized JSON route change for new work")
    cmd.add_argument("file", help="local JSON file with id, effective_kst and routes")
    commands.add_parser("seed", help="enqueue the initial portfolio once")
    commands.add_parser("status", help="show jobs and outstanding attempt receipts")
    commands.add_parser("assets", help="show input availability, never credential values")
    commands.add_parser("credits", help="show recorded Colab budget, no network access")
    commands.add_parser("import-cache").add_argument("key")
    commands.add_parser("add", help="read a JSON array under root").add_argument("file")
    hold = commands.add_parser("hold", help="exclude queued jobs from dispatch and record the reason")
    hold.add_argument("ids", metavar="ID", nargs="+")
    hold.add_argument("--reason", required=True, help="reason recorded for each new hold")
    claim = commands.add_parser(
        "claim", help="reserve individual jobs or retries, leaving new groups for claim-group"
    )
    claim.add_argument("--count", type=int, default=1)
    claim.add_argument("--id")
    group = commands.add_parser(
        "claim-group", help="reserve all independent packets for one new parallel task"
    )
    group.add_argument("--id", required=True, help="original task ID without a companion prefix")
    bind = commands.add_parser("bind", help="link an attempt to its native agent ID")
    bind.add_argument("ticket")
    bind.add_argument("agent")
    commands.add_parser("complete", help="check and ingest a worker result").add_argument("ticket")
    fail = commands.add_parser(
        "fail", help="close a stopped attempt and route fallback when appropriate"
    )
    fail.add_argument("ticket")
    fail.add_argument(
        "cause", choices=sorted(RETRYABLE | BLOCKED),
        help="use blocked, safety or access for restrictions, which are never retried",
    )
    fail.add_argument("detail")
    commands.add_parser("report", help="write the next due progress report").add_argument(
        "--now", action="store_true"
    )
    commands.add_parser("find", help="search completed records").add_argument("text")
    freeze = commands.add_parser("snapshot", help="audit and freeze the completed corpus")
    freeze.add_argument("label")
    freeze.add_argument("--parquet", action="store_true")
    parser.set_defaults(func=run)


def _dispatch(args):
    op = args.operation
    if op == "profile":
        return profile()
    root = checked_root(args.root)
    if op == "init":
        revision = (
            args.revision
            or subprocess.check_output(
                ["git", "-C", str(Path(__file__).parent), "rev-parse", "HEAD"], text=True
            ).strip()
        )
        if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
            raise ValueError("specify a full commit SHA with --revision")
        return initialize(root, revision)
    if op == "upgrade-policy":
        from .upgrade import upgrade_checkout

        return upgrade_checkout(root, args.from_revision, live=args.live)
    if op == "assets":
        from .assets import asset_status

        return asset_status(root)
    if op == "import-cache":
        from .assets import import_cached

        return {"path": str(import_cached(root, args.key))}
    if op == "credits":
        from .resources import status

        return status(root)
    queue = Queue(root)
    if op == "model-orders":
        return queue.orders()
    if op == "model-order":
        source = Path(args.file)
        if source.is_symlink() or not source.is_file() or source.stat().st_size > 65536:
            raise ValueError("expected a small regular JSON model order")
        return queue.record_order(json.loads(source.read_text(encoding="utf-8")))
    if op == "seed":
        return seed(queue)
    if op == "add":
        return queue.add(json.loads(inside(root, args.file).read_text()), select_reviews=True)
    if op == "hold":
        return queue.hold(args.ids, args.reason)
    if op == "claim":
        return queue.claim(args.count, args.id)
    if op == "claim-group":
        return queue.claim_group(args.id)
    if op == "bind":
        return queue.bind(args.ticket, args.agent)
    if op == "complete":
        return queue.complete(args.ticket)
    if op == "fail":
        return queue.fail(args.ticket, args.cause, args.detail)
    if op == "status":
        return queue.status()
    if op == "report":
        return queue.report(args.now)
    if op == "find":
        return queue.lookup(args.text)
    if op == "snapshot":
        from .corpus import snapshot

        return snapshot(queue, args.label, args.parquet)
    raise ValueError("unknown operation")


def run(args, _parser):
    previous = os.umask(0o077)
    try:
        print(encode(_dispatch(args)))
        return 0
    except (
        OSError,
        ValueError,
        sqlite3.Error,
        subprocess.CalledProcessError,
        ImportError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    finally:
        os.umask(previous)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ag2-research")
    configure(parser)
    return run(parser.parse_args(argv), parser)
