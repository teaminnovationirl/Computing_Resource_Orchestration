# Slice C-1c: the watchdog, the alerts and the limit on requests

Branch slice/C-1c (from main 29fbb3e). Rigor: full. Model Opus 5.6, effort max to plan and xhigh to build, task by task
(superpowers:executing-plans), tests first (superpowers:test-driven-development). The reviews are the only subagents, one
after the other. Saved to docs/plans/C-1c.md at step 0.

**Spec:** docs/plans/C-1.md section 5 with the changes listed below; D-251, D-253, D-333, D-349; your two messages of
2026-12-26.

## Context

Today a problem inside the server shows only in server.log. If the thread that starts jobs dies, jobs wait for ever and
every page still looks healthy. Staff who open the console later never learn what happened before. And one PC can still
hold every place of its address with requests that wait for a thread (C-1a's review 2, findings 7 and 8).

**Goal:** staff see on the console what is wrong, whether it still holds and what to do. A flood of requests or log lines
from one login or one address stays bounded.

**How:** one thread looks at the server once a second and reads only memory. What can hang (the disk, the database) is
asked on threads of its own. Alerts go to one list that every staff page gets whole. A small layer in front of the API
counts requests in progress and refuses the one too many before it takes a thread.

**Global constraints:** CLAUDE.md's invariants and coding rules; no new table, endpoint or library; no dashes in any text;
`orch` and ./data stay untouched; no push and no merge without your word; numbers not marked approved are proposals.

## Check these first

Approving the plan approves these.

1. **Two slices from this one plan.** C-1c builds the watchdog, the alerts and the console (your parts 1 to 3). C-1d builds
   the two limits (parts 4 and 5) right after it. D-225 asks that each reviewer reviews each part as its own pass: that is
   11 passes here, and C-1a needed 2. Nothing is trimmed. E4-10 then needs both. If you want one slice, say so: the tasks and
   their order stay the same.
2. **Staff pages get one message with the whole list of alerts,** not one message for each alert (question e). Nine hub
   tests use an alert as their plain event. They will publish another event type, and their assertions stay.
3. **An alert stays in the list for 24 hours, not one.** One that came at night must still be there in the morning. The cap
   of 32 stays.
4. **The checks marked new in the table,** beyond section 5. One approved number changes: disk_low means under 15% free
   and under 20 GiB. On a 1 TB disk 15% is 150 GB, so the alert would hold for ever.
5. **Log lines to the server's window leave through a thread of their own.** Today a paused window (text selected in the
   old Windows console, or Ctrl+S) stops every thread that logs, the watchdog too, and so the whole server.
6. **The limit's numbers:** 2,000 requests in progress an address, 24 a login. Staff count too.
7. **GET /api/admin/status gains two fields:** `watchdog_s`, the age of the watchdog's last look, and `alerts`, the list.
8. **Two small retries in the pages:** the login page also retries a 503, and every page's first request (/api/me) is
   tried again up to 3 times after a 429 or 503.

### For you to decide. I changed nothing.

**A pause of admission can only be ended by restarting the server.**
- What: after 3 failed starts jobs stop starting, and no button or route starts them again.
- Evidence: only app/e1_execution/supervisor.py pauses; nothing calls resume_admission(), and no slice plans it, though
  PRODUCT_SPEC section 20 says that an administrator resumes.
- Fix: a Resume button on the console with one route for administrators. Say so and it joins task 5. Until then the alert
  says "restart the server program".

**docs/plans/product-slices.md contradicts three things.**
- O-1 changes the schema at the start of a new version; D-321 says there is no upgrade script. D-321 can hold until O-1.
- B-5 moves up with its own Needs; PRODUCT_SPEC section 9 has one row "B-1 to B-6, needs Q-3". That row should then read
  B-1 to B-4 and B-6.
- E2-8 is filled from E4-10's classes, but its Needs name only C-1. They should name E4-10 too.

## What has changed since section 5 was written (5 December)

| Section 5 | Today | So |
| --- | --- | --- |
| One thread, one look a second; an alert at the start, then every 60 s; a cleared line | Still right | Over only after 10 s clear, so a condition that flickers is one alert |
| last_tick() of the admission loop | E2's admission_state() already gives the last cycle's age | Not built twice |
| last_tick() of the sweep | A sweep that is always late, or sees the clock jump, ticks on and never looks | last_look(): its last good look |
| AdmissionState gains waiting_s and queued | len(queue) takes E2's lock. C-1b's lock_timeout ends a wait at 5 s and a submit gives up at 3 s, so a look once a second can miss both | The lock remembers its longest hold and wait of the last 10 s; the count is read without it |
| A job in doubt over 30 s | A paused cycle never asks for it again | Time in a pause does not count |
| Cycles, ticks or passes failing for 60 s | One success hides a failure that comes and goes. One failed pass stays the last one for 180 s, a false alarm | A failure in every 15 s counts as failing; a pass needs 3 failures in a row |
| The pass: 300 s from the sweep's start | Every stall puts the next pass off by 180 s | Counted from the last stall |
| clock_step | Right, on the server's clock alone | clocks_apart is added for the database's |
| Disk under 15%, read every 10 s | On the watchdog's thread a stuck disk stops every check | A thread of its own, disk_silent, and the 20 GiB |
| Connections refused | C-1a: a full cap mostly takes a place instead of refusing. The counts belong to the event loop | Both counted, read on the loop, the busiest address named |
| instance_lock_lost | main.Running does not hold the lock's connection (C-1b's finding 10) | An InstanceLock object in Running |
| Three alerts at their log sites | after_commit_failed could loop | db.py only counts it |
| The hub stamps `at`, keeps 32 for an hour, sends them after the hello | 32 and the live ones pass QUEUE_MAX 64; one kind can fill the 32; a full inbox loses alerts | One message; at most 8 of a kind; kept when published, not in the inbox |
| | E1-3a added sandbox_not_removed; nothing says that a job's alert is over | Words for all kinds; Recovery says when a job's alert ends |
| | C-3 built the console and its status read | The list, the age and the delays go there |
| "Reads no untrusted input" (section 7) | True for the watchdog, not for the limits | The budget below |
| One SELECT every 10 s, no writes (section 8) | Still so | |

## Your questions, answered

**a. Who watches the watchdog?** Two others. The hub's tick runs on the event loop, and raises watchdog_silent after 15 s
without a look. The console shows "The server checked itself 1 s ago", from the status read every 5 s. The age is taken
from the end of the last look, so a hang shows like a death. When the reads fail, the page's own clock lets the age grow.
Past 15 s the line turns red and says that new problems may not show.

