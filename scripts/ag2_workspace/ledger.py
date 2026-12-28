"""Private per-session catalog and 12-hour reports. No model/network client or dispatcher."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import activity_ledger
import reader_metrics
import research_ledger
import usage_ledger

A, D = "ag_toy", "ag_toy_dist_run"
KST = timezone(timedelta(hours=9))
WORK = Path.home() / "95_genome_research"
PERIOD = 12 * 3600
TYPES = {"observational", "prediction", "literature", "synthetic", "mixed", "unknown"}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
# No local paths, prompt strings or account names in the report.
_DECISIONS = """CREATE TABLE IF NOT EXISTS decisions (
 id TEXT PRIMARY KEY, topic TEXT NOT NULL, decided INTEGER NOT NULL,
 evidence TEXT NOT NULL, result TEXT NOT NULL, validation TEXT NOT NULL,
 comparison INTEGER NOT NULL, human INTEGER NOT NULL, independent INTEGER NOT NULL,
 sources INTEGER NOT NULL, fitted INTEGER NOT NULL, late_error INTEGER NOT NULL,
 locator TEXT NOT NULL, evidence_sha256 TEXT NOT NULL
)"""
_FIELDS = {"id", "topic", "at", "data_type", "result", "validation", "ag2_comparison",
           "human", "independent", "source_count", "trained", "late_error", "locator", "sha256"}


def layout(work, session):
    if session not in (A, D):
        raise ValueError("unknown project")
    base = work / "research" / ("ag2_output_discovery" if session == A else "ag2_output_discover_dist")
    folder = work / ".codex/ag2-ledger" / A if session == A else base / "checkpoints/ag2-ledger"
    if work.resolve() != work or base.resolve() != base or folder.resolve() != folder or not base.is_dir():
        raise ValueError("unsafe workspace")
    return base, folder


def private(folder):
    if folder.resolve() != folder:
        raise ValueError("unexpected link")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("expected a private, owner-only directory")
    return folder


def atomic(path, text):
    with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def connect(path, *, readonly=False):
    if path.resolve() != path or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError("unsafe database path")
    mode = "ro" if readonly else "rwc"
    return sqlite3.connect(path.as_uri() + "?mode=" + mode, timeout=30, uri=True)


def resolve_parent(home, session, previous):
    """Bind only an unambiguous active goal with this project's exact name prefix."""
    with closing(connect(home / ".codex/goals_1.sqlite", readonly=True)) as goals:
        hits = goals.execute("SELECT thread_id FROM thread_goals WHERE status='active' "
                             "AND substr(objective,1,?)=?", (len(session)+1, session+" ")).fetchall()
    if len(hits) == 1:
        return hits[0][0]
    if not hits and previous:
        return previous
    raise ValueError("expected one active goal for this session")


