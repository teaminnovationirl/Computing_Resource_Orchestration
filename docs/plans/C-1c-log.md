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

## Step 8: the code reviewer (2026-12-26, Opus 5.6 at high effort, on 99de525)

The fixes wait until its three passes are done, so that each pass reads the same commit. Confidence in brackets.

### Pass 1, the watchdog: 13 findings, no critical one

1. [85] Important. An alert that still holds is shown as over after a late look: ages start again at the wake-up, a check with a limit over 10 s finds nothing, and CLEAR_S ends the alert while its cause stays (watchdog.py:272, 91-93, 305-310). Status: adapted, fixed: an alert from before a late look holds until its cause was seen to end after it (a new answer, a condition that is false), with no new alert before the full limit.
2. [85] Important. python_multipart's own logger is not routed, so a malformed upload writes to stderr on its request thread (logging.lastResort), which a paused window blocks (logging.py:38, 284-315). Status: adopted, fixed: the root logger gets a handler that passes WARNING and above on to the two of configure(), each kind at most once a minute.
3. [75] Minor. A loop that dies while the window is paused counts as alive, since threading's excepthook writes its traceback to stderr on the dying thread (watchdog.py:482, 542). Status: adopted, fixed: main() sets threading.excepthook to write the line thread_died through the log.
4. [80] Minor. The watchdog's thread reads source files for a traceback before its alerts go out (watchdog.py:284, 316). Status: adopted, fixed: the traceback is formatted when its line is written.
5. [70] Minor. clocks_apart uses the last answer of the database, however old (watchdog.py:608-611). Status: adopted, fixed: only an answer of the last question that is under three questions old counts.
6. [70] Minor. Hook failures and unwritten lines counted before the first look are never an alert (watchdog.py:123-129, 594, 605, 620). Status: adopted, fixed: the counts are read when the start begins and handed to the checks.
7. [65] Minor. A second, different event of a kind that happens once, within 10 s, reaches neither the board nor the log (watchdog.py:294-304). Status: adapted, fixed: for the three kinds that only happen, another detail goes out 5 s after the last one at the earliest; the newest waits, so none that lasts is lost.
8. [75] Minor. The death of the watchdog or of a probe leaves no line in server.log (watchdog.py:218-222, 149-162). Status: adopted, fixed: by finding 3's hook, and _failure() that no exception can break.
9. [75] Important, older than this slice. A server.log held open at its rotation loses the older log files too, one a line (logging.py:98-116). Status: adopted, fixed: the live file is renamed first; when that fails the lines go on into it and the rotation is tried again a minute later.
10. [70] Minor. The adapters in main._watchdog() (ahead, disk, seen) are tested on a healthy server only (main.py:688-704). Status: adopted, fixed: tests of the three adapters.
11. [45] Minor. jobs_failing may come in a database restart, from the attempts that Recovery closes (e1 service.py:94-96, watchdog.py:530-533). Status: rejected: the words are true (the server's fault ended them), the next good program ends the alert, and the measured restart with 40 jobs raised none.
12. [30] Minor. A log that hangs can make the database look unreachable, since the probe logs before good_at is set (main.py:375, watchdog.py:157). Status: rejected: a log that hangs is a disk that hangs, and disk_silent comes 15 s before, so the cause is named first.
13. [15] Minor. A sleep that falls inside a look can raise clock_step or admission_stalled beside server_stalled (watchdog.py:242-246, 266, 493). Status: rejected: a window of a few milliseconds a second, and what it adds stands beside a true server_stalled and ends by itself.

Weak, by the way: test_ends_at_once_are_each_counted_once would rarely show a missing lock (pass 2, finding 2).

Fixed: 34 tests failed on the old code and pass (152 in the three files); 7 more planted bugs, all caught.

### Pass 2, the alerts: 16 findings, no critical one

It found no way for a student to get an alert, and none published inside a transaction or under row locks.

1. [80] Important. A full or read-only disk makes E1's breaker pause as "sandbox failing": the words name Docker alone, and Resume, which asks only Docker, opens admission for up to 3 more cancelled jobs (supervisor.py:483, 1008-1088, api.py:776, alerts.py:147). Status: adapted, fixed: the alert carries the last failure's words and what to do names the disk; whether Resume also tries the disk changes the owner's amendment 1, so it is a proposal for the owner.
2. [95] Important, a test. test_alerts_from_several_threads_are_each_counted passes without the board's lock: 20 of 20 runs, measured; with a short switch interval it fails (test_alerts.py:191). Status: adopted, fixed: a switch interval of 1 microsecond; the planted bug is caught now. The test of E1's faults cannot show a missing lock on CPython 3.13 and says so.
3. [60] Minor. Resume ends the pause in force when Docker has answered, not the one it asked about (api.py:774, e2 service.py:385). Status: adapted, fixed: a note for X-2, since E1's breaker is the only one that pauses today.
4. [55] Minor. Resume waits for E2's lock without a limit while it holds its own place (api.py:782). Status: rejected: one request thread, for as long as an alert of its own (e2_lock_held) says why, and PUT policy waits the same way.
5. [75] Minor. stop_not_confirmed says "every 30 s", but the first new try after E1's own takes 3 to 4 minutes (alerts.py:170). Status: adopted, fixed: within about 4 minutes.
6. [45] Minor. "They start again by themselves" is not true of every job that server_restarted, attempt_given_back and workers_lost count (alerts.py:141, 160, 181). Status: adopted, fixed: only jobs that had not ended, up to 2 times.
7. [55] Minor. server_restarted has no line of its own in server.log, against section 20 (recovery.py:507). Status: adopted, fixed: a WARNING line.
8. [40] Minor. A stale recover ("requeued_since") can end a stop_not_confirmed that is still true (recovery.py:300). Status: adopted, fixed: a recover that did nothing ends only what Recovery itself raised.
9. [30] Minor. stop_not_confirmed can hold until a restart after a double fault (supervisor.py:415, 596, 1092). Status: adapted, fixed: a note for X-1.
10. [35] Minor. allocation_leak and job_stuck end only at a later pass, which each stall delays by 180 s (recovery.py:401). Status: rejected: it needs two stalls within minutes, which server_stalled names, and the next pass ends it.
11. [45] Minor. submit_waiting says that a Run or a Submit waited, but any thread that waited counts (e2 service.py:132). Status: adopted, fixed: the words say another step may have waited.
12. [30] Minor. With the hub's ticker dead, a change that came within the 1 s limit waits for the next change (hub.py:323). Status: rejected: it needs a hub whose ticker is dead, which has its own alert, and the console's read brings the list within 5 s.
13. [50] Minor. The board's docstring bounds its memory wrongly: a job without an allocation can hold recover_failing (alerts.py:211). Status: adopted, fixed: the docstring.
14. [30] Minor. After a step of the clock an alert may show "Over: 10:20 to 09:50" (alerts.py:237). Status: adopted, fixed: never before since.
15. [10] Minor. A lone surrogate in an alert would break the status route; no source for one was found (alerts.py:305). Status: rejected: no source for one exists, as the reviewer found too.
16. [30] Minor. post_resume uses the uploads' busy text and Retry-After of 1 s against a check of up to 20 s (api.py:772). Status: adopted, fixed: its own words, and 20 s.

Fixed: 8 tests failed first; 118 passed in the five files.

### Pass 3, the console: 27 findings, no critical one

1. [75] Important. A hidden tab keeps its title and "Live" after the server's PC is gone: no close frame comes, and the page has no silence limit of its own (alerts.js:81, live.js:136). Status: adopted, fixed: 45 s without a message closes the socket.
2. [70] Important. Reads have no timeout and pile up while the server gives no answer: 48 after 60 s; Apply and Resume wait behind them (board.js:308, api.js:98). Status: adopted, fixed: one read of a kind at a time, 30 s at most.
3. [65] Important. In a database outage the reads fail, and the page says that the server has not checked itself, though the live line brings its alerts (alerts.js:128). Status: adopted, fixed: other words while the reads fail, and "may not show here" only without the live line.
4. [85] Minor. An answer that comes late counts as fresh from its arrival (alerts.js:165). Status: adopted, fixed: from when it was asked for.
5. [60] Minor. After a return into view the old age stands for up to 7 s (alerts.js:140). Status: adopted, fixed: "Asking the server again."
6. [80] Minor. "No alerts in the last 24 hours" above "3 more came in the last 24 hours" (alerts.js:106). Status: adopted, fixed.
7. [80] Minor. The focus is lost when the button for the earlier alerts leaves (alerts.js:110). Status: adopted, fixed.
8. [70] Minor. Resume without an answer says "Checking Docker, up to 20 s" for ever (board.js:413). Status: adopted, fixed: 30 s, then it says so.
9. [60] Minor. The events do not say that they stopped with the live line (alerts.js:194). Status: adopted, fixed.
10. [55] Minor. A delay compares the database's clock with the server's (board.js:369). Status: rejected: both run on one PC, and clocks_apart names a difference over 2 s.
11. [50] Minor. "Whether it has alerts is not known" can stand above a list (alerts.js:125). Status: adopted, fixed.
12. [55] Minor. After a successful Resume whose next read fails the page still says Paused (board.js:419). Status: adopted, fixed: drawn from the answer.
13. [60] Minor. "up to 20 s" and FRESH_S are tied to their sources by no test (board.js:28, alerts.js:14). Status: adopted, fixed.
14. [50] Minor. The admission texts are written anew at every read, so a selection in them is lost (board.js:194). Status: adopted, fixed: put() moves to dom.js.
15. [45] Minor. The status line speaks again at every failed read (board.js:128). Status: adopted, fixed.
16. [45] Minor. A screen reader learns of no new alert (alerts.js:62). Status: adopted, fixed: one hidden polite line for a new one that holds.
17. [45] Minor. Past 64 that hold, the rest are called past (alerts.js:113). Status: adapted, fixed: "more are not shown".
18. [40] Minor. A screen reader hears neither "checking" nor the success of Resume for certain (board.js:416). Status: adopted, fixed: the same line.
19. [30] Minor. The words of a refusal stay as long as the pause, without a time (board.js:424). Status: rejected: they answer the last press, and the next press replaces them.
20. [20] Minor. A late answer of the old server process can replace the new one's list (alerts.js:160). Status: rejected: the next read corrects it within 5 s, and a rule by the time would fail when the clock is set back.
21. [35] Minor. "Paused" and "resume" mean the live line and admission on one screen (page.js:35, alerts.js:84). Status: rejected: the line's words are D-238's; each stands beside what it is about.
22. [25] Minor. In Windows' high contrast mode both lamps look hollow (app.css). Status: adopted, fixed.
23. [20] Minor. Entries without an id share a row, and a list without rev blocks later ones (alerts.js:93). Status: rejected: the server never sends either.
24. [30] Minor. A new alert moves Resume and Apply down (app.css). Status: rejected: the alerts stand first by the plan.
25. [20] Minor. An event after a 401 throws, since the table's body is gone (alerts.js:205). Status: adopted, fixed.
26. [60] Tests. No test for a silent socket, a late answer, a Resume without an answer, one whose next read fails, 401 on Resume; :177 checks less than its name. Status: adopted, fixed, with the fixes above.
27. [15] Style. board.js:68 is too long. Status: adopted, fixed.

Fixed: 21 tests failed first (20 on Node, 1 in pytest), then 258 Node tests (240 before) and 43 in tests/web passed. Planted page bugs: 10 of 10 caught. Three older tests got new requests, their assertions kept: the hub's pings during a wait of 60 s, the live line's own timer counted out, and a gap in seq to have two reads under way. The fake fetch now ends a request that the page breaks off, as a browser does.

## Step 9: the silent failure hunter (2026-12-26, Opus 5.6 at high effort, on 7522f66)

The console on the real server was checked once more on 7522f66: 24 of 24 on desktop and phone.

### Pass 1, the watchdog: 12 findings, no critical one

1. [90] Important. A rotation of server.log that never succeeds is swallowed: the file grows past its bound, and nothing says so (logging.py:130). Status: adopted, fixed: log_not_written says that it cannot be rotated, and why.
2. [85] Important. Lines lost during the start are taken for the baseline (watchdog.py:509): the fix of step 8's finding 6 left this count out. Status: adopted, fixed: it counts from 0, as configure() begins it anew.
3. [85] Important. "Over" is said while the check cannot see: the hub's tick and the requests after a stuck loop, the clocks after one failed question, sweep_silent once the sweep fails, a job in doubt once a pause begins. Status: adopted, fixed: a check says that it cannot tell, or that the cause lasts again but not yet for its limit, and an alert that holds goes on.
4. [75] Minor. After a failed callback on the event loop the other checks go on with the old copy (watchdog.py:488). Status: adopted, fixed: no copy, as while the loop is stuck.
5. [65] Minor. database_refuses_writes is over a minute after the last refused write, though nothing was written since (watchdog.py:645). Status: rejected: the plan's table says "in the last minute", the next write raises it again, and a full disk is disk_low's.
6. [60] Minor. PASS_MISSING_S holds "however many stalls" only for stalls of the sweep, not of the whole process (watchdog.py:59). Status: adapted, fixed: the comments say so; the process's stalls are server_stalled each time.
7. [55] Minor. Connections that fail at accept are in edge_summary only (main.py:703). Status: rejected: the plan left "no new connection gets in" out, and a client can cause such a failure at will.
8. [45] Minor. Python's "Exception ignored in" and warnings still go to stderr (logging.py:342). Status: rejected: no source of either is known, and a log call from inside the garbage collector could wait for the window's lock that its own thread holds.
9. [40] Minor. Without an edge connections_refused is off without a word (main.py:703). Status: rejected: main() always sets it; only a test's application has none.
10. [40] Minor. recover_stuck names one job although several hang (watchdog.py:608). Status: rejected: what to do is the same, and the next one is named when the first ends.
11. [35] Minor. A check that fails every other look is never check_failing, and writes a traceback at each failure (watchdog.py:270). Status: adopted, fixed: it is well again after FAILED_LATELY_S without a failure, as the loops are.
12. [25] Minor. An alert_over whose publish fails is not sent again (watchdog.py:329). Status: rejected: publish() has no way to raise for it.

Fixed: 12 tests failed first, then 121 in test_watchdog and test_log_routing passed. Planted bugs: 9 of 9 caught.

### Pass 2, the alerts: 13 findings, no critical one

1. [90] Important. A dispatch that fails after its COMMIT is shown as "A page may show old data" (alerts.py:132), while a job holds its place and does not start. Status: adopted, fixed: the words name both.
2. [85] Important. server_stalled says that running jobs start again by themselves; after a sleep they end at their time limit (alerts.py:100). Step 8's finding 6 left this one out. Status: adopted, fixed: the words. Whether such a job should run again is the owner's to decide.
3. [85] Minor. stop_not_confirmed holds until the whole recover returns, and in one case until a restart (recovery.py:296): step 8's finding 8 was fixed in part. Status: adapted, fixed: the plan ends it when the recover returns, so the first case stays; the second ends too, since the confirmed stop is remembered.
4. [80] Minor. job_stuck is over while its recover is kept or under way (recovery.py:403). Status: adopted, fixed.
5. [80] Minor. Six alerts carry no cause though the code has it (supervisor.py:388, 1020, 1100; recovery.py:333; service.py:135). Status: adapted, fixed: all but dispatch_failed, which has none at hand.
6. [75] Minor. dispatch_failed says that the job was cancelled before the cancel is tried (supervisor.py:340). Status: adopted, fixed.
7. [70] Minor. jobs_failing and admission_pause_failed name Docker, not a full disk (alerts.py:76, 152): step 8's finding 1 was fixed in part. Status: adapted, fixed: the words; why the pause failed joins the detail.
8. [60] Minor. "Jobs wait, and nothing is lost" of a database that does not answer: programs that ran may run again (alerts.py:110). Status: adopted, fixed: the words.
9. [50] Minor. While the watchdog is silent its other alerts still hold (alerts.py:135). Status: adopted, fixed: the words say that they may be over.
10. [45] Minor. "Happened 3 times" counts alerts, not failures (alerts.py:260). Status: rejected: a number in the detail would make each one a line of its own, and server.log has every failure.
11. [40] Minor. server_restarted does not say how many jobs the start could not settle (recovery.py:513). Status: adopted, fixed.
12. [35] Minor. A kind without words does not name itself (alerts.py:44). Status: rejected: test_alerts walks the code and fails for such a kind.
13. [30] Minor. hub_inbox_full reaches server.log only (hub.py:354). Status: rejected: older than the slice, every page connects again and reads everything, and a loop that is held for long is event_loop_stuck.

Fixed: 23 tests failed first, then the eight files of E1 and E4 passed (175 tests). Planted bugs: 8 of 8 caught, one of them after a further test. Ten older assertions on an alert's fields now name its cause too, so they ask for more than before.

### Pass 3, the console: 16 findings, no critical one

1. [92] Important. For about 35 s after the server's PC is gone the page says that new alerts still come over the live line (alerts.js:125, live.js:95). Step 8's fixes 1 and 3 do not fit together. Status: adopted, fixed: said only while the line brought something within 25 s, a ping and some slack.
2. [93] Important. An old read that hangs blocks its kind for up to 30 s after a reconnect (board.js:130), by step 8's fix 2. Status: adopted, fixed: a read that starts anew has a record of its own.
3. [88] Important. An exception while an answer is drawn stops that kind of read for good (board.js:136), by the same fix. Status: adopted, fixed: try and finally.
4. [90] Important. Apply has no longest wait (board.js:419). Status: adopted, fixed: 30 s, as Resume.
5. [92] Minor. A page whose live line never came up says "No event since this page opened." for ever (alerts.js:246). Status: adopted, fixed.
6. [88] Minor. A screen reader is not told when the same alert comes back (board.js:88). Status: adapted, fixed: the hidden line is written each time; the status line keeps put(), which step 8's finding 15 asked for.
7. [85] Minor. A capacity event with an older time is dropped, and the bars stand still for as long as the clock stepped back (board.js:367). Older than the slice. Status: adopted, fixed: it asks for a read.
8. [80] Minor. While the live line is taken or down the console reads everything but the bars (board.js:336). Older. Status: adopted, fixed.
9. [80] Minor. "Press Apply again" is overwritten by the next failed read, then by "Live" (board.js:154, 430). Older. Status: adopted, fixed: it stands until what it says no longer holds.
10. [60] Minor. "The server's own checks do not run" outlives the reads (alerts.js:135). Status: adopted, fixed.
11. [55] Minor. "No alerts since the server started" stands under the red line when both ways are gone (alerts.js:106). Status: adapted, fixed: it is hidden then.
12. [50] Minor. A reconnect writes "Live" over failed reads (board.js:479). Older. Status: adopted, fixed.
13. [45] Minor. A slow server is called one that does not answer (alerts.js:125). Status: adopted, fixed: "in time".
14. [35] Minor. For its first 7 s the Alerts part is an empty heading (alerts.js:131). Status: adopted, fixed: "Asking the server."
15. [30] Minor. On a phone the steady clock may stop during a sleep, so the age may be too small until the first answer (alerts.js:138). Status: rejected here: not verified, and over at the first answer; a note for the slice that checks the phones.
16. [20] Minor. A status answer without alerts is dropped without a word (alerts.js:186). Status: rejected: the server always sends them, and its tests say so.

Fixed: 16 Node tests failed first, then 267 (258 before) and 43 in tests/web passed. Planted page bugs: 12 of 12 caught; a thirteenth changed nothing that anyone sees, and the line it touched is gone. Two older tests got new requests, their assertions kept: the live line up where it was not, and its pings.

## Step 10: the last checks (2026-12-26)

- The first full run, on 22a0489: 2816 passed, 14 skipped, 1 failed: test_a_stop_while_the_lock_is_taken_again_leaves_nothing_held[taken]. Cause: PostgreSQL lets a closed connection's lock go a few ms after the close (still listed at the first look in 19 of 300 closes, 10.5 ms at the longest, always let go), and the test looked at once. The code leaves nothing held.
- Fixed in tests/system/test_startup.py only (dc08ce4), without a sleep: lock_free() waits in the database for the lock itself, at most 5 s, and two more places that take the lock right after another connection's close ask it first. The assertion that failed: 13 of 300 before, 0 of 300 after.
- Planted bugs in InstanceLock: 2 of 3 caught at first. The third, a check() that keeps its connection when close() comes after the last answer, passed the old test too; a third case of the same test, "answered", catches it now.
- The full run again, on dc08ce4: 2818 passed, 14 skipped, 86 deselected in 1250 s. pytest -m docker tests/system: 7 passed (on 22a0489; only that one test file changed after it). Node 267 of 267. ruff 0, pyright 0 on the whole project and on .claude/hooks.
- The browser check on the real server (FakeRunner, desktop and phone widths): 24 of 24, no script error.
- A clean checkout of dc08ce4 with a database and a DATA_DIR of its own: reset_db.ps1, app.main on Docker, smoke.py's five steps, the status with the watchdog's age (0.8 s) and the two alerts that the seed's open lab sessions cause, the console's page and scripts. db/invariants.sql there: 0 rows.
- The database restart of step 6 once more, since the reviews changed how alerts end (a throwaway container, fsync on, 40 jobs, 15 s without a database): e2_lock_held alone ("for 6 s"), over 26 s after the database was back; five pages loaded meanwhile got every answer within 20.3 s; nothing holds at the end, all 40 jobs released.
- Not checked here: a real sleep of the PC; the owner's own check does that.
