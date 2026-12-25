#!/usr/bin/env bash
# Run inside an interactive terminal. Only the explicit "start" subcommand starts Codex.
set -euo pipefail
umask 077
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
workspace=$(dirname "$repo")
root="$workspace/research/ag2_output_discover_dist"
old="$workspace/research/ag2_output_discovery"
mode=${1:-}
case "$mode" in
  check|start) ;;
  resume)
    [[ ${3:-} =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || {
      echo "resume requires an explicit session UUID" >&2; exit 2;
    } ;;
  *) echo "usage: $0 check | start FULL_FORK_COMMIT | resume FULL_FORK_COMMIT SESSION_UUID" >&2; exit 2 ;;
esac
for tool in bwrap codex python git flock findmnt; do command -v "$tool" >/dev/null; done
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$repo/src:$root/.deps"
export PAPER_READER_CACHE="$root/literature/cache"
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=2
export AG2_FORK="$repo" AG2_WORK="$root"
python -B -c 'from ag2_research.policy import checked_root; import os, pathlib; checked_root(pathlib.Path(os.environ["AG2_WORK"]))'
if [[ $mode != check ]]; then
  revision=$(git -C "$repo" rev-parse HEAD)
  [[ "$revision" == "${2:-}" ]] || { echo "commit mismatch" >&2; exit 1; }
  [[ -z $(git --no-optional-locks -C "$repo" status --porcelain) ]] || {
    echo "fork has uncommitted files" >&2; exit 1;
  }
  mkdir -p "$root"
fi
[[ -d $root ]] || { echo "missing project directory" >&2; exit 1; }
# Protect both links and backing storage, also for tools spawned by the TUI.
mounts=(--dev-bind / / --ro-bind "$workspace" "$workspace" --bind "$root" "$root")
if [[ -L $old/data ]]; then
  disk=$(realpath -e "$old/data")
  mounts+=(--ro-bind "$disk" "$disk")
fi
mounts+=(--chdir "$root")
bwrap "${mounts[@]}" -- bash -eu -c '
    for path in "$AG2_FORK" "$AG2_WORK/../ag2_output_discovery" "$AG2_WORK/../ag2_output_discovery/data"; do
        if [[ -e $path ]]; then
            [[ $(findmnt -T "$path" -n -o VFS-OPTIONS) == ro,* ]] || exit 1
        fi
    done
    [[ $(findmnt -T "$AG2_WORK" -n -o VFS-OPTIONS) == rw,* ]]
    python -B -m ag2_research profile > /dev/null
    codex --version
    echo "Verified read-only reference mounts and writable run directory."
'
if [[ $mode == check ]]; then exit 0; fi
export AG2_REVISION=$revision
unset AG2_RESUME_ID
if [[ $mode == resume ]]; then export AG2_RESUME_ID=$3; fi
# Prevent two live coordinators. Do not expose a TUI daemon outside this namespace.
exec bwrap "${mounts[@]}" -- flock -n -E 73 -o .coordinator.lock bash "$repo/scripts/ag2_host.sh"