def record(db, base, doc):
    """Evidence receipt. Only explicit decisions count, never task or file counts."""
    if (not isinstance(doc, dict) or doc.keys() - {"activities"} != _FIELDS
            or any(not isinstance(doc[k], str) for k in ("id","topic","at","locator","sha256"))
            or any(not ID.fullmatch(doc[k]) for k in ("id", "topic"))
            or doc["data_type"] not in TYPES
            or doc["result"] not in {"advance", "negative", "hold", "stop"}
            or doc["validation"] not in {"local", "verified"}
            or any(type(doc[k]) is not bool for k in ("ag2_comparison", "human", "independent", "trained", "late_error"))
            or type(doc["source_count"]) is not int or not 0 <= doc["source_count"] < 1000000):
        raise ValueError("invalid decision metadata")
    activity_ledger.validate_activities(doc)
    stamp = datetime.fromisoformat(doc["at"])
    if stamp.utcoffset() != timedelta(hours=9) or stamp > datetime.now(KST):
        raise ValueError("expected a past or present decision in KST")
    path = base / doc["locator"]
    if (not path.is_relative_to(base) or path.resolve() != path or not path.is_file()
            or Path(doc["locator"]).is_absolute() or path.suffix not in {".md", ".json", ".tsv", ".csv"}
            or hashlib.sha256(path.read_bytes()).hexdigest() != doc["sha256"]):
        raise ValueError("missing or changed decision evidence")
    if doc["result"] in {"advance", "negative", "stop"} and doc["validation"] != "verified":
        raise ValueError("verify a consequential decision before recording it")
    if doc["independent"] and (doc["validation"] != "verified" or doc["source_count"] < 1
                               or doc["data_type"] not in {"observational", "mixed"}):
        raise ValueError("independence requires verified measurement provenance")
    if doc["trained"] and (doc["data_type"] not in {"observational", "mixed"} or not doc["source_count"]):
        raise ValueError("training needs observed inputs")
    row = (doc["id"], doc["topic"], int(stamp.timestamp()), doc["data_type"], doc["result"],
           doc["validation"], doc["ag2_comparison"], doc["human"], doc["independent"],
           doc["source_count"], doc["trained"], doc["late_error"], doc["locator"], doc["sha256"])
    db.execute(_DECISIONS)
    if not db.execute("SELECT 1 FROM research_topics WHERE topic_id=?", (doc["topic"],)).fetchone():
        raise ValueError("unknown topic, refresh index first")
    existing = db.execute("SELECT * FROM decisions WHERE id=?", (row[0],)).fetchone()
    if db.execute("SELECT 1 FROM decisions WHERE topic=? AND evidence_sha256=? AND id<>?",
                  (doc["topic"], doc["sha256"], doc["id"])).fetchone():
        raise ValueError("same decision evidence already recorded for this topic")
    if existing is not None and tuple(existing) != row:
        raise ValueError("reused decision ID")
    activity_ledger.record(db, doc, existing=existing is not None)
    db.execute("INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)


def report(db, session, end, snapshots, usage):
    since = end - PERIOD
    period = (session, since*1000, end*1000)
    def stamp(t):
        return datetime.fromtimestamp(t, KST).strftime("%Y-%m-%d %H:%M")
    def counts(sql, params):
        return db.execute(sql, params).fetchall()
    data = counts("""SELECT e.kind, e.role, e.model, e.effort, count(*),
        sum(input_tokens), sum(read_tokens), sum(write_tokens), sum(output_tokens),
        sum(cost_tokens) FROM usage_events e WHERE e.session=? AND ts_ms>=? AND ts_ms<?
        GROUP BY 1,2,3,4 ORDER BY 10 DESC,1,2,3,4""", period)
    proxy = counts("""SELECT count(*), sum(failed), sum(retries), sum(1-metered),
        sum(CASE WHEN failed THEN cost_tokens ELSE 0 END), sum(cost_tokens)
        FROM usage_proxy WHERE session=? AND ts_ms>=? AND ts_ms<?""", period)[0]
    # A failed call may have no token usage record. Only sum measured events.
    if session == D:
        attempts = usage_ledger.dist_interval(db, period)
    else:
        attempts = counts(f"""SELECT count(DISTINCT CASE WHEN attempt>1 THEN thread END),
            count(DISTINCT CASE WHEN outcome IN ({usage_ledger.V7_FAILED_OUTCOMES_SQL}) THEN thread END),
            sum(CASE WHEN outcome IN ({usage_ledger.V7_FAILED_OUTCOMES_SQL}) THEN cost_tokens ELSE 0 END)
            FROM usage_events WHERE session=? AND ts_ms>=? AND ts_ms<?""", period)[0]
    total = sum(t[-1] for t in data)
    untyped = sum(t[-1] for t in data if t[1] == "unknown")
    verified = sum(t[-1] for t in data if t[1] == "verification")
    decisions = counts("""SELECT count(*),sum(validation='verified'),
        count(DISTINCT CASE WHEN validation='verified' AND human AND comparison AND sources>0 AND evidence IN ('observational','mixed') THEN original_id END),
        sum(independent),sum(fitted),sum(sources>1),sum(late_error),sum(result IN ('negative','stop','hold'))
        FROM activity_decisions WHERE decided>=? AND decided<?""", (since,end))[0]
    outcomes = [n or 0 for n in decisions]
    sources = counts("""SELECT count(*),sum(lower(availability) IN ('available','true')),sum(lower(availability)='public'),
        sum(dataset_id IN (SELECT dataset_id FROM research_dataset_links WHERE relation='evidence')),
        sum(overlap='unknown') FROM research_datasets WHERE session=?""", (session,))[0]
    nsrc, available, published, used, missing = [n or 0 for n in sources]
    materials = counts("""SELECT coalesce(t.data_type,'unknown'),coalesce(t.track,'unknown'),
        count(DISTINCT e.thread), sum(e.cost_tokens) FROM usage_events e
        LEFT JOIN research_topics t ON e.session=t.session AND t.topic_id=e.topic
        WHERE e.session=? AND ts_ms>=? AND ts_ms<? GROUP BY 1,2 ORDER BY 4 DESC,1,2""", period)
    costs = counts("""SELECT topic,sum(cost_tokens) FROM usage_events WHERE session=? AND ts_ms>=? AND ts_ms<?
        AND topic<>'unknown' GROUP BY 1 ORDER BY 2 DESC,1 LIMIT 10""", period)
    def metric(x):
        return f"{x:,}" if x is not None else "미상"
    def table(rows):
        return ["| "+" | ".join(metric(v) if isinstance(v, int) else str(v) for v in row)+" |" for row in rows]
    if session == D:
        def breakdown(name):
            return f"{attempts[name + '_attempts']:,}개({metric(attempts[name + '_cost_tokens'])}토큰)"
        attempt_lines = [
            f"역할 미상 {untyped:,}토큰. 사용량이 남은 대기열 재시도 {attempts['retries']}개, "
            f"실패한 시도 {attempts['failed_attempts']}개, 실패한 시도에 기록된 비교 토큰 "
            f"{metric(attempts['failed_cost_tokens'])}. 메인 사용량은 첫 표에 포함된다.",
            f"자료 요청 대기 {breakdown('data_request')}. 대기 중 사용량도 전체에 포함한다. "
            "대기는 실패에서, 대기 직후 재개는 재시도에서 제외한다.",
            f"실패 중 과거 차단 {breakdown('blocked')}, 접근 제한 {breakdown('access')}, "
            f"안전 제한 {breakdown('safety')}, 미분류 오류 {breakdown('unclassified')}.",
        ]
    else:
        attempt_lines = [
            f"역할 미상 {untyped:,}토큰. 사용량이 남은 대기열 재시도 {attempts[0]}개, 실패·차단된 시도 {attempts[1]}개, "
            f"실패·차단된 시도에 기록된 비교 토큰 {metric(attempts[2])}. 메인 사용량은 첫 표에 포함된다.",
        ]
    new_sources = counts("""SELECT count(*) FROM ledger_changes
        WHERE change='dataset' AND at>=? AND at<?""", (since,end))[0][0]
    new_topics = counts("""SELECT count(*) FROM (
        SELECT t.original_id, min(l.at) AS first_seen FROM activity_topics t
        JOIN ledger_changes l ON l.change='topic' AND l.entity=t.topic_id
        GROUP BY t.original_id HAVING first_seen>=? AND first_seen<?)
        """, (since,end))[0][0]
    period_decisions = counts("""SELECT id,original_id,decided,evidence_sha256,validation,result
        FROM activity_decisions WHERE decided>=? AND decided<? ORDER BY id""", (since,end))
    activities = activity_ledger.report(db, since, end)
    question_counts = counts("""SELECT count(DISTINCT CASE WHEN t.question <> 'unknown'
            THEN t.question END),count(DISTINCT a.original_id),count(DISTINCT e.thread),
            count(DISTINCT CASE WHEN t.question='unknown' OR a.original_id IS NULL THEN e.thread END)
        FROM usage_events e LEFT JOIN activity_topics a ON a.session=e.session AND a.topic_id=e.topic
        LEFT JOIN research_topics t ON t.session=a.session AND t.topic_id=a.original_id
        WHERE e.kind='child' AND e.session=? AND e.ts_ms>=? AND e.ts_ms<?""", period)[0]
    # Only interval facts contribute. New inventory, reading progress and
    # sync diagnostics must not generate revisions of unrelated old reports.
    signature = hashlib.sha256(json.dumps(
        [data, proxy, attempts, outcomes, period_decisions, new_sources, new_topics, materials, costs, activities, question_counts],
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    originals = snapshots["originals"]
    excluded = snapshots["receipt_exclusions"]
    lines = [
        f"# {session} 연구 및 자원 통계", "",
        f"{stamp(since)} 이상 {stamp(end)} 미만 KST. 원장 보유 수는 집계 시점의 누적값이다.", "",
        "## 자료와 판단", "",
        f"- 원본 주제·과제 {originals:,}개, 병렬 구성원을 포함한 개별 기록 {snapshots['topics']:,}건. "
        f"미확인 근거로 판단 통계에서 제외한 기록은 누적 {excluded:,}건이다.",
        f"- 자료 식별자 {nsrc:,}개, 접근 가능 표시 {available:,}개, 공개 등록 표시 {published:,}개, "
        f"정식 후보 증거 연결 {used:,}개, 중복 관계 미상 {missing:,}개. 등록과 분석을 구분한다.",
        f"- 이 구간에 처음 색인한 자료 {new_sources:,}개, 원본 주제·과제 {new_topics:,}개. 첫 소급 수집은 제외한다.",
        f"- 명시적으로 기록한 판단 {outcomes[0]}건, 검산 완료 {outcomes[1]}건, 사람 실측 기반 AG2 비교 주제 {outcomes[2]}개, "
        f"독립 검증 확인 {outcomes[3]}건, 학습 실행 {outcomes[4]}건, 복수 출처 {outcomes[5]}건, "
        f"늦게 발견한 오류 {outcomes[6]}건, 음성·보류·중단 {outcomes[7]}건.",
        "- 판단 기록이 없는 기간에는 실제 성과 수를 추정하지 않는다. 미확인 자료는 독립 재현으로 세지 않는다.",
        f"- 사용량 기록에서 확인한 질문 문구 {question_counts[0]:,}개, 원본 과제 {question_counts[1]:,}개, "
        f"하위 실행 {question_counts[2]:,}개, 질문 미상 실행 {question_counts[3]:,}개. "
        "일치하는 질문 문구만 합산한다. 실행은 스레드 단위이며 각 실행에서 여러 응답이 나올 수 있다.",
        "", *activities, "", "## 모델 사용량", "",
        f"호출별 입력에서 캐시 읽기를 빼고 출력을 합하면 {total:,}토큰이다. 검산 {verified:,}토큰. "
        + (f"검산 토큰 비중 {verified / total:.1%}." if total else "사용량 미확인."),
        "", "| 구분 | 역할 | 모델 | 강도 | 응답 | 입력 | 캐시 읽기 | 쓰기 | 출력 | 비교 토큰 |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|", *table(data), "",
        f"프록시에는 총 {metric(proxy[0])}건, 오류 {metric(proxy[1])}건, 추가 전송 {metric(proxy[2])}회, "
        f"미계측 {metric(proxy[3])}건이 있다. 실패 응답에 기록된 비교 토큰은 {metric(proxy[4])}, 전체는 {metric(proxy[5])}이다.",
        *attempt_lines,
        "대기열 연결이 없는 세션에서 재시도·실패 횟수는 미상이다. 검산 분류는 배정 또는 명시적 문구를 기준으로 한다.",
        "프록시와 세션은 같은 사용량을 서로 다른 시점에 기록한다. 두 합계를 더하지 않는다. 비용은 모델별 단가에 따라 달라진다.",
        "", "## 최초 배정에 명시된 자료 유형과 기여 유형", "",
        "| 자료 | 기여 | 실행 스레드 | 비교 토큰 |", "|---|---|---:|---:|", *table(materials),
        "", "메인과 출처가 불확실한 작업은 미상으로 남긴다. 업무 지시 또는 명시된 자료 분류에 따른 참고 통계다.",
        "", "| 병렬 구성원을 합친 원본 주제·과제 상위 10건 | 비교 토큰 |", "|---|---:|", *table(costs), "",
        *reader_metrics.report(db), "", "## 기록 범위", "",
        f"이번 수집에서 원본 로그 누락 {usage['missing_rollout']}개, 프록시 누락 {usage['missing_proxy']}개, "
        f"파싱 불가 {usage['invalid_rollout'] + usage['invalid_proxy']}건, 큰 행 건너뜀 {usage['oversized']}건.",
        "메인은 별도 해석에 다섯 유형의 진전·미룬 근거, 선행 연구와 차이, 새 DB의 실사용, AG2 대조와 "
        "모델 학습 결과, CS 학회 방법, 독립성과 중복, 검산 상태, 비용과 다음에 판단이 바뀔 조건을 남긴다.",
    ]
    lines.extend(["", f"<!-- interval-sha256 {signature} -->"])
    return "\n".join(lines)+"\n"


def index(db, session, base, folder, parent, home, now):
    jobs = base / "database/jobs.sqlite3" if session == D else None
    if jobs and (not jobs.is_file() or jobs.resolve() != jobs):
        raise ValueError("missing or linked queue")
    stats = usage_ledger.sync(db, session=session, thread=parent, state_path=home/".codex/state_5.sqlite",
                              usage_path=home/".opencodex/usage.jsonl", jobs_path=jobs)
    db.execute(_DECISIONS)
    db.execute("""CREATE VIEW IF NOT EXISTS usage_original_model AS
        SELECT session, topic AS original_id, model, effort,
               count(DISTINCT thread) AS runs, count(*) AS responses,
               sum(cost_tokens) AS cost_tokens
        FROM usage_events WHERE topic <> 'unknown'
        GROUP BY session,topic,model,effort""")
    db.execute("""CREATE TABLE IF NOT EXISTS ledger_changes(
        change TEXT, entity TEXT, at INTEGER, PRIMARY KEY(change,entity)) WITHOUT ROWID""")
    db.execute("CREATE TABLE IF NOT EXISTS ledger_meta(key TEXT PRIMARY KEY,value TEXT)")
    previous = db.execute("SELECT value FROM ledger_meta WHERE key='session'").fetchone()
    if previous and previous[0] != session:
        raise ValueError("wrong ledger")
    snapshot = research_ledger.sync(db, session=session, study_root=base, jobs_path=jobs,
                                    metadata_path=folder/"research_ledger.json")
    activity = activity_ledger.sync(db, session=session, study_root=base, folder=folder, jobs_path=jobs)
    snapshot.update(originals=activity["originals"], receipt_exclusions=activity["excluded"])
    snapshot["reading"] = reader_metrics.sync(db, session=session, study_root=base, folder=folder)
    for kind in ("dataset", "topic"):
        db.execute(f"""INSERT OR IGNORE INTO ledger_changes
            SELECT ?,{kind}_id,? FROM research_{kind}s WHERE session=?""",
                   (kind, now if previous else 0, session))
    db.executemany("INSERT OR REPLACE INTO ledger_meta VALUES(?,?)",
                   [("session", session), ("indexed_at", str(now))])
    return snapshot, stats


_FROZEN = re.compile(r"^([0-9]{8}-(?:0450|1650))(?:\.r([0-9]+))?\.md$")
_DIGEST = re.compile(r"<!-- interval-sha256 ([0-9a-f]{64}) -->")


def archive(db, folder, session, end, now, snapshot, stats):
    """Keep immutable first editions and append corrections for any prior window.

    Re-index old v6 reports exactly once. Those reports have no interval digest.
    Only compare the closed interval, not cumulative values or reader snapshots.
    """
    directory = private(folder / "reports")
    editions = {}
    for file in directory.iterdir():
        match = _FROZEN.fullmatch(file.name)
        if not match:
            continue
        if file.is_symlink() or not file.is_file():
            raise ValueError("invalid report path")
        key, revision = match.groups()
        editions.setdefault(key, {})[int(revision or "0")] = file
    latest = end.strftime("%Y%m%d-%H%M")
    editions.setdefault(latest, {})
    changed, active, index = [], [], ["# 마감 통계 판본", "",
        "같은 구간에서는 마지막 판본을 사용한다. 원본과 정정본을 합산하지 않는다.", ""]
    asof = datetime.fromtimestamp(now, KST).strftime("%Y-%m-%d %H:%M:%S KST")
    for label, versions in sorted(editions.items(), reverse=True):
        if label > latest:
            continue
        cutoff = datetime.strptime(label, "%Y%m%d-%H%M").replace(tzinfo=KST)
        data = report(db, session, int(cutoff.timestamp()), snapshot, stats)
        if not versions:
            first = directory / f"{label}.md"
            atomic(first, data)
            versions[0] = first
        else:
            n = max(versions)
            prior = versions[n].read_text()
            old = _DIGEST.search(prior)
            if not old or old.group(1) != _DIGEST.search(data).group(1):
                cause = "v7 최초 재집계" if not old else "뒤늦게 반영된 구간 기록"
                item = directory / f"{label}.r{n+1:03d}.md"
                line = f"정정본 {n+1} · {asof} · {cause}. 이전 판본은 {versions[n].name}이다."
                atomic(item, data.replace("\n", "\n\n" + line + "\n", 1))
                versions[n+1] = item
                changed.append(item.name)
        current = versions[max(versions)]
        if max(versions):
            active.append(current.name)
        index.append(f"- {label} [{current.name}]({current.name}) · 정정 {max(versions)}회")
    atomic(directory / "INDEX.md", "\n".join(index) + "\n")
    return editions[latest][0].name, changed, active


def sync(work, home, session, now=None):
    now = now or int(datetime.now().timestamp())
    base, folder = layout(work, session)
    private(folder)
    if (folder / "index.lock").is_symlink() or (folder / "parent.local").is_symlink():
        raise ValueError("unexpected link")
    with (folder / "index.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        binding = folder / "parent.local"
        parent = resolve_parent(home, session, binding.read_text().strip() if binding.is_file() else None)
        with closing(connect(folder / "index.sqlite3")) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                snapshot, stats = index(db, session, base, folder, parent, home, now)
            atomic(binding, parent+"\n")
            stamp = datetime.fromtimestamp(now, KST)
            # Snapshot completed 12h windows; the rolling dashboard doesn't modify them.
            end = stamp.replace(hour=4, minute=50, second=0, microsecond=0)
            if stamp < end:
                end -= timedelta(hours=12)
            elif stamp >= end + timedelta(hours=12):
                end += timedelta(hours=12)
            with db:
                db.execute("BEGIN")
                last, changed, active = archive(
                    db, folder, session, end, now, snapshot, stats)
                body = report(db, session, now, snapshot, stats)
            notes = ["", "## 마감 후 정정", "",
                     "[최신 판본 목록](reports/INDEX.md)에서 이전 마감의 정정 여부를 확인한다. "
                     "다음 연구 요약에 수정된 판단과 원인을 포함한다.", ""]
            notes.extend(f"- [{name}](reports/{name})" for name in active[:8])
            atomic(folder / "latest.md", body + "\n".join(notes) + "\n")
            return {"session": session, "index": snapshot, "sync": stats,
                    "report": last, "revisions": changed}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("sync","decision","status","find"))
    parser.add_argument("session", choices=(A,D))
    parser.add_argument("value", nargs="?")
    args = parser.parse_args()
    if args.action == "sync":
        result = sync(WORK, Path.home(), args.session)
    else:
        base, folder = layout(WORK, args.session)
        if args.action in ("decision", "find") and not args.value:
            parser.error("supply a receipt path or a search string")
        if args.action=="decision":
            with closing(connect(folder / "index.sqlite3")) as db, db:
                record(db, base, json.loads(Path(args.value).read_text()))
                result = {"recorded": True}
        else:
            with closing(connect(folder / "index.sqlite3", readonly=True)) as db:
                if args.action=="find":
                    result = list(db.execute("""SELECT topic_id,role,track,status,source_path FROM research_topics
                      WHERE instr(lower(topic_id || ' ' || question || ' ' || hypotheses),lower(?))
                      OR topic_id IN (SELECT topic_id FROM research_dataset_links
                      WHERE instr(lower(dataset_id),lower(?))) ORDER BY topic_id LIMIT 40""",
                                             (args.value,args.value)))
                else:
                    result = dict(db.execute("SELECT key,value FROM ledger_meta WHERE key<>'parent'"))
                    result.update(dict(db.execute("""SELECT 'topics',count(*) FROM research_topics
                        UNION ALL SELECT 'originals',count(DISTINCT original_id) FROM activity_topics
                        UNION ALL SELECT 'datasets',count(*) FROM research_datasets
                        UNION ALL SELECT 'decisions',count(*) FROM decisions""")))
    print(json.dumps(result,ensure_ascii=False))


if __name__ == "__main__":
    main()
