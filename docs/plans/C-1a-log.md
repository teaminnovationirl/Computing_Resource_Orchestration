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
