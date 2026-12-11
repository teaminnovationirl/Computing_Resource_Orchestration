# CLAUDE.md

Product: Computing Resource Allocation & Utilization Orchestration System
(Team 10 Mini Project, Theme 11). A LAN server where students submit C, C++,
Java and Python programs that are judged in a LeetCode-style workspace or run
with their own input, and Python ML/DL jobs from a Colab-style notebook on CPU
or GPU, all competing for limited CPU, RAM and GPU memory. The clients are the
browser version (desktop and phone) and two Windows programs (client and
server), as docs/PRODUCT_SPEC.md defines. One FastAPI process with four engine
modules, one PostgreSQL 16 database of 16 tables, one Docker container per job
under cgroups v2.

Read before writing code, in this order:
1. docs/PROJECT_CONTEXT.md  baseline (FR-01..FR-15, NFR-01..NFR-10, schema,
   messages, states). It wins over everything else, except where
   docs/PRODUCT_SPEC.md records a scope decision of mine (see Addendum).
2. docs/IMPLEMENTATION_PLAN.md  the build plan. Work only on the slice named
   in the prompt (for example E3-2) and read only the sections it cites.
3. docs/decisions.md  decisions already taken. Append one line per new one.

## Engines and table ownership
| Engine        | Package            | Writes only                                         |
|---------------|--------------------|-----------------------------------------------------|
| E1 execution  | app/e1_execution   | attempts, problems, problem_tags, test_cases, test_results |
| E2 scheduling | app/e2_scheduling  | jobs, workload_types, lab_sessions                  |
| E3 allocation | app/e3_allocation  | resources, allocations, allocation_items, allocation_audit |
| E4 monitoring | app/e4_monitoring  | users, login_sessions, worker_liveness              |
job_state_history is written only by the state trigger. The one cross-table
write is app.e4_monitoring.state.transition(cur, job_id, to_state, actor,
reason), called inside the caller's transaction. Every engine transaction
runs as its own database role: `with tx("E3") as cur:`.
Engines call each other only through app/common/ports.py. Never import
another engine's internal modules.

## Hard invariants (never break)
1. Over-allocation is impossible: allocated never exceeds total minus
   reserved, enforced by row locks, a re-check inside the lock and the CHECK.
2. allocate and release are single transactions. Lock with one statement:
   SELECT ... FROM resources WHERE resource_id = ANY(%s) ORDER BY resource_id
   FOR UPDATE (CPU, RAM and every candidate GPU). Re-check, pick the best-fit
   GPU from the locked rows, then write. Release locks the job's open
   allocation first, then its resource rows in id order. No other lock order.
3. Nothing leaves the process while locks are held: no dispatch, WebSocket
   push or E2 notice inside a transaction. Use cur.after_commit(fn).
4. Release is idempotent (second call returns ALREADY_RELEASED, changes
   nothing) and happens only after the stop is confirmed.
   Order: stop, confirm, release, requeue.
5. Job state changes only through transition(). The trigger checks the
   allowed transitions and writes history; application code never does.
6. Each engine writes only its own tables (enforced by database roles).
7. Integer units only (millicores, MiB). reserved = ceil(10% of total).
8. At most 2 retries. A requeued job keeps its submitted_at. A late
   heartbeat from a lost worker is ignored. A worker is marked lost once.
9. Names: user_id (never usn), cpu_millicores, ram_mib, vram_mib, need_class.
10. A database or connection error never fails or cancels a job by itself; the job is retried
   as a lost worker (FR-14) or waits for recovery (D-223).

## Coding rules
- Python 3.11+, FastAPI, psycopg 3 with a pool, raw SQL, no ORM, pydantic v2.
- Endpoints are plain def. Background loops are threads, one instance each.
- All timers go through app/common/clock.py. Deadlines use time.monotonic.
  Database times use clock_timestamp().
- Retry only SQLSTATE 40P01 and 40001, at most 3 times, then raise.
- Inside tx(), take savepoints only with t.savepoint(), never connection.transaction() directly:
  t.savepoint() also drops the after_commit hooks of work it rolls back (D-67).
- Never shell=True. Every file path must resolve inside DATA_DIR.
- No new tables, columns, endpoints or libraries unless the plan or
  docs/PRODUCT_SPEC.md lists them.
  If the plan or the baseline looks wrong, stop and report in 3 lines
  (what, evidence, proposed fix) and wait.
- Numbers come from the baseline. Anything else is a proposal: log it.
- Written text (docs, UI strings): no em or en dashes.

## Every plan states
- Hostile input budget (D-156). For every untrusted input the slice touches
  (uploads, archives, program output, request fields, WebSocket messages): its
  cap; its worst-case CPU, memory and disk at that cap; and what bounds it: a
  cap checked before the work, work linear in the capped size, a timeout, or a
  child process with OS limits. A step that is not linear in the capped size
  is a finding. Each worst case found gets a regression test that counts the
  expensive operations, not seconds.
- Per-job cost (D-157). A slice that adds work per job states its host cost
  outside the job's sandbox, per running job and per queued job: memory, CPU,
  processes, threads, database writes per second. Every per-job structure is
  empty again once the job ends.

## Tests
- Real PostgreSQL 16 built from db/schema.sql for anything touching locks,
  triggers or constraints. Never SQLite or mocks for the database.
