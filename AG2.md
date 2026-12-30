# Distributed AG2 research

The AG2 extension uses the interactive Codex session as its coordinator. It is independent of the bundled Shi reports, Rosalind API build, and perturbation-specific query prompts. Existing commands and datasets stay available. No model key or copy of the original large atlas is required for the offline checks.

## Two-session research package

Use the [workspace guide](scripts/ag2_workspace/README.md) for an independent persistent main, its [project instructions](scripts/ag2_workspace/AGENTS.md), [model orders](scripts/ag2_workspace/MODEL_ORDERS.md), shared paper tools, both approved objectives and the midnight review. The [common direction](scripts/ag2_exchange/DIRECTION.md) treats discovery, model improvement, methods, interpretation/benchmarking and resources equally. There are no field quotas. The number of concurrent workers is a scheduling choice. Before committing to validation, declare the primary contribution, the AG2 output and a comparison that would expose its value or limitations.

## Start a project session

Use a Linux checkout in `<workspace>/distributed_agent`, a sibling `research` directory and Python 3.11+. Start from the fork using the local environment that already supplies the four Codex models. The launcher uses Bash, bubblewrap, flock, findmnt, Git and the Codex CLI. Verify the mount layout first.

```bash
mkdir -p -m 700 ../research/ag2_output_discover_dist
scripts/ag2_session.sh check
scripts/ag2_session.sh start "$(git rev-parse HEAD)"
```

Both `start` and `resume` launch Codex. Each requires a clean checkout and the exact commit. It keeps the workspace and the previous study’s backing data read-only, with a writable mount for the new project. This is protection against accidental writes to those paths. The surrounding system and network remain available to the trusted local session. The launcher takes a single coordinator lock, sets a private cache, installs the [session instructions](src/ag2_research/coordinator.md) as the new project’s AGENTS.md, creates the initial tasks idempotently and runs Astra max in the foreground. It also writes a local summary every 12 hours while the session is running. There is no cloud schedule or outbound notification.

Finish or stop the old coordinator before restarting the same command. Restarting creates a fresh conversation over the durable queue. Review outstanding tickets before reassigning work. A changed commit, profile or local instructions will not overwrite prior state. Check changes and retain a separate record of any migration.

### Migrate an existing run

Keep the old source revision pinned in the queue until the migration. For a v3 through v7 installation with a verified role profile, keep work in progress running, briefly hold new claims, and use the queue's exact prior revision. The offline path omits `--live` and requires a drained coordinator. Back up user files before any migration.

```bash
export PYTHONPATH="$PWD/src"
work=../research/ag2_output_discover_dist
previous_commit=$(python -B -m ag2_research --root "$work" status | python -c 'import json, sys; print(json.load(sys.stdin)["revision"])')
python -B -m ag2_research --root "$work" upgrade-policy --from-revision "$previous_commit" --live
# Apply the earlier order only when absent and no later order is already active.
python -B -m ag2_research --root "$work" model-order scripts/ag2_workspace/model-orders/user-20261226-1727.json
python -B -m ag2_research --root "$work" model-order scripts/ag2_workspace/model-orders/user-20261228-0109.json
python -B -m ag2_research --root "$work" model-orders
```

When upgrading a live v5, v6 or v7 workspace, migrate the queue **before** installing the new shared instructions. The migration archives both the earlier release and the installed guide, including local edits. The current coordinator guide can be edited independently of the role profile. Record approved changes in the [decision history](scripts/ag2_workspace/MODEL_ORDERS.md). Then follow the [workspace update instructions](scripts/ag2_workspace/README.md) and seal the new policy.

Run the upgrade only when the old revision differs from the target. The migration verifies the original, saves the old guide, profile and consistent SQLite snapshot, and changes managed files and metadata under a write lock. The old verified v2 routing upgrade is also supported. Repeating the same migration with the original revision is idempotent. Reload the instructions, current user orders, queue state and 12-hour report process when updating live. Existing seed decisions, attempts, budget and report clock are preserved. Record new evidence under a new ID.

For previously started tasks, preserve any manual assignment overrides until settlement, including pending retries. Check the original receipts before dispatch. Never replay an already completed attempt or release a blocked task during migration. Finish untagged work as a report and register separate tracked validation and submission tasks. The new routing order governs first claims after registration.

## Select the review a decision needs

