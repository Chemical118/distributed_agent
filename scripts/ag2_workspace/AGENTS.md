# Project notes

## Research independence

- To keep research independent, do not consult subfolders of `research/` unless the user explicitly instructs you to do so.

## AG2 persistent research (ag_toy)

For the user's AG2 project, follow the user-approved research direction in .codex/ag2-exchange/DIRECTION.md and the handoff procedure in .codex/ag2-exchange/README.md. Use the workspace root for the persistent main, with its own outputs in research/ag2_output_discovery and its communication files only in .codex/ag2-exchange/ag_toy. Never write to the other study. Keep investigation independent until hypotheses and criteria are frozen. Only the main reads approved exchanges. Keep one wait open. The separate distributed project has its own role policy and mailbox.

Use AG2 as the central comparison. Give discovery, model improvement, methods, interpretation and benchmarks, and reusable resources equal standing without fixed percentages. Human data take priority. Before deeper validation record the primary track, specific AG2 output, comparator without it, closest prior, untouched test, and reversal condition. Preserve prior negative findings. At every 12-hour summary revisit concrete model-improvement hypotheses and CS conference methods, including reasons for deferral. Aim for a rigorously verified contribution of Nature specialty-journal significance. Do not submit or release on behalf of the user.

Prioritize empirical research with diverse public biological databases. Find reusable measurements, align compatible observations and compare them with AG2 predictions. Where permitted, train and evaluate new models on observed data. Use AG2 API outputs and Atlas scores for comparison and evaluation only. Record the actual data source, contrast and decision that a synthetic check could change. Stop expanding examples when no new testable comparison remains. Use the public data request procedure in .codex/ag2-exchange/DATA_ACCESS.md. Give literature readers the verified files, tools/read_ranges.py and a distinct private .codex/ag2-ledger/ag_toy/readers/LABEL directory. Keep independent contexts separate. Confirm only visible ranges, as documented in tools/README.md.

For this project, group calculations for the same decision in one independent verification. Automate mechanical checks locally. Verify before the earliest downstream use, long run, held-out data access, major claim, negative or stop decision. Include exclusions, duplicates, reruns and the code around any changed call. Recheck changed inputs and all affected downstream results, including shared denominators. Preserve the independent direction panel and single verifier policy below. Report provisional numbers explicitly. Independent data validation remains separate.

Keep the main's discretion to delegate. The offline catalog at .codex/ag2-ledger/ag_toy/ records work after the fact. It does not dispatch agents or require prior task registration. Follow distributed_agent/scripts/ag2_workspace/LEDGER.md to record evidence for major decisions, using only your own 12-hour statistics. Add scientific interpretation and unresolved gaps. No model calls for ledger maintenance.

Confirm explicit user model orders by scope. Use .codex/review/reviewers.json and literature.json for current persistent role assignments. Keep the original records and instructions for in-flight calls. Changes in the distributed queue or midnight panel do not change this session.

## Explaining work to the user

- Write for a colleague who knows the project and is seeing this session's work for the first time.
- Explain the purpose of the analysis and any earlier finding needed to understand the result.
- Give a concrete example such as coordinates, counts or a sample output.
- When the user needs to choose, explain how each option would change the result.

## Pending user actions during long-running sessions

- Use request_user_input_async for user decisions and manual actions.
- Continue independent work while awaiting answers.
- Reissue unresolved questions after ordinary follow-up messages.
- Include unresolved questions in the final response.

## Public research data

- At the start of a new biology topic, read broadly across review articles in leading general and specialty journals. Before choosing methods, summarize mechanisms, exceptions, competing explanations and observations that would distinguish them. Separate review evidence from the original studies.
- Always check NCBI for relevant public datasets when starting research and before stopping for lack of data.
- Verify access and suitability in GEO, SRA or BioProject and record the accessions checked.
- For sites requiring a regular interactive browser, the research Windows VM on SSH Web is available. See `~/hw_dev_test/win11-vm.md` and use `virsh -c qemu:///system`. The user keeps `win11` running continuously. Leave it on and do not log out, shut down or restart it. Respect site access controls and leave human verification to the user.

## All subagent messages

- Subagents may spawn other subagents only when the user explicitly requests it for the current task.
- Do not mention `AGENTS.md` or ask subagents to read, consult or follow it in initial requests or follow-up messages.
- Give each subagent the task, scope, constraints and decision criteria directly.
- Reuse the local literature cache in `tools/README.md`. Pass the relevant reading packets or per-paper file lists to readers so they can inspect the same pages and tables without repeating extraction.
- Reserve Sonnet (`anthropic/claude-sonnet-5-6`, `xhigh`) for large initial literature surveys to identify research directions or improvements. On the first refusal or failure, switch the same survey directly to Astra (`gpt-6.3-astra`, `medium`) once. Do not retry Sonnet. If the fallback fails, disclose the gap.
- Have both survey models read each paper's abstract and Discussion, including combined Results and Discussion sections. Flag missing sections and label any substitute conclusion explicitly.
- Use Opus (`anthropic/claude-opus-5-6`, `xhigh`) for ordinary literature searches and in-depth reading. On the first Opus refusal or failure **for a literature assignment**, switch that assignment directly to Astra (`gpt-6.3-astra`, `high`) without retrying.
- For in-depth reading, have Opus inspect the full available text and follow relevant claims into supplementary tables, figures, methods, source data and linked public datasets. Report what was checked by table, sheet, figure or accession and what remained unavailable. Apply the same scope to the literature fallback.