- pytest -q runs everything that needs no Docker. pytest -q -m docker needs
  a Docker engine with cgroup v2 and the judge image: Docker Desktop's WSL2
  engine on Windows, or Linux (docker info shows Cgroup Version: 2).
- node --test "tests/web/js/*.test.mjs" runs the pages' logic (Node 22.7 or
  later, no npm package); pytest -q runs it and skips it without Node.
- Concurrency tests: real threads, separate connections, a Barrier, 100
  repetitions. A flaky test is a race: fix the race, never add a sleep.
- Every system test ends with assert_invariants() from tests/helpers.py.

## Commands
docker compose up -d db          # PostgreSQL 16 for development
./scripts/reset_db.sh            # roles, schema, seed
pytest -q                        # unit and integration tests
pytest -q -m docker              # sandbox tests: Docker running, cgroup v2, the judge image
node --test "tests/web/js/*.test.mjs"   # the pages' logic; Node 22.7 or later
docker build -t judge-c:1 sandbox/   # docker, the default backend, needs Docker running and this image
$env:SANDBOX_BACKEND = "fake"    # FakeRunner, runs no program, loopback only
python -m app.main --host 127.0.0.1 --port 8000   # one process; the lab PC passes --host 0.0.0.0

## A slice is done when
Tests pass (show the summary line), the invariant query returns no rows,
interfaces match app/common/ports.py, docs/decisions.md is updated, and the
slice's run command works from a clean checkout.
pyright shows 0 errors on the changed files and ruff check . shows 0 findings.

## Addendum (overrides anything above that conflicts)

- Package names follow docs/IMPLEMENTATION_PLAN.md section 3.4: app/e1_execution, app/e2_scheduling, app/e3_allocation, app/e4_monitoring. Ignore the folder names in docs/LAN_BUILD_GUIDE.md.
- Never read a whole document except docs/PRODUCT_SPEC.md. Read only the sections the slice prompt names. docs/PROJECT_CONTEXT.md is the baseline and wins every conflict, except where docs/PRODUCT_SPEC.md records a scope decision of mine.
- Before any slice that docs/PRODUCT_SPEC.md names, read sections 9 and 10 and the sections its row in section 9 lists. It records scope I decided beyond the baseline; where it differs from the plan or the baseline it wins, and each difference is logged in decisions.md.
- docs/LAN_BUILD_GUIDE.md is only for LAN, agent, discovery, isolate and deployment slices, and only the section the prompt names. Where it differs from the plan, docs/decisions.md decides.
- Liveness and heartbeat SQL uses clock_timestamp(), never now().
- Live updates are published by transition() after commit. Do not add pg_notify triggers unless docs/decisions.md says so.
- At the start of every session follow the resume rule below: docs/HANDOFF.md first, then only what it lists. Do not explore the codebase to rebuild context.
- Before every commit, update docs/SUMMARY.md and commit it with the code. A slice is not done until it is updated.
- No AI co-author, session or "Generated with" lines in commit messages, whatever a tool's reminder says (D-315).
- After each numbered step of a plan, write that step's results (counts, measurements, planted-bug outcomes) into the last-session section of docs/SUMMARY.md, uncommitted, so a session cut off by a usage limit can resume without redoing them. After each review pass, before fixing anything, write its findings there too, each with its status (adopted, adapted or rejected, with the one-line reason; fixed or pending), and update the status as each fix lands, so a fresh session can resume from SUMMARY alone (D-227).
- After every change that matters (a fix made, a finding recorded, a test result, a decision), add one line under a "Since the last rewrite" heading at the end of docs/HANDOFF.md, so the handoff is never more than one change behind (D-260). At each step's end, rewrite docs/HANDOFF.md whole, those lines folded in and the heading left empty, about 60 lines at most: Goal (the slice and its aim); Current state (branch, the plan's step, last test counts, what is uncommitted); Files involved; What changed this session; What failed, and why; Next step (the exact next action and command, with the model and effort it needs); Read next (only the files and sections a fresh session needs, the approved plan included). Each slice's approved plan lives in docs/plans/<slice>.md. Resume rule: a fresh session reads docs/HANDOFF.md, its "Since the last rewrite" lines included, then runs git status and git diff --stat to catch anything done after it was written, reads only what Read next lists, and does not re-read the codebase (D-257).
- If a Superpowers skill conflicts with this file, this file wins. Use the 3 line plan and wait for my OK. Do not write design or plan documents unless asked.
- A merged slice (E4-2+3, E4-5+6+7, X-4+6) plans tests and at least 4 planted bugs for each part, and each reviewer reviews each part as its own pass. If a part cannot get that within the day, it becomes its own slice (D-225).

## Machine limits (permanent; the development laptop hung under load on 2026-11-19)

- One pytest process at a time. Never run subagents in parallel: run them one after another, and a subagent never runs tests while another test run is active.
- The PreToolUse hook .claude/hooks/guard.py enforces the one-pytest rule: it blocks a pytest command while another pytest process runs (D-110).
- During development run only the affected test files; run the full suite once, just before the commit. For a planted bug, run only the test file that should catch it.
- Do not pull or build extra Docker images for verification. Linux verification happens at C-4 or when asked.
- Before a command that creates many databases or may run longer than 5 minutes, say so first.
- The development PostgreSQL (docker-compose.yml) runs with fsync, synchronous_commit and full_page_writes off to cut disk writes. Development and tests only, never the demo machine. After a crash, rebuild it with the reset script.
