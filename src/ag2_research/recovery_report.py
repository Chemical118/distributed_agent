"""Read-only operational accounting for the distributed queue."""

import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from heapq import nlargest
from math import inf

from .orders import GROUPS
from .policy import DATA_REQUEST, identity

_REPORTS = {"report", "candidate", "negative"}
_COVERED = _REPORTS | {"covered"}
_TECHNICAL = {"failed", "invalid", "interrupted", "timeout"}
_DECISIONS = {"covered": "충족", "gap": "공백", "deferred": "유보", "restricted": "제한"}
_RESUMPTIONS = {"requeued": "대기열 재등록", "restart": "첫 시도 착수", "delivered": "원 과제 완료"}
_ACTIONS = {"retry_same", "send_input", "submitted", "granted", "resumed"} | _RESUMPTIONS.keys()
_GAPS = {"refused", "technical", "restriction", "unknown", "unclassified", DATA_REQUEST,
         "send_input", "denied", "review", "gap", "restricted"}
_METRICS = {
    "refused": "모델 거절 시도",
    "technical": "실행·산출물 실패",
    "retry_same": "서비스 재시도 예약",
    "send_input": "동일 작업자 보완 요청",
    "submitted": "보완 요청 전송 확인",
    DATA_REQUEST: "데이터 접근 대기",
    "granted": "접근 허용",
    "resumed": "접근 후 재개 착수",
    "denied": "접근 불허",
    "restriction": "안전·접근 제한",
    "unclassified": "미분류 종료 오류",
    "unknown": "기존 차단·결과 미상",
    "negative": "과학적 음성 보고",
}
_COLUMNS = ("해결", "부분 해결", "미해결", "검토 대기", "미상", "보류", "유보")


@dataclass(slots=True)
class _Member:
    status: str = "open"
    first_issue: float = inf
    changed: float = -inf
    gap_at: float = -inf


def _events(db, tables, plans):
    """Emit each attempt once, with separate milestones for one-off resumptions."""
    for task, (_, queued) in plans.items():
        yield task, queued, "requeued"
    delivered = set()
    for task, number, started, at, outcome in db.execute(
        "SELECT task,number,started,ended,outcome FROM attempts ORDER BY task,number"
    ):
        if task in plans:
            prior, queued = plans[task]
            if number > prior and started is not None and started >= queued:
                if number == prior + 1:
                    yield task, started, "restart"
                if outcome in _REPORTS and at is not None and at >= started and task not in delivered:
                    delivered.add(task)
                    yield task, at, "delivered"
        if outcome in _TECHNICAL:
            outcome = "technical"
        elif outcome in {"safety", "access"}:
            outcome = "restriction"
        elif outcome not in _REPORTS and outcome not in {"refused", DATA_REQUEST, "unclassified"}:
            outcome = "unknown"
        yield task, at, outcome

    # retry_same closes its ticket immediately. Its ready_at can be much later.
    # send_input keeps the ticket open and records the request at ready_at.
    if "attempt_recovery" in tables:
        yield from db.execute("""SELECT a.task,
            CASE r.action WHEN 'retry_same' THEN a.ended ELSE r.ready_at END, r.action
            FROM attempt_recovery r JOIN attempts a ON a.ticket=r.ticket
            WHERE r.action='send_input' OR (r.action='retry_same' AND a.outcome='failed')""")
    if "repair_delivery" in tables:
        yield from db.execute("""SELECT a.task,d.submitted_at,'submitted'
            FROM repair_delivery d JOIN attempts a ON a.ticket=d.ticket""")
    if "data_access_requests" in tables:
        for task, at, decision, resumed in db.execute("""SELECT a.task,r.decided_at,r.decision,b.started
                FROM data_access_requests r JOIN attempts a ON a.ticket=r.ticket
                LEFT JOIN attempts b ON b.task=a.task AND b.number=a.number+1
                WHERE a.outcome=? AND a.ended<=r.decided_at AND r.decision IN ('granted','denied')""",
                (DATA_REQUEST,)):
            yield task, at, decision
            if decision == "granted" and resumed is not None and resumed >= at:
                yield task, resumed, "resumed"

    if "task_holds" in tables:
        yield from db.execute("SELECT task,held_at,'held' FROM task_holds")


