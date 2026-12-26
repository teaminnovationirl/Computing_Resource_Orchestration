# Slice C-1c: log

Each step's results and each review pass's findings (CLAUDE.md, Planning and records; D-318). The plan is docs/plans/C-1c.md; its owner's amendments win. C-1d gets a log of its own.

## Step 0: the records (2026-12-26)

- docs/decisions.md: D-352 to D-355 accepted; D-356 (the product slices and their order), D-357 (the account rules), D-358 (the shipping rules), D-359 (this plan), D-360 to D-363 (the owner's five amendments).
- docs/PRODUCT_SPEC.md: section 1 (what ships), section 9 (For the product; E2-8 needs E4-10, W-2 needs O-1), section 10 (the order), section 19 (Accounts), section 21 (D-352 and D-353 are accepted), section 24 (B-5 points to its row). The Resume route's rows come with its own task.
- docs/plans/product-slices.md committed, with the owner's three corrections as its section 7.
- docs/NOTES.md: groups for C-1d (the three notes of the limits, moved from C-1c), E4-10, C-6, K-1, B-5, X-2, O-1 and R-1; the owner's Linux results under C-4; the three forgotten alerts under E2-8, E4-8 and E2-9; the notes of the plan's step 0.
- docs/SUMMARY.md: C-1a's merge commit, the build order.
- The databases orch_c1a and orch_c1a_clean dropped; orch, orch_template and orch_test stay.
- Before: `pytest -q` 2609 passed, 14 skipped; Node 207 of 207 (2026-12-26, C-1a's close).
