"""Offline activity counts for one private AG2 ledger.

Call validate_activities(doc) before inserting a decision. Call record(db, doc,
existing=...) in the same transaction to bind its optional activities to the
receipt. A replay must declare the same set. Old receipts remain valid.
The first five activities require explicit declarations. Comparison, training
and independent validation use their existing decision flags. A download
declaration means that the receipt confirms delivery.

Run sync after the topic and usage indexes. The activity_decisions view exposes
hash-matched decisions with session and original_id. The activity_topics table
maps every indexed topic to its original. Neither changes the source tables.
Reports use decision time. A step may have happened earlier.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import stat


_DIST = "ag_toy_dist_run"
_ROOTS = {"ag_toy": "ag2_output_discovery", _DIST: "ag2_output_discover_dist"}
_INPUTS = {"observational": "실측", "prediction": "예측", "literature": "문헌",
           "synthetic": "합성", "mixed": "혼합", "unknown": "미상"}
ACTIVITIES = {
    "literature_review": "문헌 검토",
    "db_search": "DB 검색",
    "download": "다운로드 수신 확인",
    "observation_analysis": "실측 자료 분석",
    "ag2_prediction_analysis": "AG2 예측 분석",
    "comparison": "AG2 비교",
    "model_training": "모델 학습",
    "external_validation": "독립 외부 검증",
}
_FLAGS = {"comparison": "ag2_comparison", "model_training": "trained",
          "external_validation": "independent"}
_DECLARATIONS = """CREATE TABLE IF NOT EXISTS decision_activities(
    decision_id TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, activity TEXT NOT NULL,
    PRIMARY KEY(decision_id,activity)
) WITHOUT ROWID"""


def validate_activities(doc) -> tuple[str, ...]:
    """Validate optional performed steps alongside the existing decision fields."""
    items = doc.get("activities", [])
    if (not isinstance(items, list)
            or any(not isinstance(item, str) or item not in ACTIVITIES for item in items)
            or len(set(items)) != len(items)):
        raise ValueError("expected distinct known decision activities")
    for item, flag in _FLAGS.items():
        if item in items and doc.get(flag) is not True:
            raise ValueError(f"{item} requires {flag}")
    if "observation_analysis" in items and (
            doc["data_type"] not in {"observational", "mixed"} or not doc["source_count"]):
        raise ValueError("observation analysis requires measured inputs")
    return tuple(sorted(items))


def record(db, doc, *, existing: bool):
    """Store only the enumerated labels and their binding to the decision."""
    items = validate_activities(doc)
    db.execute(_DECLARATIONS)
    rows = [(doc["id"], doc["sha256"], item) for item in items]
    if existing:
        saved = db.execute("""SELECT decision_id,evidence_sha256,activity
            FROM decision_activities WHERE decision_id=? ORDER BY activity""", (doc["id"],))
        if [tuple(row) for row in saved] != rows:
            raise ValueError("reused decision ID with different activities")
        return
    db.executemany("INSERT INTO decision_activities VALUES(?,?,?)", rows)


def _group_sources(jobs):
    try:
        import usage_ledger
    except ModuleNotFoundError as exc:
        if exc.name != "usage_ledger":
            raise
        usage_ledger = None
    group_sources = getattr(usage_ledger, "group_sources", None)
    if group_sources is not None:
        return group_sources(jobs)
    if jobs.execute("""SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='task_groups'""").fetchone():
        return dict(jobs.execute("SELECT task,source FROM task_groups"))
    return {}


def _groups(path):
    # Use the same read-only queue snapshot for current groups and legacy checks.
    for suffix in ("", "-wal", "-shm", "-journal"):
        file = Path(str(path) + suffix)
        if file.is_symlink() or ((not suffix or file.exists()) and (
                file.resolve() != file or not file.is_file() or file.stat().st_nlink != 1)):
            raise ValueError("unsafe jobs database")
    # Even mode=ro can create WAL sidecars on a closed database. Only use
    # immutable mode for a checkpointed WAL file and discard a racing snapshot.
    uri = path.as_uri() + "?mode=ro"
    wal = Path(str(path) + "-wal")
    before = None
    with path.open("rb") as stream:
        if stream.read(20)[18:] == b"\x02\x02":
            if wal.exists() != Path(str(path) + "-shm").exists():
                raise ValueError("incomplete jobs WAL")
            if not wal.exists():
                before = os.fstat(stream.fileno())
                uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as jobs:
        jobs.execute("PRAGMA query_only=ON")
        jobs.execute("PRAGMA trusted_schema=OFF")
        jobs.execute("BEGIN")
        groups = _group_sources(jobs)
    if before is not None:
        after = path.stat()
        if wal.exists() or not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError("jobs changed during snapshot")
    return groups


def _matches(root, locator, digest):
    """Hash only an in-study regular file. Pin each directory during traversal."""
    if not isinstance(locator, str) or not isinstance(digest, str):
        return False
    relative = Path(locator)
    if (relative.is_absolute() or ".." in relative.parts
            or relative.suffix not in {".md", ".json", ".csv", ".tsv"}):
        return False
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        directory = os.open(root, flags | os.O_DIRECTORY)
        try:
            for component in relative.parts[:-1]:
                child = os.open(component, flags | os.O_DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(relative.name, flags | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0
                    and hashlib.file_digest(stream, "sha256").hexdigest() == digest)
    except (OSError, ValueError):
        return False


def original_topics(db, session) -> dict[str, str]:
    """Return topic ID to original ID, including standalone topics."""
    return dict(db.execute("SELECT topic_id,original_id FROM activity_topics WHERE session=?",
                           (session,)))


def sync(db, *, session, study_root, folder, jobs_path=None) -> dict[str, int]:
    """Refresh original IDs and recheck decision files in the caller's transaction.

    The ledger folder needs no scanning. Only decisions supply file locators.
    """
    root = Path(study_root).absolute()
    if (session not in _ROOTS or root.resolve() != root or not root.is_dir()
            or (root.name in _ROOTS.values() and root.name != _ROOTS[session])):
        raise ValueError("unsafe or mismatched study root")
    groups = {}
    if session == _DIST:
        path = Path(jobs_path).absolute() if jobs_path is not None else root / "database/jobs.sqlite3"
        groups = _groups(path)

    db.execute("SAVEPOINT activity_sync")
    try:
        db.execute(_DECLARATIONS)
        db.execute("""CREATE TABLE IF NOT EXISTS activity_topics(
            session TEXT NOT NULL, topic_id TEXT NOT NULL, original_id TEXT NOT NULL,
            PRIMARY KEY(session,topic_id)) WITHOUT ROWID""")
        db.execute("""CREATE TABLE IF NOT EXISTS activity_receipts(
            decision_id TEXT PRIMARY KEY, topic_id TEXT NOT NULL, evidence_sha256 TEXT NOT NULL
        ) WITHOUT ROWID""")
        if db.execute("SELECT 1 FROM activity_topics WHERE session<>? LIMIT 1", (session,)).fetchone():
            raise ValueError("wrong activity ledger")
        topics = {key: groups.get(key, key) for key, in db.execute(
            "SELECT topic_id FROM research_topics WHERE session=?", (session,))}
        if any(topics.get(source) != source for source in topics.values()):
            raise ValueError("missing or ambiguous original topic")
        db.execute("DELETE FROM activity_topics WHERE session=?", (session,))
        db.executemany("INSERT INTO activity_topics VALUES(?,?,?)",
                       ((session, key, source) for key, source in topics.items()))
        # Never silently drop an earlier decision after an evidence file
        # changes. Preserve the receipt and report its current status.
        db.execute("""CREATE TABLE IF NOT EXISTS activity_unconfirmed(
            decision_id TEXT PRIMARY KEY, reason TEXT NOT NULL
        ) WITHOUT ROWID""")
        db.execute("DELETE FROM activity_unconfirmed")
        db.execute("DELETE FROM activity_receipts")
        matched = []
        excluded = 0
        for key, topic, locator, digest in db.execute(
                "SELECT id,topic,locator,evidence_sha256 FROM decisions"):
            if topic in topics and _matches(root, locator, digest):
                matched.append((key, topic, digest))
            else:
                reason = "evidence" if topic in topics else "topic"
                db.execute("INSERT INTO activity_unconfirmed VALUES(?,?)", (key, reason))
                excluded += 1
        db.executemany("INSERT INTO activity_receipts VALUES(?,?,?)", matched)
        db.execute("""CREATE VIEW IF NOT EXISTS activity_decisions AS
            SELECT d.*,t.session,t.original_id FROM decisions d
            JOIN activity_receipts r ON r.decision_id=d.id AND r.topic_id=d.topic
                AND r.evidence_sha256=d.evidence_sha256
            JOIN activity_topics t ON t.topic_id=d.topic""")
        db.execute("RELEASE activity_sync")
    except BaseException:
        db.execute("ROLLBACK TO activity_sync")
        db.execute("RELEASE activity_sync")
        raise
    return dict(topics=len(topics), originals=len(set(topics.values())),
                matched=len(matched), excluded=excluded)


def report(db, since, end) -> list[str]:
    """Count distinct original topics in the half-open Unix second interval."""
    inputs = {topic: kind if kind in _INPUTS else "unknown" for topic, kind in db.execute(
        """SELECT t.topic_id,t.data_type FROM research_topics t
           JOIN activity_topics a USING(session,topic_id) WHERE a.original_id=a.topic_id""")}
    used = {topic for topic, in db.execute("""SELECT DISTINCT a.original_id FROM usage_events e
        JOIN activity_topics a ON a.session=e.session AND a.topic_id=e.topic
        WHERE e.ts_ms>=? AND e.ts_ms<? AND e.topic<>'unknown'""", (since * 1000, end * 1000))}
    total, = db.execute("SELECT count(*) FROM decisions WHERE decided>=? AND decided<?",
                        (since, end)).fetchone()
    missing = dict(db.execute("""SELECT u.reason, count(*) FROM activity_unconfirmed u
        JOIN decisions d ON u.decision_id=d.id WHERE d.decided>=? AND d.decided<?
        GROUP BY u.reason""", (since,end)))
    receipts = db.execute("""SELECT d.original_id,d.validation,d.evidence,d.sources,d.human,
            d.comparison,d.fitted,d.independent,group_concat(a.activity)
        FROM activity_decisions d LEFT JOIN decision_activities a
          ON a.decision_id=d.id AND a.evidence_sha256=d.evidence_sha256
        WHERE d.decided>=? AND d.decided<? GROUP BY d.id""", (since, end))

    decided, checked, human_comparisons = set(), set(), set()
    performed = {step: set() for step in ACTIVITIES}
    verified = {step: set() for step in ACTIVITIES}
    matched = 0
    for topic, validation, evidence, sources, human, comparison, fitted, independent, labels in receipts:
        matched += 1
        decided.add(topic)
        measured = evidence in {"observational", "mixed"} and sources > 0
        # Never infer either input analysis from a comparison, an input category
        # or a human flag. The three existing outcome flags remain authoritative.
        steps = set(labels.split(",")) if labels else set()
        steps.difference_update(_FLAGS)
        if comparison:
            steps.add("comparison")
        if fitted and measured:
            steps.add("model_training")
        if independent and measured and validation == "verified":
            steps.add("external_validation")
        if validation == "verified":
            checked.add(topic)
            if human and comparison and measured:
                human_comparisons.add(topic)
        for step in steps:
            performed[step].add(topic)
            if validation == "verified":
                verified[step].add(topic)

    def row(label, topics, verified_topics):
        counts = Counter(inputs.get(t, "unknown") for t in topics)
        values = [counts[key] for key in _INPUTS] + [len(topics), len(verified_topics)]
        return "| " + label + " | " + " | ".join(f"{n:,}" for n in values) + " |"

    return [
        "## 최초 입력별 연구 단계", "",
        f"근거 파일이 일치한 판단 {matched:,}건, 주제나 근거를 확인할 수 없어 제외한 판단 {total-matched:,}건. "
        f"근거 변경·유실 {missing.get('evidence',0):,}건, 주제 미연결 {missing.get('topic',0):,}건. "
        f"사용량을 연결한 주제 {len(used):,}개와 판단만 기록한 주제 {len(decided-used):,}개를 집계했다.",
        "",
        "| 수행 단계 | " + " | ".join(_INPUTS.values()) + " | 합계 | 검산 완료 |",
        "|---|" + "---:|" * (len(_INPUTS) + 2),
        row("원본 주제", used | decided, checked),
        *(row(label, performed[key], verified[key]) for key, label in ACTIVITIES.items()),
        "",
        f"검산을 마친 사람 실측 AG2 비교 주제는 {len(human_comparisons):,}개다. "
        "각 행은 원본 주제별로 한 번씩 세며 검산 완료는 합계에 포함된다.",
        "자료 유형은 등록된 최초 입력이다. 수행 단계는 판단 시점에 명시한 항목만 센다. "
        "0은 해당 근거가 없다는 뜻이다.",
    ]