def _groups(db, tables, members, end):
    mapping = {}
    if "task_groups" in tables:
        mapping = dict(db.execute("SELECT task,source FROM task_groups"))
    sources = set(mapping.values())
    groups = defaultdict(list)
    scientific, unmapped = set(), set()
    for task, state, role, declared in db.execute("""SELECT id,state,
            CASE WHEN json_valid(spec) THEN json_extract(spec,'$.role') END,
            CASE WHEN json_valid(spec) THEN json_type(spec,'$.decision_impact')='text' END
            FROM tasks WHERE created<?""", (end,)):
        source = mapping.get(task, task)
        if task not in mapping and task not in sources and (role in GROUPS or role is None):
            unmapped.add(source)
        if declared or role in GROUPS or role == "verification":
            scientific.add(source)
        # A current state without a dated receipt belongs only in the cumulative view.
        if ((state == "held" and "task_holds" not in tables)
                or (state == "reviewed" and not tables.intersection({"review_decisions", "resumption_decisions"}))
                or (task not in members and state in {"review", "reviewed", "failed", "blocked", "held"})):
            members[task].status = state if state in {"review", "held"} else "unknown"
            members[task].first_issue = -inf
        groups[source].append(members[task])
    return groups, scientific, unmapped


def _status(states):
    if states <= _COVERED:
        return "해결"
    if "held" in states:
        return "보류"
    if states & _COVERED:
        return "부분 해결"
    if states <= {"review", "unclassified"}:
        return "검토 대기"
    if states == {"deferred"}:
        return "유보"
    if states <= {"unknown", "open"} and "unknown" in states:
        return "미상"
    return "미해결"


def _recent(items):
    labels = []
    for _, key, note in nlargest(4, items):
        try:
            label = f"`{identity(key)}`"
        except ValueError:
            labels.append("(ID 미상)")
            continue
        labels.append(f"{label}({note})" if note else label)
    return ", ".join(labels) + (f" 외 {len(items) - 4}건" if len(items) > 4 else "")


