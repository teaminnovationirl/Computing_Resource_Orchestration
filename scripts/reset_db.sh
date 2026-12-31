#!/usr/bin/env bash
# Drop and rebuild the development database. Never run it during a measured run.
# Usage: ./scripts/reset_db.sh [--demo]
# Without --demo the database holds no account: the server shows a setup code at its start and its first administrator
# claims it. --demo adds db/demo.sql (four accounts whose passwords are in the repository, two lab sessions, problem 12)
# and copies seed_data/problems; never use it on a server for students.
set -euo pipefail
DEMO=
case "${1:-}" in
    --demo) DEMO=1 ;;
    "") ;;
    *) echo "usage: scripts/reset_db.sh [--demo]" >&2; exit 2 ;;
esac
ADMIN_URL=${ADMIN_DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/postgres}
DB=${DB_NAME:-orch}
DATA=${DATA_DIR:-./data}
python -m scripts.capacity --check-database "$DB"   # D-46: stop first unless DATABASE_URL names $DB
psql "$ADMIN_URL" -v ON_ERROR_STOP=1 -f db/roles.sql
psql "$ADMIN_URL" -c "DROP DATABASE IF EXISTS $DB WITH (FORCE)" -c "CREATE DATABASE $DB"
psql "${ADMIN_URL%/*}/$DB" -v ON_ERROR_STOP=1 -f db/schema.sql -f db/seed.sql ${DEMO:+-f db/demo.sql}
# spool: uploads waiting for submit(), on the same drive as payloads so the move is a rename (D-90); only
# the server reads it, so no other local account sees uploads in flight
mkdir -p "$DATA/problems" "$DATA/payloads" "$DATA/runs" "$DATA/logs" "$DATA/spool"
# the server refuses a DATA_DIR folder that others can write (app/main.py), which a umask of 002 would leave;
# 755, not 700: the sandbox user reads payloads; logs is 700 as spool is, since server.log holds user_ids and
# addresses (C-1b's security review, finding 5)
chmod go-w "$DATA" "$DATA/problems" "$DATA/payloads" "$DATA/runs"
chmod 700 "$DATA/spool" "$DATA/logs"
if [ -n "$DEMO" ]; then cp -r seed_data/problems/. "$DATA/problems/"; fi
chmod -R go-w "$DATA/problems"   # what cp made under a umask of 002 (finding 9)
python -m scripts.capacity --profile "${CAPACITY_PROFILE:-s0}"
