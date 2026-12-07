#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export LC_ALL=C
trap 'logger -p user.err -t yantra-postgres-backup "Backup failed at line $LINENO"' ERR

backup_root="${YANTRA_MANAGED_BACKUP_DIR:-$HOME/yantra-logical-backups/scheduled}"
mkdir -p -m 700 -- "$backup_root" "$backup_root/daily" "$backup_root/weekly"
for directory in "$backup_root" "$backup_root/daily" "$backup_root/weekly"; do
    [[ ! -L "$directory" && -O "$directory" && "$(stat -c %a "$directory")" == 700 ]]
done

exec 9>"$backup_root/backup.lock"
if ! flock -n 9; then
    logger -t yantra-postgres-backup 'Skipped overlapping execution'
    exit 0
fi

work="$(mktemp -d "$backup_root/.pending-XXXXXXXX")"
mkdir -m 700 -- "$work/daily" "$work/weekly"
cleanup() {
    local directory
    for directory in "$work/daily" "$work/weekly"; do
        if [[ -d "$directory" ]]; then
            rm -f -- "$directory/yantra.dump" "$directory/SHA256SUMS"
            rmdir -- "$directory"
        fi
    done
    rmdir -- "$work"
}
trap cleanup EXIT

daily="$backup_root/daily/$(date -u +%F)"
weekly="$backup_root/weekly/$(date -u +%G-W%V)"
if [[ ! -d "$daily" ]]; then
    docker exec yantra-postgres pg_dump -w -U yantra_migrator -d yantra -Fc > "$work/daily/yantra.dump"
    test -s "$work/daily/yantra.dump"
    docker exec -i yantra-postgres pg_restore --list < "$work/daily/yantra.dump" > /dev/null
    (cd "$work/daily" && sha256sum yantra.dump > SHA256SUMS && sha256sum -c SHA256SUMS)
    mv -T -- "$work/daily" "$daily"
fi
(cd "$daily" && sha256sum -c SHA256SUMS)

if [[ ! -d "$weekly" ]]; then
    ln -- "$daily/yantra.dump" "$daily/SHA256SUMS" "$work/weekly/"
    mv -T -- "$work/weekly" "$weekly"
fi
(cd "$weekly" && sha256sum -c SHA256SUMS)

prune() {
    local keep="$1"
    shift
    local entry
    local -a entries=()
    for entry in "$@"; do
        if [[ -d "$entry" && ! -L "$entry" ]]; then
            entries+=("$entry")
        fi
    done
    local index
    local excess=$(("${#entries[@]}" - keep))
    for ((index = 0; index < excess; index++)); do
        entry="${entries[index]}"
        rm -- "$entry/yantra.dump" "$entry/SHA256SUMS"
        rmdir -- "$entry"
    done
}

shopt -s nullglob
prune 7 "$backup_root"/daily/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]
prune 4 "$backup_root"/weekly/[0-9][0-9][0-9][0-9]-W[0-9][0-9]
logger -t yantra-postgres-backup 'Daily dump and weekly copy verified'
