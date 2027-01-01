# Summary

The current state of the build on 2027-01-01. Updated once, when a slice closes, and kept under 15 KB (CLAUDE.md, Planning and records).

- Where work stands: docs/HANDOFF.md. Open notes, by the slice that needs them: docs/NOTES.md. Decisions, by number: docs/decisions.md.
- The long version of 2026-12-11: docs/archive/SUMMARY-2026-12-11.md. Where an older document cites a SUMMARY note, look in docs/NOTES.md, then there.

## Merged slices

All on main, in merge order, each with its merge commit.

- A-1 (efdf0ac) the repository; A-2 (2a6596a) roles, schema, invariant queries; A-3 (db8d35c) seed data, reset scripts, capacity profiles; A-4 (75d82ce) app/common and the test harness.
- E4-1 (530fbcb): the state machine, transition().
- E3-1 (e68e127) placement and snapshot(); E3-2 (ebd2d6a) allocate(); E3-3 (0369178) release().
- E2-1 (fceee3b) request checks and submit(); E2-2 (2be0f1c) the queue; E2-3 (54b5d19) the admission loop and both policies; E2-4 (749f38b) requeue, cancel, pause, rebuild, the resync; E2-5 (f01ffe8) submit from the spooled file, practice runs.
- T-1 (1780af6): ruff and the hooks.
- Q-1 (98faaf8): the checkpoint audit (docs/AUDIT.md).
- E1-1 (076ec2b): the judge, the files, FakeRunner.
- E2-6 (7ab0534): archives E1 cannot unpack are refused at submit.
- P-1 (ed2576b): docs/PRODUCT_SPEC.md and the DDL draft.
- E2-7 (866dd7f): profiles, derived limits, Run inputs, per-student limits.
- E1-2 (35c433a): supervisor, worker, launcher, dispatch, stop.
- E4-2+3 (ff322df): login, sessions, the REST API, uploads.
- E4-4 (cb61788): the WebSocket hub.
- E4-5+6+7 (2ff082b): liveness and the sweep, recovery, the reconciliation at startup.
- C-1b (9c951a8): one server, end to end on FakeRunner.
- E1-3a (e7ee4be): DockerRunner and the judge image, real code in real containers.
- Review pages (e708650): login, the playground and the system monitor in the browser, the demo burst.
- C-3 (4868a57): the admin console, the job log with its CSV export, a job's page; a job's language and its peak memory are stored.
- C-1a (29fbb3e): the edge: deadlines, caps and budgets on every connection, and an accept loop on Windows that no reset can end.
- C-1c (174200a): the watchdog and its 30 checks, the alerts in words for staff, the console's alerts, event delays and Resume.
- E1-4 (0201769): the 20 reference programs, statements and samples of problems 12 and 13, scripts/add_problem.py, E1Port.publish_problems().
- E4-10 with C-6 (40a9299): accounts, classes and class lists, sign up, personal codes, the first administrator's setup, and their pages.
- E2-8 (ready to merge, not yet on main): evaluations in the database and in E2: sittings, Submits that count by their arrival, the teacher's controls, outages, SittingSweep, the rejudge, scripts/add_evaluation.py. No route or page yet (E4-8, C-5a).

## Code map

app/
- `main.py`: create_app(), the lifespan's startup steps and bounded stop, the instance lock, the watchdog's parts and probes, web/ served, main().
- `watchdog.py`: one look a second over memory, two probes (disk, database), a method a check; raises alerts and their ends through the hub.
- `edge.py`: uvicorn_config(), the one way to build uvicorn; the bounds on every connection; Windows' accept loop.
- `connections.py`: the edge's numbers, and its registry: who gets a place, whose is taken, how many bytes wait.
- `config.py`: Config, 42 settings from environment variables (.env.example).
- `__init__.py` of E2 exports E2Service, of E3 snapshot, allocate and release; E1's imports nothing, for the worker; E4 has none.

