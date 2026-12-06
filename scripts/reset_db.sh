#!/usr/bin/env bash
# Drop and rebuild the development database. Never run it during a measured run.
set -euo pipefail
ADMIN_URL=${ADMIN_DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/postgres}
DB=${DB_NAME:-orch}
DATA=${DATA_DIR:-./data}
python -m scripts.capacity --check-database "$DB"   # D-46: stop first unless DATABASE_URL names $DB
psql "$ADMIN_URL" -v ON_ERROR_STOP=1 -f db/roles.sql
psql "$ADMIN_URL" -c "DROP DATABASE IF EXISTS $DB WITH (FORCE)" -c "CREATE DATABASE $DB"
psql "${ADMIN_URL%/*}/$DB" -v ON_ERROR_STOP=1 -f db/schema.sql -f db/seed.sql
# spool: uploads waiting for submit(), on the same drive as payloads so the move is a rename (D-90); only
# the server reads it, so no other local account sees uploads in flight
mkdir -p "$DATA/problems" "$DATA/payloads" "$DATA/runs" "$DATA/logs" "$DATA/spool"
# the server refuses a DATA_DIR folder that others can write (app/main.py), which a umask of 002 would leave;
# 755, not 700: the sandbox user reads payloads; logs is 700 as spool is, since server.log holds user_ids and
# addresses (C-1b's security review, finding 5)
chmod go-w "$DATA" "$DATA/problems" "$DATA/payloads" "$DATA/runs"
chmod 700 "$DATA/spool" "$DATA/logs"
cp -r seed_data/problems/. "$DATA/problems/"
chmod -R go-w "$DATA/problems"   # what cp made under a umask of 002 (finding 9)
python -m scripts.capacity --profile "${CAPACITY_PROFILE:-s0}"
