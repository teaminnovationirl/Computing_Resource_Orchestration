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

## Step 2: the list of alerts (2026-12-26)

- New tests (12 to 22 of the plan): test_alerts.py 22, test_recovery 3, test_reconcile 2, test_requeue_cancel 2, one more case of test_validation. Seen failing first: those outside test_alerts.py one by one (10 failures, test_the_admin_routes among them), test_alerts.py because its module did not exist.
- Adapted, no assertion taken away. The five hub files: 70 tests before, 70 after; seven tests of test_hub.py, one of test_hub_socket.py and the storm's flood publish `evaluation` events to pages bound to a sitting; the allow-list test checks the list's fields and its entry's. The fixtures tokens, hubs and fake moved to conftest.py, page_of, no_owner and tick to sockets.py; Page.auth() takes a staff page's list and asserts that it follows the hello. test_validation's lost COMMIT expects the one alert where it expected no event at all.
- Runs: test_alerts, the five hub files, test_api_reads, test_roles: 116 passed. test_recovery, test_reconcile, E2's test_admission, test_requeue_cancel, test_validation, test_cycle: 205 passed (one after a fix of the test's own order). test_startup, test_sweep, test_liveness, test_throttle: 67 passed, 1 skipped. ruff 0, pyright 0.
- Found while reading my own code, with a test that failed first: a laptop's sleep would have ended watchdog_silent although no look had come. Only a look ends it now.

Rulings:
- The order of the list: those that hold first, the server's own before the jobs', the oldest first; then the others, the newest first. So 64 stuck jobs never hide a full disk.
- "The same alert" of those that happened: the same kind, job, address and text. Of those that hold: the same kind and job, with the newest address and text.
- `until` of one that happened is when it happened last.
- `more` counts the ones left out by the hour, so it goes down again after 24 h.
- An empty list goes out after the hello too: it carries started_at, which the quiet line on the console needs.
- Recovery says the end of stop_not_confirmed and recover_failing each time a recover returns, whether or not it raised them, since E1's supervisor raises stop_not_confirmed too.
- queue_resync names its jobs in the text and has no job_id, since it may be about several.
- server_restarted counts every row of plan 10.7's table, an admitted job too; its text gives each row's number and the names of the broken rules.
- hub_tick_failed names the part that failed (watchdog, alerts or timers), and the parts no longer stop each other.

## Step 3: how the watchdog works (2026-12-26)

- app/watchdog.py: Found, Look, Held, Rise, Probe, Watchdog. New tests: test_watchdog.py 21 (23 to 30 of the plan, and one each for the tools of the checks and the stop). Seen failing first because the module did not exist.
- Runs: tests/common/test_watchdog.py 21 passed in 6 s, the wake-up's race 100 times among them. ruff 0, pyright 0.

Rulings:
- Lateness is measured from the beginning of the look before. A look that was itself held up for over 5 s, by a log on a disk that hangs for example, therefore counts as a stall too: what the checks measured over it cannot be trusted either.
- After a late look the two clocks are compared anew, without an alert: over a sleep they may part by more than 2 s, and a wake-up is one alert.
- A check that raises keeps the alerts it had raised: nobody looked, so nothing is over.
- The kinds that happen once go the same way as the others, so one that comes back every second is one alert a minute. Their alert_over changes nothing on the board.
- check_failing is one alert that names every broken check.
- A probe that raises is a WARNING when its failure starts or changes; the alert is the check's to raise.

## Step 4: the checks, wired in (2026-12-26)

- app/watchdog.py: Parts, Seen, Disk and checks_of(), 30 checks. app/main.py: InstanceLock, the two probes, the step "watchdog" (last at the start, first at the stop), Running.lock and Running.watchdog.
- New tests (31 to 35 of the plan): test_watchdog.py 42, so 63 in all; test_startup.py 11, so 27 in all. test_startup's two lists of steps and its order of calls gain "watchdog". Seen failing first because the names did not exist; one more, a retake that breaks halfway, failed on the finished code and led to a fix.
- test_alerts.py's walk over the code now also demands that every kind in WORDS is raised somewhere; only requests_refused (C-1d) is not.
- Runs: test_watchdog 63 and test_alerts 22 passed; test_startup 26 passed, 1 skipped (POSIX only); test_hub, test_startup_checks, test_restart, test_worker_lost_system, test_main_pool, test_server_options, test_smoke_script, test_lab_exam_fake, test_swaps passed. ruff 0, pyright 0.