**b. A check that hangs.** A look reads only memory. The disk and the database are each asked on a thread of their own, and
the look reads how old the last good answer is, so a hung question is itself an alert. What belongs to the event loop is
read by a callback there, and one that does not run for 5 s is an alert too. The watchdog never takes E2's lock: the count
of queued jobs and the lock's own times are read beside it. It updates the list of alerts first and writes the log second.

**c. False alarms.** The table of checks gives the closest normal event and the margin of each. Four rules hold for all:
- A look that comes over 5 s late raises server_stalled once, and every age starts again. So a laptop that wakes up gives
  one alert and not ten.
- A pause raises nothing but admission_paused, since cycles still end in it.
- A long job never counts, because it runs.
- A database restart while jobs wait does pass section 20's 5 s and 2 s: admission_stalled, e2_lock_held and
  submit_waiting come. That is true, since nothing starts meanwhile, and they are over within 20 s of its end.

**d. Does it still hold?** Each alert says "Holds since 10:42", "Over: 10:42 to 10:47" or "Happened at 10:42". The watchdog
ends its own, and Recovery ends those of a job once the job is settled. Those that hold stand first and are never pushed
out. The words are in the last table; a test fails when a kind has none.

**e. Many alerts at once.** The whole list is one message, at most one a second, and a newer one replaces one that still
waits. So 300 alerts are one entry of the 64, and no alert can close a page.

**f. after_commit_failed.** db.py only counts the failure. The watchdog sees the count rise and raises the alert, outside
any transaction. If that publish fails too, it is logged once and no hook runs, so nothing loops.

**g. The request limit.** It is ASGI code in front of the routes: a refused request never reaches a thread or a connection.
A request counts from the moment its head and its JSON body are whole until the app is done with it, in a `finally`, so an
exception, a closed tab and a stop all give it back. The arithmetic:

| | |
| --- | --- |
| A browser's connections to one server, all its tabs together | 6, with one request each |
| 300 students behind one address | 300 x 6 = 1,800, and room for 33 more browsers: **2,000 an address** |
| With their live sockets, 3 each | 2,000 + 900 = 2,900 of the edge's 3,000: a newcomer always finds a place |
| A login in 4 browsers, all busy | 4 x 6 = **24 a login**, under the 40 threads |

**h. A lab behind one address.** 300 browsers cannot have more than 1,800 requests in progress, whatever they do: 300 logins
and 300 sign ups at once are 600 of them. Only the 2,001st is refused. Once the server knows a token, its requests count
for the login and no longer for the address. Several pages in one browser share its 6 connections, a quarter of the 24.
What a refused page does:

