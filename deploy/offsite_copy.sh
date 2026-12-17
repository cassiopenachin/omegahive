#!/bin/sh
# Copy the finished backups off this host, then prune the remote by age.
#
# The pg dump (03:00) and the workspace bundle and host-state archive (03:15) all land in
# OMEGAHIVE_BACKUP_DIR on this host's own disk, so losing the disk loses them with
# everything else. This uploads them to OMEGAHIVE_OFFSITE_REMOTE, an rclone remote path.
#
# A COPY, NEVER A SYNC: a sync would mirror a wiped or damaged local directory onto the
# remote. Here the remote only gains files, and loses one only when it is older than
# OMEGAHIVE_OFFSITE_KEEP_DAYS (default 14) by its modification time, which rclone carries
# over from the local file, AND this host no longer keeps it. The local rotation keeps the
# newest 14 of each family by count, which can be older than the retention: a routes
# snapshot changes rarely, and a dump outage stops new dumps. The remote therefore holds
# everything the host holds, plus anything younger than the retention. Pruning runs only
# after an upload that succeeded, so a run that cannot upload never shrinks the remote.
#
# Only finished backups go: the hidden .partial files a run in progress writes match none
# of the includes, and a file modified in the last 10 minutes waits for the next run.
#
# Installed to ~/.local/bin/omegahive-offsite; omegahive-offsite.timer runs it at 03:45.
# Credentials are rclone's own (its config file); none pass through here.
set -eu

dir="${OMEGAHIVE_BACKUP_DIR:-${HOME}/omegahive-backups}"
remote="${OMEGAHIVE_OFFSITE_REMOTE:-}"
days="${OMEGAHIVE_OFFSITE_KEEP_DAYS-14}"

if [ -z "${remote}" ]; then
    echo "OMEGAHIVE_OFFSITE_REMOTE is not set: nothing to copy to (an rclone remote path)" >&2
    exit 1
fi
case "${days}" in
    ''|*[!0-9]*|0*) echo "OMEGAHIVE_OFFSITE_KEEP_DAYS must be a whole number of days above 0, not '${days}'" >&2
                    exit 1 ;;
esac

rclone copy "${dir}" "${remote}" --min-age 10m \
    --include "omegahive-*.sql" --include "hive-workspace-*.bundle" \
    --include "files-*.tar.gz" --include "routes-*.json"

kept=$(mktemp)
trap 'rm -f "${kept}"' EXIT
for f in "${dir}"/*; do
    [ -f "${f}" ] && basename "${f}"
done > "${kept}"
rclone delete "${remote}" --min-age "${days}d" --exclude-from "${kept}"
echo "copied ${dir} to ${remote}; remote files older than ${days} days and no longer kept here removed"
