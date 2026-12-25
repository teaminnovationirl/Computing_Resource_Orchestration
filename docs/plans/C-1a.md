# Slice C-1a: the edge, bounds on every connection

Branch slice/C-1a (from main 4868a57). Rigor: full. Model Opus 5.6, effort max to plan and xhigh to build, in one
session, task by task (superpowers:executing-plans), tests first (superpowers:test-driven-development). The two reviews
are the only subagents, one after the other. Saved to docs/plans/C-1a.md at step 0.

**Spec:** docs/plans/C-1.md section 4, approved on 2026-12-05 (D-254, D-255), with D-259. It stands except for the table
"What changed" below. Read both.

## Context

Since C-1b the server has run on uvicorn's own protocol classes. Nothing bounds slow or silent connections, answers that
nobody reads, or a flood in one read (D-253's known gaps). C-1a closes these gaps. Since its design was approved, C-3
added an export of up to 10 MB, and you asked for the design to be checked against today's code.

**The load it is built for:** 300 students behind one address, at most 2,700 connections of theirs at an exam start, on
one event loop. The loop's time is the scarce thing, so each rule costs a fixed amount per connection or per piece sent.

**Goal:** nobody on the LAN can stop the server, fill its memory or shut other students out by the way they use
connections, and a full lab behind one address is never refused.

**How:** uvicorn keeps parsing and serving. A wrapper around each connection's transport carries its place in a registry,
its deadlines and its write checks, from the open to the end, an upgrade included. Two thin subclasses of uvicorn's
protocol classes tell it where a request stands. Every answer leaves in pieces of 64 KiB.

**Global constraints:** CLAUDE.md's invariants and coding rules; no new table, endpoint or library; no dashes in any
text; every number below that is not marked approved is a proposal; `orch` and ./data stay untouched.

### What I checked on 2026-12-25

On this laptop (Windows 11 Home, Python 3.13.5, uvicorn 0.54.0), on loopback, with nothing saved.

| # | Check | Result |
| --- | --- | --- |
| 1 | 10 clients connect and reset while the event loop is busy for 0.2 s | asyncio closes the listening socket; every later connection is refused until a restart. A known Python bug ([issue 93821](https://github.com/python/cpython/issues/93821)), still in 3.13.5 |
| 2 | How connections are accepted on Windows | 200 can wait, whatever backlog is asked. Today's loop takes one a turn: 180 waiting take 2.0 s when a turn lasts 10 ms, and 0.1 s with 64 accepts outstanding |
| 3 | 10 MiB written at once to a client that never reads | Windows takes it whole, so it never counts as paused. In 64 KiB pieces it pauses after 384 KiB |
| 4 | What one 256 KiB read queues today | 14,563 requests (29 MiB), or 43,690 WebSocket messages, or 43,690 pieces of one unfinished message |
| 5 | 4 MiB of trailers after a chunked body, without a login | 838,849 header pairs kept (79 MiB), never paused, no limit |
| 6 | Does a 503 reach a client that is still sending? | Written at the open: lost 47 times of 72. After the head, then closed: 14 of 72. Reading on after the answer: 0 of 202 |
| 7 | An honest client asks again as soon as a 64 KiB file has arrived | 93 of 300 requests look pipelined, because Starlette ends such a file with one more empty message |
| 8 | Memory a connection | 70 KiB silent, 82 KiB for a live socket; 64 KiB of each is Windows' own read buffer |
| 9 | Throwaway sketches of the new parts on uvicorn 0.54 | After 200 resets, 50 of 50 requests are answered. 9,000 requests in one go: 1 served. One read of WebSocket frames: 16 queued. Trailers: 0 kept. The file of check 7: 300 of 300. 2,100 connections with one request each take 1.85 s, as today. A connection still being drained held the server's stop for 9.9 s, so a stop must cut those |

Not tried yet: the registry, the memory budget and the Linux options.

## Check these first: where the plan goes beyond the approved design

Approving the plan approves these.

1. **One client can stop today's server on Windows, without a login** (check 1). The fix is part of this slice: our own
   accept loop, a subclass of Python's Windows event loop.
2. **The caps go up:** 3,000 connections an address (approved: 1,500) and 4,000 in all (approved: 3,000).
3. **A pipelined request gets no 400.** D-259 said 400 and close. Instead the first request's answer comes whole and the
   connection then closes.
4. **When unread answers fill their budget, the connection paused longest is cut,** not the one whose write passes it.
5. **A refusal now reaches the page.** The server reads the request's head before it answers 503, and after an early
   refusal it reads on for up to 10 s. This resolves C-2's open note for every upload whose rest arrives in that time.
6. **TCP_USER_TIMEOUT is 75 s, not 30 s** (Linux only).
7. **Small additions:** trailers refused; pieces of one WebSocket message and frames a second bounded; asyncio's own
   errors written to server.log; `websockets` and `httptools` pinned beside uvicorn in requirements.txt.

## What changed from C-1.md section 4, and why

| | Approved | Now | Why |
| --- | --- | --- | --- |
| a | 1,500 an address, 3,000 in all | 3,000 and 4,000 | 1,500 counted 4 connections a student. A browser opens up to 6 and the hub allows 3 live sockets: 300 x 9 = 2,700, which can all be in use at once and then cannot be taken. 1,000 places stay for other addresses |
| b | 503 written as the connection opens | The head is read first, by at most 64 such connections at once; past that the oldest of them is cut | Check 6 |
| c | An early refusal closes at once | The answer, a half close, then what still arrives is read and dropped for up to BODY_S; a server stop cuts such connections | Checks 6 and 9 |
| d | Answers leave as the app writes them | In pieces of 64 KiB | Check 3, question 1 |
| e | PAUSED_MAX counts transport buffers; the write that passes it is cut | It counts an HTTP answer's bytes until they are written, those still in the app included; the longest paused is cut | In pieces, an answer waits in the app, where nothing would count it. One student with 66 unread results of 3.9 MiB would get every honest reader's next write cut. Live sockets keep their own cap |
| f | D-259: 400 and close | The first answer whole, with Connection: close; the second request is never parsed | uvicorn writes its 400 at once, so the client reads it as the answer to its first request |
| g | D-259: 16 queued messages | Also 16 pieces of an unfinished message and 100 frames a second, parsed in slices of 4 KiB | Check 4. Pings, pongs and empty pieces never reach the hub, so its limit of 10 messages a second does not see them |
| h | Trailers not mentioned | Refused | Check 5 |
| i | uvicorn's 5 s timer for idle connections | Also the edge's own, after every answer | uvicorn's is armed once and any byte turns it off: a body that ends after its answer would leave a connection with no deadline |
| j | 130 s for an upload's body | The same until it is answered, then BODY_S | A refused upload would hold its place for 130 s |
| k | asyncio's accept loop | Our own on Windows | Checks 1 and 2 |
| l | TCP_USER_TIMEOUT 30 s | 75 s | On Linux it also ends a peer whose receive window is full ([kernel patch](https://lore.kernel.org/lkml/20210114000632.GB3738@localhost.localdomain/T/)), so it would cut an honest paused reader before PAUSED_S |
| m | Linux's send buffer not mentioned | SO_SNDBUF 64 KiB, Windows' default; SO_LINGER 0 when a reader is cut | Linux lets it grow to 4 MiB a connection, outside every budget here |
| n | app/edge.py alone | Plus app/connections.py, the registry without sockets | Its rules can then be tested over thousands of random steps |

**Everything else stands:** HEAD_S, HEAD_MAX, BODY_S, WRITE_HIGH, PAUSED_S, WS_BUFFER_MAX, the order in which connections
are taken, what is never taken, the closing rule, EdgeStats, edge_summary, the 17 tests and the 13 planted bugs.

## Your questions, answered

### 1. The CSV export

In pieces, as you suggest, but at the edge instead of in the export's route. `InPieces` wraps the app in uvicorn_config()
and sends any body over 64 KiB in pieces, each once the one before has left. No route changes, and a Run's result (up to
3.9 MiB) and every later route are covered too.

- An honest reader at 1 Mbit/s takes a piece in about 0.5 s, and its pause starts again at each one. It is cut only if it
  takes less than 64 KiB in 60 s, about 9 kbit/s.
- Someone who never reads is cut 60 s after the first piece that stays.
- D-326 and D-339 stay: one export is built at a time, and its place is free while it is sent. PAUSED_MAX now bounds the
  files that wait in memory (change e).

### 2. Many requests in one read

- **HTTP:** a request that begins while another is in flight stops the parser at its first byte. One read of any size
  begins at most two requests and queues none.
- "In flight" ends with the answer's last byte (its Content-Length), not with the app's last message. Without this rule
  an honest browser would be cut off (check 7).
- **WebSocket:** at most 16 messages wait, or 16 pieces of an unfinished one, and at most 100 frames come in a second. Past
  any of them the socket closes with 1008 and its queue is cleared. A page sends at most 10 messages a second (the hub's
  limit) and a pong every 20 s.
- **Tests** give 256 KiB straight to data_received(), since one read is 64 KiB on Windows and 256 KiB on Linux. They count
  requests begun, requests queued, messages queued and frames parsed.

### 3. A lab of 300 students behind one address

- **The numbers:** 6 ordinary connections and up to 3 live sockets a student make 2,700, under the 3,000 of one address.
  Below the caps nothing is refused and nothing is taken.
- **Beside a hostile client at the same address:** each newcomer gets the place of the oldest connection that can be
  taken: a silent, trickled or unread one of the attacker's, or a student's idle one, which the browser replaces unseen.
  To push out a request that is still arriving, the attacker would first have to go through every older one, within the
  few milliseconds a request takes.
- **The one exception** is a client that keeps 3,000 valid requests being handled at the same time ("Not bounded" below).
- **On Windows** the lab must also get in. With one accept a turn, 200 waiting connections fill the queue, and Windows
  refuses the next ones. The new loop takes up to 64 a turn.
- **The proof** (tests/system/test_edge_storm.py, real app, real uvicorn, the shipped numbers): 300 signed-in students open
  6 connections and 1 live socket each. All 2,100 are open before the first request leaves. Every request gets its 200,
  every socket its hello, and the edge counts 0 refused and 0 taken.
- **The same beside an attacker,** at a fifth of the size to spare the laptop: 60 students, caps of 600 and 800, and a
  client that first fills all 600 places. Every student request is answered and none is refused.
- **What stays, and is not the edge's:** the hub lets 20 sockets sign in at once an address, and the app reads 16 uploads
  at once. The pages already retry both by themselves.

### 4. What a student sees when the caps are reached

| The student has | What the edge does | What the page shows |
| --- | --- | --- |
| A Run or Submit being uploaded, or being answered | Never taken | Nothing changes |
| A live connection | Never taken | Nothing changes |
| An idle connection | Taken first, oldest first | Nothing: the browser opens another one |
| A new request while anything can be taken | Served | Nothing changes |
| A new Run when nothing can be taken | 503 with Retry-After 1, then its upload read and dropped for up to 10 s | "the server is busy: try again. Trying again in N s.", up to 3 times by itself; then the reason stays and the button is free again |
| A page's data then | The same 503 | "the server is busy: try again" |
| A page's own file then | The same 503 | The refusal's text, or an empty page if a script was refused: reload |
| A new live connection then | The handshake is refused | "Live updates lost. Trying again in N s."; it reconnects and reloads its data by itself |
| A download that takes less than 64 KiB in 60 s | Cut | "The server did not answer. Press Export CSV again."; no part of a file is saved |

Submit has no page yet (C-2, C-5a). It uses the same POST /api/jobs, so the same rules hold, and its page will retry a 503
by itself (D-209). An upload whose rest takes longer than 10 s after a refusal still shows "The server did not answer":
a note for C-2, whose python_ml uploads can be 1 GiB.

### 5. What breaks if uvicorn is upgraded

`test_the_versions_the_edge_was_checked_with` fails first (uvicorn 0.54.0, websockets 17.4, httptools 0.9.0; on Windows also
Python 3.13). Its message names this table and the test files to run before the number may change.

| The edge relies on | If it changes | Tests that fail |
| --- | --- | --- |
| The HTTP class's callbacks (on_message_begin, on_header, on_headers_complete, on_message_complete, on_response_complete) | Deadlines and turns stop moving | 1, 2, 3, 6, 18 |
| cycle.response_complete, cycle.keep_alive, send_400_response() | A pipelined request is served, or spoils the first answer | 18, 19 |
| self.app, read for each request | Refused connections reach the real app | 25 |
| An upgrade that hands on self.transport and calls set_protocol() | A place is lost or counted twice | 10 |
| The WebSocket class's queue, frames, conn.events, handle_cont() and send_receive_event_to_app() | The queue grows without bound again | 23, 24 |
| Every write going through self.transport | Pongs escape the check | 12 |
| Config.get_loop_factory(); on Windows asyncio's _start_serving, _accept_futures, _proactor.accept, _make_socket_transport | The server does not start, or a reset stops it again | 28, 29 |

### 6. Windows and Linux

| | Windows | Linux | What the edge does |
| --- | --- | --- | --- |
| A failed accept | Ends the server for good | The loop goes on | Its own accept loop on Windows |
| Connections waiting | 200 (measured) | 2,048 (uvicorn's backlog) | 64 a turn on Windows; asyncio takes up to 2,048 a turn on Linux |
| One read | 64 KiB | 256 KiB | Slices of 16 KiB (HTTP) and 4 KiB (WebSocket) on both |
| A large write | Taken whole by Windows | Taken as far as the buffer goes | Pieces of 64 KiB on both |
| Bytes that count as waiting | The whole write in flight | Only what the kernel has not taken | A closing connection gets PAUSED_S, never an instant cut (D-253) |
| A peer that vanished | Windows gives up by itself | About 15 minutes | TCP_USER_TIMEOUT 75 s on Linux |
| Unread bytes in the kernel | 64 KiB by default | Up to 4 MiB | SO_SNDBUF 64 KiB and SO_LINGER 0 on Linux |
| Memory a connection | 70 to 82 KiB | A few KiB, to be measured | Counted in the budget below |
| Open files | No limit that matters | 5,120 needed | Raised at the start, a WARNING below it |

The tests are written for both and run on Windows now. The Linux rows come from the documentation and asyncio's source;
C-4 runs the same files on Linux (a note for C-4).

## C-1a's notes, and where each is handled

| Note in docs/NOTES.md | Here |
| --- | --- |
| The split (D-253) and its known gaps | All closed here; the watchdog and the alert backlog stay C-1c's |
| Slow connections, a cap sized for a lab, the storm through the real uvicorn (D-236) | Task 2; question 3; task 6. No proxy stands in front, so no Origin test through one |
| The hub's wiring and uvicorn's options (D-237) | Built in C-1b, unchanged |
| Stuck sockets, the ping flood, "aborts, not closes", TCP_USER_TIMEOUT, uvicorn pinned (D-240, D-241) | Tasks 4 and 5; question 5 |
| The admission rules, NOFILE_NEEDED (D-254, D-255) | Task 1; task 6 |
| One read's requests and messages (D-259) | Question 2; tasks 2 and 4 |
| The 10 MB export (C-3) | Question 1; task 3 |
| C-2's note: a refusal sent during a large upload reaches the browser as a reset | Resolved for rests of up to 10 s: task 3 |

## Design

**Where a connection stands.** Every HTTP connection has a read deadline unless the app is working on its whole request,
and a write deadline whenever its bytes wait.

| The connection is | Read deadline | Can it be taken at a cap? |
| --- | --- | --- |
| Silent, or sending a head | HEAD_S from the open or from the request's first byte | Yes, oldest first |
| Idle after an answer | KEEPALIVE_S | Yes, and it goes to the back |
| Sending a JSON body | BODY_S | Yes, it keeps its turn |
| Sending an upload | 130 s | No |
| Being answered, its request whole | None: the app's own limits | No |
| Answered while its body still arrives | BODY_S, read and dropped | Yes |
| Paused, or closing with bytes unsent | PAUSED_S from the last piece | Only when nothing above can be, longest first |
| A live socket | The hub's own | No |
| Being refused | HEAD_S | The oldest, once 64 wait |

**Numbers**

| Number | Value | |
| --- | --- | --- |
| CONNECTIONS_AN_ADDRESS, CONNECTIONS_MAX | 3,000 and 4,000 | changed |
| REFUSALS_MAX | 64 | new |
| HEAD_S, HEAD_MAX, BODY_S | 10 s, 16 KiB, 10 s | approved |
| An upload's body | UPLOAD_S + HEAD_S = 130 s | approved |
| WRITE_HIGH, PAUSED_S, PAUSED_MAX | 16 KiB, 60 s, 256 MiB | approved |
| PIECE | 64 KiB | new |
| WS_BUFFER_MAX | 256 KiB | approved |
| WS_WAITING_MAX, WS_FRAMES_PER_S, WS_SLICE | 16, 100, 4 KiB | the first from D-259, the others new |
| ACCEPTS (Windows) | 64 | new |
| TCP_USER_TIMEOUT, SO_SNDBUF (Linux) | 75 s, 64 KiB | changed, new |
| NOFILE_NEEDED | 5,120: 4,000 + 64 + 1,056 for the pools, files, pipes and workers | derived |

**What it trusts:** only the TCP peer's address (auth.address_key(), as the login and the hub). It adds no endpoint, and its
503 is a fixed text with the usual security headers.

**What a stranger sees at 3 am:** `edge_summary`, a WARNING at most once a minute while anything was taken, refused or cut:
the counts since the last one, connections open, bytes held, and the address with the most connections. A browser's spare
connection that never sends a byte is counted but causes no line.

**Threads:** everything runs on the event loop's thread, so there is no lock. Timers are the loop's call_later: real time, as
D-195 reads bounds on real waits.

## Hostile input budget (D-156)

| Input | Cap | Worst case at the cap | Bound | The test counts |
| --- | --- | --- | --- | --- |
| Connections | 3,000 an address, 4,000 in all, 64 being refused | 325 MiB on Windows (4,064 x 82 KiB) | admission in O(1) | places taken; all structures empty at the end |
| Connections reset before they are accepted | none | one counter, one log line a minute | the accept loop goes on | requests answered after 50 resets |
| A head | 16 KiB, 10 s | one parse of 16 KiB | cut before more is parsed | bytes given to the parser |
| Requests in one read | 1 behind the one in flight | its first byte | the parser stops | begun: 2; queued: 0 |
| A body | the app's caps; 10 s, an upload 130 s; no trailers | 256 KiB of one-byte chunks: 14 ms of the loop | the deadline; reading pauses past 64 KiB | header pairs kept from a trailer: 0 |
| WebSocket frames in one read | 16 messages or pieces, 100 frames a second, 8 KiB each | one slice past the limit: 682 frames, under 5 ms; 128 KiB queued a socket, 125 MiB over the hub's 1,000 | slices of 4 KiB | messages queued, frames parsed |
| Pongs nobody reads | 256 KiB a socket | 250 MiB over 1,000 sockets, which takes 334 accounts | every write checked | the buffer's peak |
| Answers nobody reads | 256 MiB over all, 60 s without a piece taken | 256 MiB and one answer | the longest paused is cut | bytes held |
| Bytes sent after a refusal | 10 s | the link's full speed, read and dropped | the deadline; can be taken meanwhile | bytes kept: 0 |

**Not bounded, and said so:** one PC that sends valid requests as fast as it can still keeps the event loop and the app's 40
request threads busy. Behind the lab's own address it can also hold all 3,000 places with requests being handled; others
there then get 503s, which the pages retry or show. edge_summary names the address, the staff alert is C-1c's, and the cure
is on the network. A limit on requests at once for each login would narrow it: I would log that as a proposal for later.

## Cost (D-157)

- **Per job:** nothing, queued or running.
- **Per connection:** one wrapper, one registry entry with at most four places in ordered dicts, at most two timers. No
  thread, no process, no database write. Everything is gone when the connection ends.
- **Per server on Windows:** 64 outstanding accepts, a socket and a small task each.

## Files

- **Create:** app/connections.py (Limits, EdgeStats, Place, Connections); tests/common/test_connections.py;
  tests/system/test_edge.py (a small ASGI app, real uvicorn, short limits, no database); tests/system/test_edge_storm.py
  (the real app); docs/plans/C-1a-log.md.
- **Modify:** app/edge.py (the protocols, the wrapper, InPieces, the loop, uvicorn_config); app/main.py (NOFILE_NEEDED,
  app.state.edge); app/e4_monitoring/uploads.py and api.py (`is_upload`, shared with EdgeMiddleware); app/common/logging.py
  (asyncio's logger); requirements.txt; tests/system/support.py (`Served(..., limits=)`); tests/system/test_server_options.py
  and tests/common/test_log_routing.py.
- **Reuse:** auth.address_key(), api.SECURITY_HEADERS, NO_STORE and UPLOADS_BUSY; Served, wait_for and settled_invariants
  (tests/system/support.py); make_accounts and session_for (tests/e4/support.py); backoff (tests/e4/test_hub_storm.py).

## Tasks (each test first, seen failing, then the code)

Tests 1 to 17 are C-1.md section 4's. A second address in a test is 127.0.0.2 (checked: it works on Windows).

**1. The registry.** app/connections.py; tests/common/test_connections.py.

- Makes:
  - The numbers above as module constants, and `Limits`, a frozen dataclass with one field for each, which tests shorten.
  - `EdgeStats`, integers only: open, open_max, admitted, taken, refused, head_timeouts, silent, body_timeouts,
    heads_too_large, pipelined, trailers, paused_cut, closing_cut, buffer_cut, ws_floods, drained, accept_failures, held,
    held_max.
  - `Place(key: str, cut: Callable[[str], None])` with `refused: bool` and `held: int`; the registry takes a connection by
    calling `place.cut(reason)`.
  - `Connections(limits)` with `stats`, `admit(place)`, `arriving(place)`, `working(place)`, `upgraded(place)`,
    `paused(place, buffered)`, `resumed(place)`, `holds(place, rest)`, `freed(place)`; all return None. admit() sets
    `refused`; a second arriving() keeps the place's turn; freed() twice changes nothing.
  - OrderedDict for the four orders: a plain dict scans the gaps that its deleted first entries leave.
- Tests: the rules of 7, 8 and 9 without sockets; test 11 as 10,000 random steps against a plain recount, everything empty at
  the end; the 65th refusal cuts the oldest one; a trickled body does not renew its turn; held bytes stay under PAUSED_MAX
  plus one answer, the longest paused is cut first and never the one that is adding.

**2. Heads, bodies and requests.** app/edge.py; uploads.py, api.py; tests/system/test_edge.py.

- Makes:
  - `is_upload(scope: Scope) -> bool` in uploads.py. In api.py, QUERY_MAX's comment no longer says "a proposal" (D-344).
  - `Edge` (limits, places, stats, the summary) and `EdgeConfig(uvicorn.Config)` with `edge: Edge`.
  - `uvicorn_config(app, *, host, port, limits=Limits()) -> EdgeConfig`.
  - `EdgeTransport(asyncio.Transport)`: passes everything on; `due(seconds | None, reason)`, `cut(reason, reset=False)`,
    `gone()`, and the flags `unread` (the peer may still be sending) and `deaf` (what arrives is dropped).
  - `CappedHttp(HttpToolsProtocol)`; the busy app, which answers 503 or refuses a handshake, set as `self.app` of a refused
    connection.
- Tests: 1 to 8, with an answered upload's body cut at BODY_S added to 6, and:
  - **18** 256 KiB of pipelined requests: 2 begun, 0 queued, 1 reached the app; its answer comes whole, then the end.
  - **20** 4 MiB of trailers: 0 header pairs kept, and the connection is cut.
  - **21** a body that ends after its answer: the connection closes within KEEPALIVE_S.
  - **22** a spare connection that never sends a byte is closed at HEAD_S and logs no WARNING.
  - **25** with nothing to take, a newcomer gets its 503 after its head, 20 times of 20, with a body of 300 bytes too.

**3. Answers.** app/edge.py; tests/system/test_edge.py.

- Makes: `InPieces(app)`, which finds the wrapper in `scope["extensions"]`; the wrapper's `close()`: a half close, then
  read and drop, while `unread`; otherwise a plain close with a PAUSED_S deadline when bytes wait. CappedHttp.shutdown()
  cuts a connection that is being drained.
- Tests: 9 and 14 with files of 1 MiB or more, since Windows takes 384 KiB before anything looks paused, and:
  - **19** a 64 KiB file asked for 200 times on one connection, each time at its last byte: 200 answers, 0 counted as
    pipelined.
  - **26** a reader whose every pause is under PAUSED_S while the whole answer takes several times as long gets every byte;
    one that never reads is cut; a client that leaves halfway brings the held bytes back to 0 at once.
  - **27** an early 413 or 503 reaches a client still sending 300 bytes, 1 MiB and 8 MiB: 20 of 20 each.
  - **30** a stop with a connection being drained takes under 2 s.
  - **31** a 304, a HEAD answer, an empty answer and a chunked one pass unchanged.

**4. Live sockets.** app/edge.py; tests/system/test_edge.py.

- Makes: `CappedWebSockets(WebSocketsSansIOProtocol)`: slices, the frame count, the limits in handle_cont() and
  send_receive_event_to_app(), the check on every write, the abort of a socket closed while paused, the queue cleared at
  the end.
- Tests: 10, 12, 13, and:
  - **23** 256 KiB of empty messages: at most 16 queued, at most 698 frames parsed, close code 1008, the queue empty.
  - **24** the same for pieces of one message, pings and pongs: at most 16 pieces kept, at most 100 frames a second and one
    slice.

**5. The operating system.** app/edge.py; app/common/logging.py; requirements.txt.

- Makes:
  - `AcceptLoop(asyncio.ProactorEventLoop)` on Windows, returned by EdgeConfig.get_loop_factory(); Linux keeps the selector
    loop. A failed accept is counted and the next one starts at once; an accept that cannot start waits 1 s.
  - Its tasks sit in a small object with cancel(), since asyncio.gather() left an error line at each stop in the sketch.
    asyncio's own line for a failed accept is dropped, as any client can cause it. A TLS server falls back to asyncio's loop
    (a note for X-5).
  - `tune(sock)`: the two Linux options. `cut(reason, reset=True)`, used on a reader that does not read, sets SO_LINGER 0
    first, on Linux only.
  - The `asyncio` logger joins ROUTED at WARNING.
  - `websockets==17.4` and `httptools==0.9.0`, the installed versions, in requirements.txt.
- Tests: 16 for the three Linux settings, on a recording socket, and:
  - **28** 50 resets while the loop is held: 50 of 50 honest requests are answered afterwards.
  - **29** 150 connections waiting are accepted within 10 turns of the loop (150 today).
  - **32** the versions (question 5).
  - An error inside a protocol callback reaches server.log.

**6. The whole server.** app/main.py; tests/system/support.py, test_server_options.py, test_edge_storm.py.

- Makes: NOFILE_NEEDED from the caps; `app.state.edge`, the counters C-1c's watchdog will read; edge_summary; the comments
  that say "until C-1a" removed.
- Tests: 17 (at most 100 KiB a connection), and with the real app, each ending with settled_invariants():
  - **15** question 3's lab at full size (marked slow), then the lab beside the attacker.
  - **33** a Run refused by the real route during a 1 MiB upload reaches the client as its own answer, 10 of 10.
  - **34** the real CSV export of over 1 MiB, read slowly, arrives byte for byte.
  - **35** a tab closed in the middle of an upload: its place and its upload permit are free at once.
- test_server_options.py: only the assertions that name uvicorn's two classes and the loop change, to our subclasses. The
  counts before and after are reported.

## Planted bugs (13 approved, 14 new; each run against only the file that should catch it, then restored)

The approved 13 keep their tests. New:

| # | Bug | Caught by |
| --- | --- | --- |
| 14 | A large answer in one write again | 26 |
| 15 | The part of an answer still in the app not counted | test_connections, 14 |
| 16 | The budget cuts the connection that passes it, not the longest paused | test_connections |
| 17 | A request behind one in flight is parsed and queued | 18 |
| 18 | "In flight" until the app's last message | 19 |
| 19 | The pieces of an unfinished message not counted | 24 |
| 20 | The queue not cleared after a flood | 23 |
| 21 | Trailers accepted | 20 |
| 22 | The 503 written at the open | 25 |
| 23 | An early answer closes without reading on | 27 |
| 24 | A stop waits for a connection being drained | 30 |
| 25 | No deadline once an answered body has ended | 21 |
| 26 | The accept loop ends at a failed accept | 28 |
| 27 | One accept at a time | 29 |

## Reviews (read only, on a commit, Opus 5.6 at high effort, one after the other)

Each is asked for every finding with a confidence score, low ones included. Findings go to docs/plans/C-1a-log.md before any
is fixed, and each fix gets a test seen failing first.

1. **pr-review-toolkit:code-reviewer.** Above all: can a place, a timer or held bytes outlive the connection; the wrapper
   across an upgrade; the state table against the code; what depends on uvicorn beyond question 5's table.
2. **backend-design:security-reviewer.** Above all: any input whose cost is not linear in its cap; any way for one address to
   keep another out, or to be refused itself; what a client can write into the log.

**Review focus**, the five cases most likely to bite a person using this, each with its test:

1. A browser asks for the next file the moment the last one has arrived (19).
2. A page that is unchanged answers 304, at every page load (31).
3. A browser's spare connection that never sends anything (22).
4. A student closes the tab in the middle of a download (26) or an upload (35).
5. The server is stopped while students are connected (30).

## Steps

- [ ] **0. Records.** This plan to docs/plans/C-1a.md, and docs/plans/C-1a-log.md opened. In decisions.md: D-344 (C-3
  merged at 4868a57; the 1,024-byte query cap and liveness_lost_idx confirmed), D-345 (E1-3b right after C-1c, which
  changes D-262 and D-316), D-346 (this plan, with what it changes in D-255 and D-259). The lines these make false: the
  order in PRODUCT_SPEC section 10, the E1-3b heading in NOTES.md, and in SUMMARY C-3's line and the build order. HANDOFF
  rewritten. Commit.
- [ ] **1. Task 1.** `pytest tests/common/test_connections.py`. Commit.
- [ ] **2. Task 2.** `pytest tests/system/test_edge.py tests/e4/test_uploads.py tests/e4/test_api_errors.py`. Commit.
- [ ] **3. Task 3.** `pytest tests/system/test_edge.py`. Commit.
- [ ] **4. Task 4.** `pytest tests/system/test_edge.py tests/e4/test_hub_uvicorn.py`. Commit.
- [ ] **5. Task 5.** `pytest tests/system/test_edge.py tests/common/test_log_routing.py`. Commit.
- [ ] **6. Task 6.** `pytest tests/system/test_edge_storm.py tests/system/test_server_options.py`, then
  `pytest tests/common/test_startup_checks.py`. The full-size lab runs alone, and I say so first. Commit.
- [ ] **7. The 27 planted bugs,** each result to the log.
- [ ] **8. Review 1,** its findings logged, then fixed. Commit.
- [ ] **9. Review 2,** the same. Commit.
- [ ] **10. The checks below,** then the records: SUMMARY, NOTES (C-1a's group leaves; new notes for C-1c, C-2, C-4 and X-5),
  PRODUCT_SPEC section 21's connection caps, D-numbers for what the build changed, HANDOFF. Last commit.

Each task ends with ruff and pyright clean on its files, its results in the log and HANDOFF rewritten. One pytest process at
a time; ruff, pyright and the Node tests may run beside it. Nothing is pushed or merged without your word.

## Verification

- `pytest -q`, about 19 minutes, so I say so first (before: 2,464 passed, 14 skipped); the pages' Node tests (before:
  207); `pytest -q -m docker tests/system`, since those tests run the whole server through the new edge; ruff 0 findings;
  pyright 0 errors; db/invariants.sql 0 rows.
- **In a real browser** (Edge, headless, as in D-308), on a throwaway database with SANDBOX_BACKEND=fake: login, a Run, live
  updates, the CSV export, an empty console. Then the same server with caps of 8 filled by a script: question 4's texts
  appear, and the Run goes through by itself once a place is free.
- **Measured and reported:** 2,100 connections with one request each (before: 1.85 s); memory a connection.
- **A clean checkout:** reset_db.ps1 on a throwaway database, the run command, scripts/smoke.py.

If the slice must shrink, only the Linux options of task 5 move, to C-4, where they can be tried on Linux.

## Owner's amendments (2026-12-25; they win over the text above)

The plan is approved, the seven points of "Check these first" included, with the four points below. It is saved here
unchanged apart from this section. Step 0 records each point in docs/decisions.md, and D-346 names them.

1. **Python on Windows.** AcceptLoop relies on private parts of Python 3.13's asyncio, and test 32 guards only the
   developer. On Windows with any other Python version the server refuses to start, before it binds the port, with one line
   that names the version it needs (a StartRefused, as for an old database). Any 3.13.x is accepted, and Linux is not
   affected. Task 5 builds it, its test first. docs/NEW_MACHINE.md, which names no Python version today, names 3.13.
2. **HTTPS (X-5).** With the fallback to asyncio's loop, HTTPS on Windows would bring back the fault that stops the server.
   The note for X-5 says so and sets a condition: X-5 is not done until tests 28 and 29 pass over HTTPS, whether our loop
   learns TLS or a program in front ends it. With a program in front, every connection comes from one address, so the note
   also says that the caps, the login throttle and the hub then need the client's real address.
3. **One PC that floods valid requests** is not left for later. The note for C-1c asks for a limit on the requests that one
   login may have in progress at once, sized so that a student with several pages open never meets it, beside the staff
   alert that names the address. The numbers are C-1c's to propose. No work on it in C-1a.
4. **Later live output.** A note for I-1, N-1 and N-2: a live socket is cut once 256 KiB wait unread (WS_BUFFER_MAX), and
   100 frames a second or 16 waiting messages close it. A live terminal or a log stream therefore sends only as fast as the
   browser reads, and sends typed keys in groups.