Use the [dist direction guide](scripts/ag2_workspace/DIST_DIRECTIONS.md) for the JSON formats and worked examples. An open hypothesis request can omit the contribution track and output heads. For a direction review, compare at least two independent questions in `alternatives` without preselecting a track. Use the chosen `line_id` for related assignments and include the review ID in the first follow-up's `after` list. Independent questions can proceed together.

Run `python -B -m ag2_research portfolio` for the last 24 hours or add `--hours 12` to match the reporting interval. The command separates original registrations, review options, linked follow-ups and outcomes from the local activity ledger. General claims interleave ready first attempts on different lines. Explicit IDs, parallel panels, existing dependencies, restrictions and retries retain their scheduling rules.

An exploratory public-data check can start without a panel. Keep untouched validation material closed until the design and independent checks are ready. Choose hypothesis generation when a new hypothesis is needed, direction for prioritization, methods for study design and challenge for a claim worth stress testing. Register distinct decisions separately. The batch CLI checks new assignments for identical review questions with the same inputs, including earlier registrations. Retrying an identical registration is idempotent. Each selected panel keeps its independent model assignments.

One valid report can support the next permitted step. A peer may still be working or may have failed technically. The coordinator keeps their assignment open and records any later dissent. The queue records the hash and source of each report supplied through a dependency. No substitution waives required evidence, explicit holds, access restrictions or safety decisions. A single opinion cannot establish consensus. Use the [history scan](scripts/ag2_workspace/LEDGER.md) to identify partial panels and technical interruptions without replaying old tasks.

## Operate the queue

The CLI is also available as `distributed_agents ag2`, `ag2-research` or `PYTHONPATH=src python -B -m ag2_research`. For a manual session, set the private cache and import path once in the shell. Use the protected launcher for actual work alongside the previous study.

```bash
export PYTHONPATH="$PWD/src"
export PAPER_READER_CACHE="$PWD/../research/ag2_output_discover_dist/literature/cache"
cd ../research/ag2_output_discover_dist
python -B -m ag2_research profile
python -B -m ag2_research init
orders=../../distributed_agent/scripts/ag2_workspace/model-orders
python -B -m ag2_research model-order "$orders/user-20261226-1727.json"
python -B -m ag2_research model-order "$orders/user-20261228-0109.json"
python -B -m ag2_research seed
python -B -m ag2_research status
python -B -m ag2_research claim --count 16
```

A claim is a reservation. It returns native `spawn_agent` arguments and a ticket. The coordinator calls the tool and immediately records its actual agent ID. There is no automatic model call from Python. Jobs occupy a slot until they are closed. The global cap is 16 active assignments. There are no reserved slots or minimum concurrency. Schedule only work justified by the current decisions. Bulk claims reserve individual work. For a new parallel job, register its base ID once and use `claim-group --id ID`. All tickets must fit. Bind and settle each independent member separately. Respect provider backoff and keep the results of completed members if another fails.

```bash
python -B -m ag2_research bind "$ticket" "$agent_id"
# After a terminal notification, review the result and any restrictions before closing the worker.
python -B -m ag2_research settle "$ticket"
```

Each attempt owns a distinct `experiments/<id>/<attempt>/` directory. Its report.md and result.json are ingested together. An example early result is

```json
{"disposition":"report","summary":"Coverage checked. Replication pending.","sources":["Local input inventory, rows 1–4"]}
```

Use `negative` for measured negatives. Workers can return `report`, `negative` or `candidate`. A candidate requires a nested, [evidence-backed record](src/ag2_research/evidence.py). See the [offline examples](tests/test_ag2_evidence.py). Only a separately logged verification report with a matching hash and verified_candidate_id can satisfy the final queue review check. File identity is checked mechanically. Scientific validity and cohort independence still require review.

### Worker settlement

The queue uses native events and checked outputs. Free text cannot select a route. Past restriction receipts remain binding. Respect applicable restrictions independently of settlement. For a pending dataset question follow the procedure below.

For an ordinary native completion, review the evidence and run `settle TICKET` **before closing the agent**. This command checks the latest matching native turn in the local Codex session record, then validates the files. It returns the next action. Only the coordinator can call native tools.

