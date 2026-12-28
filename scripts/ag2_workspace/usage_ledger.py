"""Incremental offline AG2 accounting. Only the supplied ledger is writable.

The rollout and routing ledgers measure overlapping traffic. Use usage_events for
attribution. Never sum it with usage_proxy. The latter's scope_thread identifies
the routing scope, which can be shared by a parent and its children. A request
is one proxy line after deduplication. Retries count extra sends within it.
A NULL status or send count means unknown. Failed requests without usage are
included with metered=0. No attempt is made to price them. Reused proxy request
IDs may carry distinct sends (e.g. 529 followed by 200). Compare their normalized
routing, time, status and usage fields. Rollout response IDs with unchanged
counts are treated as copies even when restamped or copied to another thread.

In the distributed usage_task_cost, data_request_attempts count pauses. A
pause retains its usage and its immediate continuation is a resume. Only
historical blocked outcomes contribute to blocked_attempts. These, access,
safety and unclassified errors contribute to failed_attempts. Costs include
every metered step. An unmetered failure contributes zero known tokens.

For distributed tasks, use task_groups.source for each task_groups.task.
For older parallel-opus-X or parallel-fable-X tasks, require a matching
queue entry X with the same role and original brief. A peer ID longer than
96 characters uses the SHA-256 of X after the prefix. Ignore the top-level
id and JSON formatting when comparing briefs.
Keep the member task, attempt, thread and metered model for cost accounting.
An ungrouped task uses its own ID as topic. A sync without jobs retains topics.

Times are UTC epoch milliseconds. KST windows start at local midnight/noon
(inclusive) and end 12 hours later (exclusive). For example, bind :start to
'2026-01-01 12:00:00' for the second half of that local day.

    SELECT session, kind, role, topic, sum(requests), sum(cost_tokens)
    FROM usage_12h WHERE kst_start=:start GROUP BY session, kind, role, topic

    SELECT model, status, sum(requests), sum(failed), sum(retries)
    FROM usage_proxy_12h WHERE session=:session AND kst_start=:start
    GROUP BY model, status

    SELECT task, role, attempts, failed_attempts, retries, cost_tokens
    FROM usage_task_cost WHERE session=:session ORDER BY cost_tokens DESC

For an arbitrary 12-hour interval, query usage_events with
ts_ms >= :since AND ts_ms < :since + 43200000. For repeated briefs use
usage_threads.prompt_hash (SHA-256 of the exact first user message), grouping
by session, prompt_hash, model and effort. Different panelists are not retries.

For ag_toy, the main is always main. A direction panel takes precedence over
brief keywords. Require an identical nonempty prompt hash under the same parent,
three distinct models within five minutes of the first start, including Fable
and Astra at max effort. All three, including Opus when present, are direction.
Outside a panel, explicit roles and verification assignments take precedence
over paper cues. Keep the Opus 정독 and Sonnet 문헌 조사 templates. Look for
other assignments in the opening 400 characters. Conflicting roles or topics
remain unknown.

For otherwise unassigned ag_toy children, look for read_ranges plus 논문,
문헌, 초록, Abstract or Discussion anywhere in the brief. Opus xhigh and
its Astra high fallback count as reading. Sonnet xhigh and its Astra medium
fallback count as survey. Recalculate labels on every sync with the brief,
including for already metered threads.

Input includes cache hits. Write tokens are a diagnostic, reasoning is part of
output. cost_tokens = max(0, input_tokens - read_tokens) + output_tokens.
Only individual token_usage_record events are counted, never cumulative or
last-usage snapshots. Missing component counts default to zero.
"""

from __future__ import annotations

from collections import defaultdict, namedtuple
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import time


_KST = "datetime((ts_ms + 32400000) / 43200000 * 43200, 'unixepoch')"
_METRICS = ("input_tokens", "read_tokens", "write_tokens", "output_tokens",
            "reasoning_tokens", "nonread_tokens", "cost_tokens")
_TOTALS = ", ".join(f"coalesce(sum({k}), 0) AS {k}" for k in _METRICS)
_COST = """max(0, input_tokens - read_tokens) AS nonread_tokens,
           max(0, input_tokens - read_tokens) + output_tokens AS cost_tokens"""
_V7_FAILURES = ("failed", "refused", "invalid", "interrupted", "timeout", "blocked")
_DIST_FAILURES = (*_V7_FAILURES, "access", "safety", "unclassified")
_OUTCOMES = {"report", "negative", "candidate", "done", "completed", "user_data_request", *_DIST_FAILURES}

# SQLite views cannot bind parameters. Use only the fixed outcome names above.
V7_FAILED_OUTCOMES_SQL = ",".join(f"'{name}'" for name in _V7_FAILURES)
FAILED_OUTCOMES_SQL = ",".join(f"'{name}'" for name in _DIST_FAILURES)
_DIST_RETRY = "t.attempt > 1 AND t.thread NOT IN (SELECT thread FROM usage_dist_resumes)"
# Older ledgers can identify bound pauses, even outside the reporting period.
# A full queue sync also covers pauses with no bound agent.
_BOUND_RESUMES = """SELECT resumed.thread FROM usage_threads paused
    JOIN usage_threads resumed ON resumed.session=paused.session AND resumed.task=paused.task
                              AND resumed.attempt=paused.attempt+1
    WHERE paused.session='ag_toy_dist_run' AND paused.outcome='user_data_request'"""