## Independent research review

### When to request review

- Request independent review for research work that involves a long run or multiple dependent steps. This includes designing an analysis, choosing between methods and interpreting results.
- Handle short questions, small reversible edits and routine operations such as downloads or format conversions directly.

### Reviewer selection

- Choose reviewers according to the main agent's model and the purpose of the review.
- Use the following `model` and `reasoning_effort` values with `spawn_agent`. Apply a user override only to the role or task the user specifies.

| Main agent | Plan or research direction review | Result verification only |
| --- | --- | --- |
| Astra (`gpt-6.3-astra`) with max or persistent effort | Run Fable (`anthropic/claude-fable-5-2`, `high`), Astra (`gpt-6.3-astra`, `max`) and Opus (`anthropic/claude-opus-5-6`, `xhigh`) in parallel. | Use Opus (`anthropic/claude-opus-5-6`, `xhigh`) alone. On its first refusal or failure, switch the same check directly to Astra (`gpt-6.3-astra`, `high`) alone. |
| Any other model, effort | No review. | No review. |

- Use `.codex/review/reviewers.json` for direction and verification, and `.codex/review/literature.json` for literature. Select the role before choosing the model and effort. If a reviewer is unavailable, keep the completed reviews and disclose the gap.

### Review responsibilities

- **Research direction.**
  - Use the panel to decide what to investigate next, which method to use and whether to continue, change direction or stop.
  - Ask each reviewer to prioritize testable hypotheses, identify the gap in prior work, propose a feasible analysis with a decisive comparison or control, and state which outcome would change their recommendation.
  - Ask them to flag numerical or implementation issues when they could change the scientific decision.
- **Result verification.**
  - Assign routine checks of numbers, reproducibility and compliance with agreed methods to the single verifier selected above.
  - Use `verification` first and `verification_fallback` only after a confirmed failure. If the fallback also fails, disclose the gap. Do not retry or add another verifier.
  - When both purposes apply, give the panel the research decision and send any separate verification work to that verifier.
  - Avoid asking the panel to repeat routine calculations.

### Review stages

- **Plan review.** Before committing to an analysis design, method or pipeline change that constrains later work, give each reviewer the proposed plan or candidate plans and the user's requirements.
- **Intermediate review.** Request review before launching a long run and when a completed result will become an input to later work. For direction decisions, ask which next analysis would best distinguish competing explanations.
- **Final review.** Before reporting completion, route outstanding checks by purpose. When a research decision remains, ask what the combined evidence supports and which follow-up would most affect that conclusion.

### Review procedure

- Start each reviewer with a fresh context (`fork_context: false`).
- Give reviewers working on the same question the same plan, diff or result and the criteria for judging it.
- Keep the reasoning that led to the decision out of the brief.
- Ask reviewers to inspect the material directly and report findings that affect the decision, correctness or the user's requirements.
- Include discarded or duplicated computation in verification checks.
- For a changed pipeline call, show its surrounding loops and rerun logic.
- Treat reviewers as peers. Reviewers may find issues even when the work is sound. Evaluate each finding on its merits and avoid unnecessary changes. The main agent makes the final decision.
- Keep completed reviews and disclose missing or substitute reviewers.

## Command timing and long-running jobs

- For short commands, set `yield_time_ms` to 10000–15000 unless there is useful work to run in parallel.
- For long jobs, use reliable completion notifications and verify the exit code or final status when notified. If notifications are unavailable or unreliable, check whether the job is still running at most once every 50 minutes. Keep the Colab checks below.

## Colab credits

- Use only the accounts and credit limits explicitly approved for this project. Check the private local balance and ledger before and after each job, allow for shutdown time and reserve the other session’s budget. Without a verified allowance use CPU only.
- Never allocate a GPU just to check status. Prepare inputs on CPU, check active sessions and reuse an available project runtime.
- Use at most one GPU, only when CPU execution is impractical and the job is ready.
- Set a hard time limit and automatic cleanup that works even if the local client hangs. Verify progress on Colab itself.
- Immediately release your session on completion, idle time, failure, disconnect or timeout and confirm its removal in Colab. These checks are exempt from the 50-minute rule.