| Action | Coordinator operation |
|---|---|
| `send_input` | Pass the returned `send_input` arguments to the native tool once. Acknowledge its receipt with `repair-sent TICKET SUBMISSION`. Keep the same ticket, worker, folder and slot. Ask only for completion of existing work. Recheck both files with `settle` on the next terminal notification. |
| `wait`, `wait_for_repair` | Wait for the current or correction turn. A repeated check of the old turn cannot send a second request. If delivery definitely failed and no new turn started, use `repair-undeliverable TICKET` and follow its action. |
| `retry_same` | Close the stopped worker. After the deadline, use `claim --id ID`, spawn in a fresh context with the same model, effort and pinned inputs, then bind. Retry an individual panel member alone. |
| `fallback` | Close the stopped worker. Respect any deadline and claim the next approved model for that original ID. |
| `completed`, `stop` | Close the worker. Preserve the accepted result or record the exhausted route and continue independent work. |
| `review` | For an active receipt, reconcile interrupted calls and unconfirmed sends. After 120 seconds `check_delivery` flags an unacknowledged repair. A verified terminal error of unknown type releases the slot into `review`. Never guess a failure category from an ambiguous HTTP status. |

One recovery is available per assigned model. A native refusal skips recovery. A verified service outage, including a model rate limit or a remote context-compaction failure, triggers a same-model retry. A reply with missing or malformed delivery files triggers correction. A failed recovery uses the next approved model if available. Explicit Retry-After values and the coordinator's pacing limits apply. For HTTP 429 without Retry-After, wait 60 seconds before a retry and 120 seconds after a second rate limit. The queue enforces `retry_at` as a UTC epoch timestamp. No command replays a closed historical assignment.

### Historical refusal recovery

A v8 upgrade takes one transactional pass over stopped individual assignments. The distributed coordinator continues the returned IDs through ordinary claim, spawn, bind, settlement, repair and service retries. It checks `status.pending_refusal_resumptions` when it starts and after each settlement. The migration itself never launches a worker.

`python -B -m ag2_research resume-refusals` previews the decision without issuing work. The authorized upgrade applies it automatically. On a prepared queue without a prior pass, `--apply` performs the same transition under the queue writer lock. No subsequent invocation grants more attempts.

The decision uses recorded refusal outcomes across the whole attempt history, the verified review dispositions, exact input receipts and any manual model substitutions. Restrictions, access waits or denials, active or already queued work, holds, parallel work, resolved or deferred results and incompatible evidence remain excluded. A reviewed hold requires a prior real refusal and an explicit unresolved decision. Only the approved models for that role still unused at transition are retained, in order, under the same task ID. The new route has its own frozen starting position. Normal output and retry checks apply at each step. Prior review records and attempts remain intact.

### Review without assigning work

After explicit authorization, move specific held jobs to review with `review-holds ID [ID ...] --reason "approval reference"`. This archives the hold, preserves every receipt and excludes the task from automatic claims. Check `pending_review` and document each disposition with `record-review ID covered|gap|deferred|restricted --note "evidence reference"`. The result records what was learned without creating a new dispatch or revising a scientific outcome. Preserve existing restrictions and exhausted attempts.

### Waiting for dataset access

New workspaces and explicit policy upgrades install a question queue. Existing installations keep their original behavior until upgraded. A question can belong to a main checkpoint, a stopped worker, or both. Dataset, scope, step and tab labels must be public local identifiers. Scope identifies the provider, dataset version and exact use. Keep credentials, signed URLs, identifying personal details and raw data out of these commands.

Whenever a human step is encountered, ask even for an optional source. Never silently discard the step based on perceived scientific value. Keep the checkpoint for a direct investigation in the private handoff notes. For example, a coordinator that encounters a CAPTCHA while checking the catalog can register it immediately.

```bash
python -B -m ag2_research request-data-access --step catalog-check --dataset-id sample --scope archive-v1-academic --kind captcha
python -B -m ag2_research status
```

Use the returned request ID for ASK. On `check_vm_captcha`, the native coordinator opens the same official page once in a new tab in the approved Windows VM Chrome session. Reuse the tab if already there. Preserve other tabs. Never automate a challenge, copy authentication state or try to bypass access controls. A search limit or HTTP status alone does not establish a CAPTCHA.

