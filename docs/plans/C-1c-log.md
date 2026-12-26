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

## Step 1: what the watchdog reads (2026-12-26)

- 26 new tests (1 to 11 of the plan): test_tx 6, test_log_routing 4, test_loop 1, test_student_limits 3, test_sweep 4, test_recovery 2, test_api_errors 1, test_breaker 2, test_supervisor 3. Seen failing first: 24 of them for the missing behaviour, the two window tests with the old handler ("the call hangs"); the two rows that must not count (a dropped connection, a duplicate key) passed from the start.
- Adapted, no assertion taken away: test_student_limits compares an AdmissionState with its three new fields; test_uploads also checks `free`; test_startup's look at the console closes the window's writer first.
- Runs: tests/common, test_loop, test_queue, test_admission, test_student_limits, test_uploads, test_api_errors: 300 passed (after one fix of the code, the route's prefix). test_supervisor, test_breaker, test_dispatch, test_sweep, test_recovery: 123 passed. ruff 0, pyright 0.
- Measured: 5,000 lines to a window that takes no output return in 0.28 s, server.log's writes included.

Rulings (small choices the plan leaves open):
- stop() counts an attempt as the server's fault only once this server has dispatched one. Otherwise a restart in a full lab would raise jobs_failing for what server_restarted already says.
- A dispatch that finds no thread for its supervisor (dispatch_failed) counts too: it ends an attempt by the server's fault like the others.
- The window's writer has a descriptor of its own (os.dup). With sys.stdout itself, a write that hangs would hold the lock that Python's exit takes, and the stop would end in a fatal error.
- A line that server.log cannot take is only counted. logging's own answer, a traceback on stderr, waits for a paused window as well, with the file's lock held.
- The hook's name in troubles() is the function's: the text of a partial holds its arguments, a user_id among them. The log line stays as it was.
