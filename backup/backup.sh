#!/bin/bash
# backup.sh -- pg_dump on a loop, running straight inside the postgres:16-
# alpine image already used by service `db`: no scheduler daemon,
# no extra image, `pg_dump` is already on this image's PATH. Runs as the
# `db-backup` service in docker-compose.yml.
#
# Why this exists from the start, not "later": video files can be
# re-uploaded from source; the slug history (which address plays what,
# and which addresses are tombstoned) cannot -- it only exists in
# this database. Losing it breaks every link already handed out to friends.
#
# Usage:
#   backup.sh          -- loop forever, one dump every 24h
#   backup.sh --once    -- do a single dump and exit (used by the compose
#                          verify step, and by hand for an on-demand backup)
set -euo pipefail

BACKUP_DIR="${MYTUBE_BACKUP_DIR:-/backups}"
KEEP_DAYS="${MYTUBE_BACKUP_KEEP_DAYS:-7}"
EVENT_DIR="${MYTUBE_BACKUP_EVENTS_DIR:-}"
EVENT_GID="${MYTUBE_BACKUP_EVENTS_GID:-}"
MAX_PENDING_EVENTS=256

dump_once() {
  mkdir -p "$BACKUP_DIR" || return 1
  local ts out pending
  ts="$(date -u +%Y%m%dT%H%M%SZ)" || return 1
  out="$BACKUP_DIR/mytube-${ts}.sql.gz"
  pending="$(mktemp "$BACKUP_DIR/.mytube-${ts}.XXXXXXXX")" || return 1

  # --clean --if-exists makes the dump self-sufficient: it emits DROP ... IF
  # EXISTS before every CREATE, so it restores into a live database as well as
  # an empty one. Without it the dump only loads into a freshly created database,
  # and restoring over an existing one fails on the first CREATE TABLE — which is
  # the case that actually matters, since you restore when the data is there and
  # wrong, not when it is absent.
  #
  # The flag below drops only the *rows* of the session table, not the table
  # itself: a session is a login, and restoring last week's dump should not
  # resurrect logins that should have died days ago. The table's own
  # definition stays in the dump, which is what keeps the restore's drop
  # order coherent -- a live database already has a sessions row referencing
  # operator_credential by foreign key (migrations run on every container
  # start), and the table-omitting form of this flag would drop both the
  # CREATE and the DROP TABLE IF EXISTS for it, leaving that foreign key
  # standing when the dump reaches DROP TABLE IF EXISTS
  # public.operator_credential and aborting the whole restore under
  # --clean --if-exists's own ON_ERROR_STOP requirement. The credential row
  # itself is deliberately not excluded: a real-cost password hash is
  # exactly what a backup is for, and a restore that left nobody able to
  # sign in would be the worse outcome.
  # Apply the caller's umask to the finished dump as a shell redirection
  # would, while keeping the mktemp staging file private.
  if pg_dump --clean --if-exists --exclude-table-data=public.sessions "$MYTUBE_DATABASE_URL" 2>/dev/null \
      | gzip > "$pending" && chmod =rw "$pending" && mv -- "$pending" "$out"; then
    echo "backup: ok -- $out ($(wc -c < "$out") bytes)"
  else
    rm -f -- "$pending"
    echo "backup: FAILED at $ts" >&2
    return 1
  fi

  # `find -delete` on zero matches is a no-op, not an error -- safe under
  # `set -e`, unlike a `grep` with no match (a shell trap).
  find "$BACKUP_DIR" -name 'mytube-*.sql.gz' -mtime "+${KEEP_DAYS}" -delete
}

# A short exclusive lock serializes publication, including one-shot runs
# alongside the scheduler. The consumer only sees completed JSON records.
publish_outcome() (
  local outcome="$1" reason="$2" occurred_at event_id
  [[ -n "$EVENT_DIR" ]] || return 0
  export LC_ALL=C
  umask 007
  mkdir -p -- "$EVENT_DIR" || return 1
  if [[ -n "$EVENT_GID" ]]; then
    [[ "$EVENT_GID" =~ ^[0-9]+$ ]] || return 1
    chgrp "$EVENT_GID" "$EVENT_DIR" || return 1
    chmod 2770 "$EVENT_DIR" || return 1
  fi
  exec 9>>"$EVENT_DIR/.producer.lock" || return 1
  timeout 5 flock -x 9 || return 1

  shopt -s nullglob
  local events=("$EVENT_DIR"/*.json)
  (( ${#events[@]} < MAX_PENDING_EVENTS )) || return 1
  occurred_at="${EPOCHREALTIME:-}"
  if [[ ! "$occurred_at" =~ ^[0-9]{10}\.[0-9]{6}$ ]]; then
    occurred_at="$(date -u +%s).000000" || return 1
  fi
  read -r event_id < /proc/sys/kernel/random/uuid || return 1

  # Reserve a single staging name while the producer lock is held, so
  # interrupted writers cannot accumulate temporary event files.
  local pending="$EVENT_DIR/.pending"
  rm -f -- "$pending" || return 1
  trap 'rm -f -- "$pending"' EXIT
  printf '{"version":1,"id":"%s","operation":"database_dump","outcome":"%s","reason":"%s","occurred_at":"%s"}\n' \
    "$event_id" "$outcome" "$reason" "$occurred_at" >"$pending" || return 1
  sync "$pending" || return 1
  mv -- "$pending" "$EVENT_DIR/$occurred_at-$event_id.json" || return 1
  sync "$EVENT_DIR"
)

run_backup() {
  local status=0 outcome=succeeded reason=completed
  dump_once || status=$?
  if (( status != 0 )); then
    outcome=failed
    reason=backup_failed
  fi
  publish_outcome "$outcome" "$reason" 2>/dev/null \
    || echo "backup: could not publish the backup outcome" >&2
  return "$status"
}

if [[ "${1:-}" == "--once" ]]; then
  run_backup
  exit $?
fi

while true; do
  run_backup || echo "backup: run failed, will retry after the usual interval" >&2
  sleep 86400
done