_DIST_BREAKDOWN = (("data_request", "user_data_request"), ("access", "access"),
                   ("safety", "safety"), ("unclassified", "unclassified"))


def _outcome_totals(outcomes):
    return ",\n       ".join(
        f"count(DISTINCT CASE WHEN t.outcome='{value}' THEN thread END) AS {key}_attempts,\n"
        f"       coalesce(sum(CASE WHEN t.outcome='{value}' THEN cost_tokens END), 0) AS {key}_cost_tokens"
        for key, value in outcomes)


def _task_cost_select(dist):
    failures = FAILED_OUTCOMES_SQL if dist else V7_FAILED_OUTCOMES_SQL
    retry = _DIST_RETRY if dist else "t.attempt > 1"
    extra = ",\n       " + _outcome_totals(_DIST_BREAKDOWN) if dist else ""
    return f"""SELECT session, task, t.role, t.topic, t.track,
       count(DISTINCT thread) AS attempts,
       count(DISTINCT CASE WHEN {retry} THEN thread END) AS retries,
       count(DISTINCT CASE WHEN t.outcome IN ({failures}) THEN thread END) AS failed_attempts,
       count(event_key) AS requests, {_TOTALS},
       count(DISTINCT CASE WHEN t.outcome='blocked' THEN thread END) AS blocked_attempts,
       coalesce(sum(CASE WHEN t.outcome IN ({failures}) THEN cost_tokens END), 0) AS failed_cost_tokens,
       coalesce(sum(CASE WHEN t.outcome='blocked' THEN cost_tokens END), 0) AS blocked_cost_tokens{extra}
FROM usage_threads t LEFT JOIN usage_events e USING(session,thread,task)
WHERE task IS NOT NULL GROUP BY session,task,t.role,t.topic,t.track"""


_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS usage_threads (
    session TEXT NOT NULL, root_thread TEXT NOT NULL, thread TEXT NOT NULL,
    kind TEXT NOT NULL, created_ms INTEGER, model TEXT, effort TEXT,
    role TEXT NOT NULL, topic TEXT NOT NULL, task TEXT, attempt INTEGER,
    outcome TEXT, track TEXT, prompt_hash TEXT, PRIMARY KEY(session, thread)
);
CREATE TABLE IF NOT EXISTS usage_records (
    session TEXT NOT NULL, thread TEXT NOT NULL, event_key TEXT NOT NULL,
    ts_ms INTEGER NOT NULL, model TEXT, effort TEXT,
    input_tokens INTEGER NOT NULL, read_tokens INTEGER NOT NULL,
    write_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    reasoning_tokens INTEGER NOT NULL, PRIMARY KEY(session, event_key)
);
CREATE INDEX IF NOT EXISTS usage_record_thread ON usage_records(session, thread);
CREATE INDEX IF NOT EXISTS usage_record_time ON usage_records(session, ts_ms);
CREATE TABLE IF NOT EXISTS usage_requests (
    session TEXT NOT NULL, root_thread TEXT NOT NULL, scope_thread TEXT NOT NULL,
    request_key TEXT NOT NULL, ts_ms INTEGER NOT NULL, duration_ms INTEGER,
    model TEXT, effort TEXT, served_model TEXT, status INTEGER, sends INTEGER,
    metered INTEGER NOT NULL, input_tokens INTEGER NOT NULL, read_tokens INTEGER NOT NULL,
    write_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    reasoning_tokens INTEGER NOT NULL, PRIMARY KEY(session, request_key)
);
CREATE INDEX IF NOT EXISTS usage_request_time ON usage_requests(session, ts_ms);
CREATE TABLE IF NOT EXISTS usage_offsets (
    session TEXT NOT NULL, source TEXT NOT NULL, thread TEXT NOT NULL,
    device INTEGER, inode INTEGER, offset INTEGER, anchor BLOB,
    model TEXT, effort TEXT, snapshot_ms INTEGER, PRIMARY KEY(session, source, thread)
);
CREATE VIEW IF NOT EXISTS usage_events AS
SELECT session, root_thread, thread, kind, role, topic, task, attempt, outcome,
       track, prompt_hash, coalesce(r.model, t.model, 'unknown') AS model,
       coalesce(r.effort, t.effort, 'unknown') AS effort, event_key, ts_ms,
       {_KST} AS kst_start, input_tokens, read_tokens, write_tokens,
       output_tokens, reasoning_tokens, {_COST}
FROM usage_records r JOIN usage_threads t USING(session, thread);
CREATE VIEW IF NOT EXISTS usage_12h AS
SELECT kst_start, session, kind, role, topic, model, effort, count(*) AS requests, {_TOTALS}
FROM usage_events GROUP BY kst_start, session, kind, role, topic, model, effort;
CREATE VIEW IF NOT EXISTS usage_proxy AS
SELECT *, {_KST} AS kst_start, status NOT BETWEEN 200 AND 299 AS failed,
       max(0, sends - 1) AS retries, {_COST}