Rulings:
- Step 3 was committed with that walk failing: it could not read the kind of the watchdog's own event, and step 3 did not run test_alerts.py. The event is now built in one place whose parameter is the kind, so the test did not have to change for it.
- What E2's lock remembers of its last 10 s counts only from 12 s (waits) and 15 s (holds) after the start or a late look on. Before, a hold that spans the laptop's sleep would be hours long. A hold that goes on counts from the start on.
- The hub's last good tick is one whose three parts all went well: a hub that ticks but no longer checks its pages is silent too. After a loop that was stuck the tick's age counts anew, since event_loop_stuck has said it.
- While the event loop is stuck, the checks that read its copy say nothing, because the copy is old. One callback waits there at most.
- connections_refused names the address that was busiest when a place was last taken or refused.
- clocks_apart leaves out the time the question itself took, so a slow answer is no difference.
- InstanceLock asks on libpq's own calls: psycopg waits for an answer without a limit, and statement_timeout is the database's, which a silent network keeps to itself. It ends its own old connection before it asks for the lock, so nobody has to look up who holds it.
- LOCK_RECENT_S and the reason "sandbox failing" moved to app/common/types.py, since the watchdog imports no engine.

## The Resume button, server side (amendment 1; 2026-12-26)

- POST /api/admin/resume for administrators, E1Port.check_sandboxes(), SandboxRunner.check() (FakeRunner is always ready). Rows in PRODUCT_SPEC section 17 (the route and the port's method) and in the role matrix (faculty 403). admission_paused and sandbox_failing say "press Resume".
- New tests: test_api_reads 5, test_breaker 1, test_alerts 2, tests/system/test_resume.py 1 on the real server; one row each in test_roles and test_ports. Seen failing first for the missing route, method and words.
- Runs: test_ports, test_roles, test_api_reads, test_alerts, test_breaker 81 passed; test_resume 1 passed, after its second Run no longer asked for a private problem. ruff 0, pyright 0.
- On the real Docker, once by hand: judge-c:1 is ready after 0.6 s; an image that is not there gives 409 "the image no-such-image:1 is not there: build it with docker build ...".

Rulings:
- One resume at a time asks Docker; another meanwhile gets 503 "the server is busy: try again". Docker may hang for 20 s, and every click would hold a request thread and a docker process (D-364, a proposal).
- Whatever the pause's reason, Docker is asked: jobs start after any resume.
- The log has two lines of its own: resumed_by (who, and which reason ended) and resume_refused (WARNING, with the runner's words).
- Left for step 10: section 20's row "The sandbox cannot start" still says that an administrator resumes once a test job starts; D-360 lets the server ask Docker instead.

## The first half's last run (2026-12-26)

- Every test file of steps 1 to 4 and of the Resume button once more, on 06fb60e, in three parts: tests/common, seven files of E2, test_startup and test_resume 464 passed, 1 skipped (POSIX only); test_alerts, the five hub files, test_api_reads, test_api_errors, test_roles and test_uploads 200 passed; test_supervisor, test_breaker, test_dispatch, test_sweep, test_recovery and test_reconcile 139 passed. ruff 0 and pyright 0 on the whole project. No test database was left behind.
- Not run: the full suite, the pages' tests and the tests marked docker. The planted bugs (1 to 26 and the two of amendment 1) and the reviews are steps 7 to 9.

## Step 5: the console (2026-12-26)

- D-364 accepted by the owner. web/js/alerts.js (alertsPart, eventsPart); board.js (the status read at each refresh of the console, Resume beside the reason); live.js (serverNow(), notAfter()); api.js (runtime.steady); words.js (minutes()); app.css.
- New tests: alerts.test.mjs 26 (36 to 42 of the plan), admin.test.mjs 6 (Resume 5, Apply's answer against an older status read), system.test.mjs 1 (who has Resume); two more rows of the numbers a script copies. Seen failing first: 35 of 240 Node tests, and both rows.
- Adapted as the plan says: 4 reads a poll instead of 3; Alerts first and Events last in the console's order, in admin.test.mjs and in test_pages.py's grid areas. Two of my new tests were wrong before they passed: a page cannot be 3 s behind at its hello, and a link that is hidden and has no address is none.
- Runs: Node 240 of 240 (before: 207); pytest tests/web 42 passed; ruff 0.
- Seen in Edge against a made-up server, 1,366 px and 360 px: no alert, 5 alerts, 40 at once, the pause with its refusal; nothing wider than the screen, no script error.

Rulings:
- The numbers and the address stand below "What to do", not above it as the plan's sketch has them: three alerts' words say "the address below" and "the line below".
- Of the alerts that no longer hold, five are shown and a button shows the others, so that a bad day never pushes the capacity bars off the screen for 24 hours. Those that hold are always all shown.
- "No alerts since the server started" becomes "No alerts in the last 24 hours" once the server has run that long, because older ones have left the list.
- While reads come, the age is what the last one said; it counts up only once a read failed, or 7 s after the last one. The plan's failed() alone would miss a PC that is gone, whose reads never end.
- serverNow() has one more bound than the plan: the status read's own time (notAfter). The promptest message alone keeps a step back of the server's clock that is smaller than the gap between two messages, and the drift between two PCs' clocks, seconds a day, would mark every event late on a console that stays open.
- The list of alerts is not among the events: its `at` is when the list was read, not when something happened.
- The console reads the status at every refresh, so at most once per 1.1 s while events come, not only once per 5 s as the plan's cost says; one GET beside the three it already sends.
- Resume shows on the system monitor too, for administrators, as the policy switch beside it does.
- An answer to Apply makes a status that was asked for before it too old to be drawn: with a read every 5 s the old policy could have come back for a moment.

## Step 6: the whole server (2026-12-26)

- New tests: test_watchdog_system.py 3 (43 to 45 of the plan); Page in tests/system/support.py keeps the lists of alerts it gets. 3 passed in 22 s. They passed at once, since steps 1 to 4 had built what they test; each was then seen failing on a planted bug of its own (S1 to S3 below).
- Measured on a throwaway container of the image already here, fsync and synchronous_commit on, FakeRunner, the pages' requests from a process of their own:

| What | Measured | Limit | Margin | The table's |
| --- | --- | --- | --- | --- |
| A cycle that starts 14 jobs, E2's lock held | 0.92 to 0.95 s; 1.13 s during 300 Submits | 5 s | 3.9 s | 4 s |
| The longest wait for the lock: 8 submits in line behind that cycle | 0.36 to 0.38 s; 1.38 s during 300 Submits | 2 s | 0.6 s | 0.7 s |
| 300 Submits at once, retried as the page does: all 16 places for uploads taken at every look | 0.4 s | 15 s | 14.6 s | 10 s |
| The same: all 40 request threads busy and others waiting | 1.2 s | 15 s | 13.8 s | 10 s |
| 300 pages at once, 4 reads each | 2.0 s, the last page served after 6 s | 15 s | 13 s | 10 s |

- No alert came in any of them, and no margin is under half of the table's, so no number changes.
- A database restart with 40 jobs running and waiting, 15 s without a database: e2_lock_held alone ("for 6 s"), over 26 s after the database was back; five pages loaded meanwhile waited 20 s and got their answers; all 40 jobs ended released.
- For later slices: of 300 Submits sent in the same instant 69 were accepted within the page's 3 retries, the others got 503 "the server is busy" four times (8 waiters for E2's lock, 16 places for uploads, every client retrying in the same half second). It was so before this slice (D-209); a note for C-5a and X-4+6.

## Step 7: planted bugs (2026-12-26)

- Each against only the file that should catch it, then restored (git status clean after each run): 1 to 20 of the plan (8, 12 and 19 in both places the plan names), the two of amendment 1, S1 to S3 for the system tests, 21 to 26 and seven more for the pages (no bound from the status read, an older list that wins, no "paused" in the title, Resume silent while it checks, a refusal swallowed, two presses that ask twice, Resume for faculty). 41 runs, all caught in the end.
- 7 (the lock check reads the cycle's age) was not caught at first: the row of the table sets the lock's age and what the lock remembers together. New test test_e2s_lock_is_judged_by_its_own_age catches it.
- 13 (the hub's check not switched off at a stop) ran first against the wrong file; test_alerts.py catches it.
