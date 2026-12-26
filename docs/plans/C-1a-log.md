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

## Step 2, task 2: heads, bodies and requests (2026-12-25)

- app/edge.py: Edge (limits, places, counts, edge_summary), EdgeTransport, CappedHttp, a first CappedWebSockets that carries the place across an upgrade, the busy app, EdgeConfig; is_upload() in uploads.py, shared with EdgeMiddleware. tests/system/test_edge.py: tests 1 to 8, 10, 18, 20, 21, 22, 25 and seven of the build's own, seen failing first (no module).
- Found while probing the parser, and not in the plan: one trailer line, or one chunk extension, that never ends makes no callback at all while the parser keeps every byte of it. A body on its way that brings no body for more than HEAD_MAX bytes is cut (counted as trailers); a test each.
- Found while writing: the edge reads on after an early answer, so uvicorn's 400 to a broken body no longer ends the connection at once, and an app waiting for that body would hold its upload permit up to BODY_S longer. send_400_response() now gives the app its disconnect at once (a test).
- The write side of the wrapper (close(), the half close, the pause) came with this step, since test 25 needs it; task 3's tests are seen failing by planting its bugs.
- Every test's server also checks that asyncio logged nothing and that the registry is empty after the stop.
- Run: test_edge.py, test_uploads.py and test_api_errors.py 99 passed. ruff 0, pyright 0.

## Step 3, task 3: answers (2026-12-25)

- app/edge.py: InPieces (an answer in pieces of 64 KiB, over with the last byte of its Content-Length). Tests 9, 14, 19, 26, 27, 30 and 31; the six that need InPieces were seen failing first, the others belong to close() of step 2 and are seen failing with planted bugs 23 and 24.
- Test 9 found two faults:
  - An answered connection whose last bytes still wait for one step of the loop (every answer on Windows) counted as idle and could be taken with them. Now one waiting byte is a pause for the registry; the app is made to wait past WRITE_HIGH as before. This also gives answers of up to 16 KiB that nobody reads their PAUSED_S.
  - The approved order (paused ones only when nothing waits) lost 89 of 3,000 honest requests to a client holding unread answers at the cap. Asked; the owner chose one line for both (D-351): 0 of 4,500.
- An automatic security review of step 2's commit: 1 finding, high, confirmed with 5 tests, adopted, fixed. A WebSocket handshake that the websockets library cannot read (over 128 headers, a line over 8,192 bytes, a body) got no answer and no end from uvicorn, and its connection was already counted as a live socket: no deadline, never taken, without a login. Now the head's deadline and the turn stay until the app accepts, and a handshake the library has given up is ended at once.
- Run: test_edge.py 53 passed, test_connections.py 26 passed. ruff 0, pyright 0.

## Step 4, task 4: live sockets (2026-12-25)

- app/edge.py: CappedWebSockets gives the library slices of WS_SLICE and closes with 1008 past 100 frames in a second, 16 messages that wait, or 16 pieces of one; the queue is emptied but for the disconnect. EdgeTransport cuts a live socket past WS_BUFFER_MAX (buffer_cut), and at its close when its reader has already made the app wait (closing_cut).
- Tests 12, 13, 23, 24 and seven of the build's own; ten seen failing first, and the healthy close and the honest page hold the limits from the other side. Test 23 and the pieces of test 24 lift the limit on frames, so each limit is shown to hold by itself.
- "Paused" in the closing rule is read as past WRITE_HIGH, where the app is made to wait: on Windows a healthy socket's close code itself still waits for a step of the loop, and would be lost.
- Beyond the plan, each with a test:
  - Connections.closing(): a closed socket whose last bytes wait can be taken, and its bytes count in the budget. It held its place for up to PAUSED_S after the hub had freed its slot, so one login could have filled the cap by opening and closing sockets.
  - After a flood the edge reads on, as after an early answer, so that the code 1008 arrives while the page still sends.
  - A stop beside a socket that its page has just closed: uvicorn sends a second close frame, the library raises, and the rest of the stop is left out. Such a socket is now left to its close.
