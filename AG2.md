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

Both `start` and `resume` launch Codex. Each requires a clean checkout and the exact commit. It keeps the workspace and the previous study’s backing data read-only, with a writable mount for the new project. This is protection against accidental writes to those paths. The surrounding system and network remain available to the trusted local session. The launcher takes a single coordinator lock, sets a private cache, installs the [session instructions](src/ag2_research/session.md) as the new project’s AGENTS.md, creates the initial tasks idempotently and runs Astra max in the foreground. It also writes a local summary every 12 hours while the session is running. There is no cloud schedule or outbound notification.

Finish or stop the old coordinator before restarting the same command. Restarting creates a fresh conversation over the durable queue. Review outstanding tickets before reassigning work. A changed commit, profile or local instructions will not overwrite prior state. Check changes and retain a separate record of any migration.

### Migrate an existing run to v7

Keep the old source revision pinned in the queue until the migration. For a v3, v4, v5 or v6 installation with unmodified policy files, keep work in progress running, briefly hold new claims, and use the queue's exact prior revision. The offline path omits `--live` and requires a drained coordinator. Back up user files before any migration.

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

When upgrading a live v5 or v6 workspace, migrate the queue **before** installing the new shared instructions. A v6 migration verifies the prior seal and retains the original workspace guide and historical manifests. Then follow the [workspace update instructions](scripts/ag2_workspace/README.md) and seal the new policy.

Run the upgrade only when the old revision differs from the target. The migration verifies the original, saves the old guide, profile and consistent SQLite snapshot, and changes managed files and metadata under a write lock. The old verified v2 routing upgrade is also supported. Repeating the same migration with the original revision is idempotent. Reload the instructions, current user orders, queue state and 12-hour report process when updating live. Existing seed decisions, attempts, budget and report clock are preserved. Record new evidence under a new ID.

For previously started tasks, preserve any manual assignment overrides until settlement, including pending retries. Check the original receipts before dispatch. Never replay an already completed attempt or release a blocked task during migration. Finish untagged work as a report and register separate tracked validation and submission tasks. The new routing order governs first claims after registration.

## Select the review a decision needs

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
python -B -m ag2_research complete "$ticket"
```

Each attempt owns a distinct `experiments/<id>/<attempt>/` directory. Its report.md and result.json are ingested together. An example early result is

```json
{"disposition":"report","summary":"Coverage checked. Replication pending.","sources":["Local input inventory, rows 1–4"]}
```

Use `negative` for measured negatives and `blocked` for inaccessible work. A candidate requires a nested, [evidence-backed record](src/ag2_research/evidence.py). See the [offline examples](tests/test_ag2_evidence.py). Only a separately logged verification report with a matching hash and verified_candidate_id can satisfy the final queue review check. File identity is checked mechanically. Scientific validity and cohort independence still require review.

Use `fail TICKET failed REASON` only after confirming the native attempt stopped. Check `model-orders` for effective assignments and `profile` for the versioned defaults. The supplied user order routes Sonnet 5.6 xhigh → Sonnet 5.5 xhigh → Astra medium and ordinary Opus xhigh → Astra high. Hypothesis, synthesis and challenge use Astra xhigh, Opus xhigh and Fable high together. Direction and methods use Astra xhigh and Opus xhigh. Modeling uses Astra xhigh. These assignments have no fallback. See the [complete role map](src/ag2_research/session.md) and [local ledger](scripts/ag2_workspace/LEDGER.md). Record access or safety restrictions as blocked. Never steal a lease. Submit arrays with `add FILE` as described in the [session guide](src/ag2_research/session.md).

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

The v7 [hold and audit procedure](scripts/ag2_workspace/README.md#보류와-과거-입력-검사) separates pending work from explicit holds. A hold applies to queued IDs only, including unstarted retries. Keep old hash lists and archived policies in place and use the v7 checker after migration.
