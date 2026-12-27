# AG2 final evidence

Declare the same `track` on the verification task, submission task and nested
`candidate`. All five tracks have equal standing. Use `report` for early leads.
Only historical snapshots may omit the track and replay the old rubric.

## What earns a score

`validate_candidate(record, root)` returns `score`, `breakdown`, `eligible` and
`reasons`. Eligibility requires **at least 80/100 and every mandatory check**.
Map each passed check to an evidence ID in `checks`. Omit pending checks. Invalid
fields, references, kinds or file hashes raise `ValueError`.

| Breakdown | Points | Required evidence |
|---|---:|---|
| `originality` | 25 | `close_prior` (10) cites a `prior` and `novel_difference` (15) documents the measured advance. Both are mandatory. |
| `impact` | 20 | `impact` shows scientific or technical importance. |
| `independent_validation` | 20 | Both checks in the selected row below are mandatory. |
| `competing_explanations` | 15 | `controls` (10) documents measured controls. `falsification` (5) shows how the claim survived a test that could have refuted it. Both are mandatory. |
| `ag2_contribution` | 10 | Mandatory `ag2_contribution` explains how AG2 informed the result. A measured failure or limit can qualify. |
| `generalization` | 10 | `generalization` documents transfer in an independent replication after validation. |

An eligible candidate may lack either `impact` or `generalization`. For example,
a method missing only `impact` earns 80. Dropping both leaves 70.

| `track` | Check citing an `observation` | Check citing an `independent_replication` | Decisive evidence |
|---|---|---|---|
| `discovery` | `discovery_result` | `new_cohort` | Same measured finding in a distinct cohort |
| `model` | `strong_controls` | `model_gain` | Improvement over strong baselines on independent measurements |
| `method` | `prior_comparison` | `method_superiority` | Better performance than prior approaches on an external benchmark. Technical gains suffice. |
| `interpretation` | `alternative_contrast` | `external_evidence` | A contrast that distinguishes competing explanations and independent evidence supporting it |
| `resource` | `incremental_utility` | `independent_downstream_use` | Added value over existing resources confirmed in independent downstream use |

## Record and artifacts

Submit one `id`, `track`, `claim`, `ncbi_checked: true`, nonempty `limitations`
and `evidence` lists, and the `checks` map. Each artifact needs a unique `id`,
`kind`, `source` (accession, DOI or stable HTTPS URL), precise `locator`, project-relative
POSIX `path` and `sha256` of a nonempty regular file without symlinks. IDs follow
`[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}`. Use only authorized artifacts and opaque
pool IDs. Keep personal identifiers and credentials out.

- **Lock the holdout** before opening the test data. Mandatory `holdout` cites a
  separate `preregistration` with `track`, held-out `cohort` and `comparator` IDs.
  Include the same `comparator` on the evidence for `controls` and both track checks.
- **Report measurements** with `cohort` and `result` on both empirical kinds. Use the
  same canonical pool ID for every split of a cohort, dataset or benchmark.
  External evidence must differ in pool, normalized source and file digest
  from every observation, including training. Report all results on one
  prespecified endpoint. Measured results must agree. Use `positive` for an
  improvement on model, method and resource tracks. Discovery and interpretation
  may also support `negative` or `measured_null`. `unknown` gives no support.
- **Link AG2 evidence** on the measured item cited by `ag2_contribution`. Set
  `ag2_prediction` to the ID of a `model_prediction` with `origin` of `ag2_api` or `ag2_atlas`.
  Predictions of any origin, including `other`, cannot be training data or
  measurements. Only observations may set `training: true`. Training rows support no checks.
- **Document the audit** in the mandatory `leakage`, `selection` and `multiplicity`
  checks. Cite empirical evidence showing how you excluded leakage, accounted
  for selection and handled multiple testing.
  Mandatory `independent_review` cites a separate `review`. The queue matches its
  hash and `verified_candidate_id` against a different agent's verification report.
  Reviewers verify source provenance, NCBI accessions checked, timing, actual
  independence and the claims at each locator. Local validation checks metadata and bytes.

For example, a method can cite `"prior_comparison": "first"` and
`"method_superiority": "second"` for a locked `prior-pipeline` comparator.
See the [synthetic records for all tracks](tests/test_ag2_evidence.py).
