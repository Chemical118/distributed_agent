"""Dist research questions, competing proposals and recent assignment counts."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing

from .policy import TRACK_LABELS, TRACKS, identity

PLANNING = {"hypothesis", "direction"}
EXECUTION = {"data_integration", "empirical_analysis", "modeling", "benchmark"}
OPTION_FIELDS = ("line_id", "question", "basis", "decision_impact")


def _key(value):
    # Catch spelling/spacing variants of the same proposal. Scientific equivalence
    # still requires the reviewers' judgement.
    text = unicodedata.normalize("NFKC", value).casefold()
    return "".join(c for c in text if not c.isspace() and not unicodedata.category(c).startswith("P"))


def normalize(spec):
    fields = {}
    if "line_id" in spec:
        fields["line_id"] = identity(spec["line_id"])
    if "alternatives" not in spec:
        return fields
    if spec["role"].strip() != "direction" or "track" in spec or fields:
        raise ValueError("alternatives require an open direction review without track or line_id")
    options = spec["alternatives"]
    if not isinstance(options, list) or len(options) < 2:
        raise ValueError("direction requires at least two alternative research questions")
    seen = {k: set() for k in ("line_id", "question", "decision_impact")}
    clean = []
    for option in options:
        if not isinstance(option, dict) or option.keys() != set(OPTION_FIELDS):
            raise ValueError(f"each alternative needs {', '.join(OPTION_FIELDS)}")
        if any(not isinstance(x, str) or not x.strip() for x in option.values()):
            raise ValueError("nonempty alternative fields required")
        item = {k: option[k].strip() for k in OPTION_FIELDS}
        identity(item["line_id"])
        for field, values in seen.items():
            key = _key(item[field])
            if not key or key in values:
                raise ValueError(f"alternatives must have distinct {field} values")
            values.add(key)
        clean.append(item)
    fields["alternatives"] = sorted(clean, key=lambda option: option["line_id"])
    return fields


def check_new(db, job, *, explicit_review):
    """Check only new registrations. Existing immutable receipts remain replayable."""
    role = job["role"]
    if role == "direction":
        # Retain the bare, unclassified role calls used by legacy API clients.
        legacy = (
            not explicit_review
            and job["heads"]
            and not any(job.get(k) for k in ("research_question", "track", "line_id", "after"))
        )
        if not job.get("alternatives") and not legacy:
            raise ValueError("D7 requires alternatives with line_id, question, basis, decision_impact")
        return
    if role == "hypothesis":
        if not job["heads"] and ("line_id" in job or "track" in job):
            raise ValueError("open D5 proposals must omit track and line_id")
        if "track" in job and not (job.get("line_id") or job["after"]):
            raise ValueError(
                "open D5 proposals must not preselect a track. Link a focused follow-up to its line_id"
            )
    if role in EXECUTION and job.get("track") and job.get("research_question") and "line_id" not in job:
        raise ValueError("use a stable line_id for research execution and its follow-ups")
    for dep in job["after"]:
        row = db.execute("SELECT json_extract(spec,'$.alternatives') FROM tasks WHERE id=?", (dep,)).fetchone()
        if not row or not row[0]:
            continue
        if job.get("line_id") not in {a["line_id"] for a in json.loads(row[0])}:
            raise ValueError(f"follow-up must name a line_id reviewed in {dep}")
        if not job.get("track") or not job.get("decision_impact"):
            raise ValueError("record the selected track and decision_impact for a D7 follow-up")


def check_assessments(options, assessments):
    """Check coverage, leaving the choice of one, several or no lines to the main."""
    if not isinstance(assessments, dict) or set(assessments) != {o["line_id"] for o in options}:
        raise ValueError("D7 assessments must cover exactly the proposed line_id values")
    for line, item in assessments.items():
        if not isinstance(item, dict) or item.get("recommendation") not in ("pursue", "defer", "merge"):
            raise ValueError(f"{line}: recommendation must be pursue, defer or merge")
        if any(not isinstance(item.get(k), str) or not item[k].strip() for k in ("reason", "revisit_if")):
            raise ValueError(f"{line}: give a reason and revisit_if criterion")


def interleave(rows, active, eligible):
    """Interleave ready first attempts. Preserve retries and unlinked FIFO positions."""
    load = Counter(json.loads(rows[k]["spec"]).get("line_id") for k in active if k in rows)
    ranked = {}
    for key, row in rows.items():
        if row["state"] != "queued" or row["attempts"]:
            continue
        spec = json.loads(row["spec"])
        line = spec.get("line_id")
        if line and eligible(key, spec):
            ranked[key] = load[line]
            load[line] += 1
    # Stable sort breaks ties in registration order, also within one line.
    ordered = iter(sorted(ranked, key=ranked.get))
    for key in rows:
        selected = next(ordered) if key in ranked else key
        yield selected, rows[selected]


def _read_decisions(root, start, end):
    path = root / "checkpoints/ag2-ledger/index.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        f = path.with_name(path.name + suffix)
        if suffix and not (f.is_symlink() or f.exists()):
            continue
        if f.resolve() != f or not f.is_file() or f.stat().st_nlink != 1:
            raise ValueError("missing or unsafe local ledger")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as catalog:
        catalog.execute("PRAGMA query_only=ON")
        catalog.execute("PRAGMA trusted_schema=OFF")
        return catalog.execute(
            """
            SELECT d.original_id,d.result,d.validation,d.fitted,d.comparison,d.independent,
                   d.evidence,d.sources,d.human,EXISTS(
                   SELECT 1 FROM decision_activities a WHERE a.decision_id=d.id
                   AND a.evidence_sha256=d.evidence_sha256 AND a.activity='observation_analysis')
            FROM activity_decisions d WHERE d.session='ag_toy_dist_run'
            AND d.decided>=? AND d.decided<? ORDER BY d.decided,d.id""",
            (start, end),
        ).fetchall()


def _evidence(root, db, start, end):
    """Separate outcome evidence from scheduling and from unverified worker summaries."""
    try:
        rows = _read_decisions(root, start, end)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        # The optional activity ledger may be absent or temporarily busy.
        return {"available": False}
    outcomes = Counter()
    observed, trained, compared, external = set(), set(), set(), set()
    lines = {}
    for topic, result, validation, fit, comparison, independent, kind, sources, human, analyzed in rows:
        outcomes[result] += 1
        verified = validation == "verified"
        measured = kind in ("mixed", "observational") and sources > 0
        if analyzed and measured and verified:
            observed.add(topic)
        if fit and measured:
            trained.add(topic)
        if verified and measured and comparison and human:
            compared.add(topic)
        if verified and measured and independent:
            external.add(topic)
        row = db.execute("SELECT json_extract(spec,'$.line_id') FROM tasks WHERE id=?", (topic,)).fetchone()
        if row and row[0]:
            lines.setdefault(row[0], Counter())[result] += 1
    return {
        "available": True,
        "decisions": dict(outcomes),
        "by_line": lines,
        "observed_verified": len(observed),
        "model_fits": len(trained),
        "human_comparisons_verified": len(compared),
        "external_verified": len(external),
    }


def _review(options, *, previous=False):
    return {"options": [o["line_id"] for o in options], "followups": [], "previous": previous, "reports": 0}


def summary(root, db, members, now, hours):
    """Count newly registered originals once, independent of retries or panel size."""
    if type(hours) is not int or not 1 <= hours <= 24 * 365:
        raise ValueError("hours must be an integer from 1 through 8760")
    end = now + 1
    start = end - hours * 3600
    rows = db.execute("SELECT id,spec FROM tasks WHERE created>=? AND created<? ORDER BY rowid", (start, end))
    tracks = Counter(dict.fromkeys(TRACKS, 0))
    roles = Counter()
    lines = Counter()
    reviews = {}
    open_proposals = reviewed = 0
    outside = 0
    for key, raw in rows:
        if members.get(key, key) != key:
            continue
        spec = json.loads(raw)
        role = spec["role"]
        roles[role] += 1
        if role == "direction" and spec.get("alternatives"):
            reviews[key] = _review(spec["alternatives"])
            reviewed += 1
        elif role == "hypothesis" and not spec.get("track") and not spec["heads"]:
            open_proposals += 1
        elif line := spec.get("line_id"):
            lines[line] += 1
            for dep in spec["after"]:
                origin = members.get(dep, dep)
                if origin not in reviews:
                    # A decision and its first follow-up can straddle a reporting boundary.
                    row = db.execute(
                        "SELECT json_extract(spec,'$.alternatives') FROM tasks WHERE id=?", (origin,)
                    ).fetchone()
                    if row and row[0]:
                        reviews[origin] = _review(json.loads(row[0]), previous=True)
                panel = reviews.get(origin)
                if panel and line not in panel["followups"]:
                    panel["followups"].append(line)
        else:
            outside += 1
        tracks[spec.get("track", "unassigned")] += 1
    if reviews:
        panel_members = {k for k, source in members.items() if source in reviews} | reviews.keys()
        for key in panel_members:
            # A group can have a valid report even if the original member failed.
            state = db.execute("SELECT state FROM tasks WHERE id=?", (key,)).fetchone()
            if state and state[0] in ("done", "negative"):
                reviews[members.get(key, key)]["reports"] += 1
    evidence = _evidence(root, db, start, end)
    prompts = []
    if roles:
        if not tracks["discovery"]:
            prompts.append("실측에서 출발한 발견 질문과 그 질문이 보류된 근거를 확인한다.")
        if not roles["modeling"] and not evidence.get("model_fits"):
            prompts.append("새 모델의 실제 학습 여부와 학습을 보류한 근거를 확인한다.")
        if roles["direction"] > reviewed:
            prompts.append("구조화된 대안 목록이 없는 과거 방향 심사가 포함됐다.")
        if len(lines) == 1:
            prompts.append("기록된 연구 질문이 하나다. 독립적인 대안과 기존 연구의 가치를 비교한다.")
    for line, results in evidence.get("by_line", {}).items():
        if sum(results.values()) >= 2 and not results["advance"]:
            prompts.append(f"{line}에서 진행 판정이 없었다. 추가로 바뀔 판단과 독립 대안을 비교한다.")
    return {
        "hours": hours,
        "originals": sum(roles.values()),
        "by_track": dict(tracks),
        "by_role": dict(roles),
        "open_hypotheses": open_proposals,
        "comparative_reviews": reviewed,
        "reviews": reviews,
        "lines": dict(lines),
        "unlinked": outside,
        "evidence": evidence,
        "review_prompts": prompts,
    }


def report_lines(snapshot):
    roles = snapshot["by_role"]
    e = snapshot["evidence"]
    progress = "실제 연구 성과는 원장 미확인 상태다."
    if e["available"]:
        progress = (
            f"같은 기간 원장에 기록된 원본 주제 중 실측 분석 검산 {e['observed_verified']}개, "
            f"사람 실측 AG2 대조 검산 {e['human_comparisons_verified']}개, 실측 학습 {e['model_fits']}개, "
            f"독립 외부 검증 {e['external_verified']}개. 이전에 배정한 과제의 새 판단도 포함한다."
        )
    return [
        f"## 최근 {snapshot['hours']}시간 연구 방향",
        "",
        (
            f"신규 원본 과제 {snapshot['originals']}건. 미리 유형을 정하지 않은 가설 제안 "
            f"{snapshot['open_hypotheses']}건, 대안 비교 심사 {snapshot['comparative_reviews']}건."
        ),
        " · ".join(f"{label} {snapshot['by_track'][track]}" for track, label in TRACK_LABELS.items())
        + f" · 미지정 {snapshot['by_track'].get('unassigned', 0)}",
        (
            f"연구 질문 ID {len(snapshot['lines'])}개, 연결 미확인 과제 {snapshot['unlinked']}건. "
            f"실측 분석 등록 {roles.get('empirical_analysis', 0)}건, 모델 학습 등록 {roles.get('modeling', 0)}건."
        ),
        "병렬 구성원과 재시도는 중복 집계하지 않는다. 메인의 직접 분석은 배정 수에서 빠진다.",
        progress,
        *[
            f"- {'이전 ' if review['previous'] else ''}심사 `{key}`에 등록한 질문 {len(review['options'])}개, "
            f"전체 대안을 다룬 보고서 {review['reports']}건, "
            f"이 기간에 후속 과제를 등록한 질문 {len(review['followups'])}개."
            for key, review in snapshot["reviews"].items()
        ],
        *[f"- {p}" for p in snapshot["review_prompts"]],
        "",
    ]