- Run: test_edge.py, test_connections.py and test_hub_uvicorn.py 93 passed. ruff 0, pyright 0.

## Step 5, task 5: the operating system (2026-12-25)

- app/edge.py: AcceptLoop on Windows (64 accepts waiting, each going on whatever happens to a connection), tune() and drop_unsent() with Linux's three options, PYTHON_ON_WINDOWS. app/common/logging.py: the asyncio logger in ROUTED at WARNING. app/main.py: check_python(), a step of the startup after logging (python_refused, D-347). requirements.txt: websockets and httptools pinned. docs/NEW_MACHINE.md names Python 3.13.
- Tests 16, 28, 29, 32, the callback's error in server.log, the refused Python (as a unit and on the real server), and three of the build's own; those of test_edge.py seen failing first with only the names in place. The two about the asyncio logger were written after its change to logging.py had been made, and are seen failing with a planted bug in step 7.
- Differences from the plan: `cut(reason, reset=True)` became a rule in end(): a connection with bytes that wait for its reader is reset, whoever ends it, so no caller can forget it. The failed accepts are counted, and asyncio's line for them dropped, in AcceptLoop itself.
- Found by a probe of 880 clients that reset at 11 different moments, with the loop free and held:
  - A client that left in the middle of an answer caused uvicorn's ERROR "ASGI callable returned without completing response", since step 3: InPieces stopped early. It now sends on, and the wrapper drops the rest.
  - That alone made asyncio log "socket.send() raised exception." for each piece written after the loss. The wrapper now also asks asyncio's transport whether it is closing.
  - A connection whose protocol could not be made stayed open, held by the accept that waited next. It is closed.
  - After the fixes: 0 lines from asyncio, 0 connections left, both stops under 0.2 s.
- Run: test_edge.py, test_log_routing.py, test_startup_checks.py and test_startup.py 137 passed, 1 skipped. ruff 0, pyright 0.

### The automatic security review of step 5's commit: 1 finding

| # | Finding | Verdict | Status |
| --- | --- | --- | --- |
| 1 | medium: asyncio's logger reaches server.log without a limit, and its _call_connection_lost may raise when it shuts down a connection its client has just reset: a client could turn the log over, login lines with it | Adapted. Not reproduced here: 880 resets at 11 moments, 80 more just before the server's own end, and 320 direct calls of shutdown() after a reset raised nothing. But Windows documents the error, and asyncio then leaves the socket open and still counted by its server, which holds up a stop. So the connection's shutdown never raises, and asyncio's lines are limited to one a minute for each fault, whatever causes them. The review's extra counter in EdgeStats: rejected, there is nothing left to count | fixed: _Accepted in edge.py and Faults in logging.py, a test each, seen failing first (the documented error simulated: the client's connection stayed open) |

## Step 6, task 6: the whole server (2026-12-25)

- app/main.py: NOFILE_NEEDED is 5,120, derived from the caps. app/edge.py: uvicorn_config() sets app.state.edge, so main() and the tests share the one way. The comments that said "until C-1a" are gone. tests/system/support.py: Served takes limits, and Peer and handshake() moved there from test_edge.py.
- tests/system/test_edge_storm.py: tests 15 (twice), 33, 34, 35 and one for edge_summary in server.log; seen failing first for app.state.edge. Test 17 is in test_edge.py.
- Test 15 at full size: 2,100 connections open in 1.6 s, 1,800 answers of 200 and 300 hellos 5.7 s later, 0 refused, 0 taken, 0 head timeouts. Beside an attacker on all 600 places: 360 of 360 answers, 60 of 60 hellos, 0 refused, 420 taken.
- Test 17: 72 KiB a silent connection, 75 KiB an idle one, 83 KiB a live socket (both ends' Python memory; the plan's bound is 100 KiB).
- Tests 34 and 35: a CSV export of over 1 MiB read slowly arrives byte for byte; two uploads broken off by closed tabs leave no permit, no place, no spool file, and the student's next Run is taken.
- test_server_options.py: 14 assert lines before, 15 after. The two protocol classes and the loop only; the loop's assertion is now one for each OS.

