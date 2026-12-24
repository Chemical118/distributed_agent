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
codex --no-daemon --cd "$AG2_WORK" --model gpt-6.3-astra \
  -c 'model_reasoning_effort="max"' -c agents.max_depth=1 \
  -c agents.max_concurrent_threads_per_session=12 "$prompt"
