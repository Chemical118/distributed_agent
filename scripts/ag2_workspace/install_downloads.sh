#!/usr/bin/env bash
# Install the catalogs and timer. Never overwrite a project's protection list.
set -euo pipefail
umask 077
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
cd -- "$HOME/95_genome_research"
[[ "$here" == "$PWD/distributed_agent/scripts/ag2_workspace" ]]
root="/home/$(id -un)/95_genome_research/shared_data"
python_bin=$(command -v python)
[[ "$python_bin" = /* && "$python_bin" != *[\&\|\"\%]* ]]
"$python_bin" -I -B -c 'import requests, hashlib; assert hasattr(hashlib, "file_digest")'
mkdir -p -m 700 -- "$root" "$HOME/.config/systemd/user"
[[ -O "$root" && "$(realpath -- "$root")" == "$root" ]]
if [[ ! -e shared_data && ! -L shared_data ]]; then
    ln -s -- "$root" shared_data
fi
[[ "$(realpath -- shared_data)" == "$root" ]]
"$python_bin" -I -B "$here/downloads.py" init
units="$HOME/.config/systemd/user"
tmp=$(mktemp -d)
trap 'rm -f -- "$tmp/ag2-downloads.service" "$tmp/ag2-downloads-preflight@.service" "$tmp/ag2-downloads.timer"; rmdir -- "$tmp"' EXIT
for service in ag2-downloads.service ag2-downloads-preflight@.service; do
    sed "s|@PYTHON@|$python_bin|g" "$here/systemd/$service" > "$tmp/$service"
done
cp "$here/systemd/ag2-downloads.timer" "$tmp/"
systemd-analyze --user verify "$tmp"/ag2-downloads.{service,timer} "$tmp/ag2-downloads-preflight@shared.service"
for unit in ag2-downloads.service ag2-downloads.timer ag2-downloads-preflight@.service; do
    [[ ! -L "$units/$unit" ]]
    install -C -m 600 "$tmp/$unit" "$units/$unit"
done
systemctl --user daemon-reload
systemctl --user enable --now ag2-downloads.timer
systemctl --user list-timers ag2-downloads.timer --no-pager
