"""Private snapshot of direct read_ranges output and acknowledgements.

One index belongs to one session. In reader_metrics an empty scope combines
readers and an empty version combines documents. reader_parts keeps the
per-version extract coordinates separate, including numbered tables and sheets.
The scope key combines a reader directory and its reader/context digest.
An acknowledgement can confirm zero lines. Repeated lines count deliveries
beyond the first, including overlaps between independent reader contexts.
Only lengths of selected parts contribute to the known denominator.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat


_DIST = "ag_toy_dist_run"
_ROOTS = {"ag_toy": "ag2_output_discovery", _DIST: "ag2_output_discover_dist"}
_DB = "reading-v1.sqlite3"
_LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
_ATTEMPT = re.compile(r"[1-9][0-9]*")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_PART = re.compile(r"body|abstract|discussion|conclusion|resources|captions|members|(?:sheet|table)-[1-9][0-9]*")
_LINES = (
    "returned_lines", "acknowledged_lines", "unique_returned_lines", "unique_acknowledged_lines",
    "repeated_lines", "repeated_ranges", "repeated_acknowledged_lines",
)
_METRICS = (
    "versions", "scopes", "requests", "acknowledgements", "interrupted", "pending",
    "truncated", "omitted_lines", "missing", "missing_ranges", "skipped_verified", "skipped_aliases",
    "parts", "unknown_parts", "known_lines", "known_acknowledged_lines", *_LINES,
)
_SCAN = ("databases", "skipped_directories", "skipped_databases", "invalid_requests")


def _directories(parent, pattern, scan):
    try:
        if stat.S_ISDIR(parent.lstat().st_mode):
            with os.scandir(parent) as entries:
                for child in entries:
                    if pattern.fullmatch(child.name) and child.is_dir(follow_symlinks=False):
                        yield Path(child.path)
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError:
        scan["skipped_directories"] += 1


def _readers(session, root, folder, scan):
    for directory in _directories(folder / "readers", _LABEL, scan):
        yield directory, "main/" + directory.name
    if session == _DIST:
        for job in _directories(root / "experiments", _LABEL, scan):
            for attempt in _directories(job, _ATTEMPT, scan):
                yield attempt / "readers", f"attempt/{job.name}/{attempt.name}"


def _private_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == os.geteuid() and not info.st_mode & 0o077)


def _rows(directory):
    """Mirror the CLI's private directory rules. Never create a receipt DB."""
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("unsafe reader directory")
    path = directory / _DB
    for entry in directory.iterdir():
        if entry == path:
            continue
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue  # A rollback journal may have disappeared.
        if entry.name != _DB + "-journal" or not _private_file(info):
            raise ValueError("unsafe reader file")
    # A WAL database can create sidecars even on a read-only connection.
    if not _private_file(path.lstat()):
        raise ValueError("unsafe database file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not _private_file(os.fstat(stream.fileno())):
            raise ValueError("unsafe database file")
        header = stream.read(20)
        if header[:16] != b"SQLite format 3\x00":
            raise ValueError("incomplete reader database")
        if header[18:] != b"\x01\x01":
            raise ValueError("unsupported reader journal")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as source:
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("PRAGMA query_only=ON")
        # Finish the read transaction before parsing. A busy or corrupt DB
        # contributes no partial counts and can be retried on the next sync.
        return source.execute("""SELECT scope, version, request, token IS NULL,
                                 returned, verified FROM requests""").fetchall()


def _number(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("invalid count")
    return value


def _ranges(data, within=None):
    """Check ordered, disjoint, inclusive spans and any containing receipt."""
    if not isinstance(data, dict):
        raise ValueError("invalid range map")
    for part, spans in data.items():
        if not _PART.fullmatch(part) or not isinstance(spans, list):
            raise ValueError("invalid part")
        outer = within.get(part, []) if within is not None else None
        previous = i = 0
        for first, last in spans:
            if not previous < _number(first) <= _number(last):
                raise ValueError("invalid interval")
            if outer is not None:
                while i < len(outer) and outer[i][1] < first:
                    i += 1
                if i == len(outer) or outer[i][0] > first or last > outer[i][1]:
                    raise ValueError("interval outside receipt")
            previous = last
    return data


def _receipt(namespace, scope, version, raw, no_token, sent, ack):
    if not _DIGEST.fullmatch(scope) or not _DIGEST.fullmatch(version):
        raise ValueError("invalid fingerprint")
    if (no_token and ack is not None) or (not no_token and sent is None):
        raise ValueError("inconsistent receipt")
    scope = sha256(f"{namespace}/{scope}".encode()).hexdigest()
    req = json.loads(raw)
    requested = _ranges(req["requested"])
    returned = _ranges(json.loads(sent), requested) if sent is not None else {}
    confirmed = _ranges(json.loads(ack), returned) if ack is not None else {}
    if not isinstance(req["missing"], list) or type(req["truncated"]) is not bool:
        raise ValueError("invalid request flags")
    lengths = req.get("part_lines", {})
    if not isinstance(lengths, dict):
        raise ValueError("invalid lengths")
    # In older show/find receipts only an open end records the drained length.
    if ("part_lines" not in req and req.get("operation") in ("show", "find")
            and req.get("lines", [])[-1:] == [None]):
        lengths = {p: spans[-1][1] for p, spans in requested.items() if spans}
    for part, length in lengths.items():
        if not _PART.fullmatch(part) or _number(length) < returned.get(part, [[0, 0]])[-1][1]:
            raise ValueError("inconsistent length")
    counts = Counter(
        requests=1, acknowledgements=int(ack is not None), interrupted=int(no_token and sent is not None),
        pending=int(sent is None), truncated=int(req["truncated"]),
        omitted_lines=_number(req["omitted_lines"]), missing=int(bool(req["missing"])),
        missing_ranges=len(req["missing"]), skipped_verified=_number(req["skipped_verified"]),
        skipped_aliases=_number(req["skipped_aliases"]),
    )
    return scope, version, counts, requested.keys() | lengths.keys(), lengths, returned, confirmed


def _intervals(spans):
    """Count line events, distinct positions and contiguous runs sent at least twice."""
    events = Counter()
    total = 0
    for first, last in spans:
        total += last - first + 1
        events[first] += 1
        events[last + 1] -= 1
    previous = active = unique = repeats = 0
    for point, delta in sorted(events.items()):
        if active:
            unique += point - previous
        if active < 2 <= active + delta:
            repeats += 1
        active += delta
        previous = point
    return total, unique, repeats


def _receipts(session, root, folder, scan):
    for directory, namespace in _readers(session, root, folder, scan):
        try:
            rows = _rows(directory)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, sqlite3.Error):
            scan["skipped_databases"] += 1
            continue
        scan["databases"] += 1
        for row in rows:
            try:
                yield _receipt(namespace, *row)
            except (KeyError, TypeError, ValueError, IndexError, RecursionError):
                scan["invalid_requests"] += 1


def _aggregate(session, root, folder):
    scan = Counter()
    totals = defaultdict(Counter)
    overall = totals["", ""]
    spans = defaultdict(lambda: ([], []))
    lengths = defaultdict(set)
    for scope, version, counts, names, sizes, sent, ack in _receipts(session, root, folder, scan):
        if (scope, version) not in totals:
            overall["versions"] += ("", version) not in totals
            overall["scopes"] += (scope, "") not in totals
            totals[scope, ""]["versions"] += 1
            totals["", version]["scopes"] += 1
            totals[scope, version].update(versions=1, scopes=1)
            totals[scope, ""]["scopes"] = totals["", version]["versions"] = 1
        for who in (scope, ""):
            totals[who, version].update(counts)
            totals[who, ""].update(counts)
            for part in names:
                out, confirmed = spans[who, version, part]
                out.extend(sent.get(part, ()))
                confirmed.extend(ack.get(part, ()))
        for part, size in sizes.items():
            lengths[version, part].add(size)

    # A legacy receipt may have no recorded length of its own. Its returned
    # positions still constrain any denominator shared across reader scopes.
    for (version, part), sizes in lengths.items():
        if len(sizes) == 1:
            size = next(iter(sizes))
            if any(last > size for _, last in spans["", version, part][0]):
                sizes.clear()
    parts = []
    for (scope, version, part), (sent, ack) in spans.items():
        returned, unique, repeats = _intervals(sent)
        acknowledged, verified, _ = _intervals(ack)
        sizes = lengths[version, part]
        size = next(iter(sizes)) if len(sizes) == 1 else None
        values = (returned, acknowledged, unique, verified, returned - unique, repeats,
                  acknowledged - verified)
        parts.append((scope, version, part, size, *values))
        for key in ((scope, version), (scope, "")):
            totals[key].update(dict(zip(_LINES, values)))
            totals[key].update(parts=1, unknown_parts=int(size is None), known_lines=size or 0,
                               known_acknowledged_lines=verified if size is not None else 0)
    return scan, totals, parts


def _columns(fields):
    return ", ".join(name + " INTEGER NOT NULL" for name in fields)


def _values(counts, fields):
    return tuple(counts[key] for key in fields)


def sync(db: sqlite3.Connection, *, session, study_root, folder) -> dict[str, int]:
    """Replace one private snapshot without committing the caller's transaction."""
    root, folder = Path(study_root).absolute(), Path(folder).absolute()
    if (session not in _ROOTS or any(name in (root.parts + folder.parts)
                                     for key, name in _ROOTS.items() if key != session)
            or (folder.name in _ROOTS and folder.name != session)):
        raise ValueError("mismatched reader session")
    for path in (root, folder):
        if ".." in path.parts or any(p.is_symlink() for p in (*reversed(path.parents), path)):
            raise ValueError("unsafe reader root")
    db.execute("SAVEPOINT reader_sync")
    try:
        db.execute(f"CREATE TABLE IF NOT EXISTS reader_scan(session TEXT PRIMARY KEY, {_columns(_SCAN)})")
        if db.execute("SELECT 1 FROM reader_scan WHERE session<>?", (session,)).fetchone():
            raise ValueError("wrong reader index")
        scan, totals, parts = _aggregate(session, root, folder)
        db.execute(f"""CREATE TABLE IF NOT EXISTS reader_metrics(
            scope TEXT, version TEXT, {_columns(_METRICS)}, PRIMARY KEY(scope, version)) WITHOUT ROWID""")
        db.execute(f"""CREATE TABLE IF NOT EXISTS reader_parts(
            scope TEXT, version TEXT, part TEXT, total_lines INTEGER, {_columns(_LINES)},
            PRIMARY KEY(scope, version, part)) WITHOUT ROWID""")
        db.execute("DELETE FROM reader_metrics")
        db.execute("DELETE FROM reader_parts")
        db.execute("INSERT OR REPLACE INTO reader_scan VALUES(?,?,?,?,?)", (session, *_values(scan, _SCAN)))
        db.executemany("INSERT INTO reader_metrics VALUES(" + ",".join("?" * (2 + len(_METRICS))) + ")",
                       ((*key, *_values(counts, _METRICS)) for key, counts in totals.items()))
        db.executemany("INSERT INTO reader_parts VALUES(" + ",".join("?" * (4 + len(_LINES))) + ")", parts)
        db.execute("RELEASE reader_sync")
    except BaseException:
        db.execute("ROLLBACK TO reader_sync")
        db.execute("RELEASE reader_sync")
        raise
    return {**{k: scan[k] for k in _SCAN}, **{k: totals["", ""][k] for k in _METRICS}}


def report(db: sqlite3.Connection) -> list[str]:
    """Render only fixed labels and aggregate counts from the last snapshot."""
    lines = ["## 문헌 출력과 수신 확인", ""]
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='reader_scan'").fetchone():
        return [*lines, "아직 수신 기록을 집계하지 않았다."]
    skipped_dirs, skipped_dbs, invalid = db.execute(
        "SELECT skipped_directories, skipped_databases, invalid_requests FROM reader_scan").fetchone()
    row = db.execute(f"SELECT {','.join(_METRICS)} FROM reader_metrics WHERE scope='' AND version=''").fetchone()
    m = dict(zip(_METRICS, row))
    within = db.execute("""SELECT coalesce(sum(repeated_lines),0) FROM reader_metrics
                           WHERE scope<>'' AND version=''""").fetchone()[0]
    across = m["repeated_lines"] - within
    unconfirmed = m["unique_returned_lines"] - m["unique_acknowledged_lines"]
    lines += [
        f"집계 시점의 누적 잠정치다. 문서 버전 {m['versions']:,}개, 독자·컨텍스트 {m['scopes']:,}개, "
        f"요청 {m['requests']:,}건이다.",
        "",
        f"- 총 {m['returned_lines']:,}행을 출력했다. 중복을 빼면 출력 {m['unique_returned_lines']:,}행, "
        f"수신 확인 {m['unique_acknowledged_lines']:,}행, 미확인 {unconfirmed:,}행이다.",
        f"- {m['repeated_ranges']:,}구간에서 {m['repeated_lines']:,}행이 반복 출력됐다. "
        f"같은 독자·컨텍스트의 추가 출력은 {within:,}행, "
        f"서로 다른 독자·컨텍스트 간 중복은 {across:,}행이다.",
        f"- 출력 제한 {m['truncated']:,}건으로 {m['omitted_lines']:,}행을 생략했다. "
        f"요청 {m['missing']:,}건에서 구간·파트 {m['missing_ranges']:,}개가 누락됐다. "
        f"출력 중단 {m['interrupted']:,}건, 완료 기록 없음 {m['pending']:,}건이다.",
    ]
    if skipped_dirs or skipped_dbs or invalid:
        lines.append(f"- 읽을 수 없는 폴더 {skipped_dirs:,}개와 DB {skipped_dbs:,}개, "
                     f"잘못된 요청 기록 {invalid:,}건을 제외했다.")
    if m["parts"]:
        lines += [
            "", "| 추출 파트 | 고유 출력 행 | 고유 확인 행 | 길이를 아는 파트의 확인 행 / 전체 행 | 길이 미상 파트 |",
            "|---|---|---|---|---|",
        ]
        sections = db.execute("""SELECT
            CASE WHEN part LIKE 'sheet-%' THEN 'sheet' WHEN part LIKE 'table-%' THEN 'table'
                 WHEN part IN ('abstract','discussion','body','captions') THEN part ELSE 'other' END,
            SUM(unique_returned_lines), SUM(unique_acknowledged_lines),
            SUM(CASE WHEN total_lines IS NOT NULL THEN unique_acknowledged_lines END),
            SUM(total_lines), SUM(total_lines IS NULL)
            FROM reader_parts WHERE scope='' GROUP BY 1""")
        by_section = {r[0]: r[1:] for r in sections}
        for key, label in (("abstract", "초록"), ("discussion", "논의"), ("body", "본문·텍스트"),
                           ("captions", "그림 설명"), ("table", "표"), ("sheet", "시트"), ("other", "기타")):
            if key in by_section:
                sent, confirmed, known, total, unknown = by_section[key]
                fraction = "미상" if total is None else ("빈 파트" if not total else f"{known:,} / {total:,}")
                lines.append(f"| {label} | {sent:,} | {confirmed:,} | {fraction} | {unknown:,} |")
    lines += [
        "",
        "문서 버전과 파트별로 직접 출력한 행만 센다. 같은 내용도 파트가 다르면 따로 센다. "
        "표·시트의 부록 여부는 알 수 없다. 수신 확인은 원문 확보나 완독, 이해, 그림 열람을 보장하지 않는다.",
    ]
    return lines
