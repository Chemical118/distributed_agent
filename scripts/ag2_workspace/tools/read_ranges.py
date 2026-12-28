#!/usr/bin/env python3
"""Read verified local extracts in bounded batches. Confirm visible lines with ack."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys

if __package__:
    from . import reading_log as log
    from .reading_source import Document, TABLE, cache_root
else:
    import reading_log as log
    from reading_source import Document, TABLE, cache_root


def encode(record):
    data = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    # Keep each record intact for readers that split on Unicode line boundaries.
    return (data.replace("\x85", "\\u0085").replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029") + "\n")


def emit(stream, data):
    if stream.write(data) != len(data):
        raise OSError("Incomplete output")
    stream.flush()


def cite(ref):
    return f"{ref[0]}:{ref[1]}"


def selection(args, doc, parts, request):
    """Map requested pages/rows to exact extract lines. Report absent tails."""
    missing = request["missing"]
    if args.cmd in ("show", "find"):
        request["lines"] = [args.start, args.end]
        if not parts:
            missing.append(args.part)
        return args.start, args.end
    first, last = args.first, args.last or args.first
    if args.cmd == "pages":
        if not doc.markers:
            raise ValueError("Pages require a cached PDF")
        request["pages"] = [first, last]
        request["low_text_pages"] = [p for p in doc.low_text_pages if first <= p <= last]
        lo, hi = 1, doc.page_count
    else:
        part = args.part
        request["rows"] = {part: [first, last]}
        if not parts:
            missing.append(part)
            return 1, 0
        offset = doc.row_offset(part)
        lo = doc.parts[part].get("first_row", 1)
        hi = lo + doc.parts[part]["rows"] - 1
    axis = args.cmd
    if first < lo:
        missing += log.labels({axis: [[first, min(lo - 1, last)]]})
    if last > hi:
        missing += log.labels({axis: [[max(first, hi + 1), last]]})
    first, last = max(first, lo), min(last, hi)
    if first > last:
        return 1, 0
    if axis == "pages":
        return doc.page_bounds(first)[0], doc.page_bounds(last)[1]
    return first - offset, last - offset


def batch(args, doc, parts, verified):
    request = dict(operation=args.cmd, part=args.part, requested={}, missing=[],
                   reread=args.reread, matched_lines=0, skipped_verified=0,
                   skipped_aliases=0, truncated=False, omitted_lines=0)
    start, end = selection(args, doc, parts, request)
    query = args.term.casefold() if args.cmd == "find" else None
    records = []
    also_sent = set()
    used = 0
    via, omitted = [], {}
    omitted_runs = 0
    for part in parts:
        n = 0
        for n, line in enumerate(doc.lines(part), 1):
            # Drain even after the output cap to check the complete part digest.
            if n < start or (end is not None and n > end):
                continue
            if query is not None and query not in line.casefold():
                continue
            request["matched_lines"] += 1
            ref = (part, n)
            refs = doc.aliases.get(ref, (ref,))
            if not args.reread:
                if log.contains(verified, *ref):
                    request["skipped_verified"] += 1
                    continue
                previous = next((r for r in refs if r != ref and log.contains(verified, *r)), None)
                if previous:
                    request["skipped_verified"] += 1
                    if len(via) < 20:
                        via.append([cite(ref), cite(previous)])
                    continue
            if ref in also_sent:
                request["skipped_aliases"] += 1
                continue
            if not request["truncated"] and len(records) < args.limit:
                data = encode(doc.record(part, n, line))
                length = len(data.encode("utf-8"))
                if used + length <= args.max_bytes:
                    used += length
                    records.append((ref, data))
                    also_sent.update(refs)
                    continue
                request["next_bytes"] = length

            # Sparse searches can omit millions of runs. Bound receipt size.
            if not request["truncated"]:
                request["truncated"] = True
                request["next"] = cite(ref)
            request["omitted_lines"] += 1
            if omitted_runs < 20 or log.contains(omitted, part, n - 1):
                before = len(omitted.get(part, []))
                log.add(omitted, part, n)
                omitted_runs += len(omitted[part]) - before

        # The digest check drained this selected part even for a bounded search.
        request.setdefault("part_lines", {})[part] = n
        log.add(request["requested"], part, start, end if end is not None else n)
        if args.cmd in ("show", "find"):
            if end is not None and end > n:
                request["missing"] += log.labels({part: [[max(start, n + 1), end]]})
            elif end is None and start > n:
                request["missing"].append(f"{part}:{start}-")
    if omitted:
        request["omitted"] = log.labels(omitted)
        request["omitted_unlisted"] = request["omitted_lines"] - log.size(omitted)
    if via:
        request["via_sample"] = via
    return request, records


def deliver(args, doc, ledger, stream):
    parts = doc.select(args.part)
    _, _, verified = ledger.coverage(doc.version)
    request, records = batch(args, doc, parts, verified)
    seq = ledger.begin(doc.version, request)
    request.pop("part_lines", None)  # Keep extract lengths in the private ledger only.
    returned = {}
    interrupted = True
    try:
        for (part, n), data in records:
            emit(stream, data)
            log.add(returned, part, n)
        interrupted = False
    finally:
        token = ledger.finish(seq, doc.version, returned, interrupted)
    return dict(request, requested=log.labels(request["requested"]),
                returned=log.labels(returned), receipt=token)


def alias_coverage(doc, parts, verified):
    projected, aligned = {}, {}
    for (part, n), refs in sorted(doc.aliases.items()):
        if part not in parts or log.contains(verified, part, n):
            continue
        previous = next((r for r in refs if log.contains(verified, *r)), None)
        if previous:
            log.add(projected, part, n)
            source, i = previous
            # Adjacent citations can share a run only at the same source offset.
            runs = aligned.setdefault((part, source, i - n), {})
            log.add(runs, part, n)
    citations = [
        [log.label(part, a, b), log.label(source, a + offset, b + offset)]
        for (part, source, offset), runs in aligned.items()
        for a, b in runs[part]
    ]
    return projected, citations


def row_coverage(doc, parts, spans):
    rows = {}
    for part in parts:
        if re.fullmatch(TABLE, part):
            offset = doc.row_offset(part)
            first = doc.parts[part].get("first_row", 1)
            last = first + doc.parts[part]["rows"] - 1
            for a, b in spans.get(part, []):
                log.add(rows, part, max(first, a + offset), min(last, b + offset))
    return log.labels(rows)


def page_coverage(doc, spans, empty):
    full, partial = [], []
    for page in range(1, doc.page_count + 1):
        if page in empty:
            continue
        a, b = doc.page_bounds(page)
        count = sum(log.contains(spans, "body", n) for n in range(a, b + 1))
        if count == b - a + 1:
            full.append(page)
        elif count:
            partial.append(page)
    return full, partial


def status(args, doc, ledger):
    """Report direct delivery separately from exact cross-section coverage."""
    parts = doc.select(args.part)
    if not parts:
        return {"missing": [args.part]}
    requested, returned, verified = ledger.coverage(doc.version)
    full = {}
    for part in parts:
        length = sum(1 for _ in doc.lines(part))
        log.add(full, part, 1, length)
    projected, citations = alias_coverage(doc, parts, verified)
    covered = log.union(verified, projected)
    remaining = log.subtract(full, covered)
    result = {"citations": citations, "empty_parts": [p for p in parts if p not in full]}
    for field, spans in (("requested", requested), ("returned", returned),
                         ("verified", verified), ("via_alias", projected),
                         ("covered", covered), ("remaining", remaining)):
        result[field] = log.labels({p: spans[p] for p in parts if p in spans})
    if any(re.fullmatch(TABLE, p) for p in parts):
        result["requested_rows"] = row_coverage(doc, parts, requested)
        result["returned_rows"] = row_coverage(doc, parts, returned)
        result["verified_rows"] = row_coverage(doc, parts, verified)
    if doc.markers and "body" in parts:
        empty = set()
        for page in range(1, doc.page_count + 1):
            a, b = doc.page_bounds(page)
            if not any(line.strip() for line in doc.prose["body"][a:b]):
                empty.add(page)
        result["empty_text_pages"] = sorted(empty)
        result["low_text_pages"] = doc.low_text_pages
        for name, spans in (("requested", requested), ("returned", returned), ("verified", covered)):
            complete, partial = page_coverage(doc, spans, empty)
            result[f"{name}_text_pages"] = complete
            result[f"partial_{name}_text_pages"] = partial
    return result


def parse_args(argv):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--session-dir", required=True, help="Dedicated private 0700 directory")
    cli.add_argument("--reader", required=True, help="Independent reader label")
    cli.add_argument("--context", required=True, help="Fresh label after a context reset")
    cli.add_argument("--cache", help="Existing paper_reader cache root")
    subs = cli.add_subparsers(dest="cmd", required=True)
    for cmd, help_text in (
        ("show", "Read extract lines or a plain text packet"),
        ("find", "Read case-insensitive literal matches only"),
        ("pages", "Read PDF text by page number"),
        ("rows", "Read a sheet or table by original row number"),
        ("status", "Report coverage without returning text"),
    ):
        p = subs.add_parser(cmd, help=help_text)
        p.add_argument("source", help="Cache key or UTF-8 .txt/.md path")
        p.add_argument("--sha256", help="Pin a plain file to its expected digest")
        if cmd == "find":
            p.add_argument("term")
        if cmd == "rows":
            p.add_argument("part", help="sheet-N or table-N")
        elif cmd == "pages":
            p.set_defaults(part="body")
        else:
            p.add_argument("--part", default="all" if cmd in ("find", "status") else "body",
                           help="Named part, prose (article views only), or all")
        if cmd in ("pages", "rows"):
            p.add_argument("first", type=int)
            p.add_argument("last", type=int, nargs="?", help="Inclusive, defaults to first")
        elif cmd != "status":
            p.add_argument("--start", type=int, default=1)
            p.add_argument("--end", type=int)
        if cmd != "status":
            p.add_argument("--limit", type=int, default=30 if cmd == "find" else 80,
                           help="Maximum returned lines")
            p.add_argument("--max-bytes", type=int, default=12000,
                           help="UTF-8 budget for complete JSON data lines, excluding receipt")
            p.add_argument("--reread", action="store_true", help="Include verified lines")
    ack = subs.add_parser("ack", help="Confirm only complete visible returned lines")
    ack.add_argument("token")
    group = ack.add_mutually_exclusive_group(required=True)
    group.add_argument("--received", nargs="+", help="Visible extract spans, e.g. body:2-4")
    group.add_argument("--all-returned", action="store_true", help="All returned lines visible")
    group.add_argument("--none", action="store_true", help="Nothing confirmed")
    subs.add_parser("stats", help="Counts only for this reader and context")
    args = cli.parse_args(argv)
    if args.cmd in ("show", "find", "pages", "rows"):
        start = getattr(args, "start", getattr(args, "first", None))
        end = getattr(args, "end", getattr(args, "last", None))
        if min(start, args.limit, args.max_bytes) < 1 or (end is not None and end < start):
            cli.error("Use positive, inclusive ranges and positive limits")
        if args.cmd == "find" and not args.term:
            cli.error("Supply a nonempty search term")
        if args.cmd == "rows" and not re.fullmatch(TABLE, args.part):
            cli.error("Rows require a numbered sheet or table")
    return args


def main(argv=None, stream=None):
    args = parse_args(argv)
    stream = sys.stdout if stream is None else stream
    doc = None
    if hasattr(args, "source"):
        doc = Document(args.source, args.cache, args.sha256)
    with log.session(args.session_dir, cache_root(args.cache), args.reader,
                     args.context, doc.folder if doc else None) as ledger:
        if args.cmd == "stats":
            result = ledger.stats()
        elif args.cmd == "ack":
            result = ledger.ack(args.token, args.received, args.all_returned)
        elif args.cmd == "status":
            result = status(args, doc, ledger)
        else:
            result = deliver(args, doc, ledger, stream)
        emit(stream, encode(result))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except BrokenPipeError:
        # Avoid a second flush at interpreter shutdown.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise SystemExit(1)
    except (ValueError, OSError, KeyError, sqlite3.Error) as error:
        raise SystemExit(str(error)) from None
