#!/usr/bin/env bash
# Internal entry point from ag2_session.sh. Keep reporting tied to this terminal session.
set -euo pipefail
umask 077
: "${AG2_WORK:?}" "${AG2_REVISION:?}" "${AG2_FORK:?}"
[[ $PWD == "$AG2_WORK" && $(findmnt -T "$AG2_FORK" -n -o VFS-OPTIONS) == ro,* ]]
python -B -m ag2_research init --revision "$AG2_REVISION"
python -B -m ag2_research model-order "$AG2_FORK/scripts/ag2_workspace/model-orders/user-20261226-1727.json"
python -B -m ag2_research model-order "$AG2_FORK/scripts/ag2_workspace/model-orders/user-20261228-0109.json"
python -B -m ag2_research seed
python -B -m ag2_research.reporter >>reports/reporter.log 2>&1 &
reporter=$!
function stop_ag2_reporter() {
  kill "$reporter" 2>/dev/null || true
  wait "$reporter" 2>/dev/null || true
}
trap stop_ag2_reporter EXIT
prompt="$(cat "$AG2_FORK/scripts/ag2_workspace/goals/ag_toy_dist_run.txt")"
limit=$(python -B -c 'from ag2_research.policy import LIMIT; print(LIMIT)')
args=(--cd "$AG2_WORK" --model gpt-6.3-astra -c 'model_reasoning_effort="max"'
      -c agents.max_depth=1 -c "agents.max_concurrent_threads_per_session=$limit")
if [[ -n ${AG2_RESUME_ID:-} ]]; then
  codex --no-daemon resume "${args[@]}" "$AG2_RESUME_ID" "$prompt"
else
  codex --no-daemon "${args[@]}" "$prompt"
fi