| Refused | What happens |
| --- | --- |
| A page's file | The browser does not ask again: the page stays empty until it is loaded again |
| The login | Tries again by itself after a 429; after a 503 too, from C-1d on |
| /api/me, a page's first request | Today the page says the server's words and stops. From C-1d on it tries 3 times first |
| A Run | Tries again up to 3 times, as today |
| The console's and the monitor's reads | Asked again with the next update, within 5 s, as today |
| Anything else (a job's page, the job log, the export, the policy) | The server's words; the user tries again |

## The checks

Each limit is compared once a second. "New" means beyond section 5, and those limits are proposals. The others are section
5's, except where the list above changes them. Times marked "measured" are my estimates until task 6 measures them.

| Kind | Raised when | Closest normal event | Margin |
| --- | --- | --- | --- |
| admission_loop_died | its thread is not alive | a stop: the watchdog stops first | by order |
| admission_cycle_failed | for 60 s its cycles have failed, all or some | the database restarts: failures for 20 s, seen for 35 s | 25 s |
| admission_stalled | jobs are queued and no cycle has ended for 5 s | one cycle that starts 14 jobs, under 1 s (measured). A database restart passes it (question c) | 4 s |
| e2_lock_held | E2's lock was held over 5 s, now or in the last 10 s | the same cycle | 4 s |
| submit_waiting | someone waited over 2 s for it, now or in the last 10 s | the same cycle, then 8 submits in line, 0.25 s (measured) | 0.7 s |
| admission_in_doubt | one job in doubt for 30 s while not paused | the database restarts during an allocation, 15 s | 15 s |
| admission_paused (new) | paused for 60 s, and jobs are queued or failing sandboxes caused the pause | an administrator's own pause: a true reminder | none needed |
| queue_standing (new) | for 60 s jobs are queued, none runs and nothing is paused | the database restarts. A long job runs, so it does not count | 45 s |
| jobs_failing (new) | the last attempts all ended by the server's fault, for 3 different users | one student's program that breaks its own sandbox, however often | 2 users |
| uploads_full (new) | at every look for 15 s all 16 places for uploads are taken | 300 Submits at once, about 5 s (measured) | 10 s |
| liveness_sweep_died | its thread is not alive | a stop | by order |
| sweep_failing | for 60 s its ticks have failed, all or some | the database restarts, 35 s | 25 s |
| sweep_silent | no good look for 30 s, and it is not failing | two stalls in a row, 6 s of quiet each | 18 s |
| recovery_pass_failing | 3 passes in a row failed | the database restarts: 1 pass | 2 passes |
| recovery_pass_silent | no pass has ended for 300 s since the last stall, or for 20 min in all | the first pass comes up to 210 s after a start or a stall | 90 s |
| recover_stuck (new) | one recover has run for 240 s | it waits for a container's start (60 s), then every Docker call of the stop takes its longest: under 180 s | 60 s |
| recovery_closed | closed while the server runs | a stop | by order |
| clock_step (once) | the PC's clock moved over 2 s against its steady clock | time sync corrects 0.5 ms a second | large |
| clocks_apart (new) | for 60 s the database's clock has been over 2 s from the server's | the laptop wakes and Docker's clock lags for some seconds | about 50 s |
| server_stalled (new, once) | a look comes over 5 s late | the laptop wakes up: this alert and no other, since every age starts again | wanted |
| disk_low | DATA_DIR's disk has under 15% and under 20 GiB free; over at 16% or 22 GiB | D: has 35 of 49 GB free today | 28 GB |
| disk_silent (new) | for 30 s the disk has not answered, or a write to server.log hangs | a sleeping disk starts in about 10 s | 20 s |
| log_not_written (new) | a line could not be written to server.log in the last minute | none. An editor that holds the file open at the 50 MiB rotation is a true alarm on Windows | |
| database_unreachable (new) | no good answer for 45 s, asked every 10 s | a restart of 15 s: at most 30 s between two good answers | 15 s |
| database_refuses_writes (new) | in the last minute a statement failed because its disk is full, its files are damaged or it only reads | none: a restart gives other errors | by cause |
| instance_lock_lost | another server holds the lock | the database restarts: taken again, a WARNING only | by cause |
| event_loop_stuck (new) | nothing has run on the event loop for 5 s | 1,000 live pages closed in one turn, under 0.5 s | 4 s |
| hub_ticker_silent (new) | no good hub tick for 30 s | one a second | 29 s |
| requests_waiting (new) | at every look for 15 s all 40 request threads are busy and others wait | 300 students open their pages at once, about 5 s (0.9 ms a request, C-1a; measured) | 10 s |
| requests_failing (new) | 3 internal errors within 10 min; over after 2 min without one | a database restart: true | |
| connections_refused | the edge took or refused a place in the last minute | 300 students behind one address use 2,700 of 3,000 | 300 places |
| requests_refused (C-1d) | the limit on requests refused one in the last minute | 300 browsers have 1,800 of the 2,000 at most | 200 |
| check_failing (new) | one check has raised for 60 s | none | |
| watchdog_silent (new) | no look for 15 s. The hub raises this one | a busy PC, 1 to 2 s late | 13 s |

Raised where they happen, once each: submit_commit_unknown; queue_resync, when it pushed jobs; server_restarted (new), when
the start finds jobs that the last stop cut off or rows that break a rule. A planned restart with nothing running gives
none. after_commit_failed is counted in db.py and raised by the watchdog.

### What the incident-thinker found

It ran once on the table's first version. I checked each finding against the code.

| Nobody would notice | Judged | Now |
| --- | --- | --- |
| Every program fails after its container has started, and each student blames their own code | adopted | jobs_failing |
| The console's list freezes while the page looks fresh, because a newer page of the account took its live line | adopted, with another fix | The status read every 5 s brings the whole list too |
| A click in the server's window stops every thread that logs | adopted | Point 5 above; disk_silent also sees a hanging write; the hub logs watchdog_silent a tick after it sent it |
| The server crashes, a colleague starts it again, and nobody learns what was lost | adapted | server_restarted, only when something was lost. The policy in force already stands on the console |
| The database answers reads but refuses writes | adopted | database_refuses_writes |
| One recover hangs for ever and its job keeps its CPU and memory | adopted | recover_stuck |
| 16 slow uploads keep every other Submit out | adopted | uploads_full |
| Right programs get "time limit exceeded" because the PC is slow | left to X-2 | The proposed check only guesses, and 14 starts at once come close to it. X-2 watches the PC's load: a note |
| No new connection gets in, or the server's address on the LAN changes | rejected | The console's own reads then fail and its age turns red, or every student's page stops at once. A note for W-2's server window |
| The PC's clock is wrong but steady | left to E4-8 | Its preflight shows the clock and the time sync, and no deadline counts before it: a note |
| E3 refuses the same job in every cycle | rejected | queue_standing says it a minute after the running jobs end |

It also showed false alarms and blind spots in the first version. Adopted: the pass checks, 20 GiB, 2,000 instead of 1,800,
60 s for clocks_apart, failures that come and go, 3 errors in 10 min instead of 5 in one, and margins measured with fsync
on. For Linux, whose steady clock stops while the PC sleeps, the words of clock_step also name the sleep. Rejected: an
alert when jobs wait 10 min behind a long job, since a long job is normal and what could hide behind it has its own alert.

## C-1c's notes, and where each is handled

| Note in docs/NOTES.md | Here |
| --- | --- |
| No watchdog alerts and no backlog yet (D-253) | Parts 1 and 2 |
| One watchdog for every loop (D-251) | Tasks 1, 3 and 4 |
| Staff see the alerts raised before they connected; the hub starts before reconcile() | Part 2. C-1b built the order, and it stays |
| main.Running does not hold the lock's connection (C-1b's finding 10) | InstanceLock, task 4 |
| Failed starts pause admission; a slow dispatch shows in held_ms (E4-3) | sandbox_failing stays E1's, and admission_paused reminds. A slow dispatch is e2_lock_held past 5 s |
| Alerts and event delays on the console (D-333) | Part 3 |
| The limit by login and by address (D-349; finding 8) | Part 4 |
| At a full cap age decides who is cut (finding 7) | Narrowed: one address holds at most 2,000 requests, so 1,000 of its places stay for others |
| The edge's counts in app.state.edge | connections_refused |
| INFO lines without a limit (finding 9) | Part 5 |

## Design

**1. The watchdog** (app/watchdog.py; it imports no engine, main.py hands it the objects)

- One daemon thread on the clock. Every second it runs each check in a try of its own.
- A check gets a `Look`: the time, and `age(at)`, which never reaches back before the thread's start or the last late look.
- What a check finds is raised at once, again every 60 s, and is over after 10 s clear. It is published first, then logged:
  `watchdog_alert` (ERROR) and `watchdog_cleared` (INFO).
- What a loop failed at counts while its last turn failed, or one failed in the last 15 s. So failures that come and go
  count too.
- Two probes, each a thread of its own, ask every 10 s. The disk: its free space, then server.log's lock, so that a hanging
  write shows too. The database: `SELECT clock_timestamp()` on the instance lock's connection.
