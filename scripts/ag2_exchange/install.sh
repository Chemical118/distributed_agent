#!/usr/bin/env bash
# Deploy the reviewed files only. Keep both mailboxes and all dated runs in place.
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
workspace="$HOME/95_genome_research"
state="$workspace/.codex/ag2-exchange"
units="$HOME/.config/systemd/user"
mode=${1:-install}
if (( $# > 1 )) || [[ "$mode" != install && "$mode" != --check ]]; then
    echo 'Usage: install.sh [install|--check]' >&2
    exit 2
fi
if [[ "$mode" == install ]]; then
    mkdir -p -- "$workspace/daily_report" "$state"/{ag_toy,history,run,tests,systemd} "$units"
fi

sync_review_file() {
    local src=$1 target=$2
    if [[ -L "$target" ]]; then
        echo "Unexpected symlink at $target" >&2
        exit 1
    fi
    if [[ "$mode" == install ]]; then
        install -C -m 0600 -- "$src" "$target"
    fi
    cmp -- "$src" "$target"
}

for file in exchange.py submission.py reporting.py review_cli.py panel.py \
            README.md OPERATIONS.md DIRECTION.md DATA_ACCESS.md tests/test_{exchange,panel,reporting,retry}.py; do
    sync_review_file "$file" "$state/$file"
done
for file in systemd/ag2-{daily-review,exchange}.{service,timer}; do
    sync_review_file "$file" "$state/$file"
    sync_review_file "$file" "$units/${file##*/}"
done
echo "Verified AG2 review files and user units. No timer or model was started."
