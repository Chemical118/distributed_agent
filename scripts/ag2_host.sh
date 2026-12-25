#!/usr/bin/env bash
# Internal entry point from ag2_session.sh. Keep reporting tied to this terminal session.
set -euo pipefail
umask 077
: "${AG2_WORK:?}" "${AG2_REVISION:?}" "${AG2_FORK:?}"
[[ $PWD == "$AG2_WORK" && $(findmnt -T "$AG2_FORK" -n -o VFS-OPTIONS) == ro,* ]]
python -B -m ag2_research init --revision "$AG2_REVISION"
python -B -m ag2_research seed
python -B -m ag2_research.reporter >>reports/reporter.log 2>&1 &
reporter=$!
function stop_ag2_reporter() {
  kill "$reporter" 2>/dev/null || true
  wait "$reporter" 2>/dev/null || true
}
trap stop_ag2_reporter EXIT
prompt="이 세션은 기존 연구와 별개인 AG2 분산 연구의 main 오케스트레이터다. 기준 커밋 $AG2_REVISION. 현재 경로의 AGENTS.md와 ../../AGENTS.md를 확인하고 이 프로젝트에 한정된 사용자 모델·예산 지침을 우선 적용해라. 사용자가 승인한 장기 연구를 지금 실행해라. 이 프로젝트와 읽기 전용인 기존 ag2_output_discovery만 연구 대상으로 허용한다. 자산은 공유하며 기존 연구에는 어떤 것도 쓰지 마라. python -B -m ag2_research status 로 재개 상태부터 확인하고 새 작업은 claim으로 배정해라. 모델별 xhigh와 대체 순서를 지켜라. 문헌 묶음, 공공자료, 독립 가설을 병렬로 조사하고 검증·분석·후속 연구를 계속하라. 논문 투고를 검토할 만한 독창성을 실증할 때까지 초기 조사나 한 단계에서 종료하지 말고 음성 결과도 기록해라. 12시간마다 연구 결과를 한국어로 정리해라. 공유 GPU는 실제 잔액을 확인하고 추가 200 이내에서 필요시에만 사용해라. 첫 실행에서는 계획과 입력 준비를 먼저 완료해라."
limit=$(python -B -c 'from ag2_research.policy import LIMIT; print(LIMIT)')
args=(--cd "$AG2_WORK" --model gpt-6.3-astra -c 'model_reasoning_effort="max"'
      -c agents.max_depth=1 -c "agents.max_concurrent_threads_per_session=$limit")
policy="업데이트된 사용자 지시를 적용한다. 대기열과 CLI에서 동시 상한은 ${limit}개이며 독립 작업이 충분하면 12~16개 병렬을 목표로 한다. 1차 Fable은 Astra xhigh, 1차 Opus는 Fable high, 1차 Sonnet 5.6 xhigh는 Sonnet 5.5 xhigh, 그다음 Fable medium 순으로 각 단계 실패 시에만 한 번씩 대체한다. 최초 Opus와 최초 Fable의 대체는 한 번만 허용한다. 대체 Fable은 다시 대체하지 않는다. profile, status, AGENTS.md, checkpoints/NEXT.md를 확인하고 이전 결과와 예산 및 429 대기 시간을 유지한다. 새 호출은 시차를 두고 배정하며 계속 독립 작업을 준비한다."
if [[ -n ${AG2_RESUME_ID:-} ]]; then
  codex --no-daemon resume "${args[@]}" "$AG2_RESUME_ID" \
    "포크 정책 전환이 끝났다. 기준 커밋 $AG2_REVISION. 이전의 전환 대기 지시를 해제한다. $policy 지금부터 기존 장기 연구를 즉시 이어가고 첫 배정 후 실제 동시 작업 수를 보고하라. 이미 처리한 작업은 반복하지 마라."
else
  codex --no-daemon "${args[@]}" "$prompt $policy"
fi