app/common/
- `db.py`: the pool, tx(), Tx.savepoint(), after-commit hooks, retrying(); counts failed hooks and refused writes.
- `clock.py`: Clock, RealClock, FakeClock.
- `types.py`: the value types the engines share (Vector, Snapshot, SubmitRequest and others).
- `ports.py`: E1Port to E4Port, install(), engines().
- `events.py`: the Hub protocol. `errors.py`: ApiError, IllegalTransition, StopNotConfirmed, NotFound.
- `logging.py`: JSON lines to the rotating DATA_DIR/logs/server.log and, through a thread of its own, to the window.

app/e1_execution/
- `service.py`: E1Service, the E1Port: dispatch, stop, the shutdown, leftover sandboxes; cancel answers 409 until X-1.
- `supervisor.py`: one thread per attempt, which alone writes its rows; the start-failure breaker; ServerFaults.
- `worker.py`: the worker process of one attempt and its line protocol.
- `launcher.py`: starts a worker, as a child process or as a thread for FakeRunner.
- `sandbox.py`: SandboxRunner, the contract of both runners, and its value types.
- `docker_runner.py`: DockerRunner, one container per attempt through the docker CLI.
- `fake_runner.py`: FakeRunner, scripted by marker comments, runs no code.
- `judge.py`: compile and run, verdicts, result.json and cases.json.
- `files.py`: payloads, cases and run folders under DATA_DIR, safe paths, zip extraction.
- `problems.py`: a new problem from a folder, checked and stored all of it or nothing; publication to the bank.

app/e2_scheduling/
- `service.py`: E2Service, the E2Port: submit, requeue, cancel_queued, pause, policy, rebuild, the queue view; TimedLock, E2's lock.
- `evaluations.py`: create() and publish() of an evaluation, record(), the one writer of its events.
- `sittings.py`: join, start, end_sitting, bind, record_flags.
- `controls.py`: settle(), with which every control and the sweep begin: an outage noted, expired sittings closed; then each thing a teacher does.
- `sweep.py`: SittingSweep, the thread that ends what its time has ended and lets the hidden cases out.
- `rejudge.py`: a problem's Submits judged again, and the cancel. `receipts.py`: the Submits the server turned away.
- `validation.py`: every check of a submit, the profiles and derived limits.
- `queue.py`: JobQueue, in FIFO and need order. `policy.py`: the FCFS and need policies. `loop.py`: AdmissionLoop, the thread that runs run_cycle().

app/e3_allocation/
- `service.py`: snapshot(), allocate(), release().
- `placement.py`: the fit check and the best-fit GPU, pure functions.
- `queries.py`: every SQL statement of E3, the lock statement included.
- `capacity.py`: capacity profiles, and capacity from docker info at startup.

app/e4_monitoring/
- `state.py`: transition(), the only way to change a job's state.
- `auth.py`: login, sessions, the throttles, canonical() (one spelling of an ID), access() on every route.
- `accounts.py`: sign up, personal codes, one's own password, the people routes; lock_accounts(), the one place that locks accounts.
- `classes.py`: classes, their sign up, the import and the single add, add_members().
- `classlist.py`: parse(), a teacher's CSV file read into USNs and names.
- `setup.py`: the setup code and the first administrator.
- `alerts.py`: WORDS, what each kind of alert says and what to do; AlertBoard, the list that staff pages get.
- `api.py`: the REST routes, the error map, the edge middleware.
- `uploads.py`: the streamed upload into the spool, the request rate.
- `joblog.py`: the job log's one read, its filters and its CSV export.
- `schemas.py`: request models and response shapes.
- `hub.py`: WS /ws/events, topics, queues and caps; the alerts to staff, and watchdog_silent.
- `liveness.py`: heartbeats, E4Service (the E4Port), LivenessSweep.
- `recovery.py`: recover(), the 30 s pass, reconcile() at startup.

