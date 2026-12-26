# Distributed AG2 research

The AG2 extension uses the interactive Codex session as its coordinator. It is independent of the bundled Shi reports, Rosalind API build, and perturbation-specific query prompts. Existing commands and datasets stay available. No model key or copy of the original large atlas is required for the offline checks.

## Start a project session

Use a Linux checkout in `<workspace>/distributed_agent`, a sibling `research` directory and Python 3.11+. Start from the fork using the local environment that already supplies the four Codex models. The launcher uses Bash, bubblewrap, flock, findmnt, Git and the Codex CLI. Verify the mount layout first.

```bash
mkdir -p -m 700 ../research/ag2_output_discover_dist
scripts/ag2_session.sh check
scripts/ag2_session.sh start "$(git rev-parse HEAD)"
```

Both `start` and `resume` launch Codex. Each requires a clean checkout and the exact commit. It keeps the workspace and the previous study’s backing data read-only, with a writable mount for the new project. This is protection against accidental writes to those paths. The surrounding system and network remain available to the trusted local session. The launcher takes a single coordinator lock, sets a private cache, installs the [session instructions](src/ag2_research/session.md) as the new project’s AGENTS.md, creates the initial tasks idempotently and runs Astra max in the foreground. It also writes a local summary every 12 hours while the session is running. There is no cloud schedule or outbound notification.

Finish or stop the old coordinator before restarting the same command. Restarting creates a fresh conversation over the durable queue. Review outstanding tickets before reassigning work. A changed commit, profile or local instructions will not overwrite prior state. Check changes and retain a separate record of any migration.

### Apply the v3 policy to an existing run

Drain active assignments, preserve the checkpoint, and exit the old coordinator after its background work has finished. From a clean source checkout, run the following with the previous pinned revision and the existing coordinator UUID.

```bash
PYTHONPATH=src python -B -m ag2_research --root ../research/ag2_output_discover_dist upgrade-policy --from-revision "$previous_commit"
scripts/ag2_session.sh resume "$(git rev-parse HEAD)" "$coordinator_uuid"
```

The offline upgrade takes the coordinator lock and rejects active leases and modified instructions. For a running unmodified v2 project, use `upgrade-policy --from-revision "$previous_commit" --live` while briefly holding new claims. This routing update uses the SQLite write transaction and preserves the current coordinator and active leases. Reload the profile in the same session after the update. It backs up the previous profile, instructions and SQLite queue in the private checkpoints directory. Recorded attempts retain their original models. Newly issued attempts follow v3. Previously dispatched final substitutes stay final. A repeated upgrade to the same commit is idempotent. The report clock and Colab accounting remain unchanged.

## Operate the queue

The CLI is also available as `distributed_agents ag2`, `ag2-research` or `PYTHONPATH=src python -B -m ag2_research`. For a manual session, set the private cache and import path once in the shell. Use the protected launcher for actual work alongside the previous study.

```bash
export PYTHONPATH="$PWD/src"
export PAPER_READER_CACHE="$PWD/../research/ag2_output_discover_dist/literature/cache"
cd ../research/ag2_output_discover_dist
python -B -m ag2_research profile
python -B -m ag2_research init
python -B -m ag2_research seed
python -B -m ag2_research status
python -B -m ag2_research claim --count 16
```

A claim is a reservation. It returns native `spawn_agent` arguments and a ticket. The coordinator calls the tool and immediately records its actual agent ID. There is no automatic model call from Python. Jobs occupy a slot until they are closed. The global cap is 16 active assignments. The scheduler prioritizes five survey, five analysis, three discovery and three review slots, lending unused capacity to ready work. The initial portfolio contains 12 jobs. Prepare independent follow-ups in advance and refill as work finishes. Stagger starts and respect provider backoff when rate limited.

```bash
python -B -m ag2_research bind "$ticket" "$agent_id"
python -B -m ag2_research complete "$ticket"
```

Each attempt owns a distinct `experiments/<id>/<attempt>/` directory. Its report.md and result.json are ingested together. An example early result is

```json
{"disposition":"report","summary":"Coverage checked. Replication pending.","sources":["Local input inventory, rows 1–4"]}
```

Use `negative` for measured negatives and `blocked` for inaccessible work. A candidate requires a nested, [evidence-backed record](src/ag2_research/evidence.py). See the [offline examples](tests/test_ag2_evidence.py). Only a separately logged verification report with a matching hash and verified_candidate_id can satisfy the final queue review check. File identity is checked mechanically. Scientific validity and cohort independence still require review.

Use `fail TICKET failed REASON` only after confirming the native attempt stopped. For survey, inventory and direction, the order is Sonnet 5.6 xhigh → Sonnet 5.5 xhigh → Fable 5.2 medium. The third attempt is reserved for a retryable failure of Sonnet 5.5. Stop on success. Primary Opus still moves once to Fable high and primary Fable once to Astra xhigh. No route retries a substitute Fable. Access restrictions are recorded as blocked. No lease is silently stolen. To revise an input, create a new task ID and retain the previous outcome. Use `add FILE` to load a topologically ordered JSON array as shown in the session instructions.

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
scripts/ag2_exchange/install.sh
scripts/ag2_exchange/install.sh --check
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
```

The tests use disposable directories, invented measurements and a fake CLI. The mount check is skipped on machines without user namespaces. The exchange tests use a separate tmux socket and synthetic ballots. No credentials are needed.
