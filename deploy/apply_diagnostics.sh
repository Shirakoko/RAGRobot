#!/bin/bash
# Invoked over SSH by upload_diagnostics.ps1. Only swaps the diagnostic snapshot.
set -euo pipefail
umask 077

root=/opt/sptaskrobot
service=sptaskrobot.service
vault=$root/local_state/diagnostics
active=$vault/active.json
previous=$vault/previous.json
mode=${1:-}
upload=''
work=''
changed=0
running=0
restart_attempted=0

if [[ "$mode" == publish ]]; then
    id=${2:-}
    digest=${3:-}
    [[ "$id" =~ ^[0-9a-f]{32}$ && "$digest" =~ ^[0-9a-f]{64}$ ]] || exit 1
    upload=$root/.diagnostic-upload-$id
    [[ -d "$upload" && ! -L "$upload" && -f "$upload/snapshot.json" && ! -L "$upload/snapshot.json" ]] || exit 1
elif [[ "$mode" != rollback ]]; then
    echo 'Expected publish or rollback.' >&2
    exit 1
fi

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
        restore "$work/previous.old" "$previous" || result=1
        if (( result == 0 && restart_attempted )); then
            sudo -n systemctl restart "$service" || result=1
        fi
        if (( result )); then
            echo "Automatic rollback failed; inspect the service and workspace: $work" >&2
        else
            echo 'The prior diagnostic snapshot was restored.' >&2
        fi
    fi
    if [[ -n "$work" ]] && (( result == 0 )); then
        rm -f -- "$work/active.old" "$work/previous.old" "$work/next"
        rmdir -- "$work"
    fi
    if [[ -n "$upload" ]]; then
        rm -f -- "$upload/snapshot.json"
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
for file in "$active" "$previous"; do
    [[ ! -L "$file" && ( ! -e "$file" || -f "$file" ) ]] || exit 1
done

if [[ "$mode" == publish ]]; then
    source=$upload/snapshot.json
    printf '%s  %s\n' "$digest" "$source" | sha256sum --check --status
else
    source=$previous
    [[ -f "$source" ]] || { echo 'No previous diagnostic snapshot.' >&2; exit 1; }
fi
"$root/.venv/bin/python" -B -m rag.diagnostic_index check --input "$source"
if [[ "$mode" == publish && -f "$active" ]] && cmp -s -- "$source" "$active"; then
    echo 'Diagnostic source content is unchanged; no restart needed.'
    exit 0
fi

work=$(mktemp -d "$vault/.switch-XXXXXXXX")
install -m 600 -- "$source" "$work/next"
if [[ -f "$active" ]]; then install -m 600 -- "$active" "$work/active.old"; fi
if [[ -f "$previous" ]]; then install -m 600 -- "$previous" "$work/previous.old"; fi
state=$(systemctl show -p ActiveState --value "$service")
case "$state" in
    active) running=1 ;;
    inactive|failed) ;;
    *) echo "Bot service is transitioning ($state); retry later." >&2; exit 1 ;;
esac

changed=1
mv -fT -- "$work/next" "$active"
if [[ -f "$work/active.old" ]]; then
    install -m 600 -- "$work/active.old" "$work/next"
    mv -fT -- "$work/next" "$previous"
else
    rm -f -- "$previous"
fi
if (( running )); then
    restart_attempted=1
    sudo -n systemctl restart "$service"
    systemctl is-active --quiet "$service"
fi
echo "Diagnostic snapshot switched; running bot restarted if active."