- If the exact step works without human action and the intended use is permitted, run `verify-vm-access ASK --dataset-id sample --scope archive-v1-academic --vm-tab TAB --verified`. The CLI records the coordinator's verification. It does not operate a browser. Continue the returned `main_steps` and acknowledge each with `resume-main-access`. For each `resume_vm_worker`, add permitted public material or a staged file reference to the supplied message and send it once via native `send_input`. Keep the same ticket, folder and repair allowance. On `check_application`, reassess the form and any prior receipt before submission. Opening a form grants no dataset rights.
- If the CAPTCHA persists, stop at the human check and run `access-prompt ASK --vm-tab TAB`. For `prepare_vm` use the same handoff for the required human action. If the VM or the target screen is unavailable, run `access-prompt ASK --vm-unavailable`. Send the returned `request_user_input_async` through the native tool and acknowledge successful delivery with `access-asked ASK`. Never collect authentication secrets.

Workers write `access.json` in their attempt folder and stop. It accepts exactly `{"dataset_id":"sample","scope":"archive-v1-academic","kind":"captcha"}`. A matching native completion and `settle` register this before the missing-output check. For ordinary forms use kind `application`. Use `request-data-access --ticket TICKET` with the same dataset, scope and kind options for direct handoff of a stopped worker. One open question covers matching requests. Acknowledgement releases only the waiting worker slots. The legacy `await-data-access` command remains available for pre-existing user questions.

For `resume_vm_worker`, record a successful send with `vm-resume-sent ASK TICKET SUBMISSION`. On `settle_worker` or `check_vm_worker`, use `settle TICKET` and compare the native turn and delivery history. Never automatically resend a reserved message. If delivery definitively failed and the original turn is still current, use `vm-resume-undeliverable ASK TICKET` to release the slot for review. A changed or unverifiable worker does not prevent other valid workers or main steps from continuing. A repeated marker requires review. If the same page actually requests human verification again, register the ticket for human handoff.

On recovery reconcile `access_actions` with native question delivery. Acknowledge an already delivered question with `access-asked ASK`. Use `access-prompt ASK --confirmed-unsent` only when delivery never occurred. `pending_data_access` includes delivered questions only. A deferred response stays pending. A denial applies to the associated scope. After the user confirms completion, independently verify access and permitted use before recording a grant.

```bash
python -B -m ag2_research resolve-data-access ASK granted --dataset-id sample --verified
# For each changed worker, resume the same model step with its previous progress.
python -B -m ag2_research claim --id "$task_id"
# For each main_steps entry, restart at the saved checkpoint and acknowledge.
python -B -m ag2_research resume-main-access ASK --step catalog-check
```

Use `later` or `denied` without `--verified` for other responses. Check `pending_main_resumes` after a restart. Legacy closed attempts are unaffected.

### Routine applications

The coordinator can submit an ordinary registration or public data request within a user's prior authorization for free noncommercial academic work. Verify service rules, existing applications and the minimum necessary, already confirmed fields. Do not infer institutional authority, ethics approval or signature rights. Use the [data access procedure](scripts/ag2_exchange/DATA_ACCESS.md).

`plan-application FILE --step STEP --dataset-id DATA --scope SCOPE` takes a small JSON file relative to the project. For workers replace `--step STEP` with `--ticket TICKET`. The main checks facts independently of the worker and website text. Use booleans and enumerations only. This example describes an eligible case.

```json
{"procedure":"data_request","receipt":"not_submitted","human":"none","outage":false,
 "free":true,"noncommercial":true,"academic":true,"scope_checked":true,
 "minimum_fields_verified":true,"service_allows":true}
```

- `procedure` accepts `registration` or `data_request`. `receipt` accepts `not_submitted`, `submitted` or `unknown`. Set `scope_checked` only for an authorized purpose and `service_allows` only for a permitted submission method.
- `human` accepts `none`, `captcha`, `login`, `mfa`, `email`, `institution`, `signature`, `consent`, `missing_info` or `decision`. Human steps enter the question flow. A standalone technical outage returns `retry_later`.
- On `submit_application`, the native coordinator submits once through the official process without another user confirmation. The queue reserves the submission first. On `check_status` verify the previous receipt. Use `application-receipt SUBMISSION received` after confirmation, or `not_submitted` only if the service confirms that no application was filed. An interrupted submission stays visible in `pending_application_receipts`. A receipt does not establish data access.