## Step 7: planted bugs (2026-12-25)

Each written into the file, only the tests that should catch it run, the file restored byte for byte.

- The 13 approved ones (docs/plans/C-1.md, section 4) and the plan's 14 to 27: 27 of 27 caught. 15 twice, in the registry (test_connections) and in InPieces (test 14).
- Seven of the build's own, for tests that had passed when first written: asyncio's logger not routed, frames not counted, waiting messages not counted, an answer without a body, a healthy socket cut at its close, any Python on Windows, frames counted for the whole connection. Six caught. The fourth (a 304 or a HEAD answer counted as under way until the app's last message) was not: test 31 only read the answer. A new test sends the next request with the head, and catches it.

## Step 8: review 1 (2026-12-25)

pr-review-toolkit:code-reviewer, Opus 5.6, effort high, read-only, on 3af0cde against 4868a57: 19 findings (1 critical, 2 important, 11 minor, 5 on tests), each checked against the code before any fix.

| # | Finding (confidence) | Verdict | Status |
| --- | --- | --- | --- |
| 1 | Critical: a live socket that the app has closed keeps a place that cannot be taken until the client answers or uvicorn's 10 s end. One client that only makes handshakes held all 3,000 places of its address after 2 s (95) | Adapted: from the app's close on it can be taken, and BODY_S is the edge's own deadline for it, not uvicorn's timer | fixed |
| 2 | Important: PAUSED_MAX counts the bytes still to be sent, while the app keeps the whole answer until its last piece is written (88) | Adopted: the whole answer counts until then, so that 256 MiB is what is really held | fixed |
| 3 | Important: a second answer waits uncounted behind an unread first one (87) | Adapted: the app is not started until the answer before has been read down to WRITE_HIGH, so nothing is built that must be counted. Counting the Content-Length would let a large download from a file, which holds nothing in memory, cut every other reader | fixed |
| 4 | Minor: on Linux end() from inside resume_writing() ends the connection twice, an ERROR line that a client can cause (80) | Adopted | fixed |
| 5 | Minor: on Windows _end_our_side()'s except can never fire, since _Accepted.shutdown() raises nothing (90) | Adopted, as a comment: the next read ends such a connection, or BODY_S, and its place can be taken | fixed |
| 6 | Minor: a broken frame before the app's accept raises AssertionError instead of ending the connection (75) | Adopted. Only in a packet of its own, before the hub accepts: uvicorn drops what comes in the handshake's | fixed |
| 7 | Minor: the stall is not carried across an upgrade (65) | Adopted, one line | fixed |
| 8 | Minor: after a plain close, bytes the kernel has taken are in no budget and hold no place (45) | Adapted: a note for C-4, which measures it on Linux. Reading on after every answer would cut an honest slow reader's last bytes at BODY_S | in the notes for C-4 at the close |
| 9 | Minor: a stop waits up to GRACEFUL_S for a reader stuck on the end of its answer (55) | Rejected: that is what GRACEFUL_S is for, and an honest slow reader gets its last bytes | closed |
| 10 | Minor: the idle deadline starts when the last piece is written, not when it has left (40) | Rejected: no data is lost, the browser opens another connection, and uvicorn's own idle timer would have to be replaced too | closed |
| 11 | Minor: a peer that has already reset may count under the address "" (40) | Adopted: the address the accept gave, which needs no call to the socket | fixed |
| 12 | Minor: the codes 1002, 1007 and 1009 can still be lost to a reset (45) | Rejected: the pages never send such frames, and treat every code but 4401 and 4409 alike | closed |
| 13 | Minor: WRITE_HIGH's comment is out of date (95) | Adopted | fixed |
| 14 | Minor: internals missing from the plan's question 5 (85) | Adopted: listed below, and a note for C-4, since test 32 checks Python on Windows only | listed below; the note at the close |
| 15 | Tests: no page that never answers the close (90) | Adopted, with finding 1 | fixed |
| 16 | Tests: the budget's tests look at the count, not at what is held (85) | Adopted, with findings 2 and 3 | fixed |
| 17 | Tests: Linux's options are tested on a fake transport (80) | Adopted, as a note for C-4 | in the notes for C-4 at the close |
| 18 | Tests: the last assertion of edge_summary's test is always true, and nothing checks the second line (90) | Adopted | fixed |
| 19 | Tests: the storm's attacker opens no live socket (80) | Adopted, with finding 1: on the real hub | fixed |
| 20 | My own, seen in the new tests' output: the websockets library writes an INFO line for each handshake ("connection open", "connection rejected"), and uvicorn an ERROR with its traceback for each text that is no UTF-8, both without a limit. A client without a login could turn server.log over, login lines with it | Fixed in app/common/logging.py: the first are dropped, as uvicorn's own handshake lines are; the second is written once in 60 s | fixed |

Seen while the review ran, before its fixes:
- The whole-server tests not yet run on the edge (hub on uvicorn, burst, demo burst, lab exam, pool, restart, smoke, swaps, worker lost): 52 passed in 177 s. ruff 0, pyright 0.
- 2,100 connections with one request each, the same script for both, the server in its own process: before the slice 1.00 to 1.34 s, with the edge 1.08 to 1.33 s, every answer 200.
- A round in which the edge closed up to 785 connections unanswered was the script's fault: its earlier rounds had used up the laptop's 16,384 client ports, the client looked for one for 14 s, and the edge closed what had been silent for HEAD_S (its count is the same number). The server without the edge refuses connections in the same state.

The fixes, each with its test seen failing first (12 new tests; those of finding 18 aside, whose two planted bugs were caught):
- app/edge.py: over() (1), the whole answer counted (2), read_up() before the app starts (3), end() in the loop's next step (4), handle_parser_exception() (6), the stall handed over (7), the address from the accept (11). app/common/logging.py: finding 20, with an end-to-end test of 15 kinds of requests and frames sent 12 times each: no line of server.log comes twice.
- Two faults of my first version, found by the tests: read_up() returned before uvicorn knew that the connection was lost, an ERROR line; and a count of the bytes waiting at the app's close, which no planted bug could show to matter, was taken out again (at most 16 KiB, which PAUSED_S bounds and close() counts).
- A hang in one new test was its app's fault: it sent without end and without ever waiting, which starves stock uvicorn's loop as well once the peer has gone (1.5 s in both, the probe's own bound). The hub waits for each event.
- test_an_honest_page_is_never_cut had a race: 30 messages at once can be read in one go, and more than 16 are a flood. It now sends ten at a time; the bug it guards against is still caught.
- The edge's tests on asyncio's selector loop, the kind Linux runs, by a throwaway plugin on this laptop: 89 of 92 passed, and the other three test AcceptLoop itself, which is Windows' alone. Linux's socket options and its kernel remain for C-4.

Internals that the edge relies on, beside the plan's question 5 (finding 14). Test 32 holds the versions; Python itself is checked on Windows only:
- uvicorn, HTTP: cycle.disconnected, cycle.message_event, cycle.response_started, cycle.response_complete, flow.drain(), timeout_keep_alive_handler(), _unset_keepalive_if_required(), and pause_writing() and resume_writing() as the switches of the app's wait.
- uvicorn, WebSocket: handshake_initiated, handshake_complete, close_sent, handle_parser_exception(), and that it does not close the transport at the app's close.
- websockets: conn.handshake_exc, conn.parser_exc, and that fail() leaves the parser discarding.
- asyncio: set_write_buffer_limits(high=0) means "resume when empty", get_write_buffer_size() counts the write in flight, TransportSocket has shutdown() and setsockopt(), and the coroutine of a Proactor accept is named accept_coro.

Run: test_edge, test_edge_storm, test_connections, test_log_routing, test_hub_uvicorn and test_server_options 136 passed in 84 s; test_edge.py once more after the last two changes. ruff 0, pyright 0.

## Step 9: review 2 (2026-12-25)

backend-design:security-reviewer, Opus 5.6, effort high, read-only and without a shell, on 70fdcd8: 14 findings, all from reading. Those that can be run were tried on the real server (throwaway database) before the verdict.

| # | Finding (severity, confidence) | Verdict | Status |
| --- | --- | --- | --- |
| 1 | High (75): a Content-Length of more than 4,300 zeros raises in EdgeMiddleware: a 500 and two tracebacks for each request, without a login or a limit | Confirmed: 3.7 KB of log a request, more with a longer path. Older than the slice. Adopted: the number is read without its zeros, and a fault that repeats is written once a minute with its count, api_failed and uvicorn's own line | fixed |
| 2 | Medium (55): a raw byte 0xFF in a query raises in the static mount and again in the error handler | Rejected: not reachable, the parser answers 400 to such a byte in the path and in the query (four requests tried). The test for finding 1 sends it too | closed |
| 3 | Medium (80): a body sent behind an unread answer waits in no budget, 64 KiB and one read for each connection | Adopted: reading stops while the app waits, and what has come counts | fixed |
| 4 | Medium if real (20 to 25): an accept that fails at once because the client has reset it puts its task to sleep for 1 s; 64 of them stop all accepts | Never seen here (880 resets), but Windows documents the error. Adopted: only another error waits | fixed |
| 5 | Low (75): after an Upgrade that the server does not know, the request's body is parsed as new requests | Adopted: that answer is the connection's last, and what follows is dropped | fixed |
| 6 | Low (65): after an early answer to Expect: 100-continue the next request is taken for the body | Rejected: a client that has declared a Content-Length must send the body or close (RFC 9112, 6.3); curl and Go close. BODY_S ends the others | closed |
| 7 | Low to medium (70), against the owner's D-346 and D-351: who is cut goes by age, so a client that replaces its connections or its unread answers fast enough has honest slow readers cut | The owner's decision stands; nothing changed. Told to the owner at the close and noted for C-1c, whose limit by login (D-349) narrows the first case | closed |
| 8 | Low (70): requests without a valid token hold places that cannot be taken while they wait for a thread, and D-349 counts by login | In the note for C-1c: its limit must count those by address | in the notes at the close |
| 9 | Low (80): a student with a login can write INFO lines without a limit (hub_socket_replaced above all) | Older than the slice, 200 bytes a line that name the user, hours to turn the log over: a note for C-1c | in the notes at the close |
| 10 | Low (70): text that is no UTF-8 before the accept raises out of data_received() | Adopted, in one rule for all of it: a client that sends anything before its handshake is answered is cut. No browser does (RFC 6455, 4.1), and two special cases go | fixed |
| 11 | Info (40): an exception while a connection is set up would leave it open | Rejected: no input causes it, and asyncio's line would show it | closed |
| 12 | Info (85), against the owner's 64 refusals: past them an honest client gets a reset in place of its 503 | Rejected: the pages try again after both | closed |
| 13 | Info (85): a flood after the app's close gives a socket a second BODY_S | Rejected: 20 s at the most, and it can be taken all the while | closed |
| 14 | Info (80): tiny segments are counted nowhere | Rejected: the plan lists one PC's flood under "Not bounded" | closed |

The fixes, each with its test seen failing first (6 new tests, and one of review 1's widened to four kinds of early bytes):
- app/e4_monitoring/uploads.py: length_of(), used by EdgeMiddleware and read_upload(). app/common/logging.py: a line with a traceback, of uvicorn, asyncio or api_failed, once a minute for each fault with held_back; other errors, a job's failures and the alerts pass as before. The set of three texts that review 1's finding 20 had added is gone: a fault covers them.
- app/edge.py: read_up() stops reading and counts what has come of the body (3), an accept that fails for a reset does not wait (4), an unknown Upgrade gets the connection's last answer (5), anything sent before the handshake is answered cuts the connection (10; two special cases removed).
- tests/system/test_edge_storm.py sends 163 hostile requests to the real routes, error handlers and pages, signed in and not: no answer of 5xx, no ERROR line. Before the fixes the only faults among them were the nine with the zeros.
- Two mistakes in my tests: a client that ends its side at once gets no answer (uvicorn's rule, and the edge's), and on Windows the body behind an unread answer is two reads, not one, both counted.

Run: test_edge, test_edge_storm, test_connections, test_log_routing, test_api_errors, test_uploads and test_hub_uvicorn: 214 passed and 2 failed for those two mistakes, which then passed. ruff 0, pyright 0.

### Checked again at the start of step 10 (2026-12-26)

Each fix of the five findings marked fixed (1, 3, 4, 5, 10) was taken out in turn, finding 1 in its four parts, and only its test run. Seven of eight were caught. The eighth was not: with int() back in read_upload(), whose 5,000 zeros are a 500, no test failed, because the storm test sent that request after 15 signed-in POSTs and the student's rate answered 429 before the body was read. The fix itself was right.
- tests/e4/test_uploads.py: a valid upload whose Content-Length has 5,000 zeros before it is taken (201), 5,000 nines are a 413. tests/system/test_edge_storm.py sends that request first. Both seen failing with int() back, and passing with the fix.
- The notes promised for the close: review 1's findings 8, 14 and 17 (C-4); review 2's 7, 8 and 9 (C-1c), 7 also told to the owner; the plan's for C-4 (the same tests on Linux) and C-2 (an upload whose rest takes longer than 10 s after a refusal); the owner's amendments 2 (X-5), 3 (C-1c) and 4 (I-1, N-1, N-2).

## Step 10: the closing checks (2026-12-26)

On 242dd60, app/ as it is to be merged:
- The full suite: 1 failed, 2,608 passed, 14 skipped in 1,181 s. The Docker system tests: 7 passed in 105 s. ruff 0, pyright 0 (the hooks too), Node 207 of 207.
- The browser check, both modes, every line ok: login, a Run, live updates, the export of 9,106 jobs, an empty console; at a full server of 8 the refusals' texts, and the Run that goes in 1.7 s after a place is free. db/invariants.sql on its database: 0 rows.
- A clean checkout: reset_db.ps1 on a throwaway database, the server, smoke.py: every step ok, 0 rows.
- 2,100 connections with one request each: 1.08 and 1.34 s with the edge, 0.99 and 1.11 s without it. Memory: 73 KiB a silent connection, 76 an idle one, 83 a live socket.

The failure: test_a_client_that_holds_unread_answers_keeps_no_one_out, a student's connection ended before its answer.
- Not a fault of the edge, but of the test's scale. A connection whose request has not arrived can be taken once everything older in the line has gone. At the test's cap of 40 the attacker got that far in 7 to 18 ms, 7 to 16 newcomers, since its own connections go to the back each time their answer moves on (6 of 6,705 requests beside 8 busy processes, each recorded on both sides; no request that the app had begun was among them). The student's thread shares its process with the server and the attacker, and on a busy machine its request then came 13 to 21 ms after the server had its connection.
- The distance grows with the cap: a connection that stays silent is pushed out after 32 to 209 ms at 40, 176 to 434 ms at 150, 372 to 794 ms at 300, 1.0 to 1.4 s at 600. At the shipped 3,000 that makes seconds (not measured), where a request takes milliseconds.
- The test's cap is now 300, with answers of 512 KiB so that the budget of unread answers is not reached; its assertions are the same three. With the student held up before each request the old scale fails 4 of 4 at 15 ms and 3 of 3 at 25 ms, with this very message, and the new one passes 2 of 2 at each. Planted again: the order before D-351, and paused connections never taken, each caught 3 of 3.
- The other tests with an attacker at work: test 7's cap of 150 needs all 149 newcomers and 130 ms or more; the storm's caps are 600, or have no attacker beside the student.

On 902374a, which differs from 242dd60 in that test and this log only: the full suite, 2,609 passed, 14 skipped in 1,202 s (before the slice 2,464 and 14).

The records: docs/SUMMARY.md; docs/NOTES.md (C-1a's group left, all the notes promised above are in); docs/PRODUCT_SPEC.md section 21, four rows; D-352 to D-355, proposals, for what the build changed.
