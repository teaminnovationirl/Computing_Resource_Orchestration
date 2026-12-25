# Slice C-1a: log

Each step's results and each review pass's findings (CLAUDE.md, Planning and records; D-318). The plan is docs/plans/C-1a.md; its owner's amendments win.

## Step 0: the records (2026-12-25)

- docs/decisions.md: D-344 (C-3 merged, two proposals confirmed), D-345 (E1-3b after C-1c), D-346 (this plan), D-347 to D-350 (the owner's four amendments).
- docs/PRODUCT_SPEC.md section 10, docs/NOTES.md (E1-3b's heading) and docs/SUMMARY.md (C-3's line, the build order): the lines those decisions made false.
- Before: `pytest -q` 2464 passed, 14 skipped; Node 207 of 207 (2026-12-24, C-3's close).

## Step 1, task 1: the registry (2026-12-25)

- app/connections.py: the numbers, Limits, EdgeStats, Place and Connections; tests/common/test_connections.py (25 tests), seen failing first.
- The 10,000 random steps found a bug the single rules did not: freeing a cut reader checked the budget again from inside the first check, where the connection that was adding was no longer spared. The budget is now checked only where bytes are added; a test of its own holds it.
- Limits also has keepalive_s (uvicorn's 5 s), since the edge arms a timer of its own with it (change i). UPLOAD_BODY_S is computed from uploads.UPLOAD_S.
- Run: 25 passed. ruff 0, pyright 0.
