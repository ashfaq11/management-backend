#!/usr/bin/env bash
# Nightly logical backup of the management schema (cron): keeps 14 compressed dumps in /var/lib/management/backups.
# Only for the Postgres container on this box; with an external/managed database use its own backups.
set -euo pipefail
docker inspect management-pg >/dev/null 2>&1 || { echo "no local management-pg container; skipping"; exit 0; }
mkdir -p /var/lib/management/backups
f=/var/lib/management/backups/management-$(date +%F).sql.gz
docker exec management-pg pg_dump -U management -d management --schema=management | gzip > "$f.tmp" && mv "$f.tmp" "$f"
ls -1t /var/lib/management/backups/management-*.sql.gz | tail -n +15 | xargs -r rm --
# restore: see restore.sh (it also reinstalls the btree_gist extension a schema-only dump omits)
