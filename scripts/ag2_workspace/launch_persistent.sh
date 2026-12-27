#!/usr/bin/env bash
# Start only when explicitly requested, inside the user's own ag_toy window.
set -euo pipefail
umask 077
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
workspace=$(cd -- "$here/../../.." && pwd -P)
cd -- "$workspace"
[[ -f AGENTS.md && -f .codex/ag2-exchange/DIRECTION.md && -f .codex/review/reviewers.json ]]
case ${1:-} in
    check) echo "ag_toy settings ready"; exit 0 ;;
    start) [[ $# == 1 ]] ;;
    resume) [[ $# == 2 && $2 =~ ^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$ ]] ;;
    *) echo "Usage: launch_persistent.sh check | start | resume THREAD_ID" >&2; exit 2 ;;
esac
prompt="$(cat "$here/goals/ag_toy.txt")"
prompt+=" 사용자 승인 목표를 확인·설정한 후 진행하세요. 기존 결과·장기 작업·기한을 먼저 확인하세요. 해당 연구 폴더만 연구 대상으로 사용하며 .codex/ag2-exchange 안내에 따라 교환과 자정 후보 제출을 유지하세요."
args=(--cd "$workspace" --model gpt-6.3-astra -c 'model_reasoning_effort="persistent"'
      -c agents.max_concurrent_threads_per_session=50 -c agents.max_depth=2
      -c model_context_window=512000 -c model_auto_compact_token_limit=430000)
# An OS lock prevents two instances started by this launcher.
if [[ $1 == resume ]]; then
    exec flock -n -E 73 -o .codex/ag2-persistent.lock codex resume "${args[@]}" "$2" "$prompt"
fi
exec flock -n -E 73 -o .codex/ag2-persistent.lock codex "${args[@]}" "$prompt"