def recovery_lines(db: sqlite3.Connection, start: int, end: int) -> list[str]:
    """Summarize recorded events in [start, end) and affected originals as of end."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    period, total = Counter(), Counter()
    members = defaultdict(_Member)
    plans = {}
    if "refusal_resumptions" in tables:
        plans = {task: (prior, queued) for task, prior, queued in db.execute(
            "SELECT task,prior_number,queued_at FROM refusal_resumptions WHERE queued_at<?", (end,))}

    def record(task, at, event, *, original_review=False):
        member = members[task]
        if at is None or at >= end:
            return
        total[event] += 1
        if at >= start:
            period[event] += 1
        member.changed = max(member.changed, at)
        if event not in _REPORTS:
            member.first_issue = min(member.first_issue, at)
        # Preserve receipt dates, but don't let the archived hold or review
        # override a restart, even when all receipts share the same second.
        historical = original_review and task in plans and at <= plans[task][1]
        if not historical and event not in _ACTIONS:
            member.status = event
        if event in _GAPS:
            member.gap_at = max(member.gap_at, at)

    for task, at, event in _events(db, tables, plans):
        record(task, at, event)
    if "hold_reviews" in tables:
        for task, held, released in db.execute("SELECT task,held_at,released_at FROM hold_reviews"):
            record(task, held, "held", original_review=True)
            record(task, released, "review", original_review=True)
    for table in ("review_decisions", "resumption_decisions"):
        if table in tables:
            for task, at, decision in db.execute(f"SELECT task,recorded_at,decision FROM {table}"):
                record(task, at, decision if decision in _DECISIONS else "unknown",
                       original_review=table == "review_decisions")

    groups, scientific, unmapped = _groups(db, tables, members, end)
    counts = defaultdict(Counter)
    resolved, gaps, interpret = [], [], []
    carried = 0
    for source, jobs in groups.items():
        first = min(j.first_issue for j in jobs)
        if first == inf:
            continue  # Clean deliveries and ordinary work in progress are not recoveries.
        latest = max(j.changed for j in jobs)
        states = {j.status for j in jobs}
        status = _status(states)
        unit = "그룹 미상 ID" if source in unmapped else "원 과제"
        counts[unit]["누적", status] += 1
        if latest >= start:
            counts[unit]["기간", status] += 1
            if status == "해결":
                note = "·".join(label for event, label in (
                    ("covered", "기존 근거로 충족"), ("negative", "음성 보고 포함")
                ) if event in states)
                resolved.append((latest, source, note))
                carried += first < start
            elif status not in {"보류", "유보"}:
                gap_at = max(j.gap_at for j in jobs)
                if gap_at >= start:
                    note = status
                    if states <= {"denied", "restricted", "restriction"}:
                        note = "접근 불허" if states == {"denied"} else "제한"
                    gaps.append((gap_at, source, note))
        if status in {"부분 해결", "미해결", "검토 대기", "미상"} and (
            source in scientific or "gap" in states
        ):
            interpret.append((latest, source, ""))

    since, until = (datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d %H:%M:%S") for t in (start, end))
    lines = [
        "", "## 분산 작업 복구", "",
        f"UTC {since} 이상 {until} 미만 · 누적은 종료 직전까지의 기록 기준", "",
        "| 시도·조치(중복 가능) | 기간 | 누적 |", "|---|---:|---:|",
    ]
    for event, label in _METRICS.items():
        if total[event] or event not in {"denied", "restriction", "unclassified", "unknown"}:
            lines.append(f"| {label} | {period[event]} | {total[event]} |")
    if any(total[key] for key in _DECISIONS):
        lines.extend(["", "검토 판정(기간/누적) · " + " · ".join(
            f"{label} {period[key]}/{total[key]}" for key, label in _DECISIONS.items())])
    if total["requeued"]:
        lines.extend(["", "과거 거절 과제 재개(기간/누적) · " + " · ".join(
            f"{label} {period[key]}/{total[key]}" for key, label in _RESUMPTIONS.items())])
    lines.extend(["", "| 복구 대상 | " + " | ".join(_COLUMNS) + " |", "|---|" + "---:|" * len(_COLUMNS)])
    for unit in ("원 과제", "그룹 미상 ID"):
        if unit == "그룹 미상 ID" and unit not in counts:
            continue
        for scope in ("기간", "누적"):
            row = " | ".join(str(counts[unit][scope, col]) for col in _COLUMNS)
            lines.append(f"| {unit} · {scope} | {row} |")
    lines.extend(["", "기간 중 변동이 있던 과제는 마감 상태로 한 번씩 센다. "
                  "음성 보고도 완료에 포함하며 기존 근거로 충족한 건은 해결로 센다."])
    if resolved or gaps or interpret:
        lines.append("")
    if resolved:
        lines.append(f"- 이번 기간 해결(이전 기간 이월 {carried}건 포함) · {_recent(resolved)}")
    if gaps:
        lines.append(f"- 신규 공백·제한·확인 대기 · {_recent(gaps)}")
    if interpret:
        lines.append(f"- 과학적 판단에 미친 영향 미상 · 메인 해석 필요 · {_recent(interpret)}")
    return lines


def legacy_lines(root, failures, former_holds, start, end):
    """Cross-check old labels outside the queue transaction. Expose counts only."""
    from .terminal import read_terminal

    period, total = Counter(), Counter()

    def count(label, at):
        total[label] += 1
        if at >= start:
            period[label] += 1

    for item in failures:
        at = item["ended"]
        if at is None or at >= end:
            continue
        if item["outcome"] == "refused":
            count("refused", at)
        elif item["outcome"] in {"blocked", "safety"} and item["agent"]:
            kind = read_terminal(root, item["agent"]).kind
            if kind == "refused":
                count("legacy", at)
                count("refused", at)
            elif kind in {"unknown", "running"}:
                count("unknown", at)
    for item in former_holds:
        at = item["former_hold"]["released_at"]
        if at < end and item["attempts"] == 0:
            count("unassigned", at)
    return ["", "### 과거 종료 기록 대조", "",
            "| 기간·누적 비교 | 기간 | 누적 |", "|---|---:|---:|",
            *(f"| {label} | {period[key]} | {total[key]} |" for key, label in (
                ("refused", "기록된 거절과 이전 종료 로그로 추가 확인한 거절 합계"),
                ("legacy", "위 합계 중 과거 차단·제한에서 확인한 거절"),
                ("unknown", "과거 차단·제한 중 종료 로그 미확인"),
                ("unassigned", "한 번도 배정되지 않고 보류에서 검토로 옮긴 과제"))),
            "", "미배정 과제는 거절 횟수에서 제외한다. 연계 여부와 연구 영향은 별도로 확인한다."]
