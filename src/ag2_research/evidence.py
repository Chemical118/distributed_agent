"""Offline validation of one claim per candidate. Only the following keys are accepted.

* id (stable ID), claim (text), ncbi_checked (literal True), limitations
  (nonempty list of texts), evidence (nonempty list), checks (optional dict).
* Each evidence item has a unique id, kind, source (NCBI accession, bare DOI
  or stable HTTPS URL), path (root-relative POSIX file), sha256 (64 hex
  digits) and locator (e.g. "Table 2, rows 4-8"). IDs start with an ASCII
  letter or digit and allow up to 128 ASCII letters, digits, . _ : or -.
  Paths use up to 64 nonhidden components of ASCII letters, digits, _ -
  and interior spaces or dots. Files must be nonempty, with no symlinks.
* observation and independent_replication also require cohort (canonical ID of
  the original participant pool, shared across ALL splits, or unknown when
  unverifiable) and result, one of
  unknown, measured_null, positive, negative. Use a common endpoint and direction
  across the claim. Only observations may set training=True (default False).
  Training rows describe inputs and never substantiate checks.
* Other kinds are prior, model_prediction and review. These have no measured
  result. model_prediction requires origin ag2_api, ag2_atlas or other.
  API/Atlas outputs must be declared as predictions and cannot be training data
  or stand in for a measured result, even under a second ID.
* checks maps each passed check below to the ID of an item documenting it at
  its locator. Omit failed or pending checks. A close_prior cites a prior,
  independent_review cites a review by a separate validation agent or a human,
  new_cohort and generalization cite independent_replication, all others cite
  observations or replications. One artifact may document multiple checks.

Rubric (100 points)
  novelty 25 = close_prior comparison 10 + novel_difference beyond it 15
  biological_importance 20 = demonstrated biological relevance
  replication 20 = new_cohort with matching measured result
  alternative_explanations 15 = controls 10 + falsification test survived 5
  ag2_value 10 = ag2_gain over baseline with an AG2 prediction on file
  generalization 10 = demonstrated transfer in an independent cohort
                      (also requires new_cohort)

Eligibility requires >=80, close_prior, controls, untouched holdout, leakage
audit passed (leakage), selection accounted for (selection), multiplicity
handled (multiplicity), new_cohort, falsification and independent_review.
Replication needs a measured discovery, a known distinct cohort, source and file
digest from every observation including training, and concordant measurements.
Unknown is never a measured null. Review requires a separate artifact. URLs
are compared by host and path, ignoring query/fragment except NCBI accessions.

This checks structure and local bytes under a trusted POSIX data directory.
Source identity, cohort labels, NCBI search, locator contents and passed checks
are attestations for audit. No network requests or submitted scores are used.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

__all__ = ["validate_candidate"]

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_ACCESSION = re.compile(
    r"(?:GSE|GSM|GDS|GPL|[SED]R[APRSX]|PRJ[DEN][A-Z]|SAM[END][A-Z]?|PMC)[0-9]+",
    re.ASCII | re.I,
)
_DOI = re.compile(r"10\.[0-9]{4,9}/[-._;()/:A-Za-z0-9]+")
_OBS = "observation"
_REP = "independent_replication"
_EMPIRICAL = {_OBS, _REP}
_GATES = (
    "close_prior",
    "controls",
    "holdout",
    "leakage",
    "new_cohort",
    "selection",
    "multiplicity",
    "falsification",
    "independent_review",
)
_CHECKS = set(_GATES) | {
    "novel_difference",
    "biological_importance",
    "ag2_gain",
    "generalization",
}
_ALLOWED_KINDS = {
    "close_prior": {"prior"},
    "independent_review": {"review"},
    "new_cohort": {_REP},
    "generalization": {_REP},
}


@dataclass(frozen=True)
class _Evidence:
    kind: str
    source: str
    digest: str
    cohort: str = ""
    result: str = "unknown"
    training: bool = False
    origin: str = ""


def _fields(obj: dict, required: set[str], optional: set[str]) -> None:
    if type(obj) is not dict or any(type(k) is not str for k in obj):
        raise ValueError("expected a dictionary with string keys")
    if missing := required - obj.keys():
        raise ValueError(f"missing field: {min(missing)}")
    if obj.keys() - required - optional:
        raise ValueError("unexpected field or check")


def _text(value: str, field: str) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 8192
        or not value.strip()
        or not value.isprintable()
    ):
        raise ValueError(f"{field} must be nonempty printable text")
    return value


def _id(value: str) -> str:
    if not _ID.fullmatch(_text(value, "id")):
        raise ValueError("invalid stable ID")
    return value


def _source(value: str) -> str:
    """Normalize common aliases for comparison, without resolving any URL."""
    value = _text(value, "source")
    if _ACCESSION.fullmatch(value) or _DOI.fullmatch(value):
        return value.lower()
    if (
        not value.isascii()
        or re.search(r'[\s\\<>"{}|^`]|%(?![0-9A-Fa-f]{2})', value)
        or not unquote(value, errors="strict").isprintable()
    ):
        raise ValueError("invalid source")
    url = urlsplit(value)
    host = url.hostname or ""
    if (
        url.scheme != "https"
        or url.netloc.lower() != host
        or "." not in host
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )
        or not url.path.strip("/")
    ):
        raise ValueError("source must be an accession, DOI or stable HTTPS URL")
    path = unquote(url.path).rstrip("/").lower()
    if host in {"doi.org", "dx.doi.org"}:
        if not _DOI.fullmatch(path[1:]):
            raise ValueError("invalid DOI URL")
        return path[1:]
    if host == "ncbi.nlm.nih.gov" or host.endswith(".ncbi.nlm.nih.gov"):
        for part in re.split(r"[/=?&]", path + "?" + unquote(url.query)):
            if _ACCESSION.fullmatch(part):
                return part.lower()
    return host + path


def _digest(root: Path, path: str) -> str:
    # Pin each parent directory while opening the next component. A preceding
    # resolve()/is_relative_to() check alone would race a symlink replacement.
    parts = _text(path, "path").split("/")
    if len(parts) > 64 or any(
        not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_. -]{0,254}", p) for p in parts
    ):
        raise ValueError("unsafe relative path")
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW
        directory = os.open(root, flags | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                raise ValueError("expected a nonempty regular file")
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, AttributeError) as exc:
        raise ValueError("cannot safely read evidence file") from exc


def _item(row: dict, root: Path, cache: dict[str, str]) -> _Evidence:
    kind = _text(row.get("kind"), "kind")
    required = {"id", "kind", "source", "path", "sha256", "locator"}
    if kind in _EMPIRICAL:
        required.update({"cohort", "result"})
    elif kind == "model_prediction":
        required.add("origin")
    elif kind not in {"prior", "review"}:
        raise ValueError("invalid evidence kind")
    _fields(row, required, {"training"})
    _text(row["locator"], "locator")
    source = _source(row["source"])
    training = row.get("training", False)
    if type(training) is not bool or (training and kind != _OBS):
        raise ValueError("only observations may be training data")
    origin = row.get("origin", "")
    if kind == "model_prediction" and _text(origin, "origin") not in (
        "ag2_api",
        "ag2_atlas",
        "other",
    ):
        raise ValueError("invalid prediction origin")
    cohort = _id(row["cohort"]).lower() if kind in _EMPIRICAL else ""
    result = _text(row.get("result", "unknown"), "result")
    if result not in ("unknown", "measured_null", "positive", "negative"):
        raise ValueError("invalid measurement result")
    digest = _text(row["sha256"], "sha256").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid sha256")
    path = _text(row["path"], "path")
    if path not in cache:
        cache[path] = _digest(root, path)
    if cache[path] != digest:
        raise ValueError("sha256 mismatch")
    return _Evidence(kind, source, digest, cohort, result, training, origin)


def _score(items: dict[str, _Evidence], checks: dict) -> dict:
    observations = [e for e in items.values() if e.kind == _OBS]
    predictions = {e.digest for e in items.values() if e.origin in ("ag2_api", "ag2_atlas")}
    if any(e.kind in _EMPIRICAL and e.digest in predictions for e in items.values()):
        raise ValueError("AG2 output reused as training data or a measurement")

    discovery = {e.result for e in observations if not e.training} - {"unknown"}
    replication = {e.result for e in items.values() if e.kind == _REP} - {"unknown"}
    cohorts = {e.cohort for e in observations}
    sources = {e.source for e in observations}
    digests = {e.digest for e in observations}
    reasons = []
    passed = set()
    for name, ref in sorted(checks.items()):
        item = items.get(_id(ref))
        if item is None:
            raise ValueError(f"{name}: unknown evidence ID")
        if item.kind not in _ALLOWED_KINDS.get(name, _EMPIRICAL):
            raise ValueError(f"{name}: wrong evidence kind")
        if item.training:
            raise ValueError(f"{name}: training data cannot support a check")
        if item.kind in _EMPIRICAL and item.result == "unknown":
            continue
        if item.kind == _REP:
            if (
                "unknown" in cohorts
                or item.cohort == "unknown"
                or item.cohort in cohorts
                or item.source in sources
                or item.digest in digests
            ):
                if name in _GATES:
                    reasons.append(f"{name}: unknown cohort or shared cohort, source or file")
                continue
            if discovery != {item.result} or replication != discovery:
                if name in _GATES:
                    reasons.append(f"{name}: requires concordant measured results")
                continue
        if item.kind == "review" and any(
            e.kind != "review" and e.digest == item.digest for e in items.values()
        ):
            reasons.append("independent_review: reused evidence file")
            continue
        passed.add(name)

    breakdown = {
        "novelty": 10 * ("close_prior" in passed)
        + 15 * ({"close_prior", "novel_difference"} <= passed),
        "biological_importance": 20 * ("biological_importance" in passed),
        "replication": 20 * ("new_cohort" in passed),
        "alternative_explanations": 10 * ("controls" in passed) + 5 * ("falsification" in passed),
        "ag2_value": 10 * (bool(predictions) and "ag2_gain" in passed),
        "generalization": 10 * ({"new_cohort", "generalization"} <= passed),
    }
    score = float(sum(breakdown.values()))
    reasons.extend(f"unmet: {name}" for name in _GATES if name not in passed)
    if score < 80:
        reasons.append("score below 80")
    return {"score": score, "eligible": not reasons, "reasons": reasons, "breakdown": breakdown}


def validate_candidate(record: dict, root: Path) -> dict:
    """Return a JSON-safe assessment. Raise ValueError for malformed evidence."""
    if not isinstance(root, Path):
        raise ValueError("expected a pathlib.Path for root")
    _fields(record, {"id", "claim", "ncbi_checked", "limitations", "evidence"}, {"checks"})
    _id(record["id"])
    _text(record["claim"], "claim")
    if record["ncbi_checked"] is not True:
        raise ValueError("ncbi_checked must be True")
    for field in ("limitations", "evidence"):
        if type(record[field]) is not list or not record[field]:
            raise ValueError(f"{field} must be a nonempty list")
    for limitation in record["limitations"]:
        _text(limitation, "limitation")
    checks = record.get("checks", {})
    _fields(checks, set(), _CHECKS)
    items: dict[str, _Evidence] = {}
    cache: dict[str, str] = {}
    for row in record["evidence"]:
        if type(row) is not dict:
            raise ValueError("expected an evidence dictionary")
        key = _id(row.get("id"))
        if key in items:
            raise ValueError("duplicate evidence ID")
        items[key] = _item(row, root, cache)
    return _score(items, checks)
