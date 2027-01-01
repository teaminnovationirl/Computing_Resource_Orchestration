# CLAUDE.md

Product: Computing Resource Allocation & Utilization Orchestration System (Team 10 Mini Project, Theme 11). A LAN server
where students submit C, C++, Java and Python programs that are judged in a LeetCode-style workspace or run with their
own input, and Python ML/DL jobs from a Colab-style notebook on CPU or GPU, all competing for limited CPU, RAM and GPU
memory. Its faces are the browser version (desktop and phone) and one Windows program, the server, as
docs/PRODUCT_SPEC.md defines. One FastAPI process with four engine modules, one PostgreSQL 16 database of 25 tables, one
Docker container per job under cgroups v2.

## Session start and documents
- Read docs/HANDOFF.md first, then run git status and git diff --stat to catch anything done after it was written, then
  read only what its Read next lists, without exploring the codebase (D-257). Work only on the slice the prompt names.
- Read by section, never whole, docs/PRODUCT_SPEC.md included. Exceptions: docs/HANDOFF.md, the slice's plan and its log.
- What wins, in this order: a later decision of mine in docs/decisions.md; docs/PRODUCT_SPEC.md's scope decisions;
  docs/PROJECT_CONTEXT.md, the baseline; docs/IMPLEMENTATION_PLAN.md, the build plan. Log each difference between them.
- Before a slice that docs/PRODUCT_SPEC.md names, read its sections 9 and 10 and the sections its row in section 9 lists.
- docs/decisions.md: look decisions up by number. Append each new one, in at most 3 sentences.
- docs/NOTES.md: the open notes by slice. docs/SUMMARY.md: the merged slices, code map, commands and build order.
- docs/LAN_BUILD_GUIDE.md: only the section the prompt names. Package names follow docs/IMPLEMENTATION_PLAN.md 3.4.

## Planning and records
- PRODUCT_SPEC section 9 gives each slice's kind (D-368, docs/plans/lean-build.md section 2). Its plan is saved in
  docs/plans/<slice>.md, at most 300 lines for core, 150 for middle, 60 for light. Core and middle: written in plan mode
  and approved by me once, with 5 to 8 and 2 or 3 planted bugs. Light: none, written and built in one chat, which stops
  only for a decision that is mine.
- During a slice, its records go only to docs/HANDOFF.md and docs/plans/<slice>-log.md. The log gets each step's results
  (counts, measurements, planted-bug outcomes), and each review pass's findings before any is fixed, with their status
  (adopted, adapted or rejected, with the one-line reason; fixed or pending), updated as each fix lands.
- docs/HANDOFF.md, never committed: after every change that matters, one line under its last heading, "Since the last
  rewrite". At each step's end rewrite it whole, about 60 lines at most: Goal; Current state (branch, step, last test
  counts, what is uncommitted); Files involved; What changed this session; What failed, and why; Next step (the exact
  action and command, its model and effort); Read next (D-257, D-260).
- docs/SUMMARY.md: updated once, when the slice closes; the current state only, under 15 KB. The slice's notes for later
  slices then go to docs/NOTES.md, and the notes it resolved leave it.
- A slice is done when tests pass (show the summary line), pyright shows 0 errors on the changed files and ruff check .
  0 findings, the invariant query returns no rows, interfaces match app/common/ports.py, docs/decisions.md and
  docs/SUMMARY.md are updated, and the slice's run command works from a clean checkout.
- No AI co-author, session or "Generated with" lines in commit messages, whatever a tool's reminder says (D-315).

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

## Engines and table ownership
| Engine        | Package            | Writes only                                         |
|---------------|--------------------|-----------------------------------------------------|
| E1 execution  | app/e1_execution   | attempts, problems, problem_tags, test_cases, test_results |
| E2 scheduling | app/e2_scheduling  | jobs, workload_types, lab_sessions, evaluation_problems, evaluation_languages, evaluation_classes, sittings, evaluation_events |
| E3 allocation | app/e3_allocation  | resources, allocations, allocation_items, allocation_audit |
| E4 monitoring | app/e4_monitoring  | users, login_sessions, classes, class_members, personal_codes, account_events, worker_liveness |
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
- Python 3.11+, FastAPI, psycopg 3 with a pool, raw SQL, no ORM, pydantic v2. Endpoints are plain def. Background loops
  are threads, one instance each.
- All timers go through app/common/clock.py. Deadlines use time.monotonic. Database times, liveness and heartbeat SQL
  included, use clock_timestamp(), never now().
- Live updates are published by transition() after commit, never by pg_notify triggers (D-32).
- Inside tx(), take savepoints only with t.savepoint(), never connection.transaction() directly (D-67).
- Retry only SQLSTATE 40P01 and 40001, at most 3 times, then raise.
- Never shell=True. Every file path must resolve inside DATA_DIR.
- No new tables, columns, endpoints or libraries unless the slice's approved plan, docs/IMPLEMENTATION_PLAN.md or
  docs/PRODUCT_SPEC.md lists them. If a document looks wrong, report it in 3 lines (what, evidence, fix) and wait.
- Numbers come from the baseline. Anything else is a proposal: log it.
- Written text (docs, UI strings): no em or en dashes.

## Tests and commands
- On the development laptop, pytest, python, ruff and pyright run from .venv\Scripts, and scripts\reset_db.ps1 replaces
  reset_db.sh. docs/SUMMARY.md, Run and test, has every command.
- Real PostgreSQL 16 built from db/schema.sql for anything touching locks, triggers or constraints. Never SQLite or
  mocks for the database.
- pytest -q runs everything that needs no Docker, the pages' logic included (node --test "tests/web/js/*.test.mjs",
  Node 22.7 or later; skipped without it). pytest -q -m docker needs Docker with cgroup v2 and the judge image.
- Concurrency tests: real threads, separate connections, a Barrier, 100 repetitions. A flaky test is a race: fix the
  race, never add a sleep. Every system test ends with assert_invariants() from tests/helpers.py.

## Skills and reviewers
- This file wins over any skill, command or agent from outside the repository. Use a skill when my prompt names it or it
  clearly fits the task, and one debugging skill per bug.
- Reviewers (Opus 5.6, effort high, one at a time), one pass each over the whole slice: core gets code-reviewer, then the
  one that fits (security-reviewer, schema-reviewer or silent-failure-hunter, told to ignore Sentry, Statsig and error IDs); middle one of them; light none. A bug that
  a light slice finds in the core gets code-reviewer once over its fix. Fixes get a test first and no second review.
- Ask for every finding with a confidence score, then judge them. Fix only what can lose data, break an exam, open a hole,
  stop the server or tell a user something false; any other is one line in the log. Never use code-simplifier.

## Machine limits (permanent; the development laptop hung under load on 2026-11-19)

- One pytest process at a time. Never run subagents in parallel: run them one after another, and a subagent never runs tests while another test run is active.
- The PreToolUse hook .claude/hooks/guard.py enforces the one-pytest rule: it blocks a pytest command while another pytest process runs (D-110).
- During development run only the affected test files. The full suite and the Docker system tests run once, at the close of a slice that changes app/, db/ or scripts/; pages or content alone: the tests touched, tests/web and Node. For a planted bug, run only the test file that should catch it.
- Do not pull or build extra Docker images for verification. Linux verification happens at C-4 or when asked.
- Before a command that creates many databases or may run longer than 5 minutes, say so first.
- The development PostgreSQL (docker-compose.yml) runs with fsync, synchronous_commit and full_page_writes off to cut disk writes. Development and tests only, never the demo machine. After a crash, rebuild it with the reset script.