Check `model-orders` for effective assignments and `profile` for the versioned defaults. The supplied user order routes Sonnet 5.6 xhigh → Sonnet 5.5 xhigh → Astra medium and ordinary Opus xhigh → Astra high. Hypothesis, synthesis and challenge use Astra xhigh, Opus xhigh and Fable high together. Direction and methods use Astra xhigh and Opus xhigh. Modeling uses Astra xhigh. These assignments have no fallback. See the [complete role map](src/ag2_research/coordinator.md) and [local ledger](scripts/ag2_workspace/LEDGER.md). Submit arrays with `add FILE` as described in the [session guide](src/ag2_research/coordinator.md).

For formal verification and submission tasks, predeclare the same `track` and use that track in the candidate. Ordinary exploration may omit it. The [evidence contract](EVIDENCE.md) describes per-track validation and all required gates. Keep rejected work and early leads separate. The 12-hour queue report groups declared tracks, leaving older untagged entries unclassified.

```bash
python -B -m ag2_research find CAGE
python -B -m ag2_research report --now
python -B -m ag2_research snapshot release-01 --parquet
```

Snapshot uses the fork's deterministic partition and reconciliation scripts. Missing, blocked or failed tasks prevent a complete release. Inspect the coverage audit, keep incomplete labels for diagnostics, and use a new label for a new snapshot. JSONL is always available on success. DuckDB is needed for optional Parquet output. Snapshots are private local files.

## Shared resources

Use `assets` to check available key names, `import-cache KEY` for verified text and the scoped environment helper for an individual service. Never print its return value. Keep the shared VM running. Use `credits` for the local accounting status and `python -B -m ag2_research.resources --root . --help` for the balance accounting example. The additional budget is 200 units across both accounts. The ledger does not query, allocate or shut down a runtime. Verify both accounts and existing sessions independently, and arrange runtime-side timeout and cleanup before admission.

## Shared summaries and the midnight panel

The optional [AG2 exchange](scripts/ag2_exchange/README.md) runs separately from the coordinator queue. It delivers the two teams' approved summaries at 00, 06, 12 and 18 KST. At midnight four reviewers work in detached windows of a dedicated `ag2-daily-YYYYMMDD` tmux session. Each ordinary round allows one retry after a technical or validation error. An explicit refusal ends that request for the current round.

Reviewers can join round two independently for missed candidates. A first-round refusal leads to a single separate assessment at the second-round boundary, without peer scores or comments. This assessment is never retried. If it fails, the panel recalculates the rankings from valid ballots and reports each reviewer's effective weight. See the [operations guide](scripts/ag2_exchange/OPERATIONS.md) for details.

The supplied user units target Linux, `$HOME/95_genome_research`, Python 3.11+ at `$HOME/.mamba/envs/codex/bin/python`, system tmux and bubblewrap, and locally authenticated `agy`, `codex` and `claude` in `$HOME/.local/bin`. Install from the fork root. This copies a fixed list of source files into `.codex/ag2-exchange` under the workspace and installs user units. It preserves inboxes, run history and reports. Prepare the distributed team's mailbox under its own project as described in the guide.

```bash
python -I -B scripts/ag2_workspace/install.py
python -I -B scripts/ag2_workspace/install.py --check
systemctl --user daemon-reload
```

Only enable the timers when the two projects are ready for shared summaries and model calls. Persistent timers can run immediately after missed schedules.

```bash
systemctl --user enable --now ag2-exchange.timer ag2-daily-review.timer
systemctl --user list-timers ag2-exchange.timer ag2-daily-review.timer
```

## Offline tests

```bash
PYTHONPATH=src python -B -m unittest discover -s tests -p 'test_ag2_*.py'
(cd scripts/ag2_exchange && python -B -m unittest discover -s tests)
(cd scripts/ag2_workspace/review && python -B -m unittest discover)
(cd scripts/ag2_workspace/tools && python -B -m unittest discover)
```

The tests use disposable directories, invented measurements and a fake CLI. The mount check is skipped on machines without user namespaces. The exchange tests use a separate tmux socket and synthetic ballots. No credentials are needed.

The [hold and audit procedure](scripts/ag2_workspace/README.md#보류와-과거-입력-검사) separates pending work from explicit holds. A hold applies to queued IDs only, including unstarted retries. Keep old hash lists and archived policies in place and use the v8 checker after migration.
