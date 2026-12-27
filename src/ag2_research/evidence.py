"""Offline final assessment of one AG2 claim. See EVIDENCE.md for the contract.

New submissions declare a track. Only snapshot replay may omit it. Checks
cite verified local artifacts by ID. Source identity, study independence,
the timing of registration and conclusions at locators require human or
independent agent review. No network requests or submitted scores are used.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .policy import TRACKS

__all__ = ["TRACKS", "validate_candidate"]

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_ACCESSION = re.compile(
    r"(?:GSE|GSM|GDS|GPL|[SED]R[APRSX]|PRJ[DEN][A-Z]|SAM[END][A-Z]?|PMC)[0-9]+",
    re.ASCII | re.I,
)
_DOI = re.compile(r"10\.[0-9]{4,9}/[-._;()/:A-Za-z0-9]+")
_OBS = "observation"
_REP = "independent_replication"
_EMPIRICAL = {_OBS, _REP}


@dataclass(frozen=True)
class _TrackTest:
    contrast: str  # measured observation
    external: str  # independent measurement of the registered contrast
    requires_gain: bool = False


_TESTS = {
    "discovery": _TrackTest("discovery_result", "new_cohort"),
    "model": _TrackTest("strong_controls", "model_gain", requires_gain=True),
    "method": _TrackTest("prior_comparison", "method_superiority", requires_gain=True),
    "interpretation": _TrackTest("alternative_contrast", "external_evidence"),
    "resource": _TrackTest("incremental_utility", "independent_downstream_use", requires_gain=True),
}
_GATES = (
    "close_prior",
    "novel_difference",
    "controls",
    "holdout",
    "leakage",
    "selection",
    "multiplicity",
    "falsification",
    "ag2_contribution",
    "independent_review",
)
_KINDS = {
    "close_prior": {"prior"},
    "independent_review": {"review"},
    "generalization": {_REP},
}

# Historical assessments are compared to stored scores and eligibility during
# snapshot reconciliation. Preserve even the gate order and optional checks.
_LEGACY_GATES = (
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
_LEGACY_CHECKS = set(_LEGACY_GATES) | {
    "novel_difference",
    "biological_importance",
    "ag2_gain",
    "generalization",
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
    comparator: str = ""
    ag2_prediction: str = ""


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


def _item(row: dict, root: Path, cache: dict[str, str], track: str | None) -> _Evidence:
    kind = _text(row.get("kind"), "kind")
    required = {"id", "kind", "source", "path", "sha256", "locator"}
    optional = {"training"}
    if kind in _EMPIRICAL:
        required.update({"cohort", "result"})
        if track is not None and not row.get("training"):
            optional.update({"comparator", "ag2_prediction"})
    elif track is not None and kind == "preregistration":
        required.update({"track", "cohort", "comparator"})
    elif kind == "model_prediction":
        required.add("origin")
    elif kind not in {"prior", "review"}:
        raise ValueError("invalid evidence kind")
    _fields(row, required, optional)
    if kind == "preregistration" and _text(row["track"], "track") != track:
        raise ValueError("preregistered track differs from candidate track")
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
    cohort = _id(row["cohort"]).lower() if "cohort" in row else ""
    comparator = _id(row["comparator"]) if "comparator" in row else ""
    prediction = _id(row["ag2_prediction"]) if "ag2_prediction" in row else ""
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
    return _Evidence(
        kind, source, digest, cohort=cohort, result=result, training=training,
        origin=origin, comparator=comparator, ag2_prediction=prediction,
    )


def _supported(
    items: dict[str, _Evidence],
    checks: dict,
    gates: tuple[str, ...],
    kinds: dict[str, set[str]],
    reasons: list[str],
) -> dict[str, _Evidence]:
    """Resolve checks and exclude unmeasured, overlapping or discordant evidence."""
    observations = [e for e in items.values() if e.kind == _OBS]
    observed = {e.result for e in observations if not e.training} - {"unknown"}
    replication = {e.result for e in items.values() if e.kind == _REP} - {"unknown"}
    cohorts = {e.cohort for e in observations}
    sources = {e.source for e in observations}
    digests = {e.digest for e in observations}
    supported = {}
    for name, ref in sorted(checks.items()):
        item = items.get(_id(ref))
        if item is None:
            raise ValueError(f"{name}: unknown evidence ID")
        if item.kind not in kinds.get(name, _EMPIRICAL):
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
                if name in gates:
                    reasons.append(f"{name}: unknown cohort or shared cohort, source or file")
                continue
            if observed != {item.result} or replication != observed:
                if name in gates:
                    reasons.append(f"{name}: requires concordant measured results")
                continue
        if item.kind in {"review", "preregistration"} and any(
            e.kind != item.kind and e.digest == item.digest for e in items.values()
        ):
            reasons.append(f"{name}: reused evidence file")
            continue
        supported[name] = item
    return supported


def _assessment(
    breakdown: dict[str, int], gates: tuple[str, ...], passed: set[str], reasons: list[str]
) -> dict:
    score = float(sum(breakdown.values()))
    reasons.extend(f"unmet: {name}" for name in gates if name not in passed)
    if score < 80:
        reasons.append("score below 80")
    return {"score": score, "eligible": not reasons, "reasons": reasons, "breakdown": breakdown}


def _legacy_score(items: dict[str, _Evidence], checks: dict) -> dict:
    predictions = {e.digest for e in items.values() if e.origin in ("ag2_api", "ag2_atlas")}
    if any(e.kind in _EMPIRICAL and e.digest in predictions for e in items.values()):
        raise ValueError("AG2 output reused as training data or a measurement")

    reasons = []
    kinds = {**_KINDS, "new_cohort": {_REP}}
    passed = set(_supported(items, checks, _LEGACY_GATES, kinds, reasons))
    breakdown = {
        "novelty": 10 * ("close_prior" in passed)
        + 15 * ({"close_prior", "novel_difference"} <= passed),
        "biological_importance": 20 * ("biological_importance" in passed),
        "replication": 20 * ("new_cohort" in passed),
        "alternative_explanations": 10 * ("controls" in passed) + 5 * ("falsification" in passed),
        "ag2_value": 10 * (bool(predictions) and "ag2_gain" in passed),
        "generalization": 10 * ({"new_cohort", "generalization"} <= passed),
    }
    return _assessment(breakdown, _LEGACY_GATES, passed, reasons)


def _check_provenance(items: dict[str, _Evidence]) -> None:
    # Check the whole submission, including unreferenced predictions and training
    # inputs. A different ID, path or locator does not confer independence.
    predictions = {key: e for key, e in items.items() if e.kind == "model_prediction"}
    sources = {e.source for e in predictions.values()}
    digests = {e.digest for e in predictions.values()}
    training = {e.digest for e in items.values() if e.training}
    for item in items.values():
        if item.ag2_prediction and item.ag2_prediction not in predictions:
            raise ValueError("ag2_prediction must reference a model_prediction")
        if item.kind in _EMPIRICAL:
            if item.source in sources or item.digest in digests:
                raise ValueError("prediction reused as training data or a measurement")
            if not item.training and item.digest in training:
                raise ValueError("training file reused as a measurement")


def _score(items: dict[str, _Evidence], checks: dict, test: _TrackTest) -> dict:
    _check_provenance(items)
    gates = (*_GATES, test.contrast, test.external)
    kinds = {
        **_KINDS,
        "holdout": {"preregistration"},
        test.contrast: {_OBS},
        test.external: {_REP},
    }
    reasons = []
    supported = _supported(items, checks, gates, kinds, reasons)
    passed = set(supported)

    # Bind both stages to the same control and the external result to the
    # prespecified test pool. A held-out split retains its original pool ID.
    plan = supported.get("holdout")
    for name in ("controls", test.contrast, test.external):
        item = supported.get(name)
        if item is None:
            continue
        if not item.comparator or item.comparator.lower() == "unknown":
            reasons.append(f"{name}: measured comparison required")
            passed.remove(name)
        elif plan and item.comparator != plan.comparator:
            reasons.append(f"{name}: comparator differs from preregistration")
            passed.remove(name)
        elif test.requires_gain and name != "controls" and item.result != "positive":
            reasons.append(f"{name}: measured improvement required")
            passed.remove(name)
    if plan and test.external in supported and supported[test.external].cohort != plan.cohort:
        reasons.append("holdout: external result differs from preregistered pool")
        passed.remove("holdout")
        passed.discard(test.external)

    # The prediction is a linked input to the comparison. Only the measured
    # evidence supports contribution, regardless of whether AG2 won.
    if contribution := supported.get("ag2_contribution"):
        prediction = items.get(contribution.ag2_prediction)
        if not prediction or prediction.origin not in ("ag2_api", "ag2_atlas"):
            reasons.append("ag2_contribution: linked AG2 prediction required")
            passed.remove("ag2_contribution")

    validated = (
        {test.contrast, test.external} <= passed
        and supported[test.contrast].comparator == supported[test.external].comparator
    )
    breakdown = {
        "originality": 10 * ("close_prior" in passed) + 15 * ("novel_difference" in passed),
        "impact": 20 * ("impact" in passed),
        "independent_validation": 20 * validated,
        "competing_explanations": 10 * ("controls" in passed) + 5 * ("falsification" in passed),
        "ag2_contribution": 10 * ("ag2_contribution" in passed),
        "generalization": 10 * (validated and "generalization" in passed),
    }
    return _assessment(breakdown, gates, passed, reasons)


def validate_candidate(record: dict, root: Path) -> dict:
    """Return a JSON-safe assessment. Only omitted track selects legacy replay."""
    if not isinstance(root, Path):
        raise ValueError("expected a pathlib.Path for root")
    _fields(record, {"id", "claim", "ncbi_checked", "limitations", "evidence"}, {"checks", "track"})
    track = None
    if "track" in record:
        track = _text(record["track"], "track")
        if track not in TRACKS:
            raise ValueError("unknown track")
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
    test = _TESTS[track] if track is not None else None
    if test is None:
        _fields(checks, set(), _LEGACY_CHECKS)
    else:
        _fields(checks, set(), {*_GATES, test.contrast, test.external, "impact", "generalization"})
    items: dict[str, _Evidence] = {}
    cache: dict[str, str] = {}
    for row in record["evidence"]:
        if type(row) is not dict:
            raise ValueError("expected an evidence dictionary")
        key = _id(row.get("id"))
        if key in items:
            raise ValueError("duplicate evidence ID")
        items[key] = _item(row, root, cache, track)
    if test is None:
        return _legacy_score(items, checks)
    return _score(items, checks, test)