web/
- One HTML file a page, 13 with `index.html`, the login: a head, a noscript line and one module script each.
- `js/api.js`: every request and download, the token, landing(role).
- `js/dom.js`: the one element builder, text only.
- `js/page.js`: the frame of every page after login, and which roles each page is for.
- `js/words.js`: the words, numbers and times the pages share.
- `js/table.js`: every table, a job's number as a link, a student's USN and name, the memory gauge.
- `js/form.js`: a form that sends itself, with the retry of a 429 and a refusal beside its field.
- `js/ask.js`: the question before what ends something, and the one box that shows a personal code.
- `js/live.js`: the live socket, its reconnects, its silence, and the server's time.
- `js/login.js`, `js/signup.js`, `js/setup.js`: the pages before login; `js/account.js`, `js/classes.js`, `js/class.js`, `js/people.js`, `js/person.js`, `js/playground.js`, `js/jobs.js`, `js/job.js`: each its page.
- `js/board.js`: the live board: capacity, admission, the queue, the running jobs, the workers.
- `js/alerts.js`: the console's alerts and the last events with their delay.
- `js/system.js`, `js/admin.js`: the board as the system monitor and as the administrators' console. `css/app.css`: the one stylesheet.

db/, seed_data/ and sandbox/
- `db/roles.sql`: the engine roles and the login orch_app.
- `db/schema.sql`: the 25 tables, checks, triggers and grants. A database older than E2-8 is refused at the start: rebuild it.
- `db/seed.sql`: what every install needs, the workload types. `db/demo.sql`: the demo's accounts, evaluations 7 (an exam, a draft) and 8 (practice), problems 12 and 13, the S0 capacity; loaded with -Demo and by the tests.
- `db/invariants.sql`: the invariants and leaks queries; each row is a violation.
- `seed_data/problems/12/`: "Sum of N integers": the statement, 2 samples, 10 cases. `13/`: "Maximum of N integers": the statement, samples and 5 cases.
- `bench/r1/`: the 20 reference programs for problem 12 and `expected.json`, what each case of each must get.
- `sandbox/Dockerfile`: the judge image, judge-c:1.

scripts/
- `reset_db.ps1`, `reset_db.sh`: rebuild the database, the data folders and the capacity.
- `capacity.py`: writes a capacity profile.
- `add_users.py`: accounts from a CSV file, --reset for new passwords.
- `add_problem.py`: a problem from a folder; its head describes the folder.
- `add_evaluation.py`: a draft evaluation from a TOML file, and its publication; its head shows a file.
- `smoke.py`: one Run through a running server.
- `demo_burst.py`: the demo students and a burst of Runs.
- `measure_exec.py`: EXEC_ALLOWANCE_S on this machine.

tests/
- `conftest.py`: orch_test, the template and the `db` fixture, one fresh database a test.
- `helpers.py`: assert_invariants(), make_job(), the race tools, the state oracle.
- `stubs.py`: StubE1 to StubE4.
- `schema/`, `common/`, `e2/`, `e3/`: the database, app/common and each engine.
- `e1/`: E1 on FakeRunner (`rig.py`, `support.py`), on a fake docker CLI (`fake_docker.py`), on containers (`boxes.py`).
- `e4/`: E4 through the API and an in-process WebSocket (`support.py`, `sockets.py`, `workers.py`).
- `system/`: the server end to end through uvicorn.
- `web/`: the pages as served; `web/js/` their logic on Node with `fakes.mjs`. `tools/`: the guard hook.

.claude/
- `settings.json`: the project's model, plugins, attribution and hooks; `settings.local.json` (untracked) adds the toasts.
- `hooks/`: `guard.py` blocks a second pytest and destructive commands, `ruff_check.py` checks every edited .py file, `notify.ps1` is the toast, `run.sh` starts a hook on the venv's Python, `pyrightconfig.json` is theirs.

