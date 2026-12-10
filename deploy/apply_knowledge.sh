#!/bin/bash
set -euo pipefail
umask 077

root=/opt/sptaskrobot
service=sptaskrobot.service
archive=${1:-}
name=${archive##*/}
if [[ "$archive" != "$root/$name" || ! "$name" =~ ^\.knowledge-upload-[0-9a-f]{32}\.tar\.gz$ || ! -f "$archive" || -L "$archive" ]]; then
    echo 'Expected a staged knowledge archive under the application directory.' >&2
    exit 1
fi

manifest=$root/feishu_sources.json
index=$root/chroma_db/feishu
stage=''
backup=''
was_active=0
stop_attempted=0
start_attempted=0

restore() {
    local saved=$1 live=$2 rejected=$3
    [[ -e "$saved" ]] || return 0
    if [[ -e "$live" ]]; then
        mv -T -- "$live" "$rejected" || return 1
    fi
    mv -T -- "$saved" "$live"
}

finish() {
    local status=$1 rollback_ok=1
    trap - EXIT
    trap '' HUP INT TERM
    set +e

    if (( status != 0 && stop_attempted )); then
        if (( start_attempted )) && ! sudo -n systemctl stop "$service"; then
            rollback_ok=0
        fi
        if (( rollback_ok )) && [[ -n "$backup" ]]; then
            restore "$backup/feishu" "$index" "$stage/rejected-feishu" || rollback_ok=0
            restore "$backup/feishu_sources.json" "$manifest" "$stage/rejected-sources.json" || rollback_ok=0
        fi
        if (( rollback_ok )); then
            echo 'Update failed; the previous knowledge files are in place.' >&2
            if (( was_active )) && ! sudo -n systemctl start "$service"; then
                echo 'Could not restart the previous service. Inspect systemctl status before retrying.' >&2
            fi
        else
            echo "Could not finish rollback. Inspect the service and backup before retrying: $backup" >&2
        fi
    fi

    rm -f -- "$archive"
    if [[ -n "$stage" ]] && ! rmdir -- "$stage" 2>/dev/null; then
        echo "Unapplied files retained at: $stage" >&2
    fi
    exit "$status"
}

trap 'finish $?' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# An upload can finish while another update is running. Only one may switch live files.
exec 9>"$root/.knowledge-sync.lock"
if ! flock -n 9; then
    echo 'Another knowledge upload is being applied. Try again after it finishes.' >&2
    exit 1
fi

if [[ "$(systemctl show -p LoadState --value "$service")" != loaded ||
      "$(systemctl show -p WorkingDirectory --value "$service")" != "$root" ||
      ! -x "$root/.venv/bin/python" || ! -f "$root/check_knowledge.py" ||
      ! -f "$manifest" || ! -f "$index/active.json" ]]; then
    echo 'First deploy the bot under /opt/sptaskrobot and set up sptaskrobot.service. Nothing was switched.' >&2
    exit 1
fi

stage=$(mktemp -d "$root/.knowledge-stage-XXXXXXXX")
tar --no-same-owner --no-same-permissions -xzf "$archive" -C "$stage" -- feishu_sources.json feishu
[[ -f "$stage/feishu_sources.json" && -f "$stage/feishu/active.json" && -f "$stage/feishu/chroma.sqlite3" ]]

mkdir -p "$root/.knowledge-backups"
backup=$(mktemp -d "$root/.knowledge-backups/$(date +%Y%m%d-%H%M%S)-XXXXXXXX")
if systemctl is-active --quiet "$service"; then was_active=1; fi
stop_attempted=1
sudo -n systemctl stop "$service"

mv -T -- "$index" "$backup/feishu"
mv -T -- "$manifest" "$backup/feishu_sources.json"
mv -T -- "$stage/feishu" "$index"
mv -T -- "$stage/feishu_sources.json" "$manifest"

cd "$root"
"$root/.venv/bin/python" -B check_knowledge.py
start_attempted=1
sudo -n systemctl start "$service"
systemctl is-active --quiet "$service"

echo "Knowledge check passed and service started. Previous snapshot: $backup"