- `InstanceLock` waits 10 s for an answer. Then it drops the connection, opens a new one and takes the lock again, so a
  connection that died silently is no false alarm. If the database still keeps the old one, it ends that first (told apart
  by the backend's pid). Only another server's connection raises instance_lock_lost.
- What belongs to the event loop is copied by one callback posted there: the edge's counts, the busy threads, the hub's last
  tick, the failed requests.
- It starts last and stops first.

**2. The alerts** (app/e4_monitoring/alerts.py, hub.py)

- `AlertBoard` keeps the list under a small lock of its own. `Hub.publish()` gives it `alert` and the new `alert_over`
  instead of the inbox, so neither a full inbox nor a hub that has not started loses one.
- Those that hold: one a check and one a job that holds an allocation; at most 64 are sent. The others: 32 of the last 24 h,
  at most 8 of a kind. A count says how many are not shown.
- The same alert again counts up in its entry. A text from outside is cut at 300 characters.
- The hub sends the list to the topic `staff` at most once a second, as one entry that a newer one replaces, and to each
  staff page right after its hello. A student never has that topic.
- The hub itself raises watchdog_silent, and ends it when looks come again.
- The words live on the server (`WORDS`), so every page shows the same ones.

**3. The console** (web/js/alerts.js, used by board.js)

```
Alerts                                          The server checked itself 1 s ago.
[solid]   Holds since 10:42     Waiting jobs are not being started.
                                No try has ended for 9 s. 12 jobs wait.
                                What to do: wait a minute, then restart the server program. Waiting jobs are kept.
[hollow]  Over: 10:12 to 10:15  The database did not answer.
[hollow]  Happened at 09:58     A program could not be started.  Job 812
Capacity and Admission, Running jobs, Workers, Queue: as today
Events                          10:42:07  Capacity changed  0.1 s
```

- Like the lamp panel of a control room: a solid mark while it holds, a hollow one afterwards, always with the words. No
  animation. One quiet line when there is no alert: "No alerts since the server started at 08:02."
- The list comes over the live line and with the status read every 5 s. The newer one wins.
- The tab's title counts the alerts that hold. It says "paused" when nothing keeps it current: the live line is down and
  the tab is hidden, so the reads rest too.
- Events: the last 50, with time and delay, the slowest named, those over 2 s marked "late". The delay is the server's now
  minus the event's `at`. The page works out the server's now from `sent_at` on every message of the connection, against its
  own steady clock, by the promptest message since it connected. So neither a wrong browser clock nor a page that falls
  behind and stays there can hide a delay.

**4. The limit on requests** (app/e4_monitoring/request_limit.py, C-1d)

- Pure ASGI inside EdgeMiddleware, on the event loop only, so without a lock. Files count like API requests, since each
  takes a thread. Live sockets keep the hub's own limits.
- The key is the login when the server knows the token, else the address (IPv6 by /64). A map from the token's hash to the
  login, at most 10,000 entries, learns from the answers of the access check and the login route.
- A JSON body (at most 4,096 bytes) is read before the request counts, so a slow body holds nothing. An upload counts from
  its head on.
- Refused: 429 "too many requests at once: try again", Retry-After 1, no log line each. requests_refused names the address.

**5. The limit on log lines** (app/common/logging.py, C-1d)

- A table names, for each line that a page can cause, the fields that make it one: hub_socket_replaced by login and address,
  for example. The same one is written once a minute, the next with `held_back`.
- At most 4,096 keys. When full, the oldest goes. Alerts and errors are never held back.

## Hostile input budget (D-156)

| Input | Cap | Worst case at the cap | Bound | The test counts |
| --- | --- | --- | --- | --- |
| Requests without a known token | 2,000 in progress an address | 1.8 s of the threads' time ahead of the others (0.9 ms each, measured) | counted before a thread, O(1) | threads and transactions of a refusal: 0 |
| Requests of one login | 24 in progress | 16 of the 40 threads stay free | the same | begun: 24 |
| A JSON body | 4,096 bytes, 10 s | 12 MiB for 3,000 connections | the edge's cap and deadline | counts held while it trickles: 0 |
| Tokens | 10,000 known | about 2 MB | the oldest goes, O(1) | entries kept |
| Refusals | 256 keys noted | 256 short entries | the oldest goes | log lines: 0 |
| Log lines a page can cause | one a minute for each line, login and address | 4,096 keys, under 1 MB | the oldest goes, O(1) | lines for 1,000 replaced sockets: 1 |
| Text in an alert (a path, an error) | 300 characters, shown as text | 96 entries, about 60 KB, one message a second | cut when added; one waiting entry a page | waiting entries after 300 alerts: 1 |

**Not bounded, and said so:**
- Requests a second. The limit counts those in progress.
- Several addresses together, up to the edge's 4,000 connections.
- Behind one gateway, a flood without a token can fill the address's 2,000. New logins there then need several tries. Those
  who are logged in go on.
- A disk that hangs while server.log is written stops every thread that logs. disk_silent says so if the live line still
  works; otherwise the console's age turns red.
- Alerts show on the console only, which faculty do not have. Nothing sends a mail or a message.

## Cost (D-157)

- **Per running job:** two clock reads each time E2's lock is used, and one entry while its recover runs, gone when that
  ends. **Per queued job:** nothing.
- **The server:** one watchdog thread, two probe threads, one writer for the window; one SELECT every 10 s; no writes.
- **Per request (C-1d):** a few dictionary steps on the event loop. **Per open console:** one more GET every 5 s.

## Files

- **Create, C-1c:** app/watchdog.py; app/e4_monitoring/alerts.py; web/js/alerts.js; tests/common/test_watchdog.py;
  tests/e4/test_alerts.py; tests/system/test_watchdog_system.py; tests/web/js/alerts.test.mjs; docs/plans/C-1c-log.md.
- **Create, C-1d:** app/common/address.py; app/e4_monitoring/request_limit.py; tests/e4/test_request_limit.py;
  tests/system/test_request_storm.py; docs/plans/C-1d-log.md.
- **Modify, C-1c:** app/main.py; types.py, db.py and logging.py in app/common; supervisor.py and service.py of E1;
  service.py, queue.py and loop.py of E2; hub.py, liveness.py, recovery.py, api.py, schemas.py and uploads.py of E4;
  board.js, live.js and api.js in web/js; web/css/app.css.
- **Modify, C-1d:** logging.py; api.py, auth.py and hub.py of E4; app/watchdog.py; web/js/login.js and page.js;
  tests/e4/test_login_burst.py.
- **Reuse:** failure_key() and first_line() (liveness.py); Repeats (logging.py); error_response() (api.py); address_key()
  and token_hash() (auth.py); is_upload() (uploads.py); table.js, words.js; Served, Page, wait_for and settled_invariants
  (tests/system/support.py); Driver and Tokens (tests/e4/sockets.py); FakeClock and OffsetClock.

## Tasks (each test first, seen failing, then the code)

**1. What the watchdog reads.** The engines' accessors, db.py, logging.py; their own test files.

- Makes:
  - types.py: `Failing(NamedTuple)`: `at: float`, `still: bool` (when a turn last failed, and whether none has succeeded
    since). `AdmissionState` gains `held_recent_s = 0.0`, `waited_recent_s = 0.0`, `queued = 0`.
  - E2: `AdmissionLoop.failing() -> Failing | None`; `JobQueue.count`, without the lock; `TimedLock.recent(within_s) ->
    tuple[float, float]`, the longest hold and wait, those going on included. Only those over 1 s are kept, 64 at most.
  - E4: `LivenessSweep.failing()`, `last_look() -> float`, `calm_since() -> float`; `Recovery.pass_ran_at() -> float |
    None`, `failed_passes() -> int`, `longest_recover() -> tuple[int, float] | None` (job, when it began), `closed`.
  - E1: `ServerFaults.ended(user_id, by_server)` and `in_a_row() -> tuple[int, int]` (attempts, users), fed by _end(),
    the counted failures of _not_run(), _abort_once() and stop(); `E1Service.faults()`.
  - db.py: `troubles() -> Troubles(failed_hooks, last_hook, refused_writes, sqlstate)`; the codes 53100, 58030, 25006,
    XX001 and XX002 count as refused writes.
  - logging.py: a handler for the window with its own daemon thread (2,000 lines wait at most, the oldest dropped and
    counted; 1 s at the stop); `unwritten() -> tuple[int, str]`; `wait_written()`.
  - E4's API: `Places(most)` in uploads.py with the semaphore's acquire() and release(), and `free`; a count of internal
    errors with the last route.
- Tests:
  - **1** A failure that comes and goes: `at` is the last one, `still` False after a success. For the loop and the sweep.
  - **2** last_look() does not move while a tick is late, fails or sees the clock jump.
  - **3** A pass counts when it has ended, not when it was handed over; failed passes count in a row, a good one ends the
    row.
  - **4** admission_state() answers, with the right count, while another thread holds E2's lock.
  - **5** A hold and a wait that ended between two looks are seen for 10 s, then gone.
  - **6** A failing hook is counted with its name and nothing is published, also when the hook is the publish itself.
  - **7** On the real database: a write in a read-only transaction and an error 53100 count as refused writes; a dropped
    connection and a duplicate key do not.
  - **8** Three users' failures by the server count 3 and 3; a good end makes it 0; ten of one user stay one user; a time
    limit is a good end.
  - **9** longest_recover() counts from when it began, not from when it was handed over.
  - **10** A window that takes no output: 5,000 lines return at once, server.log has them all, and the window later says how
    many it missed.
  - **11** A line that cannot be written is counted; wait_written() waits while another thread writes.
  - test_student_limits.py compares a whole AdmissionState: it gains the new fields' values. Tests that read the window's
    lines wait for its writer first; their assertions stay.

**2. The list of alerts.** alerts.py, hub.py, recovery.py, E2's service.py, api.py, schemas.py; tests/e4/test_alerts.py.

- Makes:
  - `Words(what, do, holds)`, `WORDS: dict[str, Words]`; `AlertBoard(clock)` with `add(event) -> bool` (the list changed)
    and `snapshot() -> dict`.
  - The message: `{type: "alerts", at, rev, started_at, alerts: [{id, kind, state, since, until, times, job_id, address,
    detail, what, do}], more}`; state is holds, over or happened.
  - `Hub.watch(last_look: Callable[[], float] | None)`; None at the stop, so a slow stop raises nothing.
    `Hub.watchdog_age() -> float | None`. hub_tick_failed is logged once a change, not every second.
  - alert_over from Recovery: stop_not_confirmed and recover_failing when a recover returns, allocation_leak and job_stuck
    when a pass no longer finds them.
  - The three alerts at their sites, each guarded, so a failing board never reaches the engine.
  - The nine hub tests publish `evaluation` events to pages bound to a sitting. The counts before and after are reported.
- Tests:
  - **12** A staff page that connects later gets one message with the alerts raised before, also from before the hub started.
  - **13** A student never gets one: not at the hello, not at a change, not by a subscription, and 403 on the status route.
  - **14** 500 others never push out an alert that holds; one kind takes at most 8 of the 32.
  - **15** alert_over turns holds into over with both times; without an alert it changes nothing; entries leave after 24 h.
  - **16** 300 alerts are one waiting entry on a page that does not read, and the page stays open; one message a second at
    most; the last state always arrives.
  - **17** A full inbox loses no alert.
  - **18** Every kind that app/ raises has words without dashes (a walk through the source); an unknown kind gets general
    ones.
  - **19** Recovery says when a job's alert is over.
  - **20** A board that raises never reaches the engine.
  - **21** A start that finds two cut-off jobs raises server_restarted; one that finds nothing does not.
  - **22** submit_commit_unknown, and a resync that pushed jobs, raise once; a resync that pushed none does not.

**3. How the watchdog works.** app/watchdog.py; tests/common/test_watchdog.py, on FakeClock.

- Makes: `Found(kind, detail="", address=None, job_id=None)`; `Look(now, since)` with `age(at)`; `Check = Callable[[Look],
  Iterable[Found]]`; `Held` (how long something was true at every look); `Rise(window_s)` (how much a count grew);
  `Probe(name, ask, clock, every_s=10)` with `good_at`, `value`, `error`; `Watchdog(checks, clock, publish, probes)` with
  `last_look()` and `stop(timeout)`.
- Tests:
  - **23** An alert at the start, every 60 s, over after 10 s clear; one that flickers for 3 s is one alert.
  - **24** A check that raises: the others go on; logged once a change; check_failing after 60 s.
  - **25** A probe that hangs stops no look, and its age grows.
  - **26** A look 40 s late is one server_stalled, and nothing else is raised after it.
  - **27** A clock step of 3 s, forward or back, is one clock_step; one of 1 s is none.
  - **28** The alert goes out although the log blocks.
  - **29** The hub raises watchdog_silent after 15 s, for a dead thread and for a hanging look; not at a stop, not after a
    wake-up; it logs it one tick later.
  - **30** last_look() moves only at the end of a look.

**4. The checks, wired in.** app/watchdog.py, app/main.py; test_watchdog.py, tests/system/test_startup.py.

- Makes: `checks_of(parts) -> list[tuple[str, Check]]`, the table above; `InstanceLock(dsn)` around take_instance_lock()
  with `check() -> datetime` and `close()`; `Running` gains `lock` and `watchdog`; the step "watchdog" after "loops".
- Tests:
  - **31** One row for each check: nothing at its closest normal event, its kind past its limit. A check without a row fails
    the test.
  - **32** The publish hook fails: one alert tried, one line, no loop.
  - **33** On the real database: a lock whose connection was ended, or went silent behind a small relay, is taken again; one
    held by another server alerts; one held by its own old connection does not; close() during a retake leaves nothing held.
  - **34** The watchdog starts last and stops first; a failing start undoes it.
  - **35** With E2's lock held for 10 s, looks go on every second and e2_lock_held comes.
  - test_startup.py's two lists of steps gain "watchdog", last at the start and first at the stop.

**5. The console.** The frontend-design skill first. web/js/alerts.js, board.js, live.js, api.js, app.css.

- Makes: `alertsPart(main) -> {show(list), age(seconds | null), failed()}`; `eventsPart(main) -> {add(event, delay)}`;
  `serverNow()` from connectLive(); `runtime.steady`.
- Tests:
  - **36** Each state in words, those that hold first, a job's link.
  - **37** The age grows while reads fail; red past 15 s; null says that the checks do not run.
  - **38** The newer list wins, whichever way it came; a page whose live line was taken still shows a new alert within 5 s.
  - **39** Markup and unknown kinds are shown as text.
  - **40** Delays: the same with a browser an hour off either way; 3 s for as long as a page stays 3 s behind; anew after a
    step of the server's clock.
  - **41** No alert is one quiet line; the title's count, and "paused".
  - **42** Four reads a poll (before: 3), none while the page is hidden. admin.test.mjs gains Alerts first and Events last
    in its order of regions; nothing leaves it.

**6. The whole server.** tests/system/test_watchdog_system.py.

- **43** The sweep's thread ends in a running server: a staff page gets liveness_sweep_died with its words.
- **44** A restart while a lab session is open is seen by staff who connect later.
- **45** The watchdog's own thread sends no SQL; its probe sends one statement every 10 s.
- Measured on a throwaway database with fsync on: a cycle that starts 14 jobs, 8 submits in line, 300 Submits at once, 300
  pages at once, a database restart. A margin under half of the table's is reported to you before the number changes.

**7. The limit on requests (C-1d).** address.py, request_limit.py, auth.py, api.py; tests/e4/test_request_limit.py,
tests/system/test_request_storm.py.

- Makes: `AN_ADDRESS = 2000`, `A_LOGIN = 24`, `KNOWN_MAX = 10_000`; `RequestCounts` with `take(key, most) -> bool`,
  `give(key)`, `learn(hashed, user_id | None)`, `user_of(hashed)`, `refusals()`; `RequestLimit(app, counts)`, which
  install() adds before EdgeMiddleware, so that it runs inside it. address_key() moves to app/common/address.py.
- Tests:
  - **46** 2,000 of one address go in, the 2,001st gets 429 with Retry-After; another address goes on; nothing is left at the
    end.
  - **47** A login counts over all its tokens and addresses, staff too, and no longer for the address.
  - **48** The count comes back after an exception, a tab closed during a body, an upload or the work, and a stop.
  - **49** With all 40 threads held a refusal comes at once, with 0 threads and 0 transactions.
  - **50** A body that trickles holds no count and no thread; one over the cap still gets its 413.
  - **51** A made-up, an expired and a logged-out token count for the address.
  - **52** Two addresses of one IPv6 /64 are one.
  - **53** 300 logins and 300 sign ups at once, then 300 browsers with 6 requests each through the real server: 0 refused.
  - **54** With 2,000 requests and 900 live sockets from one address, a newcomer there finds a place.

**8. What a refused page does (C-1d).** login.js, page.js, the check requests_refused.

- **55** The login tries again after a 503; /api/me 3 times, then the server's words; a 401 is never tried again.
- **56** requests_refused names the address with the most refusals, and is over a minute after the last one.

**9. The limit on log lines (C-1d).** logging.py, hub.py, auth.py.

- Makes: `LINES: dict[str, tuple[str, ...]]`, the line and the fields that name it; hub_rate_closed gains `user_id`; Repeats
  drops its oldest key when full, for every filter.
- Tests:
  - **57** 1,000 replaced sockets of one login are one line a minute, the next with held_back 999.
  - **58** Another login or another address shows at once.
  - **59** A full table loses only its oldest key.
  - **60** No alert and no error is held back, except repeated faults as today.
  - **61** Every log line of hub.py, auth.py and api.py is in the table, or in the test's list with what else bounds it.

## Planted bugs (each run against only the file that should catch it, then restored)

Section 5's eight are among them.

| # | Part 1, the watchdog | Test | # | Parts 2 and 3, alerts and console | Test |
| --- | --- | --- | --- | --- | --- |
| 1 | An alert at every look | 23 | 15 | The list sent to a student | 13 |
| 2 | An alert never repeated | 23 | 16 | An alert that holds pushed out by newer ones | 14 |
| 3 | A pass counted when it was handed over | 3 | 17 | One message for each alert | 16 |
| 4 | A changed failure starts the 60 s again | 31 | 18 | Alerts through the inbox | 17 |
| 5 | The clock step checked one way only | 27 | 19 | alert_over ignored | 15, 19 |
| 6 | A check that raises stops the others | 24 | 20 | One kind may fill the list | 14 |
| 7 | The lock check reads the cycle's age | 31 | 21 | Delays from the browser's clock | 40 |
| 8 | The queued count takes E2's lock | 4, 35 | 22 | The age does not grow when a read fails | 37 |
| 9 | A probe asked on the watchdog's thread | 25 | 23 | An alert that is over drawn as one that holds | 36 |
| 10 | Ages not started again after a late look | 26 | 24 | The server's now from the last 64 messages only | 40 |
| 11 | The line written before the alert | 28 | 25 | The list taken from the live line only | 38 |
| 12 | db.py publishes its alert itself | 6, 32 | 26 | An unknown kind stops the drawing | 39 |
| 13 | The hub's check not switched off at a stop | 29 | | | |
| 14 | One failed pass is enough | 31 | | | |

| # | Part 4, requests (C-1d) | Test | # | Part 5, log lines (C-1d) | Test |
| --- | --- | --- | --- | --- | --- |
| 27 | Not given back after an exception | 48 | 35 | A second address held back with the first | 58 |
| 28 | Not given back after a cancel | 48 | 36 | The table emptied when it is full | 59 |
| 29 | Counted after the thread was taken | 49 | 37 | An alert's line held back | 60 |
| 30 | A body counted while it arrives | 50 | 38 | held_back lost | 57 |
| 31 | Counted by token instead of login | 47 | 39 | The key without the login | 58 |
| 32 | Any well-formed token taken for a login | 51 | | | |
| 33 | The 2,000th refused | 46 | | | |
| 34 | IPv6 not by /64 | 52 | | | |

## Reviews (read only, on a commit, Opus 5.6 at high effort, one after the other)

Each part is its own pass. Each reviewer is asked for every finding with a confidence score, low ones included. Findings go
to the slice's log before any is fixed, and each fix gets a test seen failing first. silent-failure-hunter is told to leave
out its logging function names, Sentry, Statsig and error IDs.

- **C-1c, parts 1, 2 and 3:** pr-review-toolkit:code-reviewer, then pr-review-toolkit:silent-failure-hunter (D-253). Above
  all: anything the watchdog waits for; a way for an alert to be lost, or to hold for ever; a way for a student to get one.
- **C-1d, parts 4 and 5:** the same two, then backend-design:security-reviewer on the request limit alone. Above all: a count
  that is not given back; a way to be counted for somebody else or for nobody; a way to keep others out.

**Review focus**, the five cases most likely to bite a person using this, each with its test:

1. The laptop sleeps while the server runs: one alert, not ten (26, and your own try below).
2. An administrator opens the console on a second PC, and the first still shows new alerts (38).
3. The database restarts during a lab: only what is true, and all of it over soon after (31, and Verification).
4. 300 students open their pages when the bell rings (53).
5. Somebody clicks into the server's window (10).

## Steps

**C-1c**

- [ ] **0. Records.** One commit.
  - This plan to docs/plans/C-1c.md; docs/plans/C-1c-log.md opened; docs/plans/product-slices.md committed.
  - SUMMARY: C-1a merged at 29fbb3e; the new build order.
  - decisions.md: D-352 to D-355 accepted; D-356 the product slices and their order, D-357 the account rules, D-358 the
    shipping rules (product-slices.md section 5); D-359 this plan: the split, one message for the alerts, the numbers.
  - PRODUCT_SPEC, as section 5 of product-slices.md says: its rows into section 9, its order into section 10, the account
    rules into section 19, the shipping rules into section 1, and B-5 in section 24 points to its row.
  - NOTES: your Linux results under C-4; a group for each new slice and section 5's notes; X-2 (a slow PC), W-2 (asking the
    server from outside), E4-8 (the clock), E2-9 (queue_standing leaves out jobs held by the exam reserve), X-1 (a cancel's
    stop is no fault of the server), X-4+6 (at most 24 requests at once a login), E4-10 and X-3 (new upload routes count
    like POST /api/jobs, and a sign up tells the limit its login).
  - The databases orch_c1a and orch_c1a_clean dropped, after a look at the list. `orch` stays.
