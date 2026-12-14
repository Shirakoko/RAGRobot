#!/bin/bash
# Invoked over SSH by upload_diagnostics.ps1. Replaces the task toolchain source file.
set -euo pipefail
umask 077

root=/opt/sptaskrobot
service=sptaskrobot.service
vault=$root/local_state/diagnostics
active=$vault/active.json
mode=${1:-}
upload=''
work=''
changed=0

if [[ "$mode" != publish ]]; then
    echo 'Expected publish.' >&2
    exit 1
fi
id=${2:-}
digest=${3:-}
[[ "$id" =~ ^[0-9a-f]{32}$ && "$digest" =~ ^[0-9a-f]{64}$ ]] || exit 1
upload=$root/.diagnostic-upload-$id
[[ -d "$upload" && ! -L "$upload" && -f "$upload/source.json" && ! -L "$upload/source.json" ]] || exit 1

restore() {
    if [[ -f "$1" ]]; then
        mv -fT -- "$1" "$2"
    else
        rm -f -- "$2"
    fi
}

finish() {
    local status=$1 result=0
    trap - EXIT
    trap '' HUP INT TERM
    set +e
    if (( status != 0 && changed )); then
        restore "$work/active.old" "$active" || result=1
        if (( result )); then
            echo "Could not restore the previous file; inspect: $work" >&2
        else
            echo 'The previous toolchain source file was restored.' >&2
        fi
    fi
    if [[ -n "$work" ]] && (( result == 0 )); then
        rm -f -- "$work/active.old" "$work/next"
        rmdir -- "$work"
    fi
    if [[ -n "$upload" ]]; then
        rm -f -- "$upload/source.json"
        rmdir -- "$upload"
    fi
    exit "$status"
}

trap 'finish $?' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

exec 9>"$root/.knowledge-sync.lock"
flock -n 9 || { echo 'Another bot update is in progress.' >&2; exit 1; }
[[ "$(systemctl show -p LoadState --value "$service")" == loaded &&
   "$(systemctl show -p WorkingDirectory --value "$service")" == "$root" &&
   "$(systemctl show -p User --value "$service")" == "$(id -un)" &&
   -x "$root/.venv/bin/python" ]] || { echo 'Run as the deployed bot service user.' >&2; exit 1; }

cd "$root"
for directory in "$root/local_state" "$vault"; do
    [[ ! -L "$directory" && ( ! -e "$directory" || -d "$directory" ) ]] || exit 1
    mkdir -p -m 700 -- "$directory"
done
chmod 700 -- "$vault"
for file in "$active"; do
    [[ ! -L "$file" && ( ! -e "$file" || -f "$file" ) ]] || exit 1
done

source=$upload/source.json
printf '%s  %s\n' "$digest" "$source" | sha256sum --check --status
"$root/.venv/bin/python" -B -m rag.diagnostic_index check --input "$source"
if [[ -f "$active" ]] && cmp -s -- "$source" "$active"; then
    echo 'Toolchain source is unchanged.'
    exit 0
fi

work=$(mktemp -d "$vault/.switch-XXXXXXXX")
install -m 600 -- "$source" "$work/next"
if [[ -f "$active" ]]; then install -m 600 -- "$active" "$work/active.old"; fi

changed=1
mv -fT -- "$work/next" "$active"
echo "Toolchain source replaced."
