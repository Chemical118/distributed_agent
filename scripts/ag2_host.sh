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
policy="기준 버전 $AG2_REVISION. 현재 및 상위 지침, 공유 절차와 checkpoints/NEXT.md, profile, status, model-orders를 확인한다. 사용자 명령은 effective_routes와 effective_groups를 따르고 판단별로 필요한 심사만 선택한다. 병렬 역할은 claim-group으로 예약하고 유효한 한 건부터 독립된 후속 작업을 진행한다. 진행 중인 배정은 보존한다. 이전 결과를 반복하지 않는다. 최대 ${limit}개 동시 작업이며 429 응답의 대기 기한을 유지한다. 12시간 보고에 다섯 유형의 검토와 새 모델 가설, AG2 대조 및 보류 근거를 기록한다. 새 목표를 장기 목표로 적용하고 진행한다."
if [[ -n ${AG2_RESUME_ID:-} ]]; then
  codex --no-daemon resume "${args[@]}" "$AG2_RESUME_ID" "$prompt $policy"
else
  codex --no-daemon "${args[@]}" "$prompt $policy"
fi