- [ ] **1. Task 1.** `pytest tests/common`; then test_loop, test_queue, test_admission and test_student_limits of E2;
  test_supervisor, test_breaker and test_dispatch of E1; test_sweep, test_recovery and test_uploads of E4. Commit.
- [ ] **2. Task 2.** `pytest tests/e4/test_alerts.py`, the five test_hub files, test_recovery, test_reconcile and
  test_api_reads of E4, and test_admission of E2. Commit.
- [ ] **3. Task 3.** `pytest tests/common/test_watchdog.py`. Commit.
- [ ] **4. Task 4.** The same and `pytest tests/system/test_startup.py`. Commit.
- [ ] **5. Task 5.** `node --test "tests/web/js/*.test.mjs"`, `pytest tests/web`. Commit.
- [ ] **6. Task 6.** `pytest tests/system/test_watchdog_system.py`, then the measurements. Commit.
- [ ] **7. Planted bugs 1 to 26,** each result to the log.
- [ ] **8. code-reviewer,** three passes, findings logged, then fixed. Commit.
- [ ] **9. silent-failure-hunter,** the same. Commit.
- [ ] **10. The checks below,** then the records: SUMMARY, NOTES (C-1c's group leaves), PRODUCT_SPEC (section 20's alerts and
  its rows on restarts, the disk and stalls; the watchdog's row in section 21; the status route in section 17; admin.html in
  section 18), decisions, HANDOFF. Last commit. You merge.