docs/
- `PROJECT_CONTEXT.md` (baseline), `PRODUCT_SPEC.md` (scope), `IMPLEMENTATION_PLAN.md` (build plan), `LAN_BUILD_GUIDE.md` (LAN slices only).
- `NEW_MACHINE.md`: a new machine to a server on Docker, in eight steps. `DEMO.md`: the review's walkthrough. `AUDIT.md`: Q-1's findings.
- `drafts/p1_ddl_cases.sql`: P-1's 119 cases, all tests in tests/schema now.
- `plans/<slice>.md`: each approved plan; `plans/<slice>-log.md`: its step results and review findings.

Root: `docker-compose.yml` (PostgreSQL 16, loopback only), `pyproject.toml` (pytest, pyright, ruff), `requirements.txt` and `requirements-dev.txt` (pinned), `.env.example` (every setting).

## Run and test

PowerShell, from the repository root. Docker Desktop must run for the database and for real programs.

```
python -m venv .venv; .venv\Scripts\python -m pip install -r requirements-dev.txt
docker compose up -d db
powershell -ExecutionPolicy Bypass -File scripts\reset_db.ps1 -Demo # database orch with the demo's accounts, data folders, capacity; without -Demo a new install
docker build -t judge-c:1 sandbox/                                 # the judge image, about 2 min
.venv\Scripts\python -m app.main --host 127.0.0.1 --port 8000      # the server on Docker
$env:SANDBOX_BACKEND = "fake"                                      # set first: FakeRunner instead, loopback only
$env:SMOKE_PASSWORD = "..."; .venv\Scripts\python -m scripts.smoke --url http://127.0.0.1:8000 --user USER
.venv\Scripts\python -m scripts.add_problem FOLDER --owner FAC001  # a problem from a folder, beside a running server too
.venv\Scripts\python -m scripts.add_evaluation FILE --owner FAC001 # a draft evaluation; then --publish N --owner FAC001
.venv\Scripts\pytest -q tests\e4                                   # one engine
.venv\Scripts\pytest -q                                            # all but Docker's, needs the db service, about 32 min
.venv\Scripts\pytest -q -m docker                                  # real containers, about 5 min
node --test "tests/web/js/*.test.mjs"                              # the pages' logic, Node 22.7 or later
.venv\Scripts\ruff check .
.venv\Scripts\pyright; .venv\Scripts\pyright -p .claude/hooks
Get-Content -Raw db\invariants.sql | docker compose exec -T db psql -U postgres -d orch
```

The demo students, the burst and the review's walk: docs/DEMO.md. Linux: `. .venv/bin/activate` and `./scripts/reset_db.sh`; the suite has not run there yet (C-4).

Last full results (2027-01-01, slice E2-8 at its close, Python 3.13.5, PostgreSQL 16.16):
- `pytest -q` at 5abbc61: 3917 passed, 15 skipped, 88 deselected in 1914 s.
- `pytest -q -m docker tests/system`: 8 passed in 115 s. E1's other Docker tests last ran at C-3's close, R1 at E1-4's (20 of 20). Node: 363 of 363 at E4-10's close; web/ has not changed since.
- pyright and ruff: 0. db/invariants.sql on the clean checkout's database after the hand check: 0 rows.
- A clean checkout of 5abbc61: reset_db.ps1 -Demo, the server on Docker, smoke.py's five steps, 12 Runs, and an exam from scripts.add_evaluation whose end passed while the server was gone.

## Build order

D-369, the owner's order of 2026-12-26; docs/plans/lean-build.md has the kind of each slice (D-368) and what is dropped. A slice starts only when its Needs (PRODUCT_SPEC section 9) are merged.

1. E2-8, E4-8, C-5a, C-5b, E2-9: a whole evaluation.
2. C-4 (the lab PC), X-3 (teachers make problems), X-1 with X-2, E4-9 with C-2, K-1 (the starter problems), B-5 (the copy check).
3. I-1 (the live terminal), E1-3b with X-7 (the ML image, zips, the GPU), N-1 with N-2 (the notebook).
4. X-5 with C-1d (HTTPS, the limits on requests and log lines), O-1 (backup, restore, updates), W-2, R-1 (the release).
5. X-4+6 and Q-3 last, so that the final measurements and the audit cover everything.
