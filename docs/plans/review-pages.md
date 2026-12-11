# Review page slice (D-253): login, the playground and the system monitor, three parts per D-225

Branch slice/review-pages (from main 5b1dfcd). D-253's slice: C-5a's api.js, live.js, app.css and login (spec section
9 row 10), C-2's playground (row 17), C-3's system monitor with the policy switch (row 18). Reads 6, 7, 12, 15, 17, 18,
19, 20 and section 21's Run rows; no row of section 22 names these slices. Rigor: light by the rows, raised by D-225 to
tests and at least 4 planted bugs for each part and one review pass a part. Model opus, high effort. Saved to
docs/plans/review-pages.md at step 0.

## Context

The in-semester review (possibly 2026-12-11, on a desktop set up with docs/NEW_MACHINE.md) must show the real Docker
sandbox with a small frontend (D-253). E1-3a (merged, 5b1dfcd) runs real C, C++, Java and Python in containers
through the API; C-1b's create_app() mounts web/ at / once the folder exists, behind EdgeMiddleware's three headers.
No page exists yet. This slice builds the smallest frontend that shows it, a burst script and a one-page walkthrough.

Checked read only on 2026-12-10: web/ absent; Node v22.14.0, Edge 158 and Chrome 158 on this laptop; Python's type
table here maps .js to text/javascript. The seed has two students (password demo-student), FAC001 and ADM001.

The owner's answers of 2026-12-10: the burst comes from demo students the script makes once (a student holds one
active Run, so two seeded students never fill this laptop's 5 Run slots); the page logic is tested with Node's
built-in runner, run by pytest and skipped where Node is missing.

## Scope (owner guidance 1)

- In: login; the playground (C, C++, Java or Python, one input, Run, then output, exit code, time and memory); the
  system monitor (capacity bars from the resources rows that E1-3a writes from docker info, the queue in policy order,
  the running jobs, the admission state, live through the hub, the policy switch for administrators); js/api.js,
  js/live.js and css/app.css as C-5a's base; scripts/demo_burst.py and docs/DEMO.md (owner guidance 4).
- Out, each in its slice: CodeMirror, marked, DOMPurify, the evaluation list, the exam workspace, localStorage and
  "leave this PC", the banners and the 2-minute warning (C-5a); the bank, problem pages, five inputs and samples,
  drafts, my jobs and job detail (C-2); alerts, event delays, exam mode, cancel, the admin console (C-3); the staff
  unlock button (C-5b). No new endpoint, table, column or library; no hub change.

## Parts (D-225): each with its tests, at least 4 planted bugs and its own review pass

- **A. Base and login** (C-5a's share): web/css/app.css; web/js/api.js, live.js, dom.js (the one element builder,
  text only), page.js (header, status line, log out), login.js; web/index.html; app/main.py's `_Pages` (design 9).
- **B. Playground** (C-2's share): web/playground.html, web/js/playground.js.
- **C. System monitor and the review's support** (C-3's share): web/system.html, web/js/system.js;
  scripts/demo_burst.py; docs/DEMO.md.

## Design (each item one decision line at step 0, D-292 onward; values are proposals unless marked)

1. **No build step, no library.** Plain HTML, one stylesheet, ES modules (`<script type="module" src>`) served by the
   existing mount. The editor is a monospace textarea (CodeMirror waits for C-5a). No Markdown is shown, so no
   DOMPurify: every server text and program output goes through textContent. api.CSP stays as built: no inline script
   or style, handlers through addEventListener, bar widths through the CSSOM (element.style.width, which style-src does
   not govern), the favicon `data:,` (img-src allows data:).