FROM usage_requests;
CREATE VIEW IF NOT EXISTS usage_proxy_12h AS
SELECT kst_start, session, model, effort, served_model, status,
       count(*) AS requests, sum(metered) AS metered_requests,
       coalesce(sum(failed),0) AS failed, coalesce(sum(retries),0) AS retries,
       count(*) - count(status) AS unknown_status, count(*) - count(sends) AS unknown_sends,
       {_TOTALS}
FROM usage_proxy GROUP BY kst_start, session, model, effort, served_model, status;
"""

_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+:-]{0,127}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_TOPIC = re.compile(r"(?<![\w.-])ag2_output_discovery/([A-Za-z0-9][A-Za-z0-9._-]{0,95})/")
_ROLES = {"survey", "inventory", "reading", "analysis", "hypothesis", "synthesis",
          "challenge", "verification", "methods", "direction", "review", "literature",
          "worker", "explorer", "researcher", "reviewer", "verifier",
          "data_discovery", "data_integration", "empirical_analysis", "modeling", "benchmark"}
_ROLE_DECLARATION = re.compile(r"\b(?:your role is |(?:role|역할)\s*[:=]\s*)([a-z_]+)\b")
_PAPER_TOOL = re.compile(r"(?<![a-z0-9_])read_ranges(?![a-z0-9_])", re.I)
_PAPER_CUE = re.compile(r"논문|문헌|초록|(?<![a-z0-9_])(?:abstract|discussion)(?![a-z0-9_])", re.I)
_PAPER_ROLES = {
    ("opus", "xhigh"): "reading", ("astra", "high"): "reading",
    ("sonnet", "xhigh"): "survey", ("astra", "medium"): "survey",
}
_ROLE_HINTS = {
    "verification": r"\b(?:result verification|independent verification|independently verify|verifier)\b",
    "direction": r"\b(?:direction review|plan review|research direction reviewer)\b",
    "survey": r"\b(?:literature survey|initial survey)\b",
    "reading": r"\b(?:in-depth (?:paper )?reading|literature reader|read the full (?:text|paper))\b",
    "data_discovery": r"\b(?:data|dataset) discovery\b",
    "data_integration": r"\bdata integration\b",
    "empirical_analysis": r"\bempirical analysis\b",
    "modeling": r"\b(?:predictive model(?:l?ing)?|model (?:training|improvement))\b",
    "benchmark": r"\bbenchmark(?:ing)?\b",
}
# Korean spacing varies even within the same assignment template. Match
# actions rather than isolated words such as 자료, 분석 or 연구.
_KOREAN_HINTS = {
    "verification": r"독립(?:적)?검산|(?:수치|결과|계산)검산|검산(?:담당|전담|해주|하세|자역할)",
    "direction": r"(?:연구방향|분석계획|연구계획|분석설계|방향)(?:의|을)?(?:독립)?(?:검토|심사)",
    "reading": r"(?:논문|원문|전문)(?:을|을직접)?정독|정독(?:담당|전담)",
    "survey": r"문헌(?:조사|탐색|서베이)|초록과(?:discussion|고찰)(?:을)?(?:읽|검토)",
    "data_discovery": (r"(?:데이터(?:셋|세트|소스)?|자료원?|공개코호트)(?:의|를|을)?"
                       r"(?:탐색|발굴|검색|조사|수집|찾|물색|확보가능성|가용성조사)"),
    "data_integration": (r"(?:데이터(?:셋|세트)?|자료|표본|샘플|코호트|식별자)(?:id)?(?:의|를|을)?"
                         r"(?:통합|연계|연결|결합|병합|매핑|매칭|정합)"),
    "empirical_analysis": (r"(?:실증적?|경험적|실측|정량|통계|실제|관찰자료|데이터|자료)(?:를|의)?(?:직접)?분석"
                           r"|실증검증|분석(?:실행|수행)담당"),
    "modeling": r"모델링|모형화|(?:모델|모형|예측기)(?:을|를|의)?(?:개선|학습|훈련|구축|설계|개발|적합|미세조정)",
    "benchmark": r"벤치마(?:크|킹)|성능비교평가|평가셋구축",
}


def _label(value):
    if (isinstance(value, str) and _LABEL.fullmatch(value)
            and not value.lower().startswith(("sk-", "ghp_", "github_pat_", "akia"))):
        return value
    return None


def _family(model):
    name = (model or "").lower().rsplit("/", 1)[-1]
    match = re.fullmatch(r"(?:claude-)?(opus|sonnet|fable)(?:-[0-9.-]+)?", name)
    if match:
        return match[1]
    return "astra" if re.fullmatch(r"(?:gpt-[0-9.]+-)?astra", name) else name


def _role(prompt, agent_role, model, effort=None, *, persistent=True):
    compact = "".join(prompt.split())
    family = _family(model)
    opening = prompt[:400].lower()
    declared = _ROLE_DECLARATION.findall(opening)
    if persistent:
        roles = set(declared) & _ROLES
        if roles:
            return roles.pop() if len(roles) == 1 else "unknown"
    if "관찰연구에대한독립검토입니다" in compact and "검산" in compact:
        return "verification"
    hits = {name for name, pattern in _ROLE_HINTS.items() if re.search(pattern, opening)}
    korean = "".join(opening.split())
    hits.update(name for name, pattern in _KOREAN_HINTS.items() if re.search(pattern, korean))
    if persistent:
        # A paper can be supporting material for a different assignment.
        if hits and hits.isdisjoint({"reading", "survey"}):
            return hits.pop() if len(hits) == 1 else "unknown"
        if agent_role in _ROLES:
            return agent_role
        if hits & {"verification", "direction"} or ("정독" in compact and "문헌조사" in compact):
            return "unknown"
    if family == "opus" and "정독" in compact:
        return "reading"
    if family == "sonnet" and "문헌조사" in compact:
        return "survey"
    # Keep the distributed fallback order when no job role is available.
    if not persistent and declared and declared[0] in _ROLES:
        return declared[0]
    if len(hits) == 1:
        return hits.pop()
    if persistent and not hits and _PAPER_TOOL.search(prompt) and _PAPER_CUE.search(prompt):
        return _PAPER_ROLES.get((family, effort), "unknown")
    return agent_role if agent_role in _ROLES else "unknown"


_Thread = namedtuple("_Thread", "session root_thread thread kind created_ms model effort "
                               "role topic task attempt outcome track prompt_hash")


def _direction_panels(threads):
    # Resolve the final label before writing so unchanged panels do not get
    # downgraded and then upgraded again on every sync.
    groups = defaultdict(list)
    for t in threads.values():
        if t.kind == "child" and t.prompt_hash and t.created_ms is not None and t.model:
            groups[t.prompt_hash].append((t.created_ms, t.thread, _family(t.model), t.effort))
    for group in groups.values():
        if len(group) < 3:
            continue
        group.sort()
        start = 0
        for end in range(1, len(group) + 1):
            if end == len(group) or group[end][0] - group[start][0] > 300_000:
                for tid in _panel_ids(group[start:end]):
                    threads[tid] = threads[tid]._replace(role="direction")
                start = end


def _panel_ids(cluster):
    models = {model for _, _, model, _ in cluster}
    if len(models) != 3 or not {"fable", "astra"} <= models or "unknown" in models:
        return []
    if any(model == "astra" and effort != "max" for _, _, model, effort in cluster):
        return []
    return [tid for _, tid, _, _ in cluster]


def _read_only(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True))


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _threads(state, root):
    columns = _columns(state, "threads")
    fields = ["model", "reasoning_effort", "first_user_message", "agent_role", "created_at_ms"]
    expressions = [f"t.{name}" if name in columns else "NULL" for name in fields]
    if "created_at_ms" not in columns and "created_at" in columns:
        expressions[-1] = "t.created_at * 1000"
    return state.execute(f"""
        WITH RECURSIVE family(id) AS (
            SELECT id FROM threads WHERE id=?
            UNION
            SELECT e.child_thread_id FROM thread_spawn_edges e
            JOIN family f ON e.parent_thread_id=f.id
        )
        SELECT t.id, t.rollout_path, {', '.join(expressions)}
        FROM family f JOIN threads t ON t.id=f.id
    """, (root,))


def _valid_task_id(value):
    return bool(_label(value) and _ID.fullmatch(value))


def _legacy_pairs(jobs_db, grouped):
    # Reproduce the queue's historical peer_id convention without a dispatch
    # dependency. Generate IDs from originals so long names remain recoverable.
    prefixes = ("parallel-opus-", "parallel-fable-")
    tasks = {task for task, in jobs_db.execute("SELECT id FROM tasks") if _valid_task_id(task)}
    pending = {task for task in tasks if task.startswith(prefixes) and task not in grouped}
    if not pending:
        return []
    candidates = []
    for source in tasks:
        if source.startswith(prefixes):
            continue
        for prefix in prefixes:
            member = prefix + source
            if len(member) > 96:
                member = prefix + sha256(source.encode("ascii")).hexdigest()
            if member in pending:
                candidates.append((member, source))
    return candidates


def group_sources(jobs_db):
    """Return member to source IDs from a jobs connection or read-only path.

    Explicit groups take precedence. Omit ambiguous or invalid mappings.
    Compare legacy briefs inside SQLite so only IDs and roles leave the queue.
    """
    if isinstance(jobs_db, (str, os.PathLike)):
        with _read_only(jobs_db) as jobs:
            return group_sources(jobs)

    sources = {}
    if {"task", "source"} <= _columns(jobs_db, "task_groups"):
        sources.update(jobs_db.execute("SELECT task, source FROM task_groups"))

    candidates = _legacy_pairs(jobs_db, sources) if {"id", "spec"} <= _columns(jobs_db, "tasks") else []
    if candidates:
        # Compare JSON paths, types and values in both directions. Key order
        # and whitespace may differ. Array order and nested IDs must match.
        pairs = jobs_db.execute("""
            WITH pairs AS (
                SELECT m.id AS member, s.id AS source,
                       CASE WHEN json_valid(m.spec) THEN json_remove(m.spec,'$.id') END AS brief,
                       CASE WHEN json_valid(s.spec) THEN json_remove(s.spec,'$.id') END AS original
                FROM json_each(?) p
                JOIN tasks m ON m.id=json_extract(p.value,'$[0]')
                JOIN tasks s ON s.id=json_extract(p.value,'$[1]')
            )
            SELECT member, source, json_extract(brief,'$.role') FROM pairs
            WHERE EXISTS (
                SELECT 1 FROM json_each(brief)
                WHERE key IN ('question','brief','inputs') AND trim(value) NOT IN ('','[]','{}')
            ) AND NOT EXISTS (
                SELECT 1 FROM (
                    SELECT fullkey,type,atom,1 AS delta FROM json_tree(brief)
                    UNION ALL
                    SELECT fullkey,type,atom,-1 AS delta FROM json_tree(original)
                ) GROUP BY fullkey,type,atom HAVING sum(delta) <> 0
            )
        """, (json.dumps(candidates),))
        matches = defaultdict(set)
        for member, source, role in pairs:
            if role in _ROLES:
                matches[member].add(source)
        # A literal 64-character source can also be a long source's digest.
        for member, originals in matches.items():
            if len(originals) == 1:
                sources[member] = originals.pop()
    return {member: source for member, source in sources.items()
            if _valid_task_id(member) and _valid_task_id(source)}


def _job_query(jobs):
    # Fetch only the assignment fields. Never fetch tickets, details or the
    # question/report from the jobs database.
    fields = _columns(jobs, "attempts")
    metadata = ["a." + k if k in fields else "NULL" for k in ("number", "outcome")]
    join = ""
    if "spec" in _columns(jobs, "tasks"):
        join = "LEFT JOIN tasks t ON t.id=a.task"
        metadata.extend(f"CASE WHEN json_valid(t.spec) THEN json_extract(t.spec,'$.{k}') END"
                        for k in ("role", "track"))
    else:
        metadata.extend(["NULL", "NULL"])
    return f"SELECT a.task, {', '.join(metadata)} FROM attempts a {join} WHERE a.agent=? LIMIT 2"


def _assignment(jobs, query, child):
    rows = jobs.execute(query, (child,)).fetchall()
    if len(rows) != 1:
        return None
    task, attempt, outcome, role, track = rows[0]
    if not _valid_task_id(task):
        return None
    return (task, _number(attempt), outcome if outcome in _OUTCOMES else None,
            role if role in _ROLES else None,
            track if track in {"discovery", "model", "method", "interpretation", "resource"} else None)


def _describe(session, root, row, old, *, offline):
    tid, _, model, effort, message, agent_role, created = row
    if old and old.root_thread != root:
        raise ValueError("thread already assigned to another root")
    model = _label(model) or (old and old.model)
    effort = _label(effort) or (old and old.effort)
    prompt = message if isinstance(message, str) else ""
    prompt_hash = sha256(prompt.encode()).hexdigest() if prompt.strip() else None
    kind = "main" if tid == root else "child"
    role = "main" if tid == root else _role(prompt, agent_role, model, effort, persistent=session == "ag_toy")
    topic = "unknown"
    task = attempt = outcome = track = None
    if kind == "child" and session == "ag_toy":
        matches = set(_TOPIC.findall(prompt))
        if len(matches) == 1:
            topic = _label(matches.pop()) or "unknown"
    if old and offline and old.task:
        task, attempt, outcome, role, track = old.task, old.attempt, old.outcome, old.role, old.track
        topic = old.topic
    if old and prompt_hash is None:
        prompt_hash = old.prompt_hash
        if session == "ag_toy":
            role, topic = old.role, old.topic
    return _Thread(session, root, tid, kind, _number(created), model, effort, role, topic,
                   task, attempt, outcome, track, prompt_hash)


def _save_threads(db, current, previous):
    db.executemany("""INSERT INTO usage_threads VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(session,thread) DO UPDATE SET
        model=excluded.model, effort=excluded.effort,
        role=excluded.role, topic=excluded.topic, task=excluded.task,
        attempt=excluded.attempt, outcome=excluded.outcome, track=excluded.track,
        created_ms=excluded.created_ms, prompt_hash=excluded.prompt_hash""",
        (t for tid, t in current.items() if t != previous.get(tid)))


def _number(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and 0 <= value < 10**16 else None


def _timestamp(value):
    ms = _number(value)
    if ms is None and isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ms = int(dt.timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            return None
    return ms if ms is not None and 0 <= ms < 253402268400000 else None


def _first(data, *names):
    for name in names:
        if data.get(name) is not None:
            return data[name]
    return None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _tokens(record):
    data = _mapping(_first(record, "usage", "token_usage", "tokenUsage", "tokens")) or record
    details = _mapping(_first(data, "input_tokens_details", "inputTokensDetails", "prompt_tokens_details"))
    output = _mapping(_first(data, "output_tokens_details", "outputTokensDetails", "completion_tokens_details"))
    inp = _first(data, "input_tokens", "inputTokens", "prompt_tokens", "promptTokens", "input")
    out = _first(data, "output_tokens", "outputTokens", "completion_tokens", "completionTokens", "output")
    read = _first(data, "cached_input_tokens", "cachedInputTokens", "cache_read_input_tokens",
                  "cacheReadInputTokens", "cache_read_tokens", "cacheReadTokens", "cachedTokens",
                  "read_tokens", "cacheRead", "cached")
    write = _first(data, "cache_write_input_tokens", "cacheWriteInputTokens", "cache_creation_input_tokens",
                   "cacheCreationInputTokens", "cache_write_tokens", "cacheWriteTokens",
                   "cacheCreationTokens", "write_tokens", "cacheWrite")
    reason = _first(data, "reasoning_output_tokens", "reasoningOutputTokens", "reasoning_tokens",
                    "reasoningTokens", "reasoning")
    if read is None:
        read = _first(details, "cached_tokens", "cachedTokens", "cache_read_tokens", "cacheReadTokens")
    if write is None:
        write = _first(details, "cache_write_tokens", "cacheWriteTokens", "cache_creation_tokens")
    if reason is None:
        reason = _first(output, "reasoning_tokens", "reasoningTokens")
    if inp is None and out is None:
        return None
    values = tuple(0 if val is None else _number(val) for val in (inp, read, write, out, reason))
    return None if None in values else values


def _key(*parts):
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _rollout(db, session, thread, row, context, defaults):
    payload = _mapping(row.get("payload"))
    if row.get("type") == "turn_context":
        context[:] = [_label(payload.get("model")), _label(_first(payload, "effort", "reasoning_effort"))]
        return None
    if row.get("type") == "token_usage_record":
        data = payload or row
    elif row.get("type") == "event_msg" and payload.get("type") == "token_usage_record":
        data = payload
    else:
        return None
    data = _mapping(data.get("record")) or _mapping(data.get("token_usage_record")) or data
    source = _first(data, "thread_id", "threadId")
    if source and source != thread:
        return None  # copied parent history in a child rollout
    tokens = _tokens(data)
    stamp = _first(row, "timestamp", "timestamp_ms")
    if stamp is None:
        stamp = _first(data, "timestamp", "timestamp_ms")
    ts_ms = _timestamp(stamp)
    if ts_ms is None or tokens is None:
        raise ValueError("invalid usage record")
    # Snapshot the state fallback so a later model switch cannot reprice history.
    model = _label(_first(data, "model", "model_slug")) or context[0] or defaults[0]
    effort = _label(_first(data, "reasoning_effort", "effort", "reasoningEffort")) or context[1] or defaults[1]
    # Response IDs survive copies and replays. Without one, keep simultaneous
    # sibling calls distinct and do not use file offsets as event identities.
    identity = _first(data, "response_id", "responseId", "request_id", "requestId", "record_id")
    key = (_key("response", identity) if identity else
           _key(thread, stamp, data.get("id"), data.get("turn_id"), tokens))
    insert = """INSERT INTO usage_records VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(session,event_key) DO NOTHING"""
    fields = (ts_ms, model, effort, *tokens)
    added = db.execute(insert, (session, thread, key, *fields)).rowcount
    if added or not identity:
        return added
    # Preserve the original key for existing ledgers. An ID collision is
    # distinguishable from a restamped copy when the token breakdown differs.
    prior = db.execute("""SELECT input_tokens,read_tokens,write_tokens,output_tokens,reasoning_tokens
                          FROM usage_records WHERE session=? AND event_key=?""", (session, key)).fetchone()
    if tuple(prior) == tokens:
        return 0
    return db.execute(insert, (session, thread, _key("response-usage", key, tokens), *fields)).rowcount


def _sends(row):
    sends = _number(row.get("sendCount"))
    if sends is not None:
        return sends
    attempts = row.get("attempts")
    if isinstance(attempts, list) and attempts:
        counts = [_number(_mapping(a).get("sendCount")) for a in attempts]
        if None not in counts:
            return sum(counts)
    retries = _number(row.get("retryCount"))
    return retries + 1 if retries is not None else None


def _proxy(db, session, root, row, scopes):
    scope = row.get("conversationId")
    if not isinstance(scope, str) or scope not in scopes:
        return None
    ts_ms = _timestamp(row.get("timestamp"))
    if ts_ms is None:
        raise ValueError("invalid proxy time")
    model = _label(row.get("requestedModel")) or _label(row.get("model")) or "unknown"
    effort = _label(row.get("requestedEffort")) or "unknown"
    served = _label(row.get("servedModel"))
    duration = row.get("durationMs")
    if isinstance(duration, float) and 0 <= duration < 10**16:
        duration = round(duration)
    status = _number(row.get("status"))
    sends = _sends(row)
    tokens = _tokens(row)
    request = _first(row, "requestId", "request_id", "responseId", "id")
    key = (_key(scope, "request", request) if request else
           _key(scope, ts_ms, duration, model, effort, served, status, sends, tokens))
    fields = (ts_ms, _number(duration), model, effort, served, status, sends,
              int(tokens is not None), *(tokens or (0, 0, 0, 0, 0)))
    insert = """INSERT INTO usage_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(session,request_key) DO NOTHING"""
    prefix = (session, root, scopes[scope])
    added = db.execute(insert, (*prefix, key, *fields)).rowcount
    if added or not request:
        return added
    # First occurrences retain their original key, including records installed
    # before this change. Only a reused ID needs a second, stable key. Compare
    # stored fields so rotating a file cannot charge its old first row again.
    prior = db.execute("""SELECT ts_ms,duration_ms,model,effort,served_model,status,sends,metered,
                          input_tokens,read_tokens,write_tokens,output_tokens,reasoning_tokens
                          FROM usage_requests WHERE session=? AND request_key=?""",
                       (session, key)).fetchone()
    if tuple(prior) == fields:
        return 0
    return db.execute(insert, (*prefix, _key("proxy-attempt", key, fields), *fields)).rowcount


# Long tool outputs are irrelevant to metering. Bound allocations even for
# a single multi-GB line, and never advance the checkpoint past a partial line.
_LINE_LIMIT = 1024 * 1024
_SCOPE = re.compile(rb'"conversationId"\s*:\s*"([0-9a-f]{32})"')


def _anchor(file, offset):
    # Also detect truncate-and-regrow on the same inode. No raw log bytes or
    # full paths are written into the ledger.
    file.seek(max(0, offset - 512))
    return sha256(file.read(min(offset, 512))).digest()


def _tail(db, session, source, thread, path, stats, *, scopes=None, earliest=None, defaults=None):
    try:
        file = Path(path).open("rb") if path else None
    except (OSError, ValueError):
        file = None
    if file is None:
        stats["missing_" + source] += 1
        return
    with file:
        stat = os.fstat(file.fileno())
        snapshot_ms = time.time_ns() // 1_000_000
        key = (session, source, thread)
        old = db.execute("""SELECT device, inode, offset, anchor, model, effort, snapshot_ms
                            FROM usage_offsets WHERE session=? AND source=? AND thread=?""", key).fetchone()
        start = 0
        context = [None, None]
        # A previously unknown child can already have requests in the shared
        # log. Backfill only that log when registration was delayed.
        backfill = old and earliest is not None and earliest <= old[6]
        if (old and not backfill and (stat.st_dev, stat.st_ino) == tuple(old[:2])
                and old[2] <= stat.st_size and _anchor(file, old[2]) == old[3]):
            start = old[2]
            if start == stat.st_size:
                return
            context[:] = old[4:6]
        file.seek(start)
        pos = complete = start
        while pos < stat.st_size:
            line = file.readline(min(_LINE_LIMIT, stat.st_size - pos))
            if not line:
                break
            pos += len(line)
            if not line.endswith(b"\n"):
                while pos < stat.st_size:
                    line = file.readline(min(_LINE_LIMIT, stat.st_size - pos))
                    if not line:
                        break
                    pos += len(line)
                    if line.endswith(b"\n"):
                        complete = pos
                        stats["oversized"] += 1
                        break
                if complete != pos:
                    break
                continue
            complete = pos
            if scopes is None:
                if b'"token_usage_record"' not in line and b'"turn_context"' not in line[:256]:
                    continue
            else:
                match = _SCOPE.search(line)
                if not match or match[1].decode() not in scopes:
                    continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                if scopes is None:
                    added = _rollout(db, session, thread, row, context, defaults)
                else:
                    added = _proxy(db, session, thread, row, scopes)
            except (ValueError, RecursionError):
                stats["invalid_" + source] += 1
                continue
            if added is not None:
                stats[source + "_added" if added else "duplicates"] += 1
        stats["bytes_read"] += pos - start
        if pos < stat.st_size:
            raise OSError("usage log changed during scan")
        if pos != complete:
            stats["pending"] += 1
        db.execute("""INSERT OR REPLACE INTO usage_offsets VALUES(?,?,?,?,?,?,?,?,?,?)""",
                   (*key, stat.st_dev, stat.st_ino, complete, _anchor(file, complete),
                    *context, snapshot_ms))


def _has_resumes(db):
    return db.execute("""SELECT 1 FROM sqlite_master
        WHERE type='table' AND name='usage_dist_resumes'""").fetchone() is not None


def _install_task_cost(db, dist):
    select = _task_cost_select(dist)
    if dist:
        if not _has_resumes(db):
            db.execute("""CREATE TABLE usage_dist_resumes(
                thread TEXT PRIMARY KEY NOT NULL) WITHOUT ROWID""")
            db.execute("INSERT OR IGNORE INTO usage_dist_resumes " + _BOUND_RESUMES)
        installed = db.execute("""SELECT sql FROM sqlite_master
            WHERE type='view' AND name='usage_task_cost'""").fetchone()
        # Never migrate a persistent view, even when a caller uses a shared
        # scratch database for both sessions. Production ledgers are separate.
        if installed and select not in installed[0]:
            if db.execute("SELECT 1 FROM usage_threads WHERE session='ag_toy' LIMIT 1").fetchone():
                return
            db.execute("DROP VIEW usage_task_cost")
    db.execute("CREATE VIEW IF NOT EXISTS usage_task_cost AS\n" + select)


def _sync_resumes(db, jobs, current):
    # A pause may have no agent or rollout. Match the immediate predecessor
    # in the queue, before filtering by metered thread or reporting window.
    # Store only resume flags for this root's threads. Keep them on offline sync.
    if jobs is None or not {"task", "number", "outcome"} <= _columns(jobs, "attempts"):
        return
    waits = set(jobs.execute("SELECT task,number FROM attempts WHERE outcome='user_data_request'"))
    resumed = {t.thread for t in current.values() if t.task and t.attempt and
               (t.task, t.attempt - 1) in waits}
    prior = {tid for tid, in db.execute("SELECT thread FROM usage_dist_resumes") if tid in current}
    db.executemany("DELETE FROM usage_dist_resumes WHERE thread=?", ((tid,) for tid in prior - resumed))
    db.executemany("INSERT INTO usage_dist_resumes VALUES(?)", ((tid,) for tid in resumed - prior))


def dist_interval(db, period):
    """Metered threads in this interval, with all their in-window steps."""
    # A read-only report may run before the first migration.
    prefix = "" if _has_resumes(db) else f"WITH usage_dist_resumes AS ({_BOUND_RESUMES})"
    cursor = db.execute(f"""{prefix}
        SELECT count(DISTINCT CASE WHEN {_DIST_RETRY} THEN thread END) AS retries,
        count(DISTINCT CASE WHEN outcome IN ({FAILED_OUTCOMES_SQL}) THEN thread END) AS failed_attempts,
        coalesce(sum(CASE WHEN outcome IN ({FAILED_OUTCOMES_SQL}) THEN cost_tokens END), 0) AS failed_cost_tokens,
        {_outcome_totals((("blocked", "blocked"), *_DIST_BREAKDOWN))}
        FROM usage_events t WHERE session=? AND ts_ms>=? AND ts_ms<?""", period)
    return dict(zip((field[0] for field in cursor.description), cursor.fetchone(), strict=True))


def sync(db, *, session, thread, state_path, usage_path, jobs_path=None):
    """Update one approved thread tree. Return only integer diagnostic counts.

    Uses a savepoint so a caller's existing transaction stays open. Standalone
    calls commit atomically. Missing log files leave their checkpoints intact.
    bytes_read measures sequential log bytes, excluding checkpoint probes.
    """
    if session not in ("ag_toy", "ag_toy_dist_run") or not _label(thread) or not _ID.fullmatch(thread):
        raise ValueError("expected an approved session and parent thread ID")
    stats = dict(threads=0, rollout_added=0, proxy_added=0, bytes_read=0, duplicates=0,
                 missing_rollout=0, missing_proxy=0, invalid_rollout=0, invalid_proxy=0,
                 oversized=0, pending=0)
    db.execute("SAVEPOINT usage_sync")
    try:
        # executescript would commit the caller's other work.
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
        _install_task_cost(db, session == "ag_toy_dist_run")
        with ExitStack() as stack:
            state = stack.enter_context(_read_only(state_path))
            jobs = query = None
            if session == "ag_toy_dist_run" and jobs_path is not None:
                jobs = stack.enter_context(_read_only(jobs_path))
                jobs.execute("BEGIN")
                query = _job_query(jobs)
            previous = {row[2]: _Thread(*row) for row in db.execute(
                "SELECT * FROM usage_threads WHERE session=?", (session,))}
            current = {tid: t for tid, t in previous.items() if t.root_thread == thread}
            paths = {}
            earliest = None
            for row in _threads(state, thread):
                tid, path = row[:2]
                if not _label(tid) or not _ID.fullmatch(tid):
                    continue
                current[tid] = _describe(session, thread, row, previous.get(tid), offline=jobs is None)
                if tid not in previous:
                    created = current[tid].created_ms or 0
                    earliest = created if earliest is None else min(earliest, created)
                paths[tid] = path
            if jobs is not None:
                sources = group_sources(jobs)
                # A receipt may close after state stops listing the thread.
                # Refresh retained bindings before grouping, without rereading usage.
                for tid, meta in current.items():
                    if meta.kind != "child":
                        continue
                    binding = _assignment(jobs, query, tid)
                    if binding:
                        task, attempt, outcome, job_role, track = binding
                        meta = meta._replace(task=task, attempt=attempt, outcome=outcome,
                                             role=job_role or meta.role, track=track)
                    if meta.task:
                        current[tid] = meta._replace(topic=sources.get(meta.task, meta.task))
            if session == "ag_toy_dist_run":
                _sync_resumes(db, jobs, current)
        if thread not in paths:
            raise ValueError("parent thread missing from state database")
        if session == "ag_toy":
            _direction_panels(current)
        _save_threads(db, current, previous)
        stats["threads"] = len(paths)
        scopes = {sha256(tid.encode()).hexdigest()[:32]: tid for tid in current}
        for tid, path in paths.items():
            meta = current[tid]
            _tail(db, session, "rollout", tid, path, stats, defaults=(meta.model, meta.effort))
        _tail(db, session, "proxy", thread, usage_path, stats, scopes=scopes, earliest=earliest)
        db.execute("RELEASE usage_sync")
    except BaseException:
        db.execute("ROLLBACK TO usage_sync")
        db.execute("RELEASE usage_sync")
        raise
    return stats
