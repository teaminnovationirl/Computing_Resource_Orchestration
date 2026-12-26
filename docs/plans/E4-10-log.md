# E4-10: log

The slice's record (docs/plans/E4-10.md), steps in order. Part 1, the server: steps 0 to 9.

## Step 0, the records

The plan with the owner's six changes (R1 to R6) approved on 2026-12-26. Decisions D-373 to D-377; docs/SUMMARY.md has E1-4's merge commit.

## Step 1, the database

- Tests first: 52 failed and 151 passed before the tables, for the missing tables, names and counts; then green.
- The four tables, two columns, triggers and grants as planned. PostgreSQL 16 answers a refused ON DELETE RESTRICT with 23503, not 23001 (18's): the new tests say so.
- db/demo.sql is new; `reset_db -Demo` (`--demo`) loads it and copies seed_data/problems, tested by running the script on a database of its own, with and without it.
- Beyond the plan: an older database lacks the four tables too, and the start's answer listed them without a fix. The missing columns are now looked at first, whose answer says to rebuild with scripts/reset_db.
- tests/schema, tests/system/test_startup.py, tests/common/test_startup_checks.py and tests/e3/test_placement.py: 245 passed, 1 skipped. ruff 0, pyright 0.
