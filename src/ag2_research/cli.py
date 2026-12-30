"""CLI shared between the upstream application and a lightweight standalone host."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import access
from .policy import checked_root, encode, inside, profile
from .queue import RETRYABLE, Queue, initialize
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
        "--live", action="store_true", help="migrate verified v2 through v7 role profiles with active work"
    )
    commands.add_parser("model-orders", help="show recorded user orders and current model routes")
    cmd = commands.add_parser("model-order", help="record one authorized JSON route change for new work")
    cmd.add_argument("file", help="local JSON file with id, effective_kst and routes")
    commands.add_parser("seed", help="enqueue the initial portfolio once")
    commands.add_parser("status", help="show jobs and outstanding attempt receipts")
    portfolio = commands.add_parser("portfolio", help="summarize original tasks and research questions")
    portfolio.add_argument("--hours", type=int, default=24)
    commands.add_parser("assets", help="show input availability, never credential values")
    commands.add_parser("credits", help="show recorded Colab budget, no network access")
    commands.add_parser("import-cache").add_argument("key")
    commands.add_parser("add", help="read a JSON array under root").add_argument("file")
    hold = commands.add_parser("hold", help="exclude queued jobs from dispatch and record the reason")
    hold.add_argument("ids", metavar="ID", nargs="+")
    hold.add_argument("--reason", required=True, help="reason recorded for each new hold")
    release = commands.add_parser("review-holds", help="move approved held IDs to review without dispatch")
    release.add_argument("ids", metavar="ID", nargs="+")
    release.add_argument("--reason", required=True)
    review = commands.add_parser("record-review", help="record the evidence for a pending review")
    review.add_argument("id")
    review.add_argument("decision", choices=("covered", "gap", "deferred", "restricted"))
    review.add_argument("--note", required=True)
    resume_jobs = commands.add_parser("resume-refusals", help="preview eligible historical single-job refusals")
    resume_jobs.add_argument("--apply", action="store_true", help="queue the approved unused routes once")
    sent = commands.add_parser("repair-sent", help="acknowledge a native send_input submission")
    sent.add_argument("ticket")
    sent.add_argument("submission")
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
    commands.add_parser(
        "settle", help="check a bound worker's terminal event and outputs before closing the agent"
    ).add_argument("ticket")
    commands.add_parser(
        "repair-undeliverable", help="record a confirmed send failure for the pending correction"
    ).add_argument("ticket")
    commands.add_parser("complete", help="check and ingest a worker result").add_argument("ticket")
    fail = commands.add_parser(
        "fail", help="close a stopped attempt and route fallback when appropriate"
    )
    fail.add_argument("ticket")
    fail.add_argument(
        "cause", choices=sorted(RETRYABLE),
        help="only refusal advances the route. Use settle for service failures and missing files.",
    )
    fail.add_argument("detail")
    human = commands.add_parser("request-data-access", help="record a required human action before sending")
    human.add_argument("--kind", required=True, choices=sorted(access.STEPS))
    plan = commands.add_parser("plan-application", help="check non-sensitive facts before routine submission")
    plan.add_argument("file", help="local JSON booleans and enums only")
    for cmd in (human, plan):
        origin = cmd.add_mutually_exclusive_group(required=True)
        origin.add_argument("--step", help="local checkpoint ID for main's direct work")
        origin.add_argument("--ticket", help="worker ticket")
        cmd.add_argument("--dataset-id", required=True)
        cmd.add_argument("--scope", required=True, help="local ID for resource, version and purpose")
    receipt = commands.add_parser("application-receipt", help="record verified submission status")
    receipt.add_argument("submission_id")
    receipt.add_argument("receipt", choices=("received", "not_submitted"))
    prompt = commands.add_parser("access-prompt", help="retrieve a pending question for native delivery")
    prompt.add_argument("request_id")
    prompt.add_argument("--confirmed-unsent", action="store_true",
                        help="native history confirms the previously prepared question was never sent")
    handoff = prompt.add_mutually_exclusive_group()
    handoff.add_argument("--vm-tab", help="tab where human action is still required, public local label only")
    handoff.add_argument("--vm-unavailable", action="store_true")
    ready = commands.add_parser("verify-vm-access", help="continue an unasked CAPTCHA step usable in the VM")
    ready.add_argument("request_id")
    ready.add_argument("--dataset-id", required=True)
    ready.add_argument("--scope", required=True)
    ready.add_argument("--vm-tab", required=True, help="public local tab label only")
    ready.add_argument("--verified", action="store_true", required=True,
                       help="the exact step is usable without human action and its use is permitted")
    delivered = commands.add_parser("vm-resume-sent", help="acknowledge native VM continuation delivery")
    failed = commands.add_parser("vm-resume-undeliverable", help="settle confirmed non-delivery for review")
    for receipt in (delivered, failed):
        receipt.add_argument("request_id")
        receipt.add_argument("ticket")
    delivered.add_argument("submission")
    asked = commands.add_parser("access-asked", help="acknowledge a delivered native user question")
    asked.add_argument("request_id")
    resume = commands.add_parser("resume-main-access", help="acknowledge resumption of a direct main step")
    resume.add_argument("request_id")
    resume.add_argument("--step", required=True)
    request = commands.add_parser(
        "await-data-access",
        help="pause a ticket while awaiting the user's answer about access to a specific dataset",
    )
    request.add_argument("ticket")
    request.add_argument("--dataset-id", required=True, help="public dataset ID or local label")
    request.add_argument("--request-id", required=True, help="local ID for the pending question to the user")
    resolve = commands.add_parser("resolve-data-access", help="record verified access or the user's denial")
    resolve.add_argument("request_id")
    resolve.add_argument("--dataset-id", required=True)
    resolve.add_argument("decision", choices=("granted", "denied", "later"))
    resolve.add_argument("--verified", action="store_true", help="actual access and scope have been verified")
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
    if op == "portfolio":
        return queue.portfolio(args.hours)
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
    if op == "review-holds":
        return queue.review_holds(args.ids, args.reason)
    if op == "record-review":
        return queue.record_review(args.id, args.decision, args.note)
    if op == "resume-refusals":
        return queue.resume_refusals(apply=args.apply)
    if op == "repair-sent":
        return queue.repair_sent(args.ticket, args.submission)
    if op == "claim":
        return queue.claim(args.count, args.id)
    if op == "claim-group":
        return queue.claim_group(args.id)
    if op == "bind":
        return queue.bind(args.ticket, args.agent)
    if op == "settle":
        return queue.settle(args.ticket)
    if op == "repair-undeliverable":
        return queue.repair_undeliverable(args.ticket)
    if op == "complete":
        return queue.complete(args.ticket)
    if op == "fail":
        return queue.fail(args.ticket, args.cause, args.detail)
    if op in ("request-data-access", "plan-application"):
        origin = dict(dataset_id=args.dataset_id, scope=args.scope, step=args.step, ticket=args.ticket)
        if op == "request-data-access":
            return queue.request_data_access(kind=args.kind, **origin)
        return queue.application_plan(access.read_object(inside(root, args.file)), **origin)
    if op == "application-receipt":
        return queue.application_receipt(args.submission_id, args.receipt)
    if op == "access-prompt":
        return queue.access_prompt(args.request_id, vm_tab=args.vm_tab, unavailable=args.vm_unavailable,
                                   confirmed_unsent=args.confirmed_unsent)
    if op == "vm-resume-sent":
        return queue.vm_delivery(args.request_id, args.ticket, submission=args.submission)
    if op == "vm-resume-undeliverable":
        return queue.vm_delivery(args.request_id, args.ticket, undeliverable=True)
    if op == "verify-vm-access":
        return queue.verify_vm_access(args.request_id, dataset_id=args.dataset_id, scope=args.scope,
                                      vm_tab=args.vm_tab, verified=args.verified)
    if op == "access-asked":
        return queue.access_asked(args.request_id)
    if op == "resume-main-access":
        return queue.resume_main_access(args.request_id, args.step)
    if op == "await-data-access":
        return queue.await_data_access(
            args.ticket, dataset_id=args.dataset_id, request_id=args.request_id
        )
    if op == "resolve-data-access":
        return queue.resolve_data_access(args.request_id, args.dataset_id, args.decision, verified=args.verified)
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