**C-1d,** on slice/C-1d from the merged main

- [ ] **0.** SUMMARY's merge commit, docs/plans/C-1d-log.md opened. Commit.
- [ ] **1 to 3. Tasks 7, 8 and 9,** each with its test files, tests/e4/test_login_burst.py and the pages' tests. A commit
  each.
- [ ] **4. Planted bugs 27 to 39.**
- [ ] **5 to 7. The three reviewers:** two passes, two passes, one pass. A commit after each one's fixes.
- [ ] **8. The checks below** and the records (sections 19 and 21 of PRODUCT_SPEC). Last commit. You merge.

Each task ends with ruff and pyright clean on its files, its results in the log and HANDOFF rewritten (never committed). One
pytest process at a time. superpowers:systematic-debugging if a test fails, superpowers:verification-before-completion at
each slice's close.

## Verification (at the end of each slice)

- `pytest -q` once, about 20 minutes, so I say so first (before: 2,609 passed, 14 skipped); the pages' Node tests (before:
  207); `pytest -q -m docker tests/system` (before: 7 passed); ruff 0 findings; pyright 0 errors; db/invariants.sql 0 rows.
- **In a real browser** (Edge, headless, desktop and phone width) with SANDBOX_BACKEND=fake on a throwaway database. C-1c:
  the console with no alert, one that holds, one that is over and 40 at once; the server stopped while the console is open;
  a fourth page that takes the live line. C-1d: a script fills the address's 2,000; the login goes through by itself once
  places are free, and the alert names the address.
