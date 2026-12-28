"""Keep a single panel per decision while preserving pre-v7 registrations."""
import json

from .policy import encode

REVIEW_ROLES = {"challenge", "direction", "methods"}


def decision_key(spec):
    # Jobs have already been normalized, including hash-pinned inputs.
    text = tuple(" ".join(spec.get(k, "").split()).casefold()
                 for k in ("question", "research_question", "decision_impact"))
    return text + tuple(encode(spec.get(k, [])) for k in ("heads", "inputs", "after")) + (
        encode(sorted(spec.get("data_sources", []))),
    )


def check_new(db, job):
    """Call under the queue writer lock, after skipping existing IDs."""
    if job["role"] not in REVIEW_ROLES:
        return
    key = decision_key(job)
    rows = db.execute("""SELECT spec FROM tasks WHERE json_extract(spec,'$.role')
                         IN ('challenge','direction','methods')
                         AND json_extract(spec,'$.role') <> ?""", (job["role"],))
    for (raw,) in rows:
        previous = json.loads(raw)
        if key == decision_key(previous):
            raise ValueError(
                f"same decision assigned to {previous['role']} and {job['role']}. "
                "Choose the relevant panel or state the distinct decision each panel must resolve."
            )
