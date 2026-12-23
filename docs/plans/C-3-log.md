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
| 7 | 40: a spreadsheet reads an ID of digits, or 24E001, as a number | adapted: one line in docs/DEMO.md, no clean fix in CSV | step 11 |
| 8 | 90: an unknown parameter named query, path or body is reported as the field body | adopted | fixed |
| 9 | 30: a job's detail is three reads, so it can disagree with itself once | rejected: older than the slice, a reload corrects it | closed |
| 10 | 35: between a lost worker's failure and the requeue the job is listed as failed | rejected: it is failed then (D-320) | closed |
| 11 | 20: a title stays visible in a student's own jobs after the problem becomes private | a note for E2-8: today only bank problems take a Submit | step 11 |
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
