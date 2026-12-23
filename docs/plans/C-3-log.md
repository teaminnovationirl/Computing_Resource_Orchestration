# Slice C-3: log

Each step's results and each review pass's findings (CLAUDE.md, Planning and records; D-318). The plan is docs/plans/C-3.md; where it says "to SUMMARY", this file is meant.

## Step 0: the records (2026-12-23)

- docs/decisions.md: D-317 (the baseline change) and D-319 to D-336 (the plan's decisions and the owner's seven amendments; the effort is xhigh, D-330).
- docs/PRODUCT_SPEC.md: sections 9 (C-3's row, I-1), 10 (the order since D-316), 16 (the two columns), 17 (the list, the export, the workers), 18 (jobs.html, job.html, system.html, admin.html, the landing pages), 19 (one first condition for list and export) and 23 (row 12).
- Before: `pytest -q` 2277 passed expected (2321 of 2026-12-11 less the usage guard's 44), 14 skipped; Node 139 of 139.

## Step 1, task 1: the two columns (2026-12-23)

- db/schema.sql: jobs.language (NOT NULL, jobs_language_ck, jobs_ml_language_ck), attempts.peak_ram_mib (attempts_peak_ck). E2's insert_job() takes the language, submit() reads it from LANGUAGE_OF by the stored name; E1's `_CLOSE` writes the peak that stored_peak() gives; check_schema() refuses a database without either column.
- New tests, seen failing first: tests/schema/test_job_log_ddl.py (16), tests/e1/test_peak.py (19), tests/e2/test_language.py (26), two rows in tests/system/test_startup.py.
- The ten test inserts gained a language and nothing else: tests/conftest.py, tests/helpers.py, tests/e1/rig.py, tests/e1/test_e1_cleanup.py, tests/e2/test_student_limits.py, tests/e4/support.py, tests/e4/test_reconcile.py, tests/schema/test_capacity.py, test_grants.py, test_state_trigger.py. No assertion changed.
- Runs: schema, peak, language and startup 168 passed, 1 skipped; the affected E1, E2 and E4 files 379 passed, 3 skipped. ruff 0, pyright 0.

## Step 2, task 2: the list (2026-12-23)

- New app/e4_monitoring/joblog.py: JobFilter, JobPage, read_jobs(). GET /api/jobs reads through it; job_summary() has the 17 fields. A time is sent to PostgreSQL in UTC: a zone that Python takes and PostgreSQL refuses (+23:59) would have been a 500 (found while writing the tests).
- New tests, seen failing first: tests/e4/test_job_log.py (39), three rows and one test in tests/e4/test_roles.py.
- One request adapted in tests/e4/test_api_reads.py: the job whose verdict the list shows is now a completed one, since a job that waits no longer shows its last attempt's verdict (the plan's statement). No assertion changed.
- Run: test_job_log, test_roles and test_api_reads 59 passed. ruff 0, pyright 0.

## Step 3, task 3: the measurement (2026-12-23)

A scratch database orch_c3_measure on the development PostgreSQL, dropped afterwards: 200,000 jobs over 200 days (97.4 % completed, 2.5 % failed, 0.1 % cancelled, 24 active), 1.2 million history rows, 200,000 attempts and liveness rows, 2,000 students, 300 problems. Medians of 5 through read_jobs(), warm cache. The bar (proposals): a page in 300 ms, an export in 2 s.

| Filter | Page, no new index | Page, with it | Export, no new index | Export, with it |
| --- | --- | --- | --- | --- |
| none | 7 ms | 7 ms | 150 ms (10,001 rows) | 152 ms |
| user_id, a student's 100 jobs | 7 ms | 7 ms | 8 ms | 8 ms |
| queued, running | 7 ms | 7 ms | 7 ms | 7 ms |
| failed (2.5 %) | 18 ms | 10 ms | 1,016 ms | 155 to 173 ms |
| cancelled (0.1 %) | 252 ms | 25 ms | 949 ms | 11 ms |
| cancelled in C++ | **346 ms** | 10 ms | 334 ms | 9 ms |
| language | 11 ms | 7 ms | 167 ms | 154 ms |
| a problem with 3 old jobs, with none | 27, 37 ms | 7, 6 ms (jobs_problem_idx) | 36, 37 ms | 6, 6 ms |
| one day, first or in the middle | 45, 28 ms | 45, 28 ms (jobs_submitted_idx not used) | 67, 59 ms | 58, 58 ms |
| the last week | 7 ms | 7 ms | 159 ms (8,001 rows) | 141 ms |
| the workers read | 32 ms | 1.2 ms (liveness_lost_idx) | | |

- Kept: history_ended_idx (the only filter over the bar) and liveness_lost_idx (a read each open console repeats). Dropped: jobs_problem_idx, jobs_submitted_idx (D-337).
- history_ended_idx did nothing for the query as the plan wrote it (the ending is looked up per job): the two rare endings now also say EXISTS (... to_state = 'failed'), and the planner starts from the index.
- Generic plans (plan_cache_mode forced) are no trap: worst page 59 ms, worst export 173 ms.
- Over the bar and left as it is: "completed" when no job of 200,000 completed, 965 ms for a page (199,976 probes, one a job), the linear worst case of the hostile input budget.
- Tests, seen failing first: the probe counts (6 rows) and that history_ended_idx can serve each rare ending (2 rows; a filter that no longer matches the index's condition fails it, tried by hand). test_job_log 47 passed.

## Step 4, task 4: the export (2026-12-23)

- app/e4_monitoring/joblog.py: cell(), export(), EXPORT_MAX. GET /api/jobs.csv in api.py: staff only, one at a time (E4State.exports), logged as jobs_exported. The rows are read in one statement and the file is built after the transaction.
- cell() also looks behind spaces, quotes and characters that show nothing, and keeps them: a title in an Indic script keeps its joiners.
- New tests, seen failing first (32 failed for want of the code): test_job_log.py's export part and three role rows in test_roles.py. Run: test_job_log and test_roles 84 passed. ruff 0, pyright 0.
- The worst case, 10,000 jobs with titles of 200 four-byte characters: a file of 10.06 MB, 70 MiB at the peak of the building (tracemalloc, the rows included; the plan estimated 60 MB), 0.65 s. Titles of only ASCII: 4.1 MB, 24 MiB, 0.36 s.

## Step 5, task 5: the workers, a job's detail, planted bugs 1 to 7 (2026-12-23)

- GET /api/admin/workers (administrators; the live workers, then those last heard of in the hour before and lost, 200 at most) and liveness_lost_idx, which D-337 kept. GET /api/jobs/{id} gains language, problem_title, outcome (from the history it already reads) and each attempt's peak.
- New tests, seen failing first: 4 in tests/e4/test_api_reads.py, 2 in tests/e4/test_job_log.py, a row and a DECLARED entry in tests/e4/test_roles.py. Run: the three files 102 passed. ruff 0, pyright 0.
- Seen on the way, older than this slice and left for C-2: GET /api/jobs/{id}/run says "no longer kept" only for the states completed, failed and cancelled, but every job that ran is stored as released in the end, so a removed result is answered as "no result yet".

| Planted bug | File run | Outcome |
| --- | --- | --- |
| 1 a user_id filter replaces the own-jobs condition | test_job_log | caught, 2 failed |
| 2 the export declared for every role | test_roles | caught, 3 failed |
| 3 the guard checks only the start of a cell | test_job_log | caught, 2 failed |
| 4 the export drops the language filter | test_job_log | caught, 2 failed |
| 5 the outcome read from the first ending | test_job_log | caught, 2 failed |
| 6 the peak stored without the booking's limit | test_peak | caught, 3 failed |
| 7 jobs_ml_language_ck removed | test_job_log_ddl | caught, 3 failed |

- Added while the pages were written, its test first (D-338): the list's 18th field, end_reason. A memory kill stores no verdict, so D-331's "read from the verdict" had nothing to read. test_job_log, test_roles and test_api_reads 103 passed.
- Before the commit: tests/schema, tests/e4, test_startup, test_peak, test_language, test_student_limits and test_e1_cleanup 710 passed, 1 skipped (8 min 24 s). ruff 0, pyright 0.

## Steps 6 to 8, tasks 6 to 8: the pages (2026-12-23 and 24)

- Task 6: web/js/words.js, table.js (tables, a job's number as a link, the memory gauge); page.js (the menu by role, startPage(current, roles)); api.js (landing(), download()); dom.js (setHref(), saveFile()). tests/web/js/fakes.mjs is stricter, as a browser is: an element taken out, moved or disabled loses the focus.
- Task 7: jobs.html and job.html with jobs.js and job.js. An address with a filter the page does not know, or a date that is none, asks nothing; a date half typed (the browser gives an empty value) is refused beside its field, never dropped.
- Task 8: board.js takes over system.js's body; admin.html is the board with the running jobs in full and the workers. How long a job has run is counted by the server's clock (server_now of GET /api/me).
- Tests, seen failing first: words 5, table 7, jobs 20, job 9, admin 10, and 6 more in api and page. Node: 139 before, 196 after. Changed: the landing pages (api, login 2) and the four monitor tests the plan names (the running list's three reads, "Evaluation" now "Submit"); 2 monitor tests are new. No other assertion changed. tests/web 36 passed; ruff 0, pyright 0.
- Planted bug 8, a problem's title put into the page as markup: caught by jobs.test.mjs and by test_pages (innerHTML).

## Review 1: the server's side, commit de61ac5 (2026-12-24)

pr-review-toolkit:code-reviewer on Opus, read only. Clean: roles and scope, the CSV guard (200,000 random titles read back under three separators), headers, SQL binding and limits, invariants, no weakened assertion. Its findings, with its confidence:

| # | Finding | Judged | Status |
| --- | --- | --- | --- |
| 1 | 95: since and until take plain digits as Unix time, so since=20261211 gives every job, not a 400 | adopted: breaks D-324 | fixed |
| 2 | 75: a job lost, requeued, then cancelled while it waits shows the lost attempt's start, end reason and peak | adopted: it never ran again | fixed |
| 3 | 60: a completed Submit with a timed-out case stores the highest peak of its other cases | the value is D-317's rule, so it is the owner's to change: asked at the end | with the owner |
| 4 | 60: the one-export limit covers the building, not the sending | adapted: the comment says so; holding it while sending would let one slow reader block all | fixed |
| 5 | 90 (15 that it can be used): the guard does not look behind U+00AD, U+034F, U+061C and others, nor know the small signs | adopted: two character classes | fixed |
| 6 | 65: a repeated parameter is not refused, the last one wins | adopted: a filter given is dropped in silence, against D-324 | fixed |
| 7 | 40: a spreadsheet reads an ID of digits, or 24E001, as a number | adapted: one line in docs/DEMO.md, no clean fix in CSV | done |
| 8 | 90: an unknown parameter named query, path or body is reported as the field body | adopted | fixed |
| 9 | 30: a job's detail is three reads, so it can disagree with itself once | rejected: older than the slice, a reload corrects it | closed |
| 10 | 35: between a lost worker's failure and the requeue the job is listed as failed | rejected: it is failed then (D-320) | closed |
| 11 | 20: a title stays visible in a student's own jobs after the problem becomes private | a note for E2-8: today only bank problems take a Submit | done |
| 12 | 80: tests missing for 1, 2 and 6, for one statement at the cap, and for the detail's times, peak and end reason | adopted; the test comparing the words came with the pages | fixed |

- Fixes, each test seen failing first: 16 in test_job_log.py, 1 in job.test.mjs and 1 in jobs.test.mjs. Finding 2 also changed job.js, whose state line named the lost attempt's ending, and finding 6 jobs.js, whose address can give a filter twice.
- Finding 12's two tests of what was right already (one statement at the cap; the detail's times, peak and end reason) passed at once.
- After the fixes: test_job_log, test_api_errors, test_roles, test_api_reads and tests/web 180 passed; Node 198 of 198; ruff 0, pyright 0. The list's plan on 150 jobs: at most one attempt and one ending looked up per job shown.

## Step 9: Edge on Docker (2026-12-24)

A throwaway database orch_c3 and a scratch DATA_DIR, the server with CAPACITY_PROFILE host, headless Edge driven through DevTools. Real jobs of two students: Runs and Submits in C, C++, Java and Python, a memory kill, a crash, a wrong answer; 140 older jobs written in bulk for the pages.

- Measured peaks 1 to 64 MiB; the memory kill is "256 MiB, reached its limit". A Run ended by its time limit is "completed, Ran 1" with no peak. db/invariants.sql 0 rows after the real jobs.
- Working, 23 checks: every filter through the form, one whole day, a refusal beside its field, the second page, an address with a filter twice, the keyboard alone (filter, open a job, Back to the same list), the CSV read back (byte order mark, 15 columns, the hostile title harmless), the policy switch and a job link keeping the focus, an ended login (login page, no file). Each role lands on its own page; a student is told whom the pages are for. The browser logged only the deliberate 400 and 401.
- No page scrolls sideways at 360, 1366 and 1920 px (the log also at 768, 1349 and 1350); at 360 px the wide tables scroll inside themselves.
- Fixed on the way (app.css, two classes in jobs.js): the log is a table from 1350 px (it needs 1,271) and blocks below; student IDs and verdicts no longer break; the fields have one height; on a phone the filters stand two abreast inside the margin; the console's running table fits and its policy switch is on one row.

## The owner's look (2026-12-24): the pages approved, with changes

- Commit names: git's user.name was "Aniruddh Naik" from 2026-12-23, 23:00. Set back to InnovationIRL (D-315), and the author and committer of the three unpushed commits corrected; trees, dates, emails and messages are the same, compared one by one. ed8a0e9 is now de61ac5, ef92c45 is 3a6bbbb, 7509831 is 63d8a1e.
- D-340: the titles of full and later pages, the reason under the state on a phone, a mark at the edge of every table that scrolls sideways, "released" explained, "at least" before a peak when a case timed out. The last page, which is seldom full, says "older" too.
- Tests, seen failing first: 5 in Node (3 new; 2 changed because the words they pinned changed: a page after the first, and the peak and state of a job with a timed-out case) and 2 that pin what must not change; 3 in tests/web/test_pages.py (the phone's history, the mark, the judge's words for a time limit). In Edge, 10 checks: 7 failed before, none after; the mark is read from the pixels, at the start, part way and at the end of a table.
- Run: Node 202 of 202, tests/web 39 passed; ruff 0, pyright 0.

## Step 10, review 2: the whole branch, commit 8a27145 (2026-12-24)

pr-review-toolkit:code-reviewer on Opus, read only, its probes on a copy. Nothing critical or important. Clean in all nine areas asked: markup and links, the token in the download, the CSV guard, the roles, the focus, the monitor against main's line by line, review 1's fixes, the five cases of the review focus, the server.

| # | Finding, with its confidence | Judged | Status |
| --- | --- | --- | --- |
| 1 | 95, low: an address with a space in the problem number (`?problem_id=+12`) throws at the Older jobs link, after the rows | adopted: `+` and `*` are safe in a path of this site | fixed |
| 2 | 85, low: `1_2`, `+12`, `12.0` and ` 12` are read as numbers, so a mistyped problem lists another one's jobs | adopted: breaks D-324; digits only | fixed |
| 3 | 60, low: an export answered after Log out was pressed is still saved | adopted: the PCs are shared | fixed |
| 4 | 75, low: when the job of a focused link ends, the focus falls to the page's body | adopted: the table's region takes it; one pinned assertion changes | fixed |
| 5 | 55: a Run of several inputs with one timed out still shows an exact peak | a note for C-2: no page sends several inputs yet, and the list has nothing to tell it by. The Submit whose verdict is a wrong answer follows D-340's words | done |
| 6 | 30: a job lost, requeued, then cancelled from allocated before its new attempt was written shows the lost one | rejected: it needs a crash in that moment with the retries used up | closed |
| 7 | 60: a kept link works only in a tab that is logged in | adapted: the comment says so; returning after the login is a note for C-2 | fixed |
| 8 | 60: a section and the table's region in it have the same name, read twice | adopted: the region is "Queue table" and so on | fixed |
| 9 | 45: the focus ring of a link at a table's left edge is cut | adopted | fixed |
| 10 | 40: older Safari drops a table's meaning once CSS lays it out as blocks | adopted: explicit roles in table.js, since phones open these pages | fixed |
| 11 | 50: the scroll marks vanish in Windows' high contrast mode | rejected: no table scrolls sideways at a desktop's width | closed |
| 12 | 70: with 51 to 100 jobs running the monitor shows 50 | rejected: the plan's three reads; the words say there may be more | closed |
| 13 | 80 (no way to use it known): the CSV guard's characters that show nothing are not all of them | adopted: six more ranges | fixed |
| 14 | 85: "Apply waits for its answer" checks a property nothing sets any more | adopted | fixed |
| 15 | 80: "the list is one statement" would miss a read of attempts per row | adopted | fixed |
| 16 | 95: two comments that are not true (app.css, dom.js) | adopted | fixed |
| 17 | 70: about 40 lines under web/ and tests/web over 120 characters | adapted: no rule asks for it; the two longest are wrapped | fixed |
| 18 | 40: `job.html?id=1&id=2` shows job 1 | rejected: the page's title names the job shown | closed |

- Fixes, each test seen failing first: 6 in Node, 9 in pytest. Changed on purpose: the regions' names in two tests (finding 8) and where the focus goes when a row leaves (finding 4). The tests of findings 14 and 15 passed at once, so a bug was planted for each and caught: Apply left aria-disabled, and a read of the history per row.
- Finding 9's first fix, a ring drawn inward, crowded the job's number: the region now has 6 px of room for it instead.
- Seen in a close picture while checking it: a hairline of the scroll mark beside its cover where nothing scrolls, on 14 of 20 pages at the densities of phones and of laptops at 125 and 150 %, none at 100 %, which is why the first check passed. The marks now stand two pixels inside their covers: 0 of 20.
- In Edge: the log on a phone is one table with 51 rows and 600 cells to a screen reader; a job that ends hands its link's focus to the table; Log out during an export saves no file; the earlier page checks again, all passed.
- Run: test_job_log, test_api_errors and tests/web 168 passed, then tests/web 40; Node 205 of 205; ruff 0, pyright 0.

## Step 10, the security pass: the whole branch, commit 6b6fddb (2026-12-24)

backend-design:security-reviewer on Opus, read only. No blocking finding: no way for a student to another user's job, none for faculty to an administrator's function, no injection that works, no grant widened. Sound in all seven areas asked.

| # | Finding, with its confidence | Judged | Status |
| --- | --- | --- | --- |
| 1 | 85, low: Log out keeps the token until its answer (5 s at most), so an export that arrives in that window is still saved | adopted: review 2's fix 3 was incomplete | fixed |
| 2 | 75, low to medium: a query string has no cap; 16,000 unknown names cost an error object each, on the event loop, before any login for a part of it | adopted: a gap in this slice's hostile input budget (D-156) | fixed |
| 3 | 80, low: exports nobody reads stay in memory, 10 MB each, one more for each build | a note for C-1a, whose budget still names 3.9 MiB as the largest answer; a bound on the sending is the edge's to set | done |
| 4 | 70, low: one member of staff can hold the export place, or fill the log with small exports | rejected: staff only, each line names who, and the place is free after a second | closed |
| 5 | 60, low: no rate on reads; the "completed" filter is linear when nothing completed | rejected: D-337 names it; ordinary data takes 45 ms at most | closed |
| 6 | 75, informational: a program that writes its own number and then loops past its limit gets that number stored as measured | adopted: D-317 stores what was measured, and a run that timed out has nothing measured | fixed |
| 7 | 60, low, older: a closed staff tab may come back with its login (Ctrl+Shift+T) | a line in DEMO.md, and a note for X-5: a shorter login for staff is the owner's to decide | done |
| 8 | 85, informational: student IDs and job numbers stay in the browser's history | adapted: the same line in DEMO.md | done |
| 9 | 80, informational: the exported file stays on the PC | adapted: the same line; the page stays as the owner approved it | done |
| 10 | 70, informational: an address can put its own words after "a filter the job log does not know" | rejected: text only, behind the page's own words, and it helps to see what was mistyped | closed |
| 11 | 75, informational: only exports that succeed are logged; the pages of 50 are not | rejected: staff see every job (section 19) | closed |
| 12 | 60, informational: the CHECK on the peak is weaker than D-317's rule | rejected: it is the approved plan's own constraint; E1's one UPDATE holds the rule and test_peak pins it | closed |
| 13 | 90, low, older: every engine role can read the password and token hashes | a note for X-5; the grants are A-2's | done |
| 14 | 50, informational: a job's page receives the compile log and does not show it | rejected: C-2 shows it | closed |
| 15 | 90, informational, older: no TLS on the LAN | known, X-5 | closed |

- Fixes, each test seen failing first (D-342): 2 in Node (Log out while the file is being built, in both orders of the answers; the token gone at once), 3 in pytest (the query string's cap, counted by the requests that reach the app: 0 past it; the longest query the pages send; a peak read after a timeout). One more test pins that a read refused meanwhile opens the login once.
- Run: test_api_errors, test_peak, test_job_log and tests/web 190 passed; Node 207 of 207; ruff 0, pyright 0.
- In Edge, on the fixed code: after Log out the token is gone at once while the page still waits, no file arrives and a plain export is saved; the page says a too long address in words; each role lands on its own page; the console shows only the deliberate 400.
- An automatic check of commit a5ab44a found one more (medium): finding 6's fix covered a timeout and not a flood, whose kill ends GNU time too, so a program that wrote its own number and then flooded had it stored as measured. Adopted: seen in a real container (100 MiB stored for `cat /dev/zero`) and fixed in DockerRunner.exec for both kills, which covers cases.json as well (D-343). 3 tests with the docker stand-in and 1 with real containers, all seen failing first. The full suite had just started and was started again after it.

## Step 11, the closing checks (2026-12-24), on commit 11a2e2c

- `pytest -q`: 2464 passed, 14 skipped, 86 deselected in 1133 s (before the slice: 2277 passed, 14 skipped). `pytest -q -m docker`: 86 passed, 2478 deselected in 335 s, no container left. Node 207 of 207 (before: 139). ruff 0; pyright 0, the hooks included.
- db/invariants.sql on orch_c3 with its 210 real jobs, all released: 0 rows in both queries; on orch_clean after the smoke run: 0 rows.
- A clean checkout (a local clone of the branch, its own database orch_clean and its own DATA_DIR): reset_db.ps1 rebuilt the database, app.main started on Docker, scripts/smoke.py passed its five steps, the six pages were served; as faculty the log lists the smoke's job with its peak (2 of 256 MiB), a student gets 403 for every job and for the CSV and 404 for another's job. CAPACITY_PROFILE=host is for Linux only: on Windows reset_db.ps1 stops with it and says so, so the default s0 was used.
- Cleaned up: both servers stopped, orch_c3 and orch_clean dropped; orch (1 job) and ./data untouched. The scratch files stay in the session's temporary folder.