- **A database restart** on a throwaway container made from the image already here, never on yours, with jobs waiting: only
  the alerts of question c and requests_failing come, and each one is over by itself.
- **A clean checkout:** reset_db.ps1 on a throwaway database, the run command, scripts/smoke.py.
- **Yours, since I cannot do it:** let the laptop sleep for 2 minutes while the server runs, then open the console. It should
  show server_stalled and nothing else, unless Docker stopped the database.

## The words of each alert

A third line on the page gives the numbers: how many jobs, how long, which address. H: it can hold. O: it happened once.

| Kind | | What happened | What to do |
| --- | --- | --- | --- |
| admission_loop_died | H | Waiting jobs are not started any more: the part that starts them has stopped. | Restart the server program. Waiting jobs are kept. |
| admission_cycle_failed | H | Starting jobs keeps failing. | If the database alert is here too, start the database. Otherwise restart the server program and keep server.log. |
| admission_stalled | H | Waiting jobs are not being started. | Wait a minute, then restart the server program. Waiting jobs are kept. |
| e2_lock_held | H | One step of the queue took far too long. | If this comes often, close other programs and check the disk and the database. |
| submit_waiting | H | A Run or a Submit had to wait for the queue. | Nothing, once it is over. |
| admission_in_doubt | H | A job got its place, but the server could not confirm it. No other job starts until then. | Check the database. After 2 minutes restart the server program. |
| admission_paused | H | Starting jobs is paused, and jobs wait. | If the reason is "sandbox failing": start Docker, then restart the server program. |
| queue_standing | H | Jobs wait, none runs, and nothing is paused. | Wait 4 minutes, then restart the server program. |
| jobs_failing | H | Programs end by a fault of the server, not of the students. | Check that Docker runs, then run a small program yourself. If it fails too, restart the server program. |
| uploads_full | H | All places for sending programs are taken, so others cannot send theirs. | It is usually over in seconds. If it holds, look for an alert that names an address. |
| liveness_sweep_died, sweep_silent | H | The server no longer notices when a running program dies. | Restart the server program. |
| sweep_failing | H | The server cannot tell whether running programs are alive. | Check the database first, then restart the server program. |
| recovery_pass_failing, recovery_pass_silent, recovery_closed | H | Jobs that got stuck are no longer cleaned up. | Check the database first, then restart the server program. |
| recover_stuck | H | A lost job is stuck on its way back to the queue and keeps its CPU and memory. | Restart the server program. |
| clock_step | O | The PC's clock jumped: somebody set it, or the PC slept. | Check its date and time, and the deadlines if an evaluation runs. |
| clocks_apart | H | The database's clock and the server's do not agree. Deadlines may be wrong. | On a laptop restart Docker Desktop. Otherwise set the time sync. |
| server_stalled | O | The server stood still: the PC slept or was overloaded. | Keep the PC from sleeping. Running jobs start again by themselves. |
| disk_low | H | The disk with the server's files is almost full. | Free some space. |
| disk_silent | H | The disk with the server's files does not answer. | Check the disk, then restart the PC. |
| log_not_written | H | The server cannot write its log. | Free some space, and close programs that have server.log open. |
| database_unreachable | H | The database does not answer. | Start it. Jobs wait, and nothing is lost. |
| database_refuses_writes | H | The database cannot save anything: its disk is full, it only reads, or its files are damaged. | Free space on its disk (on a laptop Docker Desktop's) and restart it. If the files are damaged, stop the server program. |
| instance_lock_lost | H | Another server program uses the same database. | Stop one of the two now. |
| event_loop_stuck | H | No page got an answer. | If it holds, restart the server program. |
| hub_ticker_silent | H | Live pages are no longer checked. | Restart the server program when no evaluation runs. |
| requests_waiting | H | Pages are slow: every place for requests is taken. | Wait a minute, then look for an alert that names an address. |
| requests_failing | H | Pages got internal errors. | If the database alert is here too, start with that. Otherwise keep server.log. |
| connections_refused | H | There is no place left for new connections. | Look at the PC with the address below. |
| requests_refused | H | Too many requests came at once, and some were turned away. | Look at the PC with the address below. |
| check_failing | H | One of the server's own checks does not work. | Keep server.log and restart the server program. |
| watchdog_silent | H | The server's own checks have stopped. New problems may not show here. | Restart the server program. |
| submit_commit_unknown | O | A Run or a Submit may or may not have been accepted. | Look at the job list before it is sent again. |
| queue_resync | O | Jobs were missing from the queue and are back. | Nothing. If this comes often, keep server.log. |
| after_commit_failed | O | A step after a saved change failed. A page may show old data. | Load the page again. |
| server_restarted | O | The server program started again and found jobs that were cut off. | They start again by themselves, up to 2 times. If the line below names a broken rule, keep server.log. |
| restart_during_evaluation | O | The server program restarted while a lab session was open. | Ask whether students lost time. |
| sandbox_failing | O | 3 programs in a row could not start, so starting jobs is paused. | Start Docker or build the missing image, then restart the server program. |
| admission_pause_failed | O | Programs cannot start, and the pause failed too. | Start Docker, then check the database. |
| dispatch_failed | O | A job could not start and was cancelled. | It has to be sent again. |
| supervisor_failed | O | The server lost hold of a running job. | Look at the job's page in a minute. If it failed, it has to be sent again. |
| attempt_end_refused | O | Another part of the server had already ended this job. | Nothing. |
| attempt_left_for_recovery | O | A job's end could not be saved. | Check the database. The job is settled later, at the latest at the next start. |
| attempt_given_back | O | A job's end could not be saved. | Check the database. The job runs again by itself. |
| release_failed | O | A job has ended, but its CPU and memory are still booked. | Nothing: they are freed by themselves within about 4 minutes. |
| job_files_refused | O | The files of a job or of its problem are broken. | Check the problem's test files. |
| stop_not_confirmed | H | The server could not make sure that a job's program has stopped. | Check Docker. The server tries again every 30 s. |
| recover_failing | H | A lost job cannot be put back in the queue. | Check the database, then restart the server program. |
| allocation_leak | H | A job has ended, but its CPU and memory are still booked. | Nothing: the server frees them. After 5 minutes restart the server program. |
| job_stuck | H | A job got stuck. | Nothing: the server settles it. After 5 minutes restart the server program. |
| sandbox_not_removed | O | A container of an old job was left behind. | Nothing: it is removed at the next start. |
| workers_lost | O | Several running programs lost contact at once. | The PC may be overloaded. The jobs run again by themselves. |
| login_failures | O | Many wrong passwords came from one address. | Look at who sits there. |
| any other kind | O | Something went wrong in the server. | Keep server.log. |

## Owner's amendments (2026-12-26; they win over the text above)

The plan is approved: the eight points of "Check these first", the split into C-1c and C-1d among them, and the three
corrections to docs/plans/product-slices.md as proposed. The points below are added. The plan is saved here unchanged
apart from this section. Step 0 records them in docs/decisions.md, and D-359 names them.

1. **A Resume button.** Yes, in C-1c.
   - Its server side is a task of its own after task 4, tests first: one route for administrators beside PUT
     /api/admin/policy, with its rows in PRODUCT_SPEC section 17 and in the role matrix.
   - Before it resumes, it asks what the server's start asks (DockerRunner.check(), through one new method of E1Port;
     FakeRunner is always ready). While Docker or the image is missing it answers 409 with those words, and admission stays
     paused: each failed start cancels a student's job (D-06), and only the third pauses admission again (D-216). It asks
     outside E2's lock.
   - Resuming when nothing is paused changes nothing. The log line names who resumed.
   - The button belongs to task 5: shown only while admission is paused, beside the reason.
   - The words of admission_paused and sandbox_failing then say "press Resume" instead of "restart the server program".
   - Two more planted bugs: a resume that does not ask Docker, and a faculty member who may resume.
   - A note for X-2: its plan says which pauses its guard may end, since plan 10.8 would end any.
2. **Three alerts would be forgotten.** docs/plans/C-1.md section 5 moved them to later slices, and no note says so. Step 0
   writes the notes: the oldest class-1 wait over 20 s for E2-9; end now, and an extension over 30 min, for E2-8 and E4-8.
   Each comes with its words in WORDS.
3. **The teacher in the lab.** Alerts show on the administrators' console only, but in an exam the teacher is the one who is
   there. Nothing changes in C-1c. A note for C-5b: the live exam monitor shows the alerts that hold, with "tell the
   administrator" in place of what to do.
4. **InstanceLock** knows its own old connection by pid and backend_start together. PostgreSQL in Docker starts again at low
   pids after a restart, so a pid alone may belong to somebody else by then.
5. **Effort.** Steps 0 to 4 and the server side of the Resume button run at xhigh, in one chat, which then rewrites the
   handoff and stops. Steps 5 to 10 run at high, in a new chat that starts from docs/HANDOFF.md. The reviewers stay at high.
