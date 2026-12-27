"""Build a private, offline snapshot of one study on a caller-owned connection.

Each sync replaces only the selected session. Missing text is 'unknown', missing
sample sizes are NULL, and ag2_outputs is a JSON array. A blank topic_id on a
document or dataset link means study-wide. Markdown contributes references,
public accession mentions and explicitly labelled categories, never prose.
Look up research_topic_sources for the fields that need reading in context.

An optional study_root/research_ledger.json holds short public metadata.
Pass metadata_path to use a separate private JSON file for this session in
place of the study-local file. Both inputs are read-only. This example uses
invented identifiers.

    {"topics": [{"topic_id": "baseline"},
                {"topic_id": "example", "question": "Does the rank transfer?",
                 "track": "method", "ag2_outputs": ["CAGE"],
                 "depends_on": ["baseline"]}],
     "datasets": [{"dataset_id": "GSE000000", "topic_id": "example",
                   "assay": "CAGE", "sample_size": 15, "access": "open",
                   "availability": "available", "uses": "evaluation",
                   "training_eligibility": "unknown"}]}

Topic entries add or override named fields. A dataset entry without topic_id
overrides those fields in the study-wide inventory. Topic-specific entries
add evidence to the consensus. Conflicting claims remain on the individual
links and yield 'unknown' (or NULL) in the inventory. No source is fetched.

Topic fields are topic_id, depends_on (list), ag2_outputs (list of head IDs),
role, question, hypotheses, track, data_type, software, model, result, disposition,
status, previous_decisions, hold_reason, reopen_condition, ag2_connection,
expected_contribution and decision_impact. Dataset fields are dataset_id,
topic_id, source, data_type, species, assay, sample_size, access, availability,
overlap, training_eligibility and uses. Sample availability labels include
available, partial, metadata_only, unavailable and unknown. These are examples,
independent of access restrictions, observed use and training eligibility.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

_UNKNOWN = "unknown"
_DIST = "ag_toy_dist_run"
_ROOTS = {"ag_toy": "ag2_output_discovery", _DIST: "ag2_output_discover_dist"}
_TYPES = {"observational", "prediction", "synthetic", "literature", "mixed", _UNKNOWN}
_TRACKS = {"model", "discovery", "method", "interpretation", "resource", _UNKNOWN}
_HEADS = {
    "RNA_SEQ", "CAGE", "BULK_GENE_EXPRESSION", "SC_GENE_EXPRESSION",
    "SC_GENE_EXPRESSION_DENOISED", "SC_ATAC", "SPLICE_SITES", "SPLICE_SITE_USAGE",
    "SPLICE_JUNCTIONS", "DNASE", "ATAC", "CHIP_HISTONE", "CHIP_TF", "METHYLATION",
    "CONTACT_MAPS",
}
_TOPIC = (
    "role", "question", "hypotheses", "ag2_outputs", "track", "data_type", "software",
    "model", "result", "disposition", "status", "previous_decisions", "hold_reason",
    "reopen_condition", "ag2_connection", "expected_contribution", "decision_impact",
)
_FACTS = (
    "data_type", "species", "assay", "sample_size", "access", "availability",
    "overlap", "training_eligibility", "uses",
)
# Fixed column names only. Source rows are always bound parameters.
_COLUMNS = {
    "topics": ("topic_id", "kind", "source_path", "source_locator", *_TOPIC),
    "datasets": ("dataset_id", "source", *_FACTS),
    "documents": ("path", "kind", "topic_id"),
    "dependencies": ("topic_id", "depends_on"),
    "topic_sources": ("topic_id", "field", "locator"),
    "dataset_links": ("dataset_id", "topic_id", "relation", "locator", *_FACTS),
}
_KEYS = {"topics": 1, "datasets": 1, "documents": 1, "dataset_links": 4}
_MAX_BYTES = 4 * 1024 * 1024
# Do not preserve paths, interactive session IDs or credential-shaped strings.
_SENSITIVE = (
    r"(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|"
    r"(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|(?:AKIA|ASIA)[a-z0-9]{16})|"
    r"(?:^|[^a-z0-9])(?:sessions?|thread|agent|ticket|token|secret|credentials?|"
    r"cookie|password|passwd|authorization|bearer|api[ _-]?key|private|restricted_data|"
    r"patient[ _-]?id|donor[ _-]?id|sample[ _-]?id)(?:$|[^a-z0-9])|"
    r"@|://|[/\\](?:home|tmp|root|users|mnt|var)[/\\]|[\\<>])"
)
_PRIVATE = re.compile(_SENSITIVE + r"|[0-9a-f]{24,}|[a-z0-9_+=]{48,}", re.I)
_TASK_PRIVATE = re.compile(_SENSITIVE + r"|[0-9a-f]{24,}", re.I)
_PEER_ID = re.compile(r"parallel-(?:opus|fable)-[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_UNSAFE_NAME = re.compile(
    r"(?i)(?:^|[._-])(?:raw|restricted|sensitive|auth|logs?|cache|keys?|secrets?|env)(?:$|[._-])"
)


def _task_id(value) -> bool:
    """Queue slugs may use all 96 characters. Only reserved peers carry digests."""
    return (isinstance(value, str) and _ID.fullmatch(value) is not None
            and (_PEER_ID.fullmatch(value) is not None or not _TASK_PRIVATE.search(value)))


def _name(value) -> bool:
    return (isinstance(value, str) and _ID.fullmatch(value) is not None
            and not _PRIVATE.search(value) and not _UNSAFE_NAME.search(value))


def _text(value) -> str:
    """Only short, single-line values from structured metadata may be copied."""
    if isinstance(value, list):
        items = [_text(v) for v in value if isinstance(v, str)]
        value = " | ".join(v for v in items if v != _UNKNOWN)
    if not isinstance(value, str) or not 0 < len(value) <= 384:
        return _UNKNOWN
    value = value.strip()
    if (not value or not value.isprintable() or _PRIVATE.search(value)
            or re.search(r"(?:^|[\s=:(])(?:[~/]|\.\.?/)|[{}\x60]", value)
            or value.lower() in {"unknown", "n/a", "null", "?", "na"}):
        return _UNKNOWN
    return " ".join(value.split())


def _strings(value):
    return [s for s in value if isinstance(s, str)] if isinstance(value, list) else []


def _topic_value(key, value):
    if key == "ag2_outputs":
        return json.dumps(sorted(set(_strings(value)) & _HEADS))
    value = _text(value)
    if key in {"track", "data_type"}:
        allowed = _TRACKS if key == "track" else _TYPES
        return value.lower() if value.lower() in allowed else _UNKNOWN
    return value


def _regular(path):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path


def _read(path):
    """The caller has selected a summary or inventory by location and name."""
    if not _regular(path):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
            return None
        data = f.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES or b"\0" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _children(folder, *, tasks=None):
    if not folder.is_symlink() and folder.is_dir():
        for child in sorted(folder.iterdir()):
            # Only experiment directories matching a previously validated queue
            # row can use the task exception. Filenames keep the ordinary filter.
            valid = (_name(child.name) if tasks is None else
                     child.name in tasks and not _UNSAFE_NAME.search(child.name))
            if valid and not child.is_symlink():
                yield child


# Study accessions only. Do not turn a DOI, PMID, chromosome, unit count or a
# generic alphanumeric token in text into a dataset.
_REPOSITORIES = {
    "GEO": r"G(?:SE|SM|DS)\d+",
    "BioProject": r"PRJ(?:NA|EB|DB|CA)\d+",
    "SRA": r"[SED]R[APRX]\d+",
    "ENCODE": r"ENC(?:SR|FF)\d{3}[A-Z]{3}",
    "ArrayExpress": r"E-(?:MTAB|GEOD)-\d+",
    "ProteomeXchange": r"PXD\d+",
    "MassIVE": r"MSV\d+",
    "PDC": r"PDC\d+",
    "dbGaP": r"PHS\d+(?:\.V\d+\.P\d+)?",
    "EGA": r"EGA[SD]\d+",
    "Synapse": r"SYN\d{5,}",
}
_ACCESSION = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(_REPOSITORIES.values()) + r")(?![a-z0-9])",
    re.I | re.ASCII,
)


def _ids(value):
    if not isinstance(value, str):
        return set()
    ids = {m.group().upper() for m in _ACCESSION.finditer(value)}
    if ids and _PRIVATE.search(value.replace("https://", "")):
        return set()
    return ids


def _source(dataset_id):
    for name, pattern in _REPOSITORIES.items():
        if re.fullmatch(pattern, dataset_id):
            return name
    return _UNKNOWN


def _public_id(value):
    """A short named dataset is also valid in explicitly typed source fields."""
    if isinstance(value, str):
        value = value.strip()
        if _ACCESSION.fullmatch(value):
            return value.upper()
        if (_text(value) != _UNKNOWN and re.fullmatch(r"[A-Za-z][A-Za-z0-9_. -]{1,63}", value)
                and not _UNSAFE_NAME.search(value)):
            return value
    return None


def _facts(row):
    def get(*keys):
        for key in keys:
            if key in row:
                return row[key]

    def flag(key):
        return str(get(key)).lower() in {"yes", "true", "1"}

    species = _text(get("species", "taxon", "organism"))
    if species == _UNKNOWN and flag("human"):
        species = "Homo sapiens"
    size = str(get("sample_size", "series_samples", "samples", "n_samples")).strip()
    eligibility = get("training_eligibility", "training_eligible")
    if isinstance(eligibility, bool):
        eligibility = "yes" if eligibility else "no"
    access = _text(get("access", "access_level"))
    if flag("restricted"):
        access = "restricted"
    availability = _text(get("availability", "available"))
    if availability == _UNKNOWN and str(get("status")).lower().startswith("public on "):
        availability = "public"
    return (
        _topic_value("data_type", get("data_type", "material_type")), species,
        _text(get("assay", "assay_type")), int(size) if re.fullmatch(r"[0-9]{1,15}", size) else None,
        access, availability, _text(get("overlap", "sample_overlap")), _text(eligibility),
        _text(get("uses", "use")),
    )


_EMPTY = _facts({})


class _Snapshot:
    def __init__(self):
        self.topics = {}
        self.documents = {}
        self.doc_refs = set()
        self.dependencies = set()
        self.topic_sources = set()
        self.links = {}
        self.overrides = {}

    def topic(self, key, kind, path, locator):
        defaults = {k: "[]" if k == "ag2_outputs" else _UNKNOWN for k in _TOPIC}
        return self.topics.setdefault(key, dict(kind=kind, source_path=path,
                                                source_locator=locator, **defaults))

    def set_field(self, key, field, value, locator):
        normalized = _topic_value(field, value)
        if normalized not in (_UNKNOWN, "[]"):
            self.topics[key][field] = normalized
        self.topic_sources.add((key, field, locator))

    def link(self, dataset_id, key, relation, locator, facts=_EMPTY):
        self.links[dataset_id, key, relation, locator] = facts

    def mention(self, value, key, relation, locator):
        ids = _ids(value)
        if not ids and relation == "declared" and (named := _public_id(value)):
            ids.add(named)
        for dataset_id in sorted(ids):
            self.link(dataset_id, key, relation, locator)

    def datasets(self):
        # A mention adds no facts. Maintain a conflict even after later repeats.
        records = {}
        for (dataset_id, *_), facts in self.links.items():
            if dataset_id not in records:
                records[dataset_id] = [set() for _ in _FACTS]
            for values, fact, missing in zip(records[dataset_id], facts, _EMPTY):
                if fact != missing:
                    values.add(fact)
        for dataset_id, fields in records.items():
            override = self.overrides.get(dataset_id, {})
            facts = [override.get(k, next(iter(values)) if len(values) == 1 else missing)
                     for k, values, missing in zip(_FACTS, fields, _EMPTY)]
            yield dataset_id, override.get("source", _source(dataset_id)), *facts

    def rows(self):
        # Untrusted input strings are matched against the index, never opened.
        self.topic_sources.update(ref for ref in self.doc_refs if ref[2] in self.documents)
        return {
            "topics": [(key, *(topic[k] for k in _COLUMNS["topics"][1:]))
                       for key, topic in self.topics.items()],
            "datasets": list(self.datasets()),
            "documents": [(path, *info) for path, info in self.documents.items()],
            "dependencies": sorted(self.dependencies),
            "topic_sources": sorted(self.topic_sources),
            "dataset_links": [(*key, *facts) for key, facts in self.links.items()],
        }


_INVENTORY = re.compile(
    r"(?i)(?:[a-z0-9_-]+_accessions|accessions|datasets?|public_datasets|dataset_inventory|"
    r"public_sources|inventory|geo_catalog|series)\.(?:tsv|csv)"
)
_ID_KEYS = ("accession", "dataset_id", "source_id", "acc", "geo", "series", "dataset", "id")
_SUMMARIES = {
    "readme.md", "progress.md", "summary.md", "report.md", "results.md", "reading.md",
    "biology.md", "decision.md", "decisions.md", "withdrawn.md", "recheck.md", "correction.md",
}
_NOTES = {
    "datasets.md", "sources.md", "materials.md", "decision.md", "next.md", "question.md",
    "questions.md", "results.md", "result.md", "conclusion.md", "hypotheses.md", "summary.md",
}
_SECTIONS = {
    "question": r"질문|연구 문제|(?:는가|인가|일까|하나|되나|[?？])$|\bquestion\b",
    "hypotheses": r"가설|\bhypothes[ie]s\b",
    "result": r"결과|결론|관찰|\b(?:results?|conclusion|findings?)\b",
    "previous_decisions": r"결정|판단|판정|\bdecisions?\b",
    "hold_reason": r"보류|중단|\b(?:hold|held|blocked|defer)\b",
    "reopen_condition": r"재개|번복|재검토|뒤집|\b(?:reopen|reversal)\b",
    "ag2_connection": r"AG2|AlphaGenome",
    "software": r"소프트웨어|\bsoftware\b",
    "model": r"모델|\bmodel\b",
}
_LABELS = {
    "track": "track", "primary_track": "track", "연구_트랙": "track",
    "data_type": "data_type", "material_type": "data_type", "자료_유형": "data_type",
    "ag2_outputs": "ag2_outputs", "ag2_output": "ag2_outputs", "ag2_출력": "ag2_outputs",
    "status": "status", "상태": "status",
}
_STATES = {"held", "active", "complete", "done", "blocked", "negative", "withdrawn",
           "paused", "pending", "failed", "queued", "closed", "보류", "중단", "완료"}


def _label(s):
    return s.strip().strip("*").strip().lower().replace(" ", "_").replace("-", "_")


def _inventory_row(snapshot, row, key, locator):
    for column in _ID_KEYS:
        if not row.get(column):
            continue
        value = row[column]
        ids = _ids(value)
        if not ids and column in {"dataset_id", "source_id"} and (named := _public_id(value)):
            ids.add(named)
        # Don't apply one row's sample count to multiple possible cohorts.
        for dataset_id in sorted(ids):
            snapshot.link(dataset_id, key, "inventory", locator, _facts(row) if len(ids) == 1 else _EMPTY)
        if ids:
            return ids
    return set()


def _inventory(snapshot, path, key, text):
    rows = csv.reader(io.StringIO(text), delimiter="\t" if path.lower().endswith(".tsv") else ",")
    columns = [_label(k) for k in next(rows, ())]
    if not set(columns).intersection(_ID_KEYS) or len(set(columns)) != len(columns):
        return
    for values in rows:
        if len(values) == len(columns):
            _inventory_row(snapshot, dict(zip(columns, values)), key, f"{path}#L{rows.line_num}")


def _markdown(snapshot, path, key, text):
    seen, refs = set(), set()
    columns = []
    fenced = False
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not line or len(line) > 8192:
            columns = []
            continue
        locator = f"{path}#L{n}"
        if line.startswith("|"):
            cells = line.strip("|").split("|")
            if not columns:
                columns = [_label(v) for v in cells]
            elif len(cells) == len(columns) and set(columns).intersection(_ID_KEYS):
                row = dict(zip(columns, (v.strip() for v in cells)))
                seen.update(_inventory_row(snapshot, row, key, locator))
        else:
            columns = []
        for dataset_id in sorted(_ids(line) - seen):
            snapshot.link(dataset_id, key, "mention", locator)
            seen.add(dataset_id)
        if not key:
            continue
        if line.startswith(("#", "**")) or n == 1:
            for field, pattern in _SECTIONS.items():
                if field not in refs and re.search(pattern, line, re.I):
                    snapshot.topic_sources.add((key, field, locator))
                    refs.add(field)
        if ":" not in line:
            continue
        label, value = line.lstrip("- ").split(":", 1)
        label = _label(label)
        field = _LABELS.get(label)
        if not field or snapshot.topics[key]["source_path"] != path:
            if label in _TOPIC or label in ("hypothesis", "research_question"):
                field = {"hypothesis": "hypotheses", "research_question": "question"}.get(label, label)
                snapshot.topic_sources.add((key, field, locator))
            continue
        value = value.strip(" *\x60")
        if field == "ag2_outputs":
            value = re.split(r"[, /|\x60]+", value)
        elif field == "status" and value.lower() not in _STATES:
            continue
        snapshot.set_field(key, field, value, locator)


def _documents(snapshot, root, dist):
    def add(file, key="", *, reference_only=False):
        if not _regular(file):
            return
        path = file.relative_to(root).as_posix()
        inventory = _INVENTORY.fullmatch(file.name)
        snapshot.documents[path] = ("inventory" if inventory else "summary", key)
        if reference_only:
            return
        text = _read(file)
        if text is not None:
            if inventory:
                _inventory(snapshot, path, key, text)
            else:
                _markdown(snapshot, path, key, text)

    for child in _children(root):
        if child.is_file():
            if child.name.lower() in _SUMMARIES or _INVENTORY.fullmatch(child.name):
                add(child)
            continue
        if not child.is_dir():
            continue
        if child.name in {"reports", "findings", "hypotheses", "reviews", "literature"}:
            for file in _children(child):
                if file.suffix.lower() == ".md":
                    add(file, reference_only=child.name in {"reports", "reviews"})
                elif _INVENTORY.fullmatch(file.name):
                    add(file)
                elif child.name == "literature" and file.is_dir():
                    for table in _children(file):
                        if _INVENTORY.fullmatch(table.name):
                            add(table)
        elif dist:
            if child.name == "experiments":
                for folder in _children(child, tasks=snapshot.topics):
                    for report in _children(folder):
                        if report.name.lower() in _SUMMARIES:
                            add(report, folder.name, reference_only=True)
                        elif report.name.isdigit() and report.is_dir():
                            file = report / "report.md"
                            if file.is_file():
                                add(file, folder.name, reference_only=True)
        elif child.name not in {"data", "database", "scripts", "source", "results", "tools", "config"}:
            docs = [f for f in _children(child) if f.name.lower() in _SUMMARIES and _regular(f)]
            if not docs:
                continue
            first = next((f for f in docs if f.name.lower() == "readme.md"), docs[0])
            path = first.relative_to(root).as_posix()
            key = child.name
            snapshot.topic(key, "topic", path, path + "#L1")
            for file in docs:
                add(file, key)
            for folder in (child, child / "sources", child / "notes"):
                for file in _children(folder):
                    if _INVENTORY.fullmatch(file.name) or (
                            folder.name == "notes" and file.name.lower() in _NOTES):
                        add(file, key)


def _object(value):
    try:
        obj = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid research metadata JSON") from None
    if not isinstance(obj, dict):
        raise ValueError("expected a research metadata object")
    return obj


def _task(snapshot, path, key, state, spec, result, hold):
    base = f"{path}#tasks/{key}"
    snapshot.topic(key, "task", path, base)
    snapshot.set_field(key, "status", state, base + "/state")
    for field, names in {
        "role": ("role",), "question": ("research_question", "question"),
        "hypotheses": ("hypotheses", "hypothesis"), "ag2_outputs": ("heads",),
        "track": ("track",), "data_type": ("data_type",), "software": ("software",),
        "model": ("model",), "ag2_connection": ("ag2_connection",),
        "expected_contribution": ("expected_contribution",), "decision_impact": ("decision_impact",),
        "previous_decisions": ("previous_decisions",), "reopen_condition": ("reopen_condition",),
    }.items():
        for name in names:
            if spec.get(name):
                snapshot.set_field(key, field, spec[name], base + "/spec/" + name)
                break
    for dep in _strings(spec.get("after")):
        if _task_id(dep):
            snapshot.dependencies.add((key, dep))
    inputs = spec.get("inputs")
    for file in inputs if isinstance(inputs, dict) else _strings(inputs):
        snapshot.doc_refs.add((key, "input", file))
    for field in ("question", "research_question"):
        snapshot.mention(spec.get(field), key, "mention", base + "/spec/" + field)
    for i, source in enumerate(_strings(spec.get("data_sources"))):
        snapshot.mention(source, key, "declared", f"{base}/spec/data_sources/{i}")
    for field in ("summary", "disposition", "hypotheses", "previous_decisions", "decision_impact",
                  "software", "model", "hold_reason", "reopen_condition"):
        if result.get(field):
            snapshot.set_field(key, "result" if field == "summary" else field,
                               result[field], base + "/result/" + field)
    if hold:
        snapshot.set_field(key, "hold_reason", hold, f"{path}#task_holds/{key}/reason")
    snapshot.mention(result.get("summary"), key, "mention", base + "/result/summary")
    for i, source in enumerate(_strings(result.get("sources"))):
        snapshot.doc_refs.add((key, "source", source))
        snapshot.mention(source, key, "mention", f"{base}/result/sources/{i}")
    candidate = result.get("candidate")
    if isinstance(candidate, dict) and isinstance(candidate.get("evidence"), list):
        for i, item in enumerate(candidate["evidence"]):
            if not isinstance(item, dict):
                continue
            locator = f"{base}/result/candidate/evidence/{i}"
            ids = _ids(item.get("source"))
            if len(ids) != 1:
                snapshot.mention(item.get("source"), key, "mention", locator)
                continue
            kind = item.get("kind")
            facts = dict(item)
            if kind == "model_prediction":
                facts["data_type"] = "prediction"
            elif kind in ("observation", "independent_replication"):
                facts["data_type"] = "observational"
                if item.get("training") is True:
                    facts["uses"] = "training"
            else:
                snapshot.mention(item.get("source"), key, "mention", locator)
                continue
            snapshot.link(ids.pop(), key, "evidence", locator, _facts(facts))


def _jobs(snapshot, path, source):
    for suffix in ("", "-wal", "-shm", "-journal"):
        file = Path(str(path) + suffix)
        if file.is_symlink() or ((not suffix or file.exists()) and not _regular(file)):
            raise ValueError("unsafe jobs database")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("BEGIN")
        tables = {name for name, in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('tasks','task_holds')"
        )}
        if "tasks" not in tables:
            raise ValueError("missing jobs table")
        holds = dict(con.execute("SELECT task, reason FROM task_holds")) if "task_holds" in tables else {}
        for key, state, spec, result in con.execute("SELECT id, state, spec, result FROM tasks"):
            if _task_id(key):
                _task(snapshot, source, key, state, _object(spec),
                      _object(result) if result else {}, holds.get(key))


def _curate(snapshot, file, source):
    if not file.exists() and not file.is_symlink():
        return
    text = _read(file)
    if text is None:
        raise ValueError("unsafe research_ledger.json")
    records = _object(text)
    if records.keys() - {"topics", "datasets"} or any(
        not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows)
        for rows in records.values()
    ):
        raise ValueError("expected topics and datasets arrays")
    def valid_topic(key):
        return _name(key) or (isinstance(key, str) and snapshot.topics.get(key, {}).get("kind") == "task")

    seen = set()
    for i, row in enumerate(records.get("topics", [])):
        key = row.get("topic_id")
        locator = f"{source}#/topics/{i}"
        if (not valid_topic(key) or key in seen or row.keys() - set(_TOPIC) - {"topic_id", "depends_on"}
                or not isinstance(row.get("depends_on", []), list)):
            raise ValueError(f"invalid topic at {locator}")
        seen.add(key)
        snapshot.topic(key, "topic", source, locator)
        for field in _TOPIC:
            if field in row:
                if field == "ag2_outputs" and (not isinstance(row[field], list) or any(
                        not isinstance(h, str) or h not in _HEADS for h in row[field])):
                    raise ValueError(f"invalid ag2_outputs at {locator}")
                value = _topic_value(field, row[field])
                if value in (_UNKNOWN, "[]") and row[field] not in (_UNKNOWN, []):
                    raise ValueError(f"invalid {field} at {locator}")
                snapshot.topics[key][field] = value
                snapshot.topic_sources.add((key, field, locator + "/" + field))
        for dep in row.get("depends_on", []):
            if not valid_topic(dep) or dep == key:
                raise ValueError(f"invalid dependency at {locator}")
            snapshot.dependencies.add((key, dep))
    for i, row in enumerate(records.get("datasets", [])):
        dataset_id, key = _public_id(row.get("dataset_id")), row.get("topic_id", "")
        locator = f"{source}#/datasets/{i}"
        if (not dataset_id or not isinstance(key, str) or (key and key not in snapshot.topics)
                or row.keys() - set(_FACTS) - {"dataset_id", "topic_id", "source"}):
            raise ValueError(f"invalid dataset at {locator}")
        facts = _facts(row)
        snapshot.link(dataset_id, key, "curated", locator, facts)
        override = snapshot.overrides.setdefault(dataset_id, {})
        for field, value in zip((*_FACTS, "source"), (*facts, _text(row.get("source")))):
            if field not in row:
                continue
            if value in (None, _UNKNOWN) and row[field] != _UNKNOWN:
                raise ValueError(f"invalid {field} at {locator}")
            if not key or field == "source":
                if field in override and override[field] != value:
                    raise ValueError(f"conflicting {field} at {locator}")
                override[field] = value


def _replace(db, session, tables):
    # A savepoint composes with the caller's transaction. Avoid executescript,
    # which would commit unrelated changes even if the import then failed.
    db.execute("SAVEPOINT research_sync")
    try:
        for name, columns in _COLUMNS.items():
            table = "research_" + name
            fields = ", ".join(c + (" INTEGER" if c == "sample_size" else " TEXT NOT NULL")
                               for c in columns)
            keys = ", ".join(columns[:_KEYS.get(name, len(columns))])
            db.execute(f"CREATE TABLE IF NOT EXISTS {table} (session TEXT NOT NULL, {fields}, "
                       f"PRIMARY KEY (session, {keys})) WITHOUT ROWID")
            db.execute(f"DELETE FROM {table} WHERE session=?", (session,))
            params = ",".join("?" for _ in range(len(columns) + 1))
            db.executemany(f"INSERT INTO {table} (session,{','.join(columns)}) VALUES ({params})",
                           ((session, *row) for row in tables[name]))
        db.execute("CREATE INDEX IF NOT EXISTS research_by_topic "
                   "ON research_dataset_links (session,topic_id,relation)")
        db.execute("RELEASE research_sync")
    except BaseException:
        db.execute("ROLLBACK TO research_sync")
        db.execute("RELEASE research_sync")
        raise


def sync(db: sqlite3.Connection, *, session, study_root, jobs_path=None,
         metadata_path=None) -> dict[str, int]:
    """Atomically refresh this session and return the six table row counts.

    Standalone calls commit. An existing caller transaction stays open. The
    distributed queue defaults to study_root/database/jobs.sqlite3 and must
    exist. metadata_path selects one optional per-session JSON file. When set,
    the study-local fallback is ignored, including if that external file is
    absent. Its physical path is never persisted.
    """
    if session not in _ROOTS:
        raise ValueError("unknown research session")
    root = Path(os.path.abspath(study_root))
    if (root.resolve() != root or not root.is_dir()
            or (root.name in _ROOTS.values() and root.name != _ROOTS[session])):
        raise ValueError("unsafe or mismatched study root")
    snapshot = _Snapshot()
    if session == _DIST:
        default_jobs = root / "database/jobs.sqlite3"
        path = Path(os.path.abspath(jobs_path)) if jobs_path is not None else default_jobs
        _jobs(snapshot, path, "database/jobs.sqlite3" if path == default_jobs else "jobs")
    _documents(snapshot, root, session == _DIST)
    if metadata_path is None:
        _curate(snapshot, root / "research_ledger.json", "research_ledger.json")
    else:
        _curate(snapshot, Path(os.path.abspath(metadata_path)), "metadata")
    tables = snapshot.rows()
    _replace(db, session, tables)
    return {name: len(rows) for name, rows in tables.items()}