2. **Pages and landing.** index.html, playground.html, system.html (section 18's names). After login, students go to
   the playground, faculty and administrators to the monitor (until C-5a's evaluation list). Each page: a header
   (Playground, System monitor, user_id and role as text, Log out), one aria-live status line (live, reconnecting,
   waiting for you, the page's messages), a label for every input (section 18).
3. **The token** is in sessionStorage only, written, read and cleared only in api.js: one tab is one login, so a
   student tab and an administrator tab sit side by side in the demo; localStorage comes with lab sittings. It leaves
   the page only in the Authorization header and the hub's auth message, never in a URL. Each page reads GET /api/me
   first (no token: the login). Any 401 clears it and opens the login; Log out sends POST /api/auth/logout, then clears
   it whatever the answer. The login page with a valid token goes straight to the landing page.
4. **api.js**: `api(path, {method, json, form})` returns `{status, data, retryAfterS}`; status 0 when the server did
   not answer; a body that is not JSON gives data null and is never shown as markup; retryAfterS reads Retry-After as
   seconds, null when absent or unreadable. Every automatic retry (designs 6, 7, 10) waits Retry-After plus
   uniform(0, 0.5) s, so pages told the same second do not return together.
5. **live.js** (SUMMARY's E4-4 notes): `connectLive({topics, onEvent, onResync, onStatus})` opens ws: or wss: on the
   page's own host and sends `{"type": "auth", "token"}` at open; at hello it resets its retry count, subscribes each
   topic and calls onResync() (every connect: seq restarts at 1); it answers ping with pong; a seq other than the
   topic's last + 1 calls onResync(). 4401 clears the token and opens the login; 4409 is not retried by itself: the page
   reconnects when its user comes back (focus, or visibilitychange to visible), then refetches; every other close
   (4408, 4429, 1001, 1011, 1013, 1006 for a refused handshake, 1008, 1009) retries after
   min(8, 0.5 x 2^n) x uniform(0.5, 1.0) s for retry n from 0 (the owner's Must 1, as test_hub_storm.py plays it).
6. **Login**: POST /api/auth/login. A 429 is retried after its Retry-After (D-226), the server's text and the seconds
   left shown; typing in a field or pressing Log in cancels the pending retry; 401 "login failed"; 400 beside its field.
7. **Playground**:
   - Run sends FormData in this order: `workload_type=code_run`, then the file parts `source` (prog.c, prog.cpp,
     Main.java or prog.py) and `input_1` (sent even when empty); no problem_id, sample or vector field (D-231). The
     page checks the code at 1 to 65,536 bytes and the input at most 1,048,576 before sending (copies of
     SOURCE_MAX_BYTES and STDIN_MAX_BYTES; the server's 400 stays the authority and shows beside its field).
   - 201 follows the new job; 409 with job_id (the student's code job still active, section 15) follows that job and
     says so; 429 and 503 retried after Retry-After, at most 3 times, then shown; 408, 413 and 507 shown with Run
     enabled again; status 0 says the server did not answer (if the Run arrived, the next one's 409 names it).
   - Following: Run is disabled while the job is queued, admitted, allocated or running. One read of GET
     /api/jobs/{id} when following starts (its state, dated by its newest history row, and time_limit_s; this also
     covers events that came before the 201); then the user topic's job_state events for that job, each ignored unless
     its `at` is newer than the last state applied (compared to the microsecond, D-47). An end (completed, failed,
     cancelled) reads GET /api/jobs/{id}/run once; a 404 there shows the job's verdict and last history reason.
     Section 15's one-time read: no end by time_limit_s + 10 s after the last state applied reads the job once more,
     never again. onResync reads the job, and its result if it ended.
   - Shown as text: the compile output when not compiled; else stdout and stderr (a note when cut), exit code,
     time_ms, peak_ram_mib, "time limit exceeded" when timed_out, the verdict, and the input from the page's own copy
     (inputs are removed after the end, D-199).
   - A starter per language that reads one line and prints it (Java's class Main, section 2), put in when the box is
     empty or still holds a starter. Strike it if you want an empty box.
8. **System monitor**:
   - One bar per resources row (CPU millicores, RAM MiB, each GPU's VRAM): allocated filled, the reserve hatched, free
     empty, the numbers as text, a row of total 0 "none". Admission: active or paused with its reason, the policy, and
     for staff the job in doubt. The queue in the server's order (position, job, user or "another user", need class,
     wait, CPU, RAM), never re-sorted. Running jobs (allocated, running): staff from GET /api/jobs?owner=all (the newest
     50), students their own. Administrators get the switch (FCFS or need, Apply: PUT /api/admin/policy); faculty see
     the policy only.
   - Load and every onResync: GET /api/resources, /api/queue, /api/jobs, and /api/admin/status for staff (a
     student's admission line stays hidden until an admission event: no route serves it to students). The system
     topic: a capacity event redraws the bars at once when its `at` is newer than the last applied (E3 reads it under
     the CPU row's lock), and a resources answer is dropped when a capacity event came while it was in flight; an
     admission event redraws the admission state.
   - The hub sends staff no other user's job_state (D-237), so the queue and running list are refetched after system
     events: at most one refresh per REFRESH_S 1.1 s, plus one trailing after the last event (the queue view is shared
     for 1 s, QUEUE_EVERY_S). No event, no request; an answer older than the last applied one is dropped. Gap, said in
     DEMO.md: a job that queues while capacity does not change appears at the next capacity or admission event.
9. **`_Pages` in app/main.py** answers .html, .js and .css with fixed types (text/html, text/javascript, text/css,
   charset utf-8), not the OS's table: Windows takes it from the registry, and under nosniff a script served as
   text/plain never runs (a blank page on the review desktop). Every file it serves gets Cache-Control: no-cache, so a
   changed page reaches the browser at the next load (304 when unchanged). Other types keep Starlette's type.
10. **scripts/demo_burst.py** (the owner's answer):
    - `python -m scripts.demo_burst students [--count N]`: demo students 01FE24BCS903 onward (N 1 to COUNT_MAX 60,
      default 40), password from BURST_PASSWORD, through scripts.add_users' own functions; existing ones skipped, so it
      can run again; needs DATABASE_URL, as add_users does.
    - `python -m scripts.demo_burst run --url URL [--runs N] [--hold S]`: logs in the first N demo students, 4 at a
      time (CHECKS_AT_ONCE), then sends their N Runs at once from 8 threads (SUBMIT_WAITERS_MAX 8), the four languages
      in turn, each sleeping S s (1 to 4, default 3, under C's 5 s per input) then printing a line, with FakeRunner's
      markers as comments so the tests run the same programs. N defaults to 3 times the Runs that fit now (the
      smaller of free CPU over 1,000 millicores and free RAM over 512 MiB, from GET /api/resources), at most the
      students made and RUNS_MAX 60. 429 and 503 retried after Retry-After, at most 5 times; a 409 reported and skipped. One line a Run, a
      summary; exit 0 when all were accepted, 1 otherwise, 2 for a bad argument or no BURST_PASSWORD. smoke.py's
      opener (no proxy, no redirect, D-259) and multipart builder, renamed public there (`OPENER`, `multipart()`);
      answers read up to ANSWER_MAX 64 KiB; the password never printed.
11. **docs/DEMO.md**, one page: before (NEW_MACHINE.md steps 1 to 7, the students step once); tab 1 (01FE24BCS901 in
    the playground: C, Java and Python Runs, a compile error, an endless loop ending at its limit, a program printing
    HTML shown as text); tab 2 (ADM001 on the monitor); the burst from a terminal (the CPU bar filling to the reserve,
    the queue in order, each release admitting the next); the policy switch; what a "reconnecting" line means.
12. **CLAUDE.md** (approved with this plan): Tests gains "node --test tests/web/js runs the pages' logic (Node 22.7 or
    later, no npm package); pytest -q runs it and skips it without Node"; Commands gains that line.

## SUMMARY notes that touch these pages, and how each is handled (owner guidance 2)

| SUMMARY note | Handling |
| --- | --- |
| For C-5a, Must 1 of E4-4 (D-238): backoff and jitter, refetch, 4401 to the login, 4409 waits for its user | design 5; live.test.mjs pins each delay's bounds over 12 retries, the cap, the reset at hello, onResync, 4401, 4409 |
| For C-5a, the hub's protocol (D-237): auth, hello, subscribe, refused, ping, seq, older `at` ignored, read the job at its end, close codes | designs 5, 7, 8; the page sends 2 + topics messages a connect and a pong a ping; alerts stay C-3's and C-5b's |
| For C-5a (D-226): the login retries a 429 after Retry-After | design 6; login.test.mjs |
| For C-5a, from E4-3 (D-231): text fields before the file parts; 408, 413, 507 and a 503 with Retry-After | design 7 |
| For E2-8, C-5a and X-4+6 (D-209): the page retries a 503 by itself | design 7 for a Run; sitting Submits are C-5a's with E2-8 |
| From E4-3 (D-150, D-214, D-199): the Run result's 404s; the page keeps its own copy of the input | design 7 |
| For X-1, from E4-3 (D-123, D-126): admission through events; the status's fields; the queue view shared 1 s | design 8 |
| For C-1, from E4-2+3: the static mount in test_roles' walk | done in C-1b; with web/ present every system test serves the pages |
| For E4-8 and C-5b (D-235): the staff unlock on the live monitor | C-5b's, unchanged |
| For C-1a and C-1c (D-253): no edge bounds, no watchdog alerts at the review | known gaps, unchanged |

## Text only and the edge's headers (owner guidance 3)

- Every output, compile log, error, reason, verdict and user_id reaches the page through dom.js and textContent.
  test_pages.py fails on innerHTML, outerHTML, insertAdjacentHTML, document.write, eval, new Function, setAttribute
  of on* or style, or javascript: under web/js (C-5a's innerHTML check; no DOMPurify wrapper to allow), and on an
  inline script, an on* or style attribute, a style element or a javascript: URL in a page. Node tests render hostile
  output (`<img src=x onerror=...>`, `</pre><script>`) and count elements made: only the page's own.
- As served through create_app(): every page, script and stylesheet with api.CSP unchanged, nosniff, no-referrer and
  its pinned type. connect-src falls back to default-src 'self', which current browsers apply to same-host ws: and
  wss:; step 6 runs the pages in headless Edge and fails on any CSP report.

## Hostile input budget (D-156)

| Input | Cap | Worst case | Bounded by | Test that counts |
| --- | --- | --- | --- | --- |
| Program output shown | 64 KiB a stream (OUTPUT_CAP_BYTES), compile log 16 KiB; result.json about 0.9 MiB for one input | one JSON parse, three text nodes, no markup parsed | the server's caps; linear | 64 KiB of `<` makes one text node, no element |
| Server texts | the server's | one text node each | textContent | same |
| Hub events | the hub's queue (64, coalescing) | O(1) each, a capacity event O(rows) | REFRESH_S; seq check O(1) | 200 events in 3 s give at most 4 refreshes |
| Lists | 50 jobs (JOBS_PAGE); the queue's length | O(rows) a refresh, replaced | replaceChildren | 3 refreshes of 50 rows leave 50 |
| Reconnects | 8 s backoff | one socket at a time | live.js | 100 failures: 100 sockets, never two open |
| Playground fields | code 64 KiB, input 1 MiB | one TextEncoder pass each | the check before the request | 1 MiB + 1 sends nothing |
| Burst arguments and answers | count 60, runs 60, hold 1 to 4; ANSWER_MAX 64 KiB | 60 logins, 60 Runs | argparse ranges before any request | runs 61: no request |

## Per-job cost (D-157)

No new server work per job: pages and script use existing routes. An open monitor adds at most one refresh (2 to 4
indexed reads) per 1.1 s while system events flow, none otherwise; a Run from the playground costs one POST and two or
three reads. In the browser, a followed job is a few fields and one timer, dropped at its end; the monitor's rows are
rebuilt from each answer. The script holds at most 8 threads and nothing per job but its printed line.

## Files

- New: web/index.html, playground.html, system.html; web/css/app.css; web/js/api.js, live.js, dom.js, page.js,
  login.js, playground.js, system.js; scripts/demo_burst.py; docs/DEMO.md, docs/plans/review-pages.md;
  tests/web/test_pages.py, test_pages_js.py; tests/web/js/fakes.mjs and api, live, login, playground, system
  .test.mjs; tests/system/test_demo_burst.py.
- Changed: app/main.py (`_Pages`), scripts/smoke.py (two renames), CLAUDE.md (design 12), pyproject.toml (pyright's
  include, if it lists folders), .gitattributes (LF for .js, .mjs, .html, .css, if missing), docs/decisions.md,
  docs/SUMMARY.md.

## Tests (test first, each part RED then GREEN)

- tests/web/test_pages.py (no database, no Docker; TestClient on create_app() without its lifespan): each file's
  status, pinned type, CSP, nosniff, no-referrer, no-cache; the pin with the OS table patched to text/plain; every src
  and href resolves under web/; the HTML and JS rules above; storage named only in api.js; every '/api/...' literal
  matches a route of the app.
- tests/web/test_pages_js.py: runs `node --test tests/web/js` (an argument list, timeout 120 s), shows node's output on
  failure; skips naming Node 22.7 where it is missing or older.
- tests/web/js: fakes.mjs (a small DOM with focus and visibility, scripted fetch, a WebSocket with a server side,
  storage, location, timers, random); api (Bearer, 401, Retry-After, status 0), live (design 5), login (design 6),
  playground (design 7: field order, file names, sizes, 409 follow, retries, `at` order, events before the 201, the
  one-time read once, the result as text), system (design 8: bars, `at` order, answers in flight, server order, roles,
  the throttle).
- tests/system/test_demo_burst.py: the students step on the system database (bcrypt cost 4, existing skipped); `run`
  as its command against the real server on FakeRunner with 3 Run slots (scripts.capacity's write): every Run
  accepted and released, one admitted after another's release (job_state_history), exit 0, no password printed; a
  stub server for the 503 retry (requests counted); a dead proxy in the environment ignored; runs past the students
  made refused before any request; settled_invariants at the end.

## Planted bugs (each run against only the file that should catch it, restored with Edit)

- A: backoff without jitter (live); 4409 retried with backoff (live); a login 429 not retried (login); a 401 that
  keeps the token (api); an error text set with innerHTML (test_pages, login); `_Pages` without the pin (test_pages).
- B: source before workload_type; stdout shown as markup; an older event applied; the one-time read repeated; a 409's
  job_id ignored (all playground).
- C: the queue sorted on the page; an older capacity event applied; the switch shown to faculty; a refresh per event;
  a resources answer applied over a newer event (all system); the burst stopping at a 503; a proxy from the
  environment; existing students not skipped; the password printed (all test_demo_burst).

## Steps (results to SUMMARY's last session; a HANDOFF line per change, HANDOFF rewritten at each step's end)

0. The plan to docs/plans/review-pages.md; decision lines; CLAUDE.md's line; check that Node loads web/js as modules
   with no warning (fallback: `--experimental-default-type=module` in the wrapper).
1. Part A, test first; green with tests/web, test_startup_checks.py and test_roles.py.
2. Part B, test first.
3. Part C's monitor, test first; then demo_burst.py with smoke.py's renames (test_smoke_script.py green); DEMO.md.
4. The planted bugs (20).
5. The browser check on Docker: the server with SANDBOX_BACKEND unset; a throwaway scratchpad script drives headless
   Edge through the DevTools protocol (websockets, installed) along DEMO.md (student Runs in three languages, the
   compile error, the endless loop, the HTML program; ADM001's monitor; the burst; the policy switch), screenshots at
   1280 and 360 px read back, failing on any console error, exception or CSP issue. Then you try DEMO.md once in a real
   Edge window (the 4409 focus case and the feel are yours).
6. Full checks and the slice commit: pytest -q (about 17 minutes, said first), node --test, pyright 0 (project and
   -p .claude/hooks), ruff 0, both invariant queries 0 rows; SUMMARY (status, code map, run and test, notes For C-5a,
   C-2, C-3 and For C-4: reset or remove the demo students, Next), decisions and the plan committed with the code.
7. Review passes, one at a time: pr-review-toolkit:code-reviewer, model opus, high effort, part A, then B, then C, each
   on its own files. Brief: cross-site scripting (every sink, every server text and program output); the security
   headers (the CSP as served, inline code, types under nosniff); the token's storage (sessionStorage only, cleared at
   401 and logout, never in a URL or log, sent only in Authorization and the hub's auth); CLAUDE.md's rules; for C also
   the script's password and network handling. Findings into SUMMARY first (adopted, adapted or rejected with a
   reason, D-227), each fix with a test seen failing, a commit after each pass.
8. Close: step 5 again if a fix touched a page; the clean-checkout run (the exported index, the server on Docker, the
   login served, the burst); HANDOFF rewritten; wait for your merge.

## Verification

- `pytest -q` and `node --test tests/web/js` summary lines; pyright 0; ruff 0; db/invariants.sql 0 rows.
- Step 5's record: a clean console, the screenshots read, Runs answered by real containers, the burst queuing and
  admitted as capacity frees, the policy switched.
- From a clean checkout: `python -m app.main` on Docker serves the login at http://127.0.0.1:8000/; both demo_burst
  steps work.

## Time and the split (owner guidance 5)

About 10 hours: steps 0 to 6 about 7.5, the three review passes with fixes about 2, the close 0.5. One long day, at
its edge. Every part serves the review (D-253, owner guidance 4), so no part can move out without losing some of the
demo: no split up front. If steps 0 to 3 pass about 5 hours, I stop and tell you, and you pick what moves (section 10's
pace rule; D-225 makes a part whose tests, planted bugs or review pass cannot close today its own slice). From step 6
the branch runs the whole demo.
