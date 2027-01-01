# Product spec: scope beyond the baseline

Decided on 2026-11-20 (D-82), extended on 2026-11-21 (D-88 to D-102), 2026-11-24 (D-158) and 2026-11-27
(D-159 to D-191). Binding for every later slice. Where this file differs from docs/IMPLEMENTATION_PLAN.md or
docs/PROJECT_CONTEXT.md, this file wins, and each difference is logged in docs/decisions.md; section 23 lists the
baseline deviations. In sections 2 and 6 to 24 every rule is tagged (owner decision) or (proposal); a value marked
proposal changes only through a decision line. A slice reads sections 9 and 10 and the sections its row in
section 9 lists, not the whole file (D-160).

## 1. Clients and deployment

One backend (the FastAPI server with the four engines) and one API serve the browser version and the server program.
Neither contains engine logic, and client machines never execute jobs.

- **Browser version** (used for the demo): works on desktop and on phones with no app to install.
  Every page is responsive and usable at 360 px width.
- **Windows server program** (.exe, slice W-2): starts, stops and monitors the server engine and shows
  the admin console (capacity, queue, workers, running jobs, policy, cancel). The engine needs Linux
  with cgroups v2: on a Windows lab PC it runs in WSL2 with Docker, on a Linux PC natively. Which of
  the two the lab PC uses is decided before E1-3.
- **HTTPS on the LAN** with the team certificate (LAN guide D-27, accepted by D-99): each phone and
  laptop trusts the team's `rootCA.pem` once, a setup step in the README (C-4). `rootCA-key.pem` is
  never shared.
- **Fallback** if the lab PC is not available: the team laptop runs the engine in WSL2 or a Linux VM,
  CPU only (D-101).

**What ships to a college** (D-358; the rules are owner decisions)

- The shipped server runs on Docker Engine, on Linux or inside WSL2, and never needs Docker Desktop, whose licence
  makes larger organisations and government bodies pay (docs.docker.com/subscription/desktop-license, read
  2026-12-26). Docker Desktop stays for development.
- A shipped install holds no demo account and no default database password: its setup makes its own.
- HTTPS (X-5) comes before the first college, since sign up and login send passwords. Until then a pilot uses
  passwords made for the pilot.
- Everything works without the Internet, and no student's data leaves the college's server unless staff export it.
- Statements, test cases and pictures are our own work, never copied from another site.
- Not planned: licence keys, payments, email, several servers for one college.

## 2. Code evaluation in four languages

Built by: E2-7 (the job's vector), E1-2 (the runs), E1-3 (the stack ulimit).

| Language | Upload | Stored as | Compile | Run | Time limit multiplier |
| --- | --- | --- | --- | --- | --- |
| C | `.c` | `prog.c` | `gcc -O2 -std=c17 -o /out/prog /job/prog.c -lm` | `/out/prog` | x1 |
| C++ | `.cpp` | `prog.cpp` | `g++ -O2 -std=c++17 -o /out/prog /job/prog.cpp` | `/out/prog` | x1 |
| Java | `.java` | `Main.java` | `javac -encoding UTF-8 -d /out /job/Main.java` | `java -Xmx<M>m -Xss64m -XX:+UseSerialGC -cp /out Main` | x2 |
| Python | `.py` | `prog.py` | a syntax check that runs no code (D-145) | `python3 -I -B /job/prog.py` | x3 |

- Submissions are full programs that read stdin and write stdout, in all four languages (D-91); function-signature
  templates (`class Solution`) are a later proposal, because they need a wrapper per problem and per language.
  (owner decision)
- Only the extension of the uploaded file's name counts, matched exactly in lower case (`.C` is refused: gcc would
  compile it as C++). The name itself is never stored, logged or used in a path (D-76); E2 checks it at submit
  (built). (owner decision)
- E2 checks a `.java` file only for its extension and size; the judge compiles `Main.java` with javac, and if no
  class Main can be run the verdict is a compile error with the message "Java submissions must declare class Main"
  (built). (owner decision)
- Memory: a judged job's ram_mib is its problem's memory_limit_mib and a Run's is its language profile's
  (section 12); a memory kill still fails the job with memory_limit. This reverses the column part of D-34.
  (owner decision)
- `M`, the JVM heap, is three quarters of the job's ram_mib; the rest is left for metaspace, thread stacks and the
  JIT (D-85). (proposal)
- Stack, so deep recursion does not crash (D-100): C and C++ get a stack limit equal to the job's memory limit
  (`docker --ulimit stack`) and Java gets `-Xss64m`; the commands are built, E1-3 adds the ulimit. (proposal)
- The multiplier scales every per-input limit: the problem's per-case limit (`problems.time_limit_ms`) for Submit
  and for a Run inside a problem, and the playground's 5 s (section 7) (D-85). (proposal)
- Every compile step keeps `COMPILE_TIMEOUT_S`; Java has two, javac and the check that class Main can run (D-146).
  (owner decision)
- The C and C++ commands are plan 9.4's (owner decision); the Java and Python commands and the JVM flags are
  proposals. (proposal)

## 3. python_ml jobs (machine learning and deep learning)

- Workload type `python_ml` (db/seed.sql): default need class 3, like the other general types.
  `max_time_limit_s` is 3,600 now; 14,400 is a proposal that needs the CHECK on
  `workload_types.max_time_limit_s` widened, which is a schema change not yet made (D-85).
- Payload: one `.py` file, stored as `prog.py`, or one `.zip`, stored as `payload.zip`, with `main.py`
  at its top level. Before anything is stored, E2 checks that the zip opens; has no absolute path, no
  `..` part and no link, under both the name stored and the name zipfile extracts to; has at most `PYTHON_ML_MAX_ENTRIES` entries (10,000) whose declared sizes
  total at most `PYTHON_ML_UNZIPPED_MAX_BYTES` (4 GiB); and that the upload is at most
  `PYTHON_ML_UPLOAD_MAX_BYTES` (1 GiB). The three are Config settings (proposals, D-85). It also refuses
  what the extraction below refuses and the zip's directory already shows (D-153, D-154): methods other
  than stored and deflated, encryption, two files or a file and a folder of one name, more folders than
  entries allowed, names too deep or too long to store, and records that overstate or share their data;
  E2 may refuse more than E1, never less.
- E1-1 extracts the zip safely: the same caps hold for the bytes actually written, because a zip's
  declared sizes can lie, and nothing lands outside the job's folder.
- No network inside the sandbox (baseline). Datasets and weights come in the zip or from a read-only
  shared datasets folder that administrators fill.
- Libraries are pre-installed in a separate ML image: Python, numpy, pandas, scikit-learn,
  matplotlib, PyTorch and TensorFlow with CUDA.
- The allocated GPU is pinned with `docker run --gpus device=<gpu_index>`. VRAM is enforced by
  admission (E3), not by the kernel.
- Logs stream to the job page while the job runs, throttled.
- Output files are kept in the job's output folder under a size cap and are downloaded as section 4
  says.

## 4. Uploads and downloads

- Uploads are spooled to a file on disk and never held whole in memory (D-90). E4-2+3 streams each
  upload into `DATA_DIR/spool`, reading at most the type's cap plus one byte, and deletes a spool file
  that is still there after submit() returns or raises.
- `E2Port.submit(user, req, source: Path)`: the source is the spooled file instead of bytes, an
  approved interface change made in E2-5. submit() refuses any path that does not resolve inside
  `DATA_DIR/spool` (ValueError, nothing written), validates the file in chunks (zipfile opens it by
  path) and moves it into `payloads/<hex>/<stored name>` with `os.replace`.
- `DATA_DIR/spool` sits on the same drive as `DATA_DIR/payloads`, so the move is a true rename:
  `os.replace` never copies, and a spool folder on another drive fails loudly.
- E2-5 adapts the E2-1 tests to pass a spooled file instead of bytes, with the same checks and the same
  expected results, so every behaviour they prove stays proven.
- Output downloads follow the baseline role rules (FR-15): the job's owner, faculty and administrators
  (D-98).

## 5. Two sandbox images

- **Judge image** (light): gcc, g++, OpenJDK and Python. All code evaluation and every practice run use
  it, so judging stays fast.
- **ML image**: the libraries of section 3, used only by `python_ml` jobs.

## 6. Problem bank and playground

Built by: E4-2+3 (statement and samples), E4-9 (the bank API), E1-4 (problem 12's statement and samples), C-5a (the
vendored libraries), C-2 (the pages).

- Problem bank: every problem whose visibility is bank, filtered by topic tags (sorting, dp, arrays, ...),
  difficulty and the user's status, with the user's best verdict, 50 a page. (owner decision; page size proposal)
- Status: solved when one of the user's Submits outside a sitting was accepted, attempted when there were Submits
  but none was accepted, else unsolved. (proposal)
- Problem page, a split view: on the left the statement (`statement.md`, rendered through the vendored marked and
  DOMPurify), its samples, its limits (time per case, memory) and its tags; on the right the editor with a language
  dropdown and a starter template per language (Java: `public class Main` with `main`), a Testcase panel with the
  samples and custom inputs, a Result panel and a Submissions tab. (owner decision)
- Run and Submit work as section 7 says. (owner decision)
- Submissions tab: the user's code_eval jobs for the problem outside any sitting, newest first. (owner decision)
- After a wrong Submit in the bank, the result shows the first failing hidden case: its input, the expected output
  and the program's output, each cut at 4 KiB with a note when cut, through GET /api/jobs/{id}/first_failing;
  never for a job in a sitting (section 19). (owner decision; the cap and the route proposal)
- Playground: editor, language, up to 5 inputs and Run; output only, no problem, no verdict. (owner decision)
- Samples are `samples/<n>.in` and `samples/<n>.out` beside `statement.md` (D-93), at most 5 a problem; shown with
  the statement, used by Run's AC or WA, never by Submit. (owner decision; the 5 proposal)
- Editor: vendored CodeMirror 5 with highlighting and line numbers for the four languages (D-94); C-5a vendors
  CodeMirror 5, marked and DOMPurify, each pinned to one release. In the bank and the playground unsaved code is a
  browser draft per problem and language (D-94); inside a sitting drafts live on the server (section 13).
  (owner decision)
- Memory per test case is not stored (D-95); a Run shows memory per input. (owner decision)

## 7. Run and Submit

Built by: E2-7 (request, validation, payload), E1-2 (runs, result file), E4-2+3 (endpoint, spooling), C-5a and C-2
(pages).

- Run and Submit work the same in every mode: the bank, a practice sitting and a lab sitting; the playground has
  Run only. (owner decision)
- Run is a code_run job. Its inputs are the problem's samples, as edited, plus custom inputs: at most 5 in all, each
  at most STDIN_MAX_BYTES (1 MiB, D-96), each sent as a file part and spooled like the source (section 4).
  (owner decision; the 5 and the 1 MiB proposal)
- An input may carry a sample number. E1 gives it AC or WA only when it equals `samples/<n>.in` byte for byte,
  comparing its output with `samples/<n>.out` on the host as plan 9.6 compares cases; every other input shows output
  only. An edited sample is thus a custom input, and E2 never reads E1's files. (proposal)
- One compile, then each input under its per-input limit: inside a problem the problem's time_limit_ms x the
  language factor; in the playground 5 s x the factor (C and C++ 5 s, Java 10 s, Python 15 s). (owner decision for
  the problem's limit; the playground values proposal)
- Per input the result gives stdout (also what a stopped input had printed), stderr, time, memory, whether it timed
  out, the exit code, and AC or WA for a sample. Compile errors, TLE and RE are reported. A Run is never a
  submission. (owner decision)
- A Run inside a problem is killed at its language profile's memory, not the problem's (section 12), so a Run can
  pass where Submit fails with memory_limit; the result says which limit applied. (proposal)
- code_run takes an optional problem_id (a Run inside a problem); inside a sitting it is required. (owner decision)
- Payload: `payloads/<hex>/<source>`, `inputs/<k>.in` for k = 1 to 5, and `inputs.json`, a list of
  `{"k": 1, "sample": 2}` with sample null for a custom input. It replaces D-96's `input.txt`. (proposal)
- Result file `runs/<job_id>/a<n>/result.json`: `{compiled, compile_output, runs: [{k, sample, verdict, exit_code,
  time_ms, peak_ram_mib, timed_out, stdout, stdout_truncated, stderr, stderr_truncated}]}` with verdict AC, WA or
  null, written after the confirmed stop and before the transition; D-150's rules hold per item. attempts.verdict
  is "Compilation Error" or "Ran <n>". (proposal; replaces D-150's single run)
- Submit is a code_eval job: every hidden case, a verdict per case and overall, as plan 9.6 says. It is a
  submission. (owner decision)
- The contents of hidden cases reach a student only as section 19 allows. (owner decision)
- Both kinds of job get their resources and their time limit from section 12; no user enters them. (owner decision)

## 8. Notebook (Colab style)

Built by: N-1 (the simplest version), N-2 (figures, streaming, .ipynb).

- For Python; it runs python_ml jobs; C, C++ and Java use section 6. (owner decision)
- N-1, the simplest version first: code cells and text cells; running cell k runs cells 1 to k as one job, so
  variables carry over, and the output is split back per cell; "Run all" runs every cell; a status chip per cell
  (queued, running, then the verdict or the exit code); notebooks are saved on the server as one file per notebook
  under DATA_DIR (no new table), owned by their user. (owner decision)
- Resources: no runtime panel. A job gets the CPU profile, or the GPU profile when its code imports torch,
  tensorflow or jax (section 12); the page may override the choice, CPU or GPU, and nothing else. This replaces
  D-97's runtime panel. (owner decision)
- A side panel shows the free CPU, RAM and GPU from the system topic (section 15). (owner decision)
- N-2: matplotlib uses the Agg backend and every figure a cell shows is saved and displayed under that cell; logs
  stream to the page, throttled; notebooks export and import as `.ipynb`; dataset upload (zip) and output download.
  (owner decision)
- Text cells render Markdown through the vendored marked and DOMPurify, so no script can run; all job output is
  shown as text, never as HTML. (owner decision)
- It works on phones; it is blocked while a lab sitting is open (section 19). (owner decision)
- A persistent kernel per user is a later proposal, not built. (proposal)

## 9. Slice map

- A slice reads sections 9 and 10, the rows of sections 21 and 22 that name it, every other section that names it,
  and section 19 if it builds an API or a page (D-160); Reads lists the sections beyond 9 and 10. (owner decision)
- Kind says how a slice is reviewed (D-368; docs/plans/lean-build.md section 2 has the whole rule). Core: two reviewers,
  one pass each, and 5 to 8 planted bugs. Middle: one reviewer, one pass, and 2 or 3. Light: neither. (owner decision)
- Sizes S, M and L and the merges E4-2 with E4-3, E4-5 with E4-6 and E4-7, and X-4 with X-6 are proposals; C-5 was
  split into C-5a and C-5b at the P-1 plan review. (proposal)
- A slice starts only when everything in its Needs column is merged (D-84); built slices are in SUMMARY's status
  table. (owner decision)

**Must, for the final demo**

| # | Slice | Builds | Needs | Size | Kind | Reads |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | E2-7 | section 12's profiles and derived limits; optional vectors; Run's request side (inputs, samples, the payload of section 7); code_run with a problem; the per-student limits of section 15; E2Port.admission_state() with the ages of E2's lock and of the last cycle; a submit's 3 s wait for E2's lock and its active-job check before it; the header-offset check (owner OK of 2026-11-27: for a file, refuse an offset below 0 or above the archive size minus 30, with E1's text, right after the one-member-twice check; "an offset past the end" leaves ONLY_E1 in test_zip_parity); problems' columns, problem_tags and the active-jobs index of section 16, with CLAUDE.md's table count and ownership table; the seed maxima | P-1 | L | core | 2, 3, 7, 12, 15, 16, 17, 19 |
| 2 | E1-2 | supervisor, worker, launcher, dispatch and stop (plan 9.4 to 9.7); judged runs with the problem's memory; Run's input list and result.json runs[] (section 7); the python_ml run path for prog.py, without figures and log streaming (N-2; payload.zip moved to E1-3, D-212); the start-failure breaker of section 20, D-06 kept (D-216); the linked-output regression test of section 19; the bound on results kept on disk (D-215) and the worker's stderr logged before its removal (D-217) | E2-7 | L | core | 2, 3, 7, 12, 19, 20 |
| 3 | E4-2+3 | login, sessions and scripts/add_users.py (plan 10.1); the REST core (plan 10.2): errors, upload spooling of the source and the inputs, the route classes of section 19, jobs, the Run result, problem statement and samples, resources, queue, admin policy and status; the role matrix; the login throttle, the per-user request limits and the security headers of section 19 | E2-7 | L | core | 4, 6, 7, 12, 17, 19 |
| 4 | E4-4 | the hub (plan 10.4) with the topics of section 15, auth, subscriptions with ownership checks, bounded queues and coalescing; sitting_id in job_state; a sequence number per topic and socket pings; the hub's access query, socket caps and checks, allow-listed events (section 19) | E4-2+3 | M | core | 13, 15, 17, 19, 20 |
| 5 | E4-5+6+7 | liveness and sweep, recover() and the startup reconciliation (plan 10.5 to 10.7); the stall grace, a pool of 2 connections of their own, reconcile_done and the lost-workers alert (section 20) | E1-2 | L | core | 20 |
| 6 | C-1 | app/main.py, stub swaps 1 to 7 (plan 12.2), the system tests on FakeRunner; the advisory lock against a second instance, the watchdog (E2's lock and cycle ages, clock steps), log rotation and the staff alerts of section 20; uvicorn with --no-proxy-headers and --ws-max-size 8192 (section 19) | 1 to 5 | M | core | 7, 12, 15, 19, 20 |
| | **Progress demo** (after C-1, 6 slices) | | | | | |
| 7 | E2-8 | section 16's evaluation tables, jobs' columns and the seed evaluations, with CLAUDE.md's ownership table; the E2Port evaluation methods of section 17; the need class from the sitting; the deadline refusal; both kinds; SittingSweep, reopening on extend, undo end now, request ids, queued Runs cancelled at a sitting's end, rejudge in batches with cancel; the Submit cap per problem; release ending undo, reopen and extension; seed problem 13; scripts/add_evaluation.py | C-1, E4-10 | L | core | 11, 13, 14, 15, 16, 17, 19, 20 |
| 8 | E2-9 | exam admission (section 15): the drain, the per-job reserve rule, R from the roster, the reserve switch; queue_view() and the admission event | E2-8 | M | core | 15, 16, 17, 20 |
| 9 | E4-8 | the evaluation API (section 17), binding, lockdown, the hidden-case rules, drafts, flags, results and summary, CSV, the monitor feed; the preflight, join_refused and binding_refused, the draft 507 and limits, move and reopen ending login sessions, the routes for another window, a cancel and the time back (D-389), the bound session's lifetime, scopes and ownership checks (section 19) | E2-8, E4-4 | L | core | 11, 13, 14, 15, 16, 17, 19, 20 |
| 10 | C-5a | vendored CodeMirror 5, marked and DOMPurify; api.js, live.js and app.css; login, the evaluation list, the exam workspace; reconnect jitter, the offline and not-saved banners, the 2-minute warning; text-only output and the innerHTML check, the leave-this-PC button; the rule of the Run and Submit buttons, the Submits left and the two one-time reads | E4-8 | L | middle | 6, 7, 11, 13, 18, 19, 20 |
| 11 | C-5b | the faculty live monitor with extend, end, lock and every other control; confirmations, the board's age and active job ages | C-5a | M | middle | 13, 18, 19, 20 |
| | **Checkpoint: ready for the lab PC** (11 slices) | | | | | |
| 12 | E1-3 | DockerRunner, both images, the stack ulimit, peak memory per exec, EXEC_ALLOWANCE_S measured; /out capped; the linked-output regression test; GPU parts if the PC is ready (plan 9.3); the python_ml payload.zip path moved from E1-2 (D-212: the unpack in a child process with OS limits and section 21's archive row, BadArchive's ending, main.py's run, the archive's removal), the first item deferred past the demo if this slice runs long | E1-2 | L | core | 1, 2, 3, 5, 12, 19, 20 |
| 13 | E1-4 | R1 reference programs (plan 9.9), the statements and samples of problems 12 and 13, scripts/add_problem.py, E1Port.publish_problems() | E1-3 | S | light | 6, 7, 12, 13, 17, 19 |
| 14 | C-4 | the lab evaluation and the baseline's lab-exam scenario (plan 16.2) on Docker, the README with section 20's runbooks and deployment notes, scripts/backup.sh; a browser demo with real code | C-1, C-5b, E1-4 | M | middle; core for what it changes in app/ | 1, 13, 20 |
| 15 | X-1 | cancel (FR-10, plan 9.7) | C-4 | S | core | 17, 19, 20 |
| 16 | E4-9 | the bank API (filters, status, submissions, GET /api/jobs/{id}/first_failing) and the practice sittings view | E4-8 | M | middle | 6, 7, 14, 16, 17, 19 |
| 17 | C-2 | bank list, problem page, playground, practice pages, my jobs and job detail, on C-5a's workspace; split like C-5 if it cannot hold to about a day | E4-9 | L | middle | 6, 7, 11, 14, 18, 19 |
| 18 | C-3 | the admin console; the job log for faculty and administrators with its filters and its CSV export, and a job's page; each role on its own page after login; jobs.language and attempts.peak_ram_mib (D-316, D-317; the system monitor came with the review pages) | E4-2+3, E4-4 | L | middle | 15, 16, 17, 18, 19 |
| 19 | X-4+6 | one KPI run per NFR (plan 13, trimmed), the simulated lab evaluation of section 15 (300 students, a last-minute burst, a reconnect storm), the report | C-4 | M | light | 15, 20 |
| 20 | Q-3 | the final audit, mainly security | 1 to 19 | M | the audit | all |
| | **Final demo** (20 slices) | | | | | |

**Should** (section 10 has the order)

| Slice | Builds | Needs | Size | Kind | Reads |
| --- | --- | --- | --- | --- | --- |
| X-3 | faculty authoring: problems (statement, samples, cases, limits, tags, difficulty, a reference solution with suggested limits) and evaluation setup (problems with points and order, window, languages, roster, IP range, preview as a student, publish); until then scripts/add_problem.py and scripts/add_evaluation.py | C-4 | L | middle | 6, 12, 13, 14, 16, 17, 18, 19 |
| I-1 | interactive Runs: a live terminal in the playground over a WebSocket of its own, the program under a pseudo-terminal in the same sandbox; one session a student, an idle timeout, a session cap, CPU time limited apart from waiting time, a small CPU booking that may use idle cores and never more than one; own work only, never in evaluations (D-336, proposal) | C-2 | L | core | 7, 12, 17, 18, 19 |
| N-1 | the notebook, simplest version (section 8) | C-4 | L | middle | 3, 8, 12, 17, 18, 19 |
| N-2 | figures, log streaming, .ipynb, dataset upload and output download | N-1 | M | middle | 3, 8, 12, 17, 18, 19 |
| X-7 | GPU jobs on the lab PC: the GPU profile and pinning; the python_ml import scan of section 12, moved from E2-7 (D-197) | E1-3 | M | core | 3, 12, 21 |
| X-2 | the health guard (plan 10.8), with a pause on low free disk (section 20) | C-1 | S | core | 15, 20 |
| X-5 | TLS; log rotation moved to C-1 | C-4 | S | core | 1 |
| W-2 | the Windows server program, with O-1's backup, restore and update as buttons and E4-10's setup code | C-3, O-1 | M | middle | 1, 18 |

**For the product** (D-356: the slices are owner decisions, every number and mechanism in them a proposal that the
slice's own plan settles; docs/plans/product-slices.md says what was missing)

| Slice | Builds | Needs | Size | Kind | Reads |
| --- | --- | --- | --- | --- | --- |
| E4-10 | accounts, server side, by section 19's rules: names and classes; sign up, change of password, personal codes; the staff routes with the class list's import; the first administrator of a new install; db/seed.sql split into what every install needs and the demo data, which is loaded only when asked for | C-1c | L | core | 16, 17, 19, 21, 23 |
| C-6 | the pages for it: sign up, first setup, my account, people and classes; names beside the USN in the job log, the console and a job's page | E4-10 | M | middle | 18, 19 |
| K-1 | the starter problems: about 40 original ones over the usual topics, each with a statement, samples, hidden cases, limits, tags, a difficulty and a reference solution in every language, all of them run through the judge | X-3 | M | light | 6, 12 |
| B-5 | the copy check after a lab evaluation, moved up from section 24: pairs of similar final submissions side by side for the evaluation's faculty to judge; it never marks anyone by itself | C-5b, X-3 | M | middle | 13, 19, 21, 24 |
| O-1 | backup, restore and updates: a backup every night and before each update, to a second disk or a USB drive; a restore that a test proves; numbered changes of the schema, applied at the start after a backup, so that a new version keeps the data; a server older than its database refuses to start | C-4 | L | core | 16, 20 |
| R-1 | the release: the product's name and logo set in one place, and a version number on the pages and in the log; short guides for a student, a teacher and an administrator; our licence and the notices of the open source parts we ship; a support file with logs, version and settings and never a password, a token or a student's code; a demo mode with sample classes, problems and a finished evaluation, for a pitch | O-1, W-2 | M | light | 1, 18 |

**Dropped** (D-369), each until a college asks for it: L-1 to L-3 (the agent on each lab PC and its discovery of the
server), W-1 (the Windows client), B-1 to B-4 and B-6 (charts of time and memory, a runtime percentile, mock tests made by
students). Q-2 was folded into each slice's reviews.

## 10. Build order and the lab PC checkpoint

- Order (owner decision, 2026-12-01, D-203): E2-7, E1-2, E4-2+3, E4-4, E4-5+6+7, C-1, E1-3, E1-4, E2-8, E4-8,
  C-5a; **the 11 December demo**, a lab evaluation in the browser with real code; then C-5b, C-3, E2-9, C-4, X-1,
  E4-9, C-2, X-4+6 and Q-3 by 18 December. The same 20 slices; every Needs column of section 9 holds in this order.
  Should: X-3, N-1, N-2, X-7, X-2, X-5, W-1, W-2. After the demo: L-1 to L-3, B-1 to B-6. (owner decision)
- The section 9 rows "Progress demo" and "Checkpoint: ready for the lab PC" no longer apply: the real sandbox (E1-3)
  and the lab PC's slices come before the 11 December demo, which replaces "the first real run is on the lab PC" and
  the checkpoint. (owner decision, 2026-12-01)
- 11 slices lead to the 11 December demo, and 20 to 18 December. (owner decision, 2026-12-01)
- Dates: the in-semester demo is 2026-12-11, at the latest 2026-12-18; the end-semester final review comes after.
  Nothing is cut, and every slice keeps its rigor. (owner decision, 2026-12-01)
- Pace: 9 slices were built from 2026-11-21 to 2026-11-27, but E2-6 alone took 3 days at full rigor; 20 slices need
  about one a day, so the map fits only if full-rigor slices hold to about a day. If the checkpoint slips, the owner
  picks what to defer. (owner decision)
- The table order of plan 14.1 is not required; every Needs column holds (D-84). This replaces D-102's order.
  (owner decision)
- Order since 2026-12-26 (D-369, docs/plans/lean-build.md section 3), which replaces the ones above; slices joined by
  "with" share one plan, one branch and one close: 1 E1-4; 2 E4-10 with C-6; 3 E2-8; 4 E4-8; 5 C-5a; 6 C-5b; 7 E2-9;
  8 C-4; 9 X-3; 10 X-1 with X-2; 11 E4-9 with C-2; 12 K-1; 13 B-5; 14 I-1; 15 E1-3b with X-7; 16 N-1 with N-2; 17 X-5
  with C-1d; 18 O-1; 19 W-2; 20 R-1; 21 X-4+6; 22 Q-3. (owner decision)
- C-1d waits for X-5 and then covers every route that exists, sign up included: it has to be there before the first
  college, not before the exam pages. E1-3b comes just before the notebook, the first slice that needs it.
  (owner decision)
- Accounts come before E2-8 because evaluations need classes and names: built after them, the exam pages, the monitor
  and the export would all be opened again. X-4+6 and Q-3 stay last, so that they cover everything. (owner decision)
- I-1 comes after C-2 (D-336, D-369), and E2-8 also builds the playground memory of D-335. (proposal)
- The final review is in the last week of January 2027 and no date drives the build: the aim is a product that
  colleges can install and run. No slice is cut. (owner decision, 2026-12-23, D-334)

## 11. Modes and sittings

Built by: E2-8 (sittings), E4-8 (API), C-5a (the lab pages), C-2 (the practice pages).

| Mode | Rule | Tag |
| --- | --- | --- |
| Lab evaluation | Faculty creates it with a fixed window. A student joins inside the window and gets one sitting that ends at closes_at plus any extension; they may end early after a confirmation and cannot rejoin unless faculty reopens them. Monitored live, with the controls of section 13. | owner decision |
| Practice evaluation | Faculty creates it with problems, a duration and an optional availability window. A student starts a sitting at any time and a timer of that duration starts; they may end early; sittings are unlimited. Faculty sees every sitting, the first and the best highlighted. Not monitored live. | owner decision |
| Problem bank | Every published problem with Run, Submit and the submission history (section 6). | owner decision |
| Playground | Code with inputs, output only, no problem (section 6). | owner decision |
| Notebook | python_ml (section 8). | owner decision |

- Priority: lab evaluation, practice evaluation, problem bank, playground, notebook. (owner decision)
- A student has at most one open sitting; joining a lab evaluation ends an open practice sitting (end reason
  replaced). Starting a practice sitting while a lab sitting is open is refused (409). (owner decision; the refusal
  proposal)
- A sitting is open while ended_at is NULL and its deadline has not passed, and every read of "open" tests both. One
  past its deadline is closed lazily (ended_at = deadline, end reason deadline) by the next write that needs it, in
  that write's transaction (section 16). (proposal)
- A lab sitting may be joined from opens_at until closes_at; its deadline is closes_at as it stands then, and every
  extension of the class moves both. (owner decision)
- A practice window bounds when a sitting may start; the deadline is started_at plus the duration, also past the
  window's end; without a window the evaluation is stored as open from its creation for 10 years, since no timestamp
  may be infinite (section 16). (owner decision; the 10 years proposal)
- Only students sit; faculty and administrators preview instead (section 13). (proposal)
- The need class of each mode is section 15's. (owner decision)

## 12. Resources: profiles and derived limits

Built by: E2-7 (profiles, validation, seed maxima), E1-2 (applies them), E1-3 (measures EXEC_ALLOWANCE_S), E1-4
(scripts/add_problem.py refuses limits above the maximum), X-3 (the reference solution), X-7 (the GPU profile on the
lab PC and the import scan, D-197).

- No user enters resources. For code_eval, code_run and python_ml the API's vector fields (cpu_millicores, ram_mib,
  vram_mib, time_limit_s) are optional: absent means the profile, present must lie between today's minimum and the
  profile's value, and the job gets the value sent. The benchmark types cpu_bound, mem_bound, gpu_bound and mixed
  keep explicit vectors. (owner decision)

| Work | CPU (millicores) | RAM (MiB) | VRAM (MiB) | Time | Tag |
| --- | --- | --- | --- | --- | --- |
| Submit (code_eval) | JUDGE_CPU_MILLICORES, 1,000 | the problem's memory_limit_mib | 0 | derived | owner decision (a fixed CPU, the problem's memory); 1,000 proposal |
| Run, C and C++ (code_run) | 1,000 | 256 | 0 | derived | owner decision (one profile per language, smallest for C and C++, then Java, then Python); values proposal |
| Run, Java | 1,000 | 384 | 0 | derived | proposal |
| Run, Python | 1,000 | 512 | 0 | derived | proposal |
| Run in the playground, any language | as above | the larger of the above and the server's allocatable memory per judge slot (4,213 on S0), fixed when it is sent | 0 | derived | owner decision (D-335, D-389); a Run of a problem keeps its language's profile |
| python_ml, CPU | 2,000 | 4,096 | 0 | 1,800 s | owner decision (a CPU or a GPU profile); values proposal |
| python_ml, GPU | 2,000 | 8,192 | 6,144 | 1,800 s | proposal |

- The profiles are Config settings (JUDGE_CPU_MILLICORES, RUN_PROFILE_C, RUN_PROFILE_CPP, RUN_PROFILE_JAVA,
  RUN_PROFILE_PY, ML_PROFILE_CPU, ML_PROFILE_GPU), with PLAYGROUND_INPUT_S (5), EXEC_ALLOWANCE_S (0.5),
  RUN_MAX_INPUTS (5) and STDIN_MAX_BYTES (1 MiB, moved out of validation.py), all in .env.example. (proposal)
- Derived time limit: time_limit_s = ceil(steps x COMPILE_TIMEOUT_S + the sum of the per-input limits +
  EXEC_ALLOWANCE_S x (steps + inputs)) + 2, where steps is 2 for Java and 1 otherwise, the per-input limits are every
  case's (Submit) or every input's (Run, section 7), and EXEC_ALLOWANCE_S covers the start of each command in the
  sandbox, measured on the lab PC by E1-3. Problem 12 (10 cases of 1,000 ms): Python Submit 48 s, Java 48 s, C 28 s;
  the playground with 5 inputs: Python 90 s, Java 76 s, C and C++ 40 s. (owner decision for the derivation; the
  formula and the values proposal)
- Seed: max_time_limit_s of code_eval and code_run is 300 (were 60 and 10). (proposal)
- A problem is refused when it is written (scripts/add_problem.py of E1-4, the authoring page of X-3) if, over the
  four languages, its largest derived Submit limit exceeds code_eval's maximum or its largest derived Run of 5
  inputs exceeds code_run's (D-201: Java's second compile step makes its limit the largest for short problems). At
  submit a job whose own derived limit exceeds its type's maximum is refused, a guard (400 problem_id "has limits
  above the maximum for <type>"). (owner decision, 2026-11-30)
- The python_ml profile is GPU when the source imports torch, tensorflow or jax, read with ast at submit from
  prog.py or from main.py of the zip; at most the first 1 MiB is parsed (inflated from the zip at most 1 MiB + 1)
  and a larger file gets the CPU profile. The request field ml_profile (cpu or gpu) overrides the choice. On a host
  with no GPU row the scan's choice falls back to CPU and an explicit gpu is refused (400 ml_profile). (owner
  decision for the scan and the override; the cap and the fallback proposal) X-7 builds the scan; until then
  python_ml gets the CPU profile unless ml_profile is gpu, which E2-7 builds (D-197). (owner decision, 2026-11-30)
- Reference solution: faculty may upload one; it runs as a code_eval job on every case, must be accepted, and
  suggests limits that faculty then adjust: time_limit_ms = the slowest case x 3, rounded up to 100 ms, at least
  500; memory_limit_mib = its peak x 2, rounded up to 64, at least 128; each case's peak is kept in its run folder.
  (owner decision for the upload and the suggestion; the factors proposal)
- memory_limit_mib is 128 to 2,048, default 256: 128 so that a JVM starts. (owner decision for the column; the
  range proposal)

## 13. Lab evaluations

Built by: E2-8 (state and controls), E4-8 (API, integrity, results, the monitor feed), E4-4 (topics), C-5a (student
pages), C-5b (the live monitor), C-4 (on Docker), E1-4 (publication to the bank), X-3 (setup pages; until then
scripts/add_evaluation.py of E2-8).

**Setup**

| Item | Rule | Tag |
| --- | --- | --- |
| Problems | its owner's own private problems that no practice evaluation holds (EV003), each with points (1 to 1,000) and an order (1 to 20) | owner decision, private problems only included (2026-11-30); the ownership rule and the ranges proposal |
| Window | opens_at and closes_at, at most 6 h while it is a draft (EV005); extensions after publishing are not capped, and a bound login session outlives its sitting (section 19) | owner decision; 6 h proposal |
| Languages | a subset of C, C++, Java and Python | owner decision |
| Classes | an evaluation may name up to 10 classes of its teacher (evaluation_classes) and is then for their students only (roster_only; they are its roster), unless open_to_all is said; a lab evaluation that names none must say open_to_all (D-393). Who belongs to a class is looked up when they join, never copied, so a student accepted a moment before is in; the monitor lists who has not started | owner decision (D-388, D-393) |
| Lab IP range | optional CIDR: joins and every evaluation request must come from it | owner decision; "every request" proposal |
| Scoring | partial (points x passed / total) or all_or_nothing, default partial | owner decision for partial marks; the setting proposal |
| Preview | faculty and administrators open the student view of a draft, without a sitting | owner decision |
| Publish | draft to published; only a published evaluation can be joined or make exam admission live | owner decision; the live rule proposal |
| Preflight | before publishing, faculty checks from a lab PC the address the server sees, the window against server_now and its time zone, the roster count, free disk, capacity and R in slots (section 20) | proposal |

**Live monitor**

- Per student: status (not started, in progress, ended, locked), solved count, score, submissions, current problem,
  last activity and flags; per problem the solve counts; the exam queue wait (the oldest queued class-1 job of the
  evaluation). (owner decision)
- Also per student the active job and its age and a "second device blocked" flag, and for the evaluation the jobs
  still judging after the deadline (section 20). (proposal)
- Pushed over the hub, coalesced per evaluation once a second; a student's row is recomputed with one indexed query
  when one of the sitting's jobs is queued or ends, by one thread (MonitorFeed, in E4) that reads the database and
  never calls E2. (owner decision for the push and the one query; the thread proposal)
- Last activity and the current problem live in E4's memory per open sitting and are dropped when it ends; after a
  restart a row shows the time of the last job. (proposal)

**Actions** (faculty on their own evaluations, administrators on any)

| Action | Effect | Tag |
| --- | --- | --- |
| Extend | everyone: closes_at and every open sitting's deadline gain n s, and the sittings that ended by the deadline write again if that leaves them 60 s; one student: that sitting alone. n is -10,800 to 10,800 and leaves nobody less than 60 s; refused after End now (undo it) and once the cases are out; a student who sits another lab evaluation is skipped and counted. More time for everybody also answers an outage. The answer counts the sittings extended, reopened and skipped | owner decision (D-389) |
| End now, and its undo | closes_at becomes now and every open sitting ends (evaluation_ended); its event keeps the old closes_at. Until the cases are out it can be undone (undo_end_now): whoever it cut off writes again with the time they had left, 60 s at least | owner decision (D-389) |
| Lock, unlock | locked_at is set or cleared; while locked, Run, Submit and draft saves are refused and the timer keeps running | owner decision |
| Reopen | a sitting that ended opens again (the same row) until its own or the class's end, whichever is later, and n s longer, with 60 s at least; refused while the student has another open sitting and once the cases are out; it clears the binding, so the student binds it again with a login | owner decision (D-389); the binding rule proposal |
| Move | ends every login session of the student (E4) and clears the binding (E2); the student's next login that opens the evaluation binds it, so an old PC cannot rebind first | owner decision; the session rule proposal |
| Give the time back | after an outage: every end that the server's absence came before, closes_at too, becomes the later of now and that end, plus the time that was lost before it; whoever ran out of time writes again, who had ended has ended; once an outage, 409 without one | owner decision (D-389) |
| Another window, or cancel | while nobody has sat it: a published evaluation moves to another window (reschedule), a draft or a published one is cancelled for good and its problems are free again | owner decision (D-388, D-389) |
| Announce | at most 1,000 characters and 20 an evaluation, pushed to its students | owner decision; the caps proposal |
| Rejudge | after the problem's cases are fixed: one new code_eval job per original submission of the problem in the evaluation, on the same payload, rejudge_of the original, class 3, outside the per-student limit and the deadline; one rejudge per problem at a time; its jobs are inserted 100 a transaction, at most 2,000, the count shown first; cancel rejudge (rejudge_cancelled) cancels its queued jobs; the student, whose jobs they are, cannot cancel them | owner decision; the job rules proposal |
| Hold or release | results_held hides the score of the end summary until released; releasing the cases is refused while a student writes, closes the window for whoever has not come, and is final: it ends the evaluation's undo, reopen and extension; events results_held, results_released and cases_released | owner decision (D-389); the event kinds proposal |
| Export CSV | one row per student: user_id, status, per problem the best verdict and score, the total | owner decision; the columns proposal |
| Publish to the bank | the evaluation's problems become bank problems, once their cases are out: an event by E2, then the change by E1, guarded by EV003 (section 16) | owner decision; the two writes proposal |
| Reserve | administrators only: exam admission stops or resumes holding the reserve for this evaluation, kept in memory until a restart (reserve_changed) | proposal |

- Every control carries a request_id made by the page; a repeat answers as the first did and applies nothing
  (evaluation_events_request_uk); end now and an extension over 30 min alert the evaluation's staff. (proposal)

**Integrity**

- A sitting is bound to the login session that started it: it stores the SHA-256 of that token, and a second device
  is refused unless faculty moves the sitting (section 19). (owner decision)
- While a lab sitting is open, the student's API serves only that evaluation: no bank, playground, notebook or old
  submissions (section 19). (owner decision)
- Tab switches, focus loss and large pastes (over 200 characters) are recorded as flags, never treated as proof; the
  page sends counts at most once per 30 s. (owner decision; 200 and 30 s proposal)
- Every control and flag is an append-only evaluation event with its actor. (owner decision)

**Robustness**

- The editor autosaves to the server: one file per sitting, problem and language, 2 s after the last edit, at
  most one save per 5 s a student, at most 64 KiB a file and 5 MiB a sitting, only for the evaluation's problems
  and languages; a student moved to another PC continues where they stopped. (owner
  decision; the numbers proposal)
- Server time is the truth: every answer that carries a deadline also carries server_now, the page counts down from
  the server's deadline with the offset it measured, and the hub's sent_at refreshes it. (owner decision)
- Logout is refused (409) while the user has an open lab sitting, and the page hides it. (proposal)
- SittingSweep, one thread in E2: every 30 s, and when a sitting ends, it closes the expired sittings (ended_at =
  deadline, end reason deadline, an end event without actor) and publishes each end after COMMIT; every control does the
  same for its evaluation first, and the lazy close of section 11 stays as the backstop. It writes until when the server
  was up, so that the next start knows an outage (section 20), and lets the hidden cases out (section 19). (proposal)
- When a sitting ends by any path, its queued Runs are cancelled; its Submits stay, since one made before the end
  counts. (proposal)

**Results**

- Per problem the best submission counts (the highest score, ties to the earliest); a rejudged submission counts with
  its newest rejudge's verdict. (owner decision; the tie and rejudge rules proposal)
- Partial marks are points x hidden cases passed / total, to two decimals; all_or_nothing gives the points only when
  every case passed; solved means every case passed. (owner decision)
- A student's own summary (solved, wrong, not attempted, score, submissions) shows when they end; with results_held
  the score waits for the release. (owner decision)
- Results are computed by query, never stored. (proposal)

## 14. Practice evaluations

Built by: E2-8, E4-8, E4-9 (the sittings view), C-2 (pages); X-3 adds the setup page.

- Faculty creates one with problems (its owner's own or bank problems; points and order as section 13), a
  duration (5 min to 6 h) and an optional
  availability window; scripts until X-3. (owner decision; the duration range proposal)
- A student starts a sitting at any time inside the window and its timer starts; they may end early; sittings are
  unlimited, one open at a time. (owner decision)
- A practice sitting's hidden cases are visible to its student once that sitting has ended. (owner decision)
- Faculty sees every sitting with its score; per student the first (earliest started) and the best (highest score,
  ties to the earlier) are highlighted. (owner decision)
- Not monitored live; no binding, no lockdown and no IP range. (owner decision for the monitoring; the rest
  proposal)
- Jobs of a practice sitting are class 2 (section 15). (owner decision)
- A problem of a lab evaluation whose cases are not released cannot be added to a practice evaluation
  (section 19). (proposal)

## 15. Scheduling

Built by: E2-7 (per-student limits), E2-8 (need class, deadline), E2-9 (exam admission), E4-4 (topics), E4-8 (the
monitor feed), C-3 (exam mode shown), X-2 (the health pause), X-4+6 (the benchmark).

**Need class** (replaces D-86)

- A job in an open lab sitting is class 1, in an open practice sitting class 2, any other job its type's
  default_need_class, which is 3 for every type: code_eval's seed default moves from 2 to 3. The class is fixed at
  submit (context section 11). (owner decision; the seed move proposal)
- The request names its sitting (sitting_id); E2 checks that the sitting is the user's, open, not locked and before
  its deadline, that its evaluation holds the problem and allows the language, and derives lab_session_id and the
  class from it. (owner decision)
- A submit after the sitting's deadline is refused (409); one made before it counts even if it is judged later. It is
  judged by when it reached the server, not by when it is stored (D-392). The check runs with the sitting row locked FOR SHARE in the insert transaction, so an extension or an end now waits for
  the submit, or the submit sees it. (owner decision; the lock proposal)

**Exam admission**

- A published lab evaluation is live from opens_at until the latest of closes_at, its latest open sitting's deadline
  and the end of its last class-1 job, so the drain after the deadline keeps class 1 first; end now ends its
  sittings, not the drain. A draft is never live, so the seed's draft session 7 leaves admission alone. (owner
  decision; the drain and the draft rule proposal)
- While one is live: the first class-1 job in arrival order that fits the free capacity goes first; classes 2 and 3
  see the free capacity minus the unused reserve, max(0, R minus what class-1 jobs hold), per CPU and RAM; the 60 s
  guard applies among classes 2 and 3 only, so a lower-class head never blocks class 1; the policy is need, and the
  administrator's choice is kept and returns once nothing is live. (owner decision)
- R is 50% of allocatable CPU and RAM, or with roster_only ceil(the distinct students of its classes / 15) judge slots
  (JUDGE_CPU_MILLICORES and the evaluation's largest memory_limit_mib each) when that is smaller, at least 2 slots; live evaluations add up, at
  most 50%. Evidence: by Little's law the class-1 jobs in service are lambda x W; with each student acting about once
  a minute at the peak (lambda = students / 60 s) and W about 4 s a job, that is students / 15, so 50% of S0, 14
  slots of 1,000 millicores, covers about 200 students at the mean. X-4+6's simulated lab evaluation measures it on
  the lab PC. (proposal)
- The reserve starts before opens_at, per job: a class 2 or 3 job may use the reserved share then only if its time
  limit plus the stop grace ends before the next opens_at. The reserve is thus free when the evaluation opens, and
  short jobs are not blocked by a fixed lead time. (owner decision for the lead; the per-job rule proposal)
- An administrator can switch the reserve off for an evaluation (section 13); exam_reserve logs every change of the
  live set and of R. (proposal)
- Cost: one read a cycle while an evaluation is live or opens within the largest max_time_limit_s (what class-1 jobs
  hold, from the open allocations, and the next opens_at); no new lock; all under E2's lock as today. queue_view()
  shows the order exam admission tries; the admission event gains exam_mode and the live evaluations. (proposal)
- A health pause (FR-04) stops every class, class 1 included; running jobs are untouched. (owner decision)

**Per-student limits**

- Per student, active meaning queued, admitted, allocated or running: a Run (code_run) is accepted only while no
  code job of the student is active, a Submit (code_eval) only while no Submit of the student is active, and at most
  one python_ml job is active. A Submit replaces its student's own queued Run: E2 cancels the Run under its lock,
  then inserts the Submit. A Run already past queued is not cancelled, since that needs the cancel of FR-10; the
  Submit is accepted beside it, as a requeue already may leave two jobs active, so a Submit is never refused
  because of its student's own Run. The page disables Run while any code job of the student is active, and Submit
  only while a Submit is active. (owner decision)
- Checked inside the insert transaction under E2's lock, which already serializes every submit (D-125), with one
  query on a partial index of active jobs: no new lock. 409 {"error": "job <id> is still running", "job_id"}.
  Faculty and administrators are not limited; rejudge jobs are not counted; a requeue may leave two active for a
  while. (proposal)
- A submit waits for E2's lock at most 3 s, then answers 503 with Retry-After, so a stalled admission cycle never
  ties up the server's 40 request threads (section 20); past 8 submits already waiting it answers 503 at once
  (D-206). A sitting's Submit waits up to 10 s, however many wait (D-392). (proposal)
- E2 reads the active-job check before it takes its lock and answers 409 at once, the check under the lock
  deciding. (proposal)
- E2Port.active_job(user, workload_type) gives that read to E4, which answers 409 before it reads an upload byte, so
  it needs workload_type before the file part; the check under E2's lock still decides (D-208). (owner decision,
  2026-12-01)
- Students are refused the benchmark types (cpu_bound, mem_bound, gpu_bound, mixed) with 403; faculty and
  administrators keep them for the KPI runs. E2's submit refuses them, and E4-2+3's role matrix too (section 23,
  row 11, D-207). (owner decision, 2026-12-01)
- A sitting's Submit that reached the server before its deadline counts even when the server turned it away: one that
  ends in a 503, a database error, a full or failing disk, or the 409 for another active Submit leaves a receipt in E2's
  memory for 120 s (behind another Submit 120 s from that one's end, 15 min at most; 20 a student), and the same file
  sent again counts as of its first arrival (D-209, D-392, D-394). The page sends it again by itself, so in a sitting
  Submit is not greyed out while another is judged (C-5a); X-4+6's last-minute burst counts every Submit turned away by
  the server's fault, target 0. (owner decision)
- In a lab sitting a student makes at most 30 Submits per problem, and the exam page shows the Submits left for each
  problem (section 19). (owner decision)

**Push, never poll**

- Results, timer changes and announcements go over the hub; nothing polls. (owner decision)
- Two one-time reads are allowed, never periodic: a page reads the sitting once when its countdown reaches zero, and
  reads a job once when it has no result by its derived limit plus 10 s. (owner decision)
- Topics: user:<user_id> (own jobs and sitting), evaluation:<id> (its students: timer, announcements, end),
  monitor:<id> (its faculty and administrators, after an ownership check), staff (alerts), system (capacity and
  admission, for the pages that subscribe: the system monitor and the notebook panel). (proposal)
- job_state events carry sitting_id: transition() returns it from the row it updates, and E2's submit event carries
  it too; a rejudge job's events carry rejudge_of. (proposal)
- Every event of a topic carries a sequence number, and a page that sees a gap refetches; the hub pings each socket,
  so a half-open connection closes and the page reconnects with backoff and jitter. (proposal)
- Fixed profiles keep concurrency and the per-job overhead predictable (CLAUDE.md, per-job cost). (owner decision)

**Benchmark**

- A simulated lab evaluation: 300 virtual students, each acting every 30 to 90 s with 3 Runs to 1 Submit, a burst in
  the last minute and a reconnect storm after a restart, and python_ml jobs filling the rest of the server in the
  background; it measures click-to-result p95, the invariant and leaks queries and deadlocks. Targets: p95 under 10 s for Run and Submit on the lab PC, no class-1 job waiting
  behind a lower class, 0 rows, 0 deadlocks. (owner decision for the benchmark; the numbers and targets proposal)

## 16. Data model draft

Built by: E2-7 (problems' columns, problem_tags, the seed maxima), C-3 (jobs.language, attempts.peak_ram_mib and the
job log's indexes), E4-10 (the accounts' tables) and E2-8 (the evaluation tables, jobs' columns and indexes, the
triggers, the demo's evaluations), all in db/schema.sql; read by E2-9, E4-8, E4-9 and X-3.

**db/schema.sql counts, not the DDL at this section's end.** That is P-1's draft of 2026-11-30, kept for its comments; E2-8
built it with ten differences, each with its reason in docs/plans/E2-8.md, section 1 (D-388).

| Tables | Owner (writes) | Tag |
| --- | --- | --- |
| lab_sessions (extended), evaluation_problems, evaluation_languages, evaluation_classes, sittings, evaluation_events; jobs.sitting_id and jobs.rejudge_of | E2 | proposal |
| problems (memory_limit_mib, difficulty, visibility), problem_tags | E1 | proposal |
| jobs.language (E2), attempts.peak_ram_mib (E1) | E2, E1 | owner decision (D-317) |
| users (name, status, a password_hash that may be empty), classes, class_members, personal_codes, account_events | E4 | owner decision (D-374, D-381) |
| none: drafts are files under DATA_DIR/drafts, and the monitor's per-sitting fields live in memory | E4 | proposal |

- E2 owns the evaluation tables because a submit locks its sitting row FOR SHARE, which needs UPDATE privilege, and a
  control and its event are one transaction, which runs as one role. (proposal)
- Every foreign key from a new table into another engine's table is RESTRICT, never CASCADE: a cascade would write
  that engine's rows around its grants (D-138). (proposal)
- Tables go from 15 to 25 and foreign keys from 17 to 39, E4-10's four tables included. The multivalued
  attributes (tags, languages) are relations (Elmasri and Navathe step 6), so 4NF holds. BCNF holds except for four
  copies that foreign keys pin to their source, as M2 pins allocation_audit.job_id: sittings.kind, jobs.lab_session_id
  and jobs.user_id beside sitting_id, and evaluation_events.lab_session_id beside sitting_id. lab_sessions_kind_uk,
  sittings_session_uk and sittings_job_uk exist only as the targets of those keys: PostgreSQL needs a unique
  constraint on exactly the referenced columns. CLAUDE.md's table count and ownership table change with E2-7 and E2-8.
  (proposal; the CLAUDE.md change owner decision)
- Accounts (E4-10; D-374, D-375, D-381). users.status is new (staff or a class list made the account, and it has no
  password yet), waiting (signed up without being on the list, can do nothing), active or blocked; the password is empty
  while an account is new, and set while it waits or is active. A user ID has one spelling: users_one_spelling_uk is
  unique over its capitals. A class has one teacher (FA001, FA002), its members are students and stay students (EV002),
  personal_codes holds the SHA-256 of at most one code a person, and account_events is append-only (AO001) and names the
  class of a sign up, a join and a leave. No users row is ever deleted. (owner decision)
- Triggers: EV001 an evaluation's problems and languages are fixed once it has a sitting, and its classes only grow;
  EV002 the members of a class and who sits are students and stay students; EV003 a problem of a lab evaluation whose
  cases are hidden (until cases_released_at is set, or the evaluation is cancelled) cannot join a practice evaluation
  or the bank, and a lab evaluation takes only private problems that no practice evaluation holds, one advisory lock a
  problem, by problem_id (D-391); EV004 a sitting needs a published evaluation, its window, unreleased cases and, with
  roster_only, one of its classes, the database sets its deadline, and a reopened sitting needs time left and
  unreleased cases; EV005 an evaluation starts as a draft, is published with at least one problem and one language
  and, with roster_only, a class, never returns to draft, is cancelled, moved or scored otherwise only while nobody
  has sat it, and its cases come out only once its window has closed and nobody writes; EV006 a rejudge judges an
  original submission again, of the same sitting, problem, user, payload and language; AO001 an evaluation event never
  changes. (owner decision, D-388)
- E2's transactions stay READ COMMITTED (app/ sets no other level): EV001 and EV004 see a row committed after their
  transaction began only at that level. (proposal)
- No timestamp is infinite, since psycopg 3 cannot load one: a practice evaluation without a window is stored as
  open from its creation for 10 years, and lab_sessions_finite_ck refuses infinity. (proposal)
- An open sitting has ended_at NULL and its deadline ahead. Every read of "open" tests both (lockdown, logout, case
  release, exam admission); a write that needs one open sitting per student first closes an expired one (ended_at
  = deadline, end reason deadline, no actor); every close writes ended_at = greatest(started_at,
  least(clock_timestamp(), deadline)), so a backward clock step cannot fail it; SittingSweep finds the expired ones
  through sittings_open_deadline_idx. (proposal)
- Rules the schema does not hold, checked by the code that writes the rows: 8 tags a problem, one rejudge per problem at
  a time (E2, under its lock), at most 20 announcements an evaluation. That an evaluation allows a job's language is a
  foreign key. (proposal)
- jobs.language is c, cpp, java or py, never empty, and py for a python_ml job; E2 writes it at submit from the stored
  file's name. attempts.peak_ram_mib is the highest measured memory among the runs or cases of an attempt that ended
  completed, in whole MiB rounded up and at most the booked memory; it is empty otherwise, and nothing is decided by
  it. (owner decision, D-317, D-319)
- Setup rewrites an evaluation's problem list by deleting and reinserting it in one transaction, so
  evaluation_problems_position_uk stays non-deferrable. (proposal)
- Publication to the bank is two writes by two engines: E4 calls e2.record_publication(), which writes one
  published_to_bank event per evaluation (a repeat writes none) and returns the problem ids, then
  e1.publish_problems(), which sets visibility bank, is idempotent and is guarded by EV003. A failure between them
  leaves the event without the change until the request is repeated. (proposal)
- jobs.lab_session_id's foreign key becomes ON DELETE RESTRICT: a job names a session only through its sitting, so
  SET NULL could only collide with jobs_sitting_session_ck (section 23, row 9). (proposal)
- docs/drafts/p1_ddl_cases.sql keeps P-1's 119 cases for this DDL (good rows, and one bad row per CHECK, unique
  index, foreign key, trigger and grant, with the SQLSTATE each expects); tests/schema has them all as tests.
  (proposal)

```sql
BEGIN;

-- E1 (E2-7): a memory limit, a difficulty and a visibility per problem; topic tags as a relation
ALTER TABLE problems
    ADD COLUMN memory_limit_mib INTEGER NOT NULL DEFAULT 256 CHECK (memory_limit_mib BETWEEN 128 AND 2048),
    ADD COLUMN difficulty       TEXT    NOT NULL DEFAULT 'medium' CHECK (difficulty IN ('easy', 'medium', 'hard')),
    ADD COLUMN visibility       TEXT    NOT NULL DEFAULT 'private' CHECK (visibility IN ('bank', 'private'));

CREATE TABLE problem_tags (
    problem_id BIGINT NOT NULL REFERENCES problems (problem_id) ON DELETE CASCADE,
    tag        TEXT   NOT NULL CHECK (tag ~ '^[a-z0-9-]{1,24}$'),
    PRIMARY KEY (problem_id, tag)
);
CREATE INDEX problem_tags_tag_idx ON problem_tags (tag, problem_id);

-- E2 (E2-8): lab_sessions become evaluations
ALTER TABLE lab_sessions DROP CONSTRAINT lab_sessions_kind_check;
ALTER TABLE lab_sessions
    ADD CONSTRAINT lab_sessions_kind_ck CHECK (kind IN ('exam', 'practice')),
    ADD COLUMN title             TEXT        NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    ADD COLUMN status            TEXT        NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published')),
    ADD COLUMN duration_s        INTEGER     CHECK (duration_s BETWEEN 300 AND 21600),
    ADD COLUMN scoring           TEXT        NOT NULL DEFAULT 'partial'
                                             CHECK (scoring IN ('partial', 'all_or_nothing')),
    ADD COLUMN roster_only       BOOLEAN     NOT NULL DEFAULT false,
    ADD COLUMN ip_range          CIDR,
    ADD COLUMN results_held      BOOLEAN     NOT NULL DEFAULT false,
    ADD COLUMN cases_released_at TIMESTAMPTZ,
    ADD COLUMN created_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    ADD CONSTRAINT lab_sessions_duration_ck CHECK ((kind = 'practice') = (duration_s IS NOT NULL)),
    ADD CONSTRAINT lab_sessions_finite_ck CHECK (isfinite(opens_at) AND isfinite(closes_at)),
    ADD CONSTRAINT lab_sessions_kind_uk UNIQUE (lab_session_id, kind);  -- only the target of sittings_evaluation_fk

CREATE TABLE evaluation_problems (
    lab_session_id BIGINT   NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE CASCADE,
    problem_id     BIGINT   NOT NULL REFERENCES problems (problem_id) ON DELETE RESTRICT,
    position       SMALLINT NOT NULL CHECK (position BETWEEN 1 AND 20),
    points         INTEGER  NOT NULL CHECK (points BETWEEN 1 AND 1000),
    PRIMARY KEY (lab_session_id, problem_id),
    CONSTRAINT evaluation_problems_position_uk UNIQUE (lab_session_id, position)
);
CREATE INDEX evaluation_problems_problem_idx ON evaluation_problems (problem_id);

CREATE TABLE evaluation_languages (
    lab_session_id BIGINT NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE CASCADE,
    language       TEXT   NOT NULL CHECK (language IN ('c', 'cpp', 'java', 'py')),
    PRIMARY KEY (lab_session_id, language)
);

CREATE TABLE evaluation_roster (
    lab_session_id BIGINT NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE CASCADE,
    user_id        TEXT   NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    PRIMARY KEY (lab_session_id, user_id)
);
CREATE INDEX evaluation_roster_user_idx ON evaluation_roster (user_id);

CREATE TABLE sittings (
    sitting_id       BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    lab_session_id   BIGINT      NOT NULL,
    kind             TEXT        NOT NULL,  -- a copy of lab_sessions.kind, pinned by sittings_evaluation_fk
    user_id          TEXT        NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    deadline         TIMESTAMPTZ NOT NULL,  -- set by EV004 at insert
    ended_at         TIMESTAMPTZ,
    end_reason       TEXT CHECK (end_reason IN ('student', 'deadline', 'faculty', 'evaluation_ended', 'replaced')),
    locked_at        TIMESTAMPTZ,
    bound_token_hash TEXT CHECK (bound_token_hash ~ '^[0-9a-f]{64}$'),
    client_ip        INET,
    CONSTRAINT sittings_evaluation_fk FOREIGN KEY (lab_session_id, kind)
        REFERENCES lab_sessions (lab_session_id, kind) ON DELETE RESTRICT,
    CONSTRAINT sittings_end_ck CHECK ((ended_at IS NULL) = (end_reason IS NULL)
                                      AND (ended_at IS NULL OR ended_at BETWEEN started_at AND deadline)),
    CONSTRAINT sittings_deadline_ck CHECK (deadline > started_at),
    CONSTRAINT sittings_exam_only_ck CHECK (kind = 'exam' OR (locked_at IS NULL AND bound_token_hash IS NULL)),
    CONSTRAINT sittings_replaced_ck CHECK (end_reason IS DISTINCT FROM 'replaced' OR kind = 'practice'),
    CONSTRAINT sittings_session_uk UNIQUE (sitting_id, lab_session_id),      -- only the target of the events' key
    CONSTRAINT sittings_job_uk UNIQUE (sitting_id, lab_session_id, user_id)  -- only the target of jobs_sitting_fk
);
CREATE UNIQUE INDEX sittings_one_open_uk ON sittings (user_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX sittings_one_exam_uk ON sittings (lab_session_id, user_id) WHERE kind = 'exam';
CREATE INDEX sittings_evaluation_idx ON sittings (lab_session_id, sitting_id);
CREATE INDEX sittings_user_idx ON sittings (user_id, sitting_id);
CREATE INDEX sittings_open_deadline_idx ON sittings (deadline) WHERE ended_at IS NULL;  -- SittingSweep

CREATE TABLE evaluation_events (
    event_id       BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    lab_session_id BIGINT      NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE RESTRICT,
    sitting_id     BIGINT,
    actor_id       TEXT        REFERENCES users (user_id) ON DELETE RESTRICT,
    kind           TEXT        NOT NULL CHECK (kind IN ('publish', 'join', 'start', 'end', 'extend', 'end_now',
                                   'undo_end_now', 'lock', 'unlock', 'reopen', 'move', 'bind', 'announce',
                                   'rejudge', 'rejudge_cancelled', 'results_held', 'results_released',
                                   'cases_released', 'flags', 'published_to_bank', 'reserve_changed')),
    detail         JSONB       NOT NULL DEFAULT '{}',
    request_id     UUID,  -- made by the page for a control, so a repeat applies once
    at             TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT evaluation_events_sitting_fk FOREIGN KEY (sitting_id, lab_session_id)
        REFERENCES sittings (sitting_id, lab_session_id) ON DELETE RESTRICT,
    CONSTRAINT evaluation_events_request_uk UNIQUE (lab_session_id, request_id),
    CONSTRAINT evaluation_events_scope_ck CHECK (
        (kind NOT IN ('join', 'start', 'end', 'lock', 'unlock', 'reopen', 'move', 'bind', 'flags')
            OR sitting_id IS NOT NULL)
        AND (kind NOT IN ('publish', 'end_now', 'undo_end_now', 'announce', 'rejudge', 'rejudge_cancelled',
                          'results_held', 'results_released', 'cases_released', 'published_to_bank',
                          'reserve_changed')
            OR sitting_id IS NULL)),
    CONSTRAINT evaluation_events_actor_ck CHECK (actor_id IS NOT NULL OR kind = 'end'),
    CONSTRAINT evaluation_events_detail_ck CHECK (
        jsonb_typeof(detail) = 'object' AND octet_length(detail::text) <= 8192
        AND (kind <> 'extend' OR (detail ? 'seconds' AND jsonb_typeof(detail -> 'seconds') = 'number'
                                  AND (detail ->> 'seconds') ~ '^-?[0-9]{1,5}$'))
        AND (kind <> 'announce' OR (detail ? 'text' AND jsonb_typeof(detail -> 'text') = 'string'))
        AND (kind <> 'flags' OR (detail ?& ARRAY['tab', 'blur', 'paste']
                                 AND jsonb_typeof(detail -> 'tab') = 'number'
                                 AND jsonb_typeof(detail -> 'blur') = 'number'
                                 AND jsonb_typeof(detail -> 'paste') = 'number'
                                 AND (detail ->> 'tab') ~ '^([0-9]{1,3}|1000)$'
                                 AND (detail ->> 'blur') ~ '^([0-9]{1,3}|1000)$'
                                 AND (detail ->> 'paste') ~ '^([0-9]{1,3}|1000)$')))
);
CREATE INDEX evaluation_events_evaluation_idx ON evaluation_events (lab_session_id, event_id);
CREATE INDEX evaluation_events_sitting_idx ON evaluation_events (sitting_id, event_id) WHERE sitting_id IS NOT NULL;
CREATE INDEX evaluation_events_announce_idx ON evaluation_events (lab_session_id, event_id) WHERE kind = 'announce';
CREATE TRIGGER evaluation_events_append_only BEFORE UPDATE OR DELETE ON evaluation_events
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- E2 (E2-8): jobs name their sitting; a rejudge names the job it judges again; a session only through its sitting
ALTER TABLE jobs DROP CONSTRAINT jobs_lab_session_id_fkey;
ALTER TABLE jobs
    ADD CONSTRAINT jobs_lab_session_id_fkey FOREIGN KEY (lab_session_id)
        REFERENCES lab_sessions (lab_session_id) ON DELETE RESTRICT,
    ADD COLUMN sitting_id BIGINT,
    ADD COLUMN rejudge_of BIGINT REFERENCES jobs (job_id) ON DELETE RESTRICT,
    ADD CONSTRAINT jobs_sitting_fk FOREIGN KEY (sitting_id, lab_session_id, user_id)
        REFERENCES sittings (sitting_id, lab_session_id, user_id) ON DELETE RESTRICT,
    ADD CONSTRAINT jobs_evaluation_problem_fk FOREIGN KEY (lab_session_id, problem_id)
        REFERENCES evaluation_problems (lab_session_id, problem_id) ON DELETE RESTRICT,
    ADD CONSTRAINT jobs_sitting_session_ck CHECK ((sitting_id IS NULL) = (lab_session_id IS NULL)),
    ADD CONSTRAINT jobs_sitting_type_ck CHECK (sitting_id IS NULL
                                               OR (type_code IN ('code_eval', 'code_run') AND problem_id IS NOT NULL)),
    ADD CONSTRAINT jobs_rejudge_ck CHECK (rejudge_of IS NULL OR (type_code = 'code_eval' AND sitting_id IS NOT NULL
                                                                 AND rejudge_of <> job_id));
CREATE INDEX jobs_sitting_idx ON jobs (sitting_id, problem_id, job_id) WHERE sitting_id IS NOT NULL;
CREATE INDEX jobs_evaluation_problem_idx ON jobs (lab_session_id, problem_id) WHERE lab_session_id IS NOT NULL;
CREATE INDEX jobs_rejudge_idx ON jobs (rejudge_of) WHERE rejudge_of IS NOT NULL;
-- E2-7 creates it without the rejudge_of clause, which E2-8 adds with the column
CREATE INDEX jobs_active_user_idx ON jobs (user_id, type_code)
    WHERE state IN ('queued', 'admitted', 'allocated', 'running') AND rejudge_of IS NULL;

-- EV001: an evaluation's problems and languages stay as they are once it has a sitting; the row lock makes a change
-- and a join (EV004's FOR SHARE) take turns
CREATE FUNCTION freeze_evaluation() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v_ids BIGINT[];
BEGIN
    IF TG_OP = 'INSERT' THEN
        v_ids := ARRAY[NEW.lab_session_id];
    ELSIF TG_OP = 'DELETE' THEN
        v_ids := ARRAY[OLD.lab_session_id];
    ELSE
        v_ids := ARRAY[OLD.lab_session_id, NEW.lab_session_id];
    END IF;
    PERFORM 1 FROM lab_sessions WHERE lab_session_id = ANY(v_ids) ORDER BY lab_session_id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM sittings WHERE lab_session_id = ANY(v_ids)) THEN
        RAISE EXCEPTION 'evaluation % has sittings: its problems and languages are fixed', v_ids
            USING ERRCODE = 'EV001';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER evaluation_problems_fixed BEFORE INSERT OR UPDATE OR DELETE ON evaluation_problems
    FOR EACH ROW EXECUTE FUNCTION freeze_evaluation();
CREATE TRIGGER evaluation_languages_fixed BEFORE INSERT OR UPDATE OR DELETE ON evaluation_languages
    FOR EACH ROW EXECUTE FUNCTION freeze_evaluation();

-- EV002: roster and sitting users are students, and a student with such rows stays one (as FA001 and FA002)
CREATE FUNCTION require_student() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM users WHERE user_id = NEW.user_id AND role = 'student') THEN
        RAISE EXCEPTION '%.user_id must be a student, got %', TG_TABLE_NAME, NEW.user_id USING ERRCODE = 'EV002';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER evaluation_roster_student BEFORE INSERT OR UPDATE OF user_id ON evaluation_roster
    FOR EACH ROW EXECUTE FUNCTION require_student();
CREATE TRIGGER sittings_student BEFORE INSERT ON sittings
    FOR EACH ROW EXECUTE FUNCTION require_student();

CREATE FUNCTION keep_student_role() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF OLD.role = 'student' AND NEW.role <> 'student' AND (
           EXISTS (SELECT 1 FROM evaluation_roster WHERE user_id = OLD.user_id)
        OR EXISTS (SELECT 1 FROM sittings WHERE user_id = OLD.user_id)) THEN
        RAISE EXCEPTION 'user % has roster or sitting rows and must stay a student', OLD.user_id
            USING ERRCODE = 'EV002';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER users_keep_student BEFORE UPDATE OF role ON users
    FOR EACH ROW EXECUTE FUNCTION keep_student_role();

-- EV003: a lab evaluation's cases stay hidden until 15 min after it closes with every sitting ended (the windows of
-- undo end now and of reopening by extension), or until they are released (draft lab evaluations count); its
-- problems join no practice evaluation and not the bank before then, and a lab evaluation takes only private
-- problems that no practice evaluation holds
CREATE FUNCTION cases_hidden(p_problem_id BIGINT) RETURNS boolean LANGUAGE sql
SET search_path = public, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1
        FROM evaluation_problems ep
        JOIN lab_sessions s ON s.lab_session_id = ep.lab_session_id
        WHERE ep.problem_id = p_problem_id AND s.kind = 'exam' AND s.cases_released_at IS NULL
          AND (s.closes_at + interval '15 minutes' > clock_timestamp()
               OR EXISTS (SELECT 1 FROM sittings t
                          WHERE t.lab_session_id = s.lab_session_id AND t.ended_at IS NULL
                            AND t.deadline > clock_timestamp())))
$$;
CREATE FUNCTION guard_bank() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF cases_hidden(NEW.problem_id) THEN
        RAISE EXCEPTION 'problem % belongs to a lab evaluation whose cases are hidden', NEW.problem_id
            USING ERRCODE = 'EV003';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER problems_bank_guard BEFORE UPDATE OF visibility ON problems
    FOR EACH ROW WHEN (NEW.visibility = 'bank' AND OLD.visibility <> 'bank') EXECUTE FUNCTION guard_bank();
CREATE FUNCTION guard_evaluation_problem() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v_kind TEXT := (SELECT kind FROM lab_sessions WHERE lab_session_id = NEW.lab_session_id);
BEGIN
    IF v_kind = 'practice' AND cases_hidden(NEW.problem_id) THEN
        RAISE EXCEPTION 'problem % belongs to a lab evaluation whose cases are hidden', NEW.problem_id
            USING ERRCODE = 'EV003';
    END IF;
    IF v_kind = 'exam' AND (
           EXISTS (SELECT 1 FROM problems WHERE problem_id = NEW.problem_id AND visibility = 'bank')
        OR EXISTS (SELECT 1 FROM evaluation_problems ep JOIN lab_sessions s ON s.lab_session_id = ep.lab_session_id
                   WHERE ep.problem_id = NEW.problem_id AND s.kind = 'practice')) THEN
        RAISE EXCEPTION 'problem % is public: a lab evaluation takes only private problems no practice evaluation holds',
            NEW.problem_id USING ERRCODE = 'EV003';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER evaluation_problems_guard BEFORE INSERT OR UPDATE ON evaluation_problems
    FOR EACH ROW EXECUTE FUNCTION guard_evaluation_problem();

-- EV004: a sitting needs a published evaluation, its window and its roster; the database sets its deadline; a
-- reopened sitting needs time left. FOR SHARE makes a join or a reopen and an extend or an end now (UPDATEs of the
-- evaluation's row) take turns.
CREATE FUNCTION sitting_rules() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v lab_sessions%ROWTYPE;
BEGIN
    SELECT * INTO v FROM lab_sessions WHERE lab_session_id = NEW.lab_session_id FOR SHARE;
    IF TG_OP = 'INSERT' THEN
        IF v.status <> 'published' OR clock_timestamp() < v.opens_at OR clock_timestamp() >= v.closes_at THEN
            RAISE EXCEPTION 'evaluation % is not open for a new sitting', NEW.lab_session_id USING ERRCODE = 'EV004';
        END IF;
        IF v.roster_only AND NOT EXISTS (SELECT 1 FROM evaluation_roster
                                         WHERE lab_session_id = NEW.lab_session_id AND user_id = NEW.user_id) THEN
            RAISE EXCEPTION 'user % is not on the roster of evaluation %', NEW.user_id, NEW.lab_session_id
                USING ERRCODE = 'EV004';
        END IF;
        IF v.kind = 'exam' THEN
            NEW.deadline := v.closes_at;
        ELSE
            NEW.deadline := NEW.started_at + make_interval(secs => v.duration_s);
        END IF;
    ELSIF NEW.deadline <= clock_timestamp() THEN
        RAISE EXCEPTION 'sitting % would reopen with no time left', NEW.sitting_id USING ERRCODE = 'EV004';
    ELSIF v.cases_released_at IS NOT NULL THEN
        RAISE EXCEPTION 'evaluation % has released its cases: no sitting reopens', NEW.lab_session_id
            USING ERRCODE = 'EV004';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER sittings_rules BEFORE INSERT ON sittings
    FOR EACH ROW EXECUTE FUNCTION sitting_rules();
CREATE TRIGGER sittings_reopen BEFORE UPDATE OF ended_at ON sittings
    FOR EACH ROW WHEN (OLD.ended_at IS NOT NULL AND NEW.ended_at IS NULL) EXECUTE FUNCTION sitting_rules();

-- EV005: an evaluation's life: created as a draft (a lab one spans at most 6 h while it is one), published with a
-- problem and a language, never back to draft, its scoring fixed once it has sittings
CREATE FUNCTION evaluation_rules() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' AND NEW.status <> 'draft' THEN
        RAISE EXCEPTION 'an evaluation is created as a draft' USING ERRCODE = 'EV005';
    END IF;
    IF NEW.status = 'draft' AND NEW.kind = 'exam' AND NEW.closes_at > NEW.opens_at + interval '6 hours' THEN
        RAISE EXCEPTION 'a lab evaluation spans at most 6 hours' USING ERRCODE = 'EV005';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'published' AND NEW.status = 'draft' THEN
            RAISE EXCEPTION 'evaluation % is published and cannot return to draft', OLD.lab_session_id
                USING ERRCODE = 'EV005';
        END IF;
        IF OLD.status = 'draft' AND NEW.status = 'published' AND (
               NOT EXISTS (SELECT 1 FROM evaluation_problems WHERE lab_session_id = NEW.lab_session_id)
            OR NOT EXISTS (SELECT 1 FROM evaluation_languages WHERE lab_session_id = NEW.lab_session_id)) THEN
            RAISE EXCEPTION 'evaluation % needs a problem and a language to be published', NEW.lab_session_id
                USING ERRCODE = 'EV005';
        END IF;
        IF NEW.scoring <> OLD.scoring AND EXISTS (SELECT 1 FROM sittings WHERE lab_session_id = OLD.lab_session_id) THEN
            RAISE EXCEPTION 'evaluation % has sittings: its scoring is fixed', OLD.lab_session_id
                USING ERRCODE = 'EV005';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER lab_sessions_rules BEFORE INSERT OR UPDATE ON lab_sessions
    FOR EACH ROW EXECUTE FUNCTION evaluation_rules();

-- EV006: a rejudge judges an original submission again: the same sitting, problem, user and payload
CREATE FUNCTION rejudge_rules() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM jobs o
                   WHERE o.job_id = NEW.rejudge_of AND o.type_code = 'code_eval' AND o.rejudge_of IS NULL
                     AND o.sitting_id = NEW.sitting_id AND o.problem_id = NEW.problem_id
                     AND o.user_id = NEW.user_id AND o.payload_path = NEW.payload_path) THEN
        RAISE EXCEPTION 'job % must judge again an original submission of its sitting, problem, user and payload',
            NEW.job_id USING ERRCODE = 'EV006';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER jobs_rejudge BEFORE INSERT ON jobs
    FOR EACH ROW WHEN (NEW.rejudge_of IS NOT NULL) EXECUTE FUNCTION rejudge_rules();

-- Grants: reads open to every engine; writes to the owner, by column where a column must not be written
GRANT SELECT ON problem_tags, evaluation_problems, evaluation_languages, evaluation_roster, sittings,
                evaluation_events TO orch_app, e1_role, e2_role, e3_role, e4_role;
GRANT INSERT, UPDATE, DELETE ON problem_tags TO e1_role;
GRANT INSERT, UPDATE, DELETE ON evaluation_problems, evaluation_languages, evaluation_roster TO e2_role;
GRANT INSERT (lab_session_id, kind, user_id, bound_token_hash, client_ip) ON sittings TO e2_role;
GRANT UPDATE (deadline, ended_at, end_reason, locked_at, bound_token_hash, client_ip) ON sittings TO e2_role;
GRANT INSERT (lab_session_id, sitting_id, actor_id, kind, detail, request_id) ON evaluation_events TO e2_role;

COMMIT;
```

- Seed (db/seed.sql, and the evaluations in db/demo.sql; every evaluation is created as a draft, given its problems and languages, then published, as
  EV005 asks): code_eval gets default_need_class 3 and max_time_limit_s 300, code_run max_time_limit_s 300 (E2-7).
  Problem 12 stays private (easy; tags arrays and math), since EV003 keeps a lab evaluation's problems out of the
  bank and of practice evaluations; session 7 is the lab evaluation of context section 12's sample, a draft with a
  window of now minus 1 h to now plus 5 h, problem 12 for 100 points and the four languages, published by the tests
  and the demo script that need it. E2-8 adds problem 13, a bank problem ("Maximum of N integers", easy, tags arrays,
  with 5 cases in seed_data/problems/13), and session 8, a published practice evaluation open from the seed's time
  for 10 years, 3,600 s, problem 13 for 100 points and the four languages. (proposal)

## 17. API

Built by: E4-2+3, E4-4 (WebSocket), E4-8, E4-9, E4-10 (accounts and classes), X-1, X-3, N-1; the port methods by E2-7,
E2-8, E2-9 and E1-4.

- Each endpoint serves an owner decision of sections 6, 7 and 11 to 15; its path, fields and status codes are
  proposals. Every route has a lockdown class of section 19: always, evaluation or blocked. (proposal)
- Errors: 400 {field, error}, 401, 403 (role, roster, IP range, binding, lockdown), 404, 409, 413, 429, 503 with
  Retry-After, and 507 when the disk is full; ApiError maps to its status, anything else to a 500 that never echoes
  the exception (plan 10.2). (proposal)
- Every control request carries request_id, a UUID made by the page; a repeat answers as the first did and applies
  nothing (section 13). (proposal)
- Plan 10.2's GET /api/lab_sessions and POST /api/lab_sessions, and its unfiltered GET /api/problems and POST
  /api/problems, are superseded by these routes. (proposal)

| Endpoint | Who; class | Does | Answers | Slice | Tag |
| --- | --- | --- | --- | --- | --- |
| POST /api/auth/login | public; always | plan 10.1, throttled (section 19) | 200 {token, role, user_id}; 400 a password over 72 bytes; 401, an account without a password included; 403 the right password of a waiting or blocked account; 429 | E4-2+3, E4-10 | proposal |
| POST /api/auth/logout | any; always | ends the login session | 204; 409 while a lab sitting is open | E4-2+3 | proposal |
| GET /api/me | any; always | the user and the open sitting | 200 {user_id, role, name, sitting (sitting_id, lab_session_id, kind, deadline) or null, server_now} | E4-2+3, E4-8, E4-10 | proposal |
| GET /api/setup, POST /api/setup {code, user_id, name, password} | public; always | whether the server still needs its first administrator; makes them, with the code from the server's window | 200 {needed}; 201 as login; 400; 401 wrong code; 409 an administrator or this ID exists; 429 | E4-10 | owner decision (D-357); the shape proposal |
| POST /api/auth/signup {user_id, class_code, password} | public; always | on the class's list: works at once and is logged in; on no list: waits for the teacher | 201 {status: active, token, role, user_id} or {status: waiting, user_id}; 400; 409 taken, has a personal code, on another class's list only (D-382), or the waiting places are full; 429 | E4-10 | owner decision (D-357, D-382); the shape proposal |
| POST /api/auth/code {user_id, code, password} | public; always | a personal code sets the password, and logs in | 200 as login; 400; 401 one text for wrong, used, expired and unknown; 429 | E4-10 | owner decision (D-357); the shape proposal |
| PUT /api/me/password {old_password, password} | any; blocked | a new password; ends the user's other logins | 204; 400; 429 | E4-10 | owner decision (D-357); the shape proposal |
| GET /api/classes, POST {name} | teachers their own, administrators all; making one, teachers; blocked | the classes with their counts; a new class | 200; 201; 409 the same name, or 50 classes | E4-10 | owner decision (D-357); the shape proposal |
| GET /api/classes/{id}, PUT {name} | its teacher, administrators; blocked | its students and those who wait, each with name, state, when and from which address; rename | 200; 404; 409 | E4-10 | as above |
| POST /api/classes/{id}/list (the CSV file itself) | as above | everybody on the list joins; nobody is taken out, no opened account is changed (section 19) | 200 {added, already, new_accounts, accepted, names_kept, not_in_file, read_as}; 400 naming the line; 409 over 500; 413 | E4-10 | as above |
| POST /api/classes/{id}/members {user_id, name}, DELETE /api/classes/{id}/members/{user_id} | as above | one student in; one out, whose account stays | 200; 204; 404 | E4-10 | as above |
| POST and DELETE /api/classes/{id}/signup | as above | opens the sign up with a new class code for 2 hours; ends it | 200 {class_code, ends_at}; 204 | E4-10 | as above |
| GET /api/people?q=&role=&status=&after=, POST /api/people {user_id, name, role} | administrators; blocked | the accounts, 50 a page by ID; a new teacher or administrator with a personal code to hand over, also under an ID that only a sign up holds (D-376) | 200; 201 {user_id, code, expires_at}; 409 with the reason | E4-10 | as above |
| GET /api/people/{user_id}, PUT {name} | a teacher of one of their classes, administrators; blocked | the account, its classes and its last 50 events, a teacher without what belongs to another teacher's class (D-380); a corrected name | 200; 404 | E4-10 | owner decision (D-380) |
| POST /api/people/{user_id}/accept {name?}, /refuse | the teacher of the class whose code was used, administrators; blocked | in the class and active; or new again, without a password | 200; 400 the name is missing; 404; 409 not waiting | E4-10 | owner decision (D-357, D-375) |
| POST /api/people/{user_id}/code | a teacher of one of their classes or, while they wait, of the class whose code was used (D-383), administrators; never for oneself; blocked | a personal code, shown this once; the old password and every login end at once | 201 {code, expires_at}; 409 blocked | E4-10 | owner decision (D-375, D-383) |
| POST /api/people/{user_id}/block, /unblock | administrators; blocked | ends every login, live page and open code, and a teacher's open sign ups (D-384); back to active or new | 200; 409 waiting, or the last administrator | E4-10 | owner decision (D-375, D-384) |
| POST /api/jobs | any; blocked, evaluation with sitting_id | e2.active_job before any file part is read (409 at once), then e2.submit; multipart: workload_type before the file parts, problem_id, sitting_id, source, input_1 to input_5 (files), sample_1 to sample_5, ml_profile, and the optional cpu_millicores, ram_mib, vram_mib, time_limit_s | 201 {job_id, state, need_class}; 400; 403; 409 {error, job_id} for an active job; 409 ended, locked or past the deadline, or over 30 Submits for the problem in a lab sitting; 429 over the per-user rate; 503 when python_ml validations are busy or E2's lock waits over 3 s | E4-2+3, E4-8 | proposal |
| GET /api/jobs?owner=me or all&before= and the filters user_id, language, problem_id, state, since, until | own; faculty and administrators all; blocked | 50 a page, newest first, each with its language, problem title, outcome, times, resources, peak memory and why its last attempt ended, for staff with its student's name (E4-10); an unknown or malformed parameter is refused (D-324) | 200; 400; 403 owner=all for a student | E4-2+3, C-3 | owner decision (D-316); the shape proposal |
| GET /api/jobs.csv with the same filters | faculty and administrators; blocked | the jobs the filters match, newest first, as a file (D-326) | 200 text/csv; 400 over 10,000 jobs; 403; 503 with Retry-After while another export runs | C-3 | owner decision (D-316); the caps proposal |
| GET /api/jobs/{id} | owner, faculty, administrators; evaluation for the open sitting's jobs | the job with history, attempts, case verdicts and compile log | 200; 404 | E4-2+3 | proposal |
| GET /api/jobs/{id}/first_failing | the job's owner; blocked | for the owner's own bank job outside a sitting that was not accepted: the first failing case and the program's output, from the job's own test results, each cut at 4 KiB | 200; 404 | E4-9 | proposal |
| GET /api/jobs/{id}/run | as above | result.json of section 7, only once the attempt has started (D-150) | 200; 404 | E4-2+3 | proposal |
| GET /api/problems?tag=&difficulty=&status=&before= | any; blocked | bank problems with the user's status and best verdict | 200 | E4-9 | proposal |
| GET /api/problems/{id} | a bank problem for anyone; a private one inside its sitting (evaluation) and for staff | statement, samples, limits, tags, difficulty | 200; 404 for a private problem elsewhere | E4-2+3 | proposal |
| GET /api/problems/{id}/submissions | own; blocked | own code_eval jobs outside sittings | 200 | E4-9 | proposal |
| GET /api/problems/{id}/cases/{case_no} | section 19's practice, lab and staff rows | input and expected output, each cut at 4 KiB | 200; 404 for every refusal | E4-8 | proposal |
| GET /api/resources, GET /api/queue | any; blocked | plan 10.2 | 200 | E4-2+3 | proposal |
| GET /api/admin/workers | administrators; blocked | every live worker and those lost in the last hour: job, attempt, last heartbeat, status; at most 200 | 200; 403 | C-3 | proposal (D-322) |
| PUT /api/admin/policy, GET /api/admin/status | administrators; faculty for the status; blocked | e2.set_policy, e2.admission_state(); the status also carries watchdog_s, the seconds since the watchdog's last look (null while none runs), and alerts, the whole list that staff pages get (C-1c, D-359) | 200; 400; 403 | E4-2+3; C-1c | proposal; the two fields owner decisions |
| POST /api/admin/resume | administrators; blocked | ends a pause of admission: asks what the server's start asks of Docker (e1.check_sandboxes, outside E2's lock), then e2.resume_admission(); nothing when nothing is paused (D-360) | 200 {paused: false}; 403; 409 with the reason while no program can start, and admission stays paused; 503 while another resume asks | C-1c | owner decision (D-360); the 503 proposal |
| POST /api/jobs/{id}/cancel | owner, administrators; blocked | plan 10.2 | 202; 403; 404; 409 | X-1 | proposal |
| GET /api/evaluations | everyone; evaluation (only the open one while a lab sitting is open) | students: published evaluations they may join or start; faculty: their own; administrators: all | 200 [{lab_session_id, title, kind, opens_at, closes_at, duration_s, status, my_sitting}] | E4-8 | proposal |
| POST /api/evaluations/{id}/sittings | students; always | e2.join (lab) or e2.start (practice), with the token's hash and the client's address | 201 {sitting_id, deadline, server_now}; 403 roster or IP range; 409 already joined, outside the window, a lab sitting open, a draft | E4-8 | proposal |
| GET /api/sittings/{id} | its student (bound), the evaluation's faculty, administrators; evaluation | the sitting; problems (order, points, title); languages; deadline and server_now; locked; announcements; own verdicts; the Submits left for each problem | 200; 403 | E4-8 | proposal |
| POST /api/sittings/{id}/end | its student; evaluation | e2.end_sitting | 200 with the summary | E4-8 | proposal |
| GET, PUT /api/sittings/{id}/drafts/{problem_id}/{language} | its student (bound, not locked), readable by the evaluation's faculty and administrators; evaluation | the draft file | 200; 204; 409 locked or ended; 413 over 64 KiB; 429 within 5 s; 507 when the disk is full | E4-8 | proposal |
| POST /api/sittings/{id}/flags | its student; evaluation | e2.record_flags with counts {tab, blur, paste} | 204; 429 | E4-8 | proposal |
| GET /api/sittings/{id}/summary, GET /api/sittings/{id}/jobs | its student, the evaluation's faculty, administrators; evaluation | section 13's summary; the sitting's jobs | 200 | E4-8 | proposal |
| GET /api/evaluations/{id}/monitor | its faculty, administrators | rows, solve counts, queue wait, server_now; then the hub's monitor topic | 200; 403 | E4-8 | proposal |
| POST /api/evaluations/{id}/extend {seconds, user_id?}, POST /api/evaluations/{id}/end | as above | e2.extend, e2.end_now | 200 {closes_at, extended, reopened, skipped}, 200 {ended}; 400; 409 | E4-8 | proposal |
| POST /api/evaluations/{id}/time_back | as above | e2.give_time_back, after an outage | 200 as extend; 409 without an outage | E4-8 | owner decision (D-389) |
| PUT /api/evaluations/{id}/window {opens_at, closes_at}, POST /api/evaluations/{id}/cancel | as above | e2.reschedule, e2.cancel_evaluation, while nobody has sat it | 200; 400; 409 | E4-8 | owner decision (D-389) |
| POST /api/evaluations/{id}/end/undo | as above | e2.undo_end_now, until the cases are out | 200 as extend; 409 | E4-8 | owner decision (D-389) |
| GET /api/evaluations/{id}/preflight | as above | the address the server sees, the window with server_now and its time zone, the roster count, free disk, capacity, R in slots and the time sync | 200 | E4-8 | proposal |
| POST /api/sittings/{id}/lock, /unlock, /move, /reopen {seconds?} | the evaluation's faculty, administrators | e2.lock_sitting, unlock_sitting, move, reopen | 200; 409 | E4-8 | proposal |
| POST /api/evaluations/{id}/announcements {text} | its faculty, administrators | e2.announce | 201; 400; 409 over 20 | E4-8 | proposal |
| POST /api/evaluations/{id}/rejudge {problem_id} | as above | e2.rejudge | 202 {job_ids}; 409 one in progress or over 2,000 jobs | E4-8 | proposal |
| POST /api/evaluations/{id}/rejudge/cancel {problem_id} | as above | e2.cancel_rejudge | 200 {cancelled} | E4-8 | proposal |
| PUT /api/evaluations/{id}/reserve {on} | administrators | e2.set_reserve | 200 | E4-8 | proposal |
| PUT /api/evaluations/{id}/release {results, cases} | as above | e2.release_evaluation | 200; 409 while a student writes | E4-8 | proposal |
| GET /api/evaluations/{id}/results.csv | as above | streamed | 200 text/csv | E4-8 | proposal |
| POST /api/evaluations/{id}/publish_problems | as above | e2.record_publication, then e1.publish_problems | 200; 409 cases not released | E4-8 | proposal |
| GET /api/evaluations/{id}/sittings | as above | every sitting with its score, the first and the best marked | 200 | E4-9 | proposal |
| POST and PUT /api/evaluations, POST /api/evaluations/{id}/publish, GET /api/evaluations/{id}/preview, POST and PUT /api/problems | faculty | setup and authoring with the reference solution (sections 12 and 13) | 200; 201; 400 | X-3 | proposal |
| GET /api/notebooks, GET, PUT and DELETE /api/notebooks/{name} | own; blocked | notebook files (section 8) | 200; 204; 404 | N-1 | proposal |
| WS /ws/events | after auth | plan 10.4's auth within 5 s; {"type": "subscribe", "topic": "monitor" or "system", "id"}; at most 4 KiB a message and 10 a second | hello, then the topics of section 15 | E4-4 | proposal |

**Port methods** (app/common/ports.py; each runs outside a transaction and publishes after COMMIT, invariant 3)

| Method | Does | Slice | Tag |
| --- | --- | --- | --- |
| E2Port.admission_state() | paused, reason, policy, in_doubt, and the ages of E2's lock and of the last cycle; from E2-9 also exam_mode, the live evaluations and R | E2-7, E2-9 | proposal |
| E2Port.active_job(user, workload_type) | read-only: the job a new job of the user would collide with (section 15), or none; E4 calls it before it reads an upload byte (D-208) | E2-7 | owner decision |
| E2Port.join(user, lab_session_id, token_hash, client_ip), E2Port.start(user, lab_session_id) | create a sitting (section 11) | E2-8 | proposal |
| E2Port.end_sitting(sitting_id, by); extend(lab_session_id, seconds, by, request_id, user_id=None), give_time_back(lab_session_id, by, request_id), end_now(...), undo_end_now(...), reschedule(lab_session_id, opens_at, closes_at, by, request_id), cancel_evaluation(...) | section 13; Extended(closes_at, extended, reopened, skipped) for whatever gives time | E2-8 | proposal |
| E2Port.lock_sitting(sitting_id, by, request_id), unlock_sitting(...), move(...), reopen(sitting_id, by, request_id, seconds=0), bind(sitting_id, token_hash) | sections 13 and 19 | E2-8 | proposal |
| E2Port.announce(lab_session_id, text, by, request_id), rejudge(lab_session_id, problem_id, by, request_id) -> job ids, cancel_rejudge(...), release_evaluation(lab_session_id, results, cases, by, request_id), record_flags(sitting_id, counts) | section 13 | E2-8 | proposal |
| E4Port.sittings_ended(user_ids) | closes the sockets of those whose lab sitting ended; E4-8 adds the end of their bound logins | E2-8, E4-8 | proposal |
| E2Port.set_reserve(lab_session_id, on, by) | the reserve switch, in memory (section 15) | E2-9 | proposal |
| E2Port.record_publication(lab_session_id, by) -> problem ids | the published_to_bank event, once per evaluation; refuses while the cases of one of its problems are hidden, here or in another lab evaluation | E2-8 | proposal |
| E1Port.check_sandboxes() | read-only: asks the runner what the server's start asks (Docker answers, on cgroup version 2, the image is there); ApiError 409 in its words while no program can start; up to 20 s, so never under a lock | C-1c | owner decision (D-360) |
| E1Port.publish_problems(problem_ids, by) | visibility bank for all of them, or NotFound for an unknown id and none; idempotent; from E2-8 EV003 refuses a problem of a lab evaluation whose cases are hidden | E1-4 | proposal |

## 18. Pages

Built by: C-5a, C-5b, C-2, C-3, C-6, X-3, N-1, N-2; W-2 shows the administrators' in a native window.

| Page | Users | What | Slice | Tag |
| --- | --- | --- | --- | --- |
| index.html, login | everyone | user_id and password; the token in sessionStorage, in localStorage while a lab sitting is open (section 19); students go to their open sitting or the evaluation list, faculty and administrators to their evaluations | C-5a | owner decision; the storage proposal |
| signup.html | public | USN, code and a new password twice; one field for both codes: 8 characters sign up with the class's code, 12 are a personal code. Then the playground, or "your teacher has to accept this account" | C-6 | owner decision (D-357); the one field proposal |
| setup.html | public | the first administrator, with the code from the server's window; says so once the server is set up | C-6 | owner decision (D-357) |
| account.html | everyone | name, ID and role; a new password, which ends the other logins | C-6 | owner decision (D-357) |
| classes.html, class.html?id= | teachers their own, administrators all | the classes with how many have signed up and who waits; one class: its code across the panel for the projector over a bar that fills with sign ups, read again every 5 s while it is open; who waits, with Accept and Refuse; the students with state, time and address; the class list, one student in or out, a personal code | C-6 | owner decision (D-357); the panel proposal |
| people.html, person.html?id= | administrators; person.html also a teacher for the students of their classes | every account by ID, name, role and state, and a new teacher or administrator; one account with its classes and history, its name, a personal code, block and unblock | C-6 | owner decision (D-357, D-380) |
| evaluations.html | everyone | students: the published evaluations they may join or start; faculty and administrators: their evaluations with monitor links | C-5a | owner decision |
| exam.html?sitting= | the sitting's student | problem tabs; statement; editor with server drafts; Run with samples and custom inputs; Submit; results per input and per case; the server's countdown; announcements; end early after a confirmation; the summary; offline and "not saved" banners; a warning 2 minutes before the deadline; the Submits left for each problem | C-5a | owner decision; the banners and the warning proposal |
| monitor.html?evaluation= | its faculty, administrators | rows with each student's active job and its age, solve counts, queue wait, jobs still judging, the board's age, and every control of section 13, each with a confirmation naming the new deadline and the sittings it touches | C-5b | owner decision; the ages and the confirmation's content proposal |
| exam.html in practice mode, sittings.html?evaluation= | students; faculty and administrators | the practice sitting with its timer; every sitting, the first and the best marked | C-2 | owner decision |
| problems.html, problem.html?id=, playground.html | everyone outside a lab sitting | section 6 | C-2 | owner decision |
| jobs.html, job.html?id= | everyone outside a lab sitting; until C-2 faculty and administrators only | own jobs (all for faculty and administrators, with filters and the CSV export, read on demand); a job with its facts, history, attempts and verdicts; from C-2 also the students' own jobs, the compile log, the Run results and the first failing case | C-3, C-2 | owner decision (D-316, D-328) |
| system.html | everyone, students seeing only their own jobs | capacity bars with the reserve, queue in policy order, running jobs, admission | review pages | owner decision |
| admin.html | administrators | the monitor's parts with every running job's student, language and resources, the workers, the policy switch; the alerts in words with how long ago the server checked itself, the last 50 events with their delay, and Resume while admission is paused (C-1c, D-333, D-359, D-360); exam mode from E2-9, cancel from X-1 | C-3; C-1c | owner decision |
| authoring pages | faculty | section 13's setup and section 12's reference solution | X-3 | owner decision |
| notebook.html | everyone outside a lab sitting | section 8 | N-1, N-2 | owner decision |

- No page has resource fields; plan 11's submit.html is dropped (section 12). (owner decision)
- After login a student lands on the playground, faculty on the job log and an administrator on the console, until
  index.html's evaluation lists of C-5a exist (D-328). (owner decision)
- Shared: js/api.js, js/live.js (reconnect with backoff and jitter, a refetch on a sequence gap, onResync) and
  css/app.css as plan 11 describes, written by C-5a; every page is responsive and usable at 360 px (section 1).
  (owner decision; the jitter and the gap refetch proposal)
- Run is disabled while any code job of the student is active, and Submit only while a Submit is active (section
  15); a page reads the sitting once when its countdown reaches zero, and a job once when it has no result by its
  derived limit plus 10 s, never periodically. (owner decision)
- Every input has a label; state changes go through an aria-live region. (proposal)
- Accept, Refuse, Take out, Block and a personal code each ask first, naming the account and what ends. A personal code
  is shown once, in a box that Done, leaving the page and Back all empty (D-310). The student's name stands beside the
  USN in the job log, a job's page, the console and the monitor, in one piece under it where both do not fit. (proposal)

## 19. Access rules

Built by: E4-2+3 (the frame, login throttle, request limits, headers), E4-4 (the hub's checks), E4-8 (sittings,
binding, drafts, cases), E4-9 (the bank's first failing case), E2-7 (the active-job check before the lock), E2-8
(ownership of problems in evaluations, the Submit cap), E1-2 and E1-3 (case files never shown through a link), E1-4
(the publication check), C-1 (uvicorn's options), E4-10 (accounts), X-1, X-3; pages hide what the API refuses and show
text as text: C-5a, C-5b, C-2, C-3, C-6.

**Roles**

- A student reaches only their own jobs, sittings, drafts and summaries. (owner decision)
- Faculty reach the controls, monitor, results and sittings of their own evaluations, and see all jobs (context
  section 7), in the job log and its CSV export too. (owner decision)
- The job list and the export share one first condition, the caller's own jobs unless the caller is faculty or an
  administrator and asked for all; filters are only added to it with AND, so none can widen it (D-325). A text cell
  of the export never starts a formula in a spreadsheet (D-326). (owner decision for the roles; the mechanism proposal)
- Administrators run every control on any evaluation; owning one stays faculty only (FA001). (owner decision)
- Faculty write only their own problems and evaluations: every authoring and control route checks owns_problem or
  owns_evaluation, and faculty who do not own one get 404 on it. An evaluation takes only its owner's problems, and
  a practice evaluation also bank problems. Request models never carry faculty_id, status, cases_released_at or
  results_held, which change only through their controls (publish, release, hold). The owner of a problem may fix
  its cases during an evaluation and then rejudge it; nobody else may. (proposal)

**Accounts** (built by E4-10 and C-6; D-357, D-374 to D-384; the rules are owner decisions, their numbers and mechanisms
proposals)

- Sign in stays as it is built: a user ID, the USN for a student, and a password. There is no email, since a lab may
  have no Internet. An ID counts in capitals and without spaces around it everywhere (D-376).
- Only students sign up. An administrator makes every teacher's and administrator's account.
- A teacher makes a class, gives it the class list (a CSV file of USN and name) and opens its sign up, which shows a
  class code for the projector. It ends after 2 hours, or when the teacher ends it.
- To sign up, a student gives the USN, the class code and a password of their own, of 8 characters to 72 bytes. A USN
  on the class list gets a working account at once, with the list's name. One on no list waits until the teacher of the
  class or an administrator accepts it, or a new list of that class names it, and can do nothing until then. One that
  only another class's list names is refused, and told to use its own class's code (D-382).
- The class list makes the accounts, without a password, so the teacher sees who is still missing. It never takes anybody
  out and never changes an account that somebody has opened (D-375).
- A sign up never takes over a USN that has an account. The teacher sees who signed up, when and from which address, so
  a classmate who took someone's USN is found, and the account reset. An administrator can give an ID that only a sign
  up holds to a new teacher (D-376).
- A personal code, for one student and one use, covers the rest: a forgotten password, a taken USN, and a class whose
  teacher wants something stricter than one code for all. Staff never see or choose a student's password. A teacher makes
  one for the students of their classes and for who waits for them (D-375, D-383); it ends the old password and every
  login when it is made, works for 7 days, and while it is unused the class code does not open that USN (D-378).
- A change of password asks for the old one and ends the user's other login sessions. Blocking an account ends all of
  them; its jobs and marks stay. Only administrators block, never the last of them, and a blocked teacher's open sign ups
  end (D-384).
- What staff do to an account is kept: who, what, to whom, when and from which address, joining and leaving a class
  included (D-381). A teacher sees of it only what concerns their own classes, and no address of staff (D-380).
- While no administrator exists, the server shows a one-time setup code in its own window only, and the setup page asks
  for it. So nobody on the network can claim a new server first.
- Sign up is public, so it has its own rows in section 21: 300 students behind one address can sign up within a few
  minutes; its password hashes share the login's 4 places; waiting accounts have a cap.

**Login and request limits**

- Login is throttled in E4's memory: per user_id and address, 5 failures, then a delay that doubles from 60 s; per
  address, 20 failures a minute, after which only accounts that already failed from that address wait, so one
  student's failures never make a lab behind one gateway wait, and staff get an alert (login_failures) when an
  address passes 20 failures a minute; at most 4 bcrypt checks at once, else 429, which the login page retries by
  itself after its Retry-After; a password over 72 bytes answers 400. Keying on the address too means a student
  cannot lock another user out. (proposal; the per-address rule, the alert and the page's retry owner decisions,
  D-226)
- Per student, before any lock: Run and Submit 1 per 2 s, a burst of 3 and 2 in flight, else 429; staff are exempt,
  as section 15 exempts them from the per-student limits. E2 reads the active-job check before it takes its lock,
  so a 409 never waits for it (section 15). (proposal; students only an owner decision, D-226)
- In a lab sitting a student makes at most 30 Submits per problem, which bounds what timing and verdicts per case can
  leak; verdicts and times per case stay visible (section 7), and the exam page shows the Submits left for each
  problem. (owner decision)

**Lockdown and scope**

- One access dependency loads the user, the role and the user's open lab sitting (evaluation, binding, IP range) in
  the same indexed query that checks the token, and returns the caller's scope (sitting_id, lab_session_id), which
  every evaluation query takes as a bound parameter. (proposal)
- Every route declares a class: always (login, logout, me, sign up, setup, a personal code, joining), evaluation
  (served inside the open lab sitting, scoped to it) or blocked (the default); a test walks app.routes and fails on a
  route without one, and a table-driven test runs every route in five contexts: no sitting, a practice sitting, a
  bound lab sitting, a second device, a request from outside the IP range. (proposal)
- While a student's lab sitting is open, blocked routes answer 403 {"error": "a lab evaluation is in progress"} and
  evaluation routes serve only that evaluation: its problems, private ones included (GET /api/problems/{id} serves
  no other problem then), and the sitting's jobs, drafts and summary; earlier submissions are not served. (owner
  decision)
- An unknown or foreign sitting, job or evaluation id answers 404, since the ids are sequential; a repeated request_id
  with another kind or target answers 409. (proposal)
- Practice sittings have no lockdown. (proposal)

**Binding**

- Joining stores the SHA-256 of the request's token; while the sitting is open, every evaluation request of the
  student must carry that token, else 403 {"error": "this sitting is open on another device: ask your faculty to move
  it"}. A refused request logs binding_refused (user_id, sitting_id, address) and flags the monitor row "second device
  blocked". (owner decision; the log and the flag proposal)
- Move and reopen first end every login session of the student (E4), then clear the binding (e2.move or e2.reopen,
  repeatable by request_id); the student's next evaluation request, which needs a new login, binds it (event bind).
  e2.bind sets the hash only where it is NULL or names a login session that no longer exists, so a failed second step
  never locks the student out. (owner decision for move; the order and reopen's rule proposal)
- The cap of 10 logins a user never drops the login that an open lab sitting is bound to (D-390). (owner decision)
- The bound login session expires 2 minutes after the sitting's deadline (set at bind, extension and reopen), and E4
  ends it when the sitting ends. While a lab sitting is open the page keeps the token in localStorage, so a closed tab
  or a restarted browser on the same PC keeps the sitting; it clears it when the sitting ends, at logout, and with a
  "leave this PC" button that clears the page's storage without a server call. (proposal)

**IP range**

- When set, joins and every evaluation request must come from it, judged on the TCP peer address
  (request.client.host). C-1 runs uvicorn with --no-proxy-headers, so no X-Forwarded-For can stand in for the peer;
  a test sends one from loopback and still sees the peer. (owner decision for the range; the peer rule proposal)

**The hub**

- The hub's auth message runs the access dependency's query (the binding, the IP range, the open sitting) and keeps
  the token's hash on the connection; the code that ends sessions or sittings (move, reopen, logout, a role change,
  a sitting's end) closes the matching sockets with 4401, and the hub checks each socket again every 60 s. (proposal)
- At most 3 sockets per user and 20 unauthenticated per address; uvicorn runs with --ws-max-size 8192, so the 4 KiB
  message cap is checked before a message is held. (proposal)
- Events to students are built from an allow-list of fields (type, job_id, state, verdict, sitting_id, rejudge_of, at,
  seq), never from a job row; subscribing to a monitor topic passes the monitor endpoint's ownership check. (proposal)
- The hub sends a student in a lab sitting only the sitting's job events and its evaluation's topic. (owner decision)

**Hidden cases**

| Context | Who sees a hidden case's input and expected output | Tag |
| --- | --- | --- |
| Bank problem, own Submit outside a sitting, not accepted | its student: the first failing case of that job with the program's output, each cut at 4 KiB, through GET /api/jobs/{id}/first_failing, read from the job's own test results | owner decision; the route and the cap proposal |
| Practice sitting | its student: every case of the evaluation's problems, once that sitting has ended | owner decision |
| Lab evaluation | its students: once cases_released_at is set, by its teacher or by SittingSweep after 15 min in which the server was up, counted from when the window has closed and nobody writes; never by the clock alone, not while an outage waits for its answer, and not for an evaluation that nobody sat. It ends the evaluation's undo, reopen and extension | owner decision (D-388, D-389) |
| Faculty owning the problem or the evaluation, administrators | always | proposal |
| Anything else | nobody | owner decision |

- Every student read of a case also tests NOT cases_hidden(problem_id), and every refusal is the same 404, so no
  answer tells whether a private problem or a case exists. (proposal)
- A lab evaluation takes only private problems that no practice evaluation holds, and a problem of a lab evaluation
  whose cases are hidden joins no practice evaluation and not the bank (EV003, section 16); E1's publish_problems
  refuses it too. (owner decision for private problems only; the mechanism proposal)
- Case files and run outputs are read under DATA_DIR with a byte cap, never through a link (docs/NOTES.md, the note on
  reading out/): a program that links its output file to a file under DATA_DIR/problems gets WA and shows nothing, on
  the judge's compare path and on every display, a regression test of E1-2 and E1-3. (proposal)

**Jobs and drafts**

- A student's job for a private problem outside its sitting is refused as 404 problem_id "does not exist": E4 checks
  access, E2 checks the sitting, and the database ties a sitting job to its evaluation's problems (section 16).
  (owner decision for the privacy; the layering proposal)
- Inside a lab sitting a Submit or a Run needs sitting_id; without it, it is blocked. (owner decision)
- A draft is written only for a problem and a language of the sitting's evaluation, by its sitting's bound student,
  at most 5 MiB a sitting in all, one save per 5 s a student; it is read by that student and the evaluation's faculty
  and administrators; its path is built from integers and the fixed language set. (proposal)

**Pages and headers**

- Every response carries Content-Security-Policy (default-src 'self'; script-src 'self'; object-src 'none';
  base-uri 'none'; frame-ancestors 'none'; img-src 'self' data:; style-src as vendored CodeMirror needs, checked in
  C-5a), X-Content-Type-Options nosniff and Referrer-Policy no-referrer. (proposal)
- Pages show every program output, compile log, announcement, title and name as text (textContent), and Markdown only
  through DOMPurify; a check in C-5a fails on innerHTML outside the DOMPurify wrapper. (proposal)

## 20. Failure scenarios and operations of a lab evaluation

Built by: E2-8, E2-9, E4-8, E4-4 (sequence numbers), E4-5+6+7 (reconciliation, liveness), E1-2 (start failures),
E1-3 (/out), C-1 (one instance, the watchdog, logs), C-4 (runbooks, deployment, rehearsal on Docker), C-5a and C-5b
(the pages' side), X-4+6 (measured). The rules live in sections 13, 15, 16 and 19; this table says how they meet each
failure.

| Scenario | What happens and how it recovers | Tag |
| --- | --- | --- |
| The last-minute burst | Submits sent before the deadline count even when judged later. Exam admission stays live until the evaluation has no class-1 job left that has not ended (section 15), so no lower-class head blocks them after closes_at; the summary and the CSV mark submissions still judging, and the monitor shows the drain. X-4+6 measures a burst of 300 students in the last minute. | proposal |
| A Run near the deadline | a Submit replaces its student's own queued Run, and a Run already past queued runs beside the Submit (section 15), so no Run of the student keeps them from submitting before the deadline. | owner decision |
| An extension after the deadline | SittingSweep (section 13) closes expired sittings every 30 s with an end event and a push; extending everyone also reopens the sittings that ended by the deadline, until the cases are out, and the answer counts the sittings extended, reopened and skipped. | owner decision (D-389) |
| The server is gone during a lab evaluation (a power cut, a crash) | while one runs, the time until which the server was up is stored every 30 s; the next look after more than 90 s notes the outage (an event server_down, the alert evaluation_downtime with its minutes) if it cost somebody who was writing, or a class that could not join yet. The sittings whose time ran out meanwhile close at their deadlines, and the cases stay hidden until the teacher answers: give the time back, extend the class, or release the cases. Several outages are added up. A cut that outlasts the lab's hours: reopen students one by one, or a new evaluation. | owner decision (D-388, D-389) |
| Nobody can join at opens_at | before publishing, faculty runs the preflight (section 13): the address the server sees for the request, the window against server_now and its time zone, the roster count, free disk, capacity and R in slots; a refused join logs join_refused with its reason and address. On WSL2 the server needs mirrored networking or a bridged VM, so that the TCP peer is the student's PC; otherwise the IP range sees every client as the gateway (C-4). | proposal |
| The sandbox cannot start (Docker down, an image missing) | a start failure ends its job as D-06 says (cancelled, "sandbox failed to start", no requeue); after 3 start failures within 60 s E1 pauses admission (reason "sandbox failing") and alerts staff, so queued jobs wait instead of failing one by one; an administrator presses Resume on the console, which asks Docker first and refuses in its words while no program can start (D-360), and 3 more failures after the resume pause it again (D-216, owner decision); a failure of one job's or problem's own files is alerted for that job and pauses nothing (D-219, D-221); faculty may rejudge the jobs that failed. | proposal |
| A stall inside E2's lock | a submit waits for E2's lock at most 3 s, then answers 503 with Retry-After (section 15); C-1c's watchdog alerts when E2's lock has been held over 5 s, a submit waited over 2 s for it, or the last cycle is over 5 s old with jobs queued, and admission_state() carries both ages for the admin status; the runbook forbids an open psql transaction during a live evaluation. A lock_timeout and a statement_timeout per transaction stay proposals for the X slices. | proposal |
| The server restarts mid-exam | sittings, deadlines and events are in the database and drafts on disk; reconciliation settles every job before admission resumes, and a job lost to the restart is requeued and spends a retry (FR-14); pages see the server offline while it starts (uvicorn binds after the lifespan's startup, to check on the lab PC), reconnect with backoff and jitter and refetch; timers continue from the stored deadlines; reconcile_done logs its counts and ms; staff are alerted when a published evaluation is open or has an open sitting and when the start found jobs that were cut off (server_restarted), also those who connect later (C-1c); the monitor shows the downtime and faculty may extend. | proposal |
| A second server process starts by mistake | C-1 takes a session advisory lock before reconciliation and refuses to start without it, so a second process never reconciles the first one's jobs. | proposal |
| The disk fills | log rotation is C-1's (logging's rotating handler); E1-3 caps /out; a draft save answers 507 and the page shows "not saved"; the preflight shows free disk; PGDATA sits on its own volume; scripts/backup.sh copies the database and the drafts before a lab evaluation, every 15 min during it and after it (C-4); a pause of admission on low disk joins X-2's health guard. C-1c alerts when the disk has under 15% and under 20 GiB free, when it does not answer for 30 s, when server.log cannot be written and when the database refuses writes. | proposal |
| A database or host stall stops heartbeats | the sweep marks nobody lost for LOST_AFTER_S after its own tick ran late by more than half of it or failed, since that is a stall, not a lost worker; heartbeats and the sweep use their own pool of 2 connections; more than 3 workers lost within 10 s alerts staff (E4-5+6+7). A server that stood still for over 5 s, a laptop's sleep included, is one alert, server_stalled, and every age of the watchdog starts again (C-1c). | proposal |
| The database drops while a job's end is saved | E1 retries the save with backoff for up to 60 s, since the results are already on disk; if it still fails, the job goes back to E4 (reopen_worker), whose sweep treats it as a lost worker and requeues it (FR-14), or, while the database stays down, it waits for the reconciliation at startup; staff are alerted either way. A database or connection error never fails or cancels a job by itself (CLAUDE.md invariant 10, D-222, D-223). | owner decision; the 60 s a proposal |
| A faculty mistake | end now can be undone until the cases are out; an extension takes a negative n and leaves nobody less than 60 s; every control carries a request_id, so a repeat applies once; the confirmation names the new deadline and the sittings it touches; end now and an extension over 30 min alert the staff (section 13). | owner decision (D-389) |
| A rejudge storm or a rejudge during the window | its jobs are class 3, outside the reserve, so live class-1 work is not slowed; they are inserted 100 a transaction, releasing E2's lock between batches, at most 2,000 a rejudge, the count shown before it starts; cancel rejudge cancels its queued jobs; their events carry rejudge_of, and a page waits only for the job it sent, so a rejudge never disables a Run or a Submit; results take the newest rejudge. | proposal |
| A lost result or timer change | every event of a topic carries a sequence number and a page that sees a gap refetches; the hub pings each socket, so a half-open connection closes and the page reconnects and refetches; the monitor shows each student's active job and its age, and faculty may cancel a stuck job once X-1 exists. Two one-time reads, never periodic: a page reads the sitting once when its countdown reaches zero, and a job once when it has no result by its derived limit plus 10 s (section 15). | proposal; the two reads owner decision |
| A student's PC dies, or a second device | the sitting stays open and bound; a login elsewhere gets 403; faculty moves the sitting, which ends every login session of the student (E4) and clears the binding (E2), so only a new login binds it and the old PC cannot rebind first; drafts reload; the deadline stands unless faculty extends; a refused request logs binding_refused and flags the monitor row "second device blocked"; another browser on the same PC is another device. | owner decision (move, binding); the rest proposal |
| The network drops | the page keeps the editor and the last deadline; draft saves retry with backoff; Run and Submit show offline; on reconnect the page refetches; a Submit that reaches the server after the deadline is refused, so the page warns 2 minutes before it. | proposal |
| An extension during a pending submit | the submit holds the sitting row FOR SHARE; the extension waits for it, or the submit waits for the extension; a submit refused at the old deadline passes when sent again after the extension. | proposal |
| The reserve is mis-sized | R follows the roster and a lower-class job may use the reserve before opens_at only if it ends by then (section 15); an administrator can switch the reserve off for an evaluation; exam_reserve logs every change of the live set and of R. | proposal |
| The monitor goes stale | the feed never dies: it logs a failing row or tick once per change and goes on; every push carries a sequence number and sent_at, so the page shows its age; reloads get the board cached in the last second, not a fresh query; hub_slow_client_closed logs a dropped slow client; after a restart, last activity reads "unknown since the restart". | proposal |
| The server clock steps | every close writes ended_at = greatest(started_at, least(clock_timestamp(), deadline)), so a backward step cannot fail an end now (section 16); C-1c's watchdog compares time.time() with time.monotonic() every second and alerts on a step over 2 s, and when the database's clock has been over 2 s from the server's for 60 s; the preflight shows the time sync; faculty extends by a forward step. | proposal |
| Client clock skew | deadlines are compared in the database with clock_timestamp(); the page counts with the offset from server_now; client clocks never decide. | owner decision |
| A closed tab, or a shared lab PC | the token in localStorage reopens the sitting in the same browser on the same PC; the bound session expires 2 minutes after the deadline and ends with the sitting, and "leave this PC" clears the page's storage (section 19). | proposal |

- Alerts (C-1c, D-359; docs/plans/C-1c.md has each kind's limit, its closest normal event and its words): one watchdog
  thread looks at the server once a second and reads only memory; the disk and the database are asked on threads of
  their own. An alert is raised at once and again every 60 s while it holds, and is over after 10 s clear; after
  a sleep of the PC only once its cause was seen to end, though every other age starts again, and never while its check
  cannot look. Staff pages
  get the whole list as one message, right after the hello and at most once a second: those that hold, and the last 32
  others of 24 hours, at most 8 of a kind. The hub raises watchdog_silent when no look came for 15 s. Each alert is a
  line in server.log too.
- The kinds: the loops and threads of E2 and E4 (died, failing, silent), E2's lock and a job in doubt, a pause of
  admission, a queue that stands, programs that end by the server's fault, uploads and request threads all taken,
  recovery, the clocks, a server that stood still, the disk, server.log, the database, the instance lock, the event loop
  and the hub, internal errors, refused connections, and those that E1, E2, recovery and the login raise where they
  happen; for evaluations end now, an extension over 30 min and an outage (evaluation_ended_now, evaluation_extended,
  evaluation_downtime), and SittingSweep's thread (sitting_sweep_died, sitting_sweep_failing). Still to come with their
  slices: the oldest class-1 wait over 20 s (E2-9); the limit on requests (C-1d).
- Runbooks in the README (C-4): a stuck lock holder (pg_stat_activity, pg_blocking_pids, pg_terminate_backend); an
  accidental end now or extension; a Docker or image outage; a full disk; a restart or a double start during a
  live evaluation; a clock step; restoring the database and the drafts from the last backup, rehearsed once on the
  lab PC. (proposal)
- Deployment on the lab PC (C-4): WSL2 mirrored networking or a bridged VM; PGDATA on its own volume; LimitNOFILE
  65,536 for the server; time sync that steps only at boot; no deploy, restart or open psql transaction while an
  evaluation is live. (proposal)
- A start failure ends the job as D-06 says, without requeue; D-72's "requeue" is corrected to that in E1-2
  (section 22). (proposal)

## 21. Hostile input budget and cost

- Every slice that touches one of these inputs states its rows in its plan (CLAUDE.md, D-156) and tests each worst
  case by counting the expensive operations, not seconds. (owner decision)

| Input | Cap | Worst case at the cap | Bounded by | Slice | Tag |
| --- | --- | --- | --- | --- | --- |
| Run inputs | 5, each 1 MiB, spooled file parts | 5 MiB of disk; 5 execs; 5 host compares of at most OUTPUT_CAP_BYTES; removed after the COMMIT that ends the Run, so at most 5 MiB live a student (10 MiB while a released Run waits for its requeue) | the caps, checked before any work; linear | E2-7, E4-2+3, E1-2 | owner decision (5, the stdin cap, the removal, D-199); proposal (1 MiB) |
| python_ml import scan | the first 1 MiB of prog.py or of main.py, inflated at most 1 MiB + 1 | one ast tree of 1 MiB; CPU and memory measured by X-7 | the cap before the parse; E4's bound on concurrent python_ml validations (docs/NOTES.md, D-155); a child process with OS limits if X-7's measure exceeds the budget | X-7 (D-197), E4-2+3 | proposal |
| python_ml archive | PYTHON_ML_UPLOAD_MAX_BYTES (1 GiB) | removed after the COMMIT that ends the job, so at most 1 GiB live a student (2 GiB while a released one waits for its requeue) | whoever ends the job: E2 (E2-7), E1-2, X-1 | E2-7, E1-2, X-1 | owner decision (D-199) |
| Draft save | 64 KiB a file, 5 MiB a sitting, the evaluation's problems and languages only, one save per 5 s a student | 5 MiB a sitting; at most 13 KiB/s a student | caps and rate before the write; write and rename | E4-8 | proposal |
| Login | 5 failures per user and address, then a doubling delay; 20 failures a minute an address, then only accounts that already failed from it wait; 4 bcrypt checks at once; passwords of at most 72 bytes | 4 x about 0.25 s of CPU at once; a spray from one address gets one quick guess at each account, then 20 a minute, and alerts staff | the limiter and the semaphore before bcrypt | E4-2+3 | proposal; the per-address rule and the alert owner decisions (D-226) |
| Sign up | 4 KiB a body; a password of 8 characters to 72 bytes; 100 waiting accounts a class | a wrong code, a taken USN or a full class: one read, no hash; else one hash of about 0.25 s, so 300 students behind one address need about 20 s of the four places | the code and the USN are checked before the hash; the login's 4 places and 8 waiters, then 429 with Retry-After, which the page retries | E4-10 | proposal (D-377) |
| Personal code, setup code, old password | 12 characters; one open code a person, for 7 days | a wrong code: one read, no hash; a wrong old password: one hash | codes have a throttle of their own by ID and address (D-379), the old password the login's: 5, then the doubling delay | E4-10 | proposal (D-377, D-379) |
| Class list | 256 KiB; 500 rows; 500 students a class; 50 classes a teacher | one parse of 256 KiB; 9 statements for 500 rows as for 1; no Submit waits for its locks (D-376) | the token and the role before the first byte; the cap at the edge and the 10 s of a JSON body; work linear in the bytes | E4-10 | proposal (D-377) |
| Names, the search for people | 100 characters; 64 characters, 50 a page | one pass over users (10,000 rows, a few ms), administrators only | the CHECK and the query model | E4-10 | proposal |
| A class's page | 500 students and 100 waiting | about 60 KB, read every 5 s while its sign up is open | the caps above | E4-10, C-6 | proposal |
| Account events | no row that a student can repeat | one row a staff action, a join, a leave, a sign up or a used code | a change of one's own password writes a log line, no row | E4-10 | proposal |
| Run and Submit requests | 1 per 2 s a student (staff exempt), a burst of 3, 2 in flight; 30 Submits per problem in a lab sitting | O(1) a refused request | the token bucket before any lock; one indexed count for the cap | E4-2+3, E2-8 | owner decision for the 30 Submits and for students only (D-226); the rest proposal |
| WebSocket connections | 3 a user, 20 unauthenticated an address, 8 KiB a frame (uvicorn --ws-max-size) | 3 sockets a user | caps before the auth message is read | E4-4, C-1 | proposal |
| Connections | 3,000 an address, 4,000 in all; 64 more being told 503 | about 100 KiB each, 400 MiB in all | O(1) admission: the one that has waited or paused longest is taken, never a request being handled, an upload's body or a live socket the hub keeps | C-1a | owner decision (D-346, D-351, D-353) |
| A request's head and body | a head of 16 KiB in 10 s; a JSON body in 10 s, an upload's in 130 s; one request at a time, no trailers | one parse of 16 KiB | deadlines and caps before more is parsed | C-1a | owner decision (D-346) |
| Answers nobody reads | 256 MiB over all, each counted whole until its last piece is written; 60 s without a piece of 64 KiB read | 256 MiB of answers that wait for their reader; those between two pieces count too and cannot be cut, so for a moment more | the longest paused is cut | C-1a | owner decision (D-346; what counts, D-352) |
| A live socket's frames | 100 a second, 16 messages waiting, 256 KiB unread | 128 KiB queued a socket | slices of 4 KiB; 1008 or a cut past a limit | C-1a | owner decision (D-346, D-350) |
| A sitting's Submit | 64 KiB; 30 a problem | two indexed reads more than any Submit, of at most 31 Submits and their rejudges; 16 threads wait up to 10 s | E4's 16 upload places, held until E2 answers; the wait | E2-8 | owner decision (D-392) |
| Receipts of Submits turned away | 20 a student, 5,000 in all; 120 s, behind another Submit 120 s from its end, 15 min at most | one SHA-256 of 64 KiB a Submit in a sitting; about 1 MiB of memory | made only when the server turned it away; a student's own oldest goes first, so nobody pushes out another's | E2-8 | owner decision (D-392, D-394) |
| Flags | 3 counts of 0 to 1,000, at most once per 30 s; 200 rows a sitting | two indexed reads and one row; about 10 inserts/s at 300 students | rate and count under the sitting's lock | E4-8, E2-8 | proposal |
| Announcement | 1,000 characters, 20 an evaluation | one row and one push to N students | the count under the evaluation's lock | E4-8, E2-8 | proposal |
| Classes, problems, tags | 10 classes an evaluation, 20 problems, 8 tags of 24 characters | 30 rows | CHECKs and the writing code | E2-8, X-3 | proposal |
| IP range, client address | one CIDR, one address | O(1) | ipaddress reads it: a zone is cut, IPv4 inside IPv6 unpacked | E2-8, E4-8 | proposal |
| Extension, window | -10,800 to 10,800 s; 6 h | one row a sitting, as many statements for 500 sittings as for one | the range before any lock; linear | E2-8, E4-8 | proposal |
| An evaluation's file (staff, on the server's PC) | 64 KiB, 20 problems, 10 classes | one parse | the size before the parse | E2-8 | proposal |
| Hidden case display | 4 KiB a field | 3 reads of 4 KiB + 1 | the read cap before any work | E4-8, E4-9 | proposal |
| Client WebSocket message | 4 KiB, 10 a second a connection | O(1) | cap and rate before parsing | E4-4 | proposal |
| Monitor feed | one row a sitting a second | O(changed rows) a second | coalescing; bounded by the roster | E4-8 | proposal |
| CSV export | 500 x 20 cells | 10,000 cells | the caps above; streamed | E4-8 | proposal |
| Draft path | sitting_id and problem_id integers, the language from a fixed set | | no user text in a path | E4-8 | proposal |
| Evaluation event detail | 8 KiB, a JSON object, the keys of its kind | 8 KiB a row | the CHECK | E2-8 | proposal |
| Reference solution | section 2's source caps | one code_eval job | as any Submit | X-3 | proposal |

| Per job or sitting | Host cost outside the sandbox | Empty again when | Slice | Tag |
| --- | --- | --- | --- | --- |
| A submit | one indexed query (active jobs), one row lock (the sitting), one read of the problem's limits and case count | the transaction ends | E2-7, E2-8 | proposal |
| A Run | up to 5 files, 5 execs and 5 host compares; holds its slot at most its derived limit (90 s for a Python playground run) | the job's folder rules (D-150) | E2-7, E1-2 | proposal |
| A terminal sitting job | one indexed monitor query and one coalesced row | the push | E4-8 | proposal |
| Exam admission | one read a cycle while something is live | the cycle ends | E2-9 | proposal |
| A rejudge | one job per original submission, 2,000 at most, one rejudge a problem at a time: 20 transactions, E2's lock for 100 inserts at a time, no file copied | its jobs end | E2-8 | proposal |
| An open sitting | one row; two fields in E4's memory; one hub subscription per connection; drafts on disk | memory when the sitting ends; the subscription when the connection closes; drafts once results are released | E2-8, E4-4, E4-8 | proposal |
| SittingSweep | one thread; one read every 30 s, and while a lab evaluation runs one transaction and one row for each; one push per sitting it ends | the tick ends; its clock of an evaluation once the cases are out | E2-8 | proposal |
| The watchdog (C-1c) | one thread that looks once a second and reads only memory, one probe thread for the disk and one for the database with one SELECT every 10 s, one writer for the server's window; no writes | two clock reads each time E2's lock is used; one entry while a job's recover runs, gone when it ends; nothing for a queued job | C-1c | D-359 |

## 22. Conflicts with the code and their resolutions

| # | Owner decision | Where it conflicts | Resolution | Slice | Tag |
| --- | --- | --- | --- | --- | --- |
| 1 | kind exam or practice | schema CHECK kind IN ('exam','lab'); validation.py Session ("exam" or "lab"); seed session 8 'lab'; test_validation.py:166, 177, 212 and tests/schema/test_triggers.py:4 | the CHECK becomes ('exam','practice'); 'lab' retired; seed 8 a practice evaluation; the four test uses take 'practice' | E2-8 | proposal |
| 2 | need class from the context | validate(): 1 for a request naming an open exam session, else the type default (code_eval 2 in the seed); D-86; plan 8.1; context section 7 and section 12's sample | SubmitRequest.lab_session_id becomes sitting_id; E2 derives lab_session_id and the class from the sitting (exam 1, practice 2), else default_need_class, code_eval's seed default 2 to 3; the sample's test opens a lab sitting first | E2-8 | proposal |
| 3 | vector fields optional for code_eval, code_run, python_ml | validate() requires four ints; SubmitRequest fields are int; test_validation, test_v1_batch | the fields become int or None: absent is the profile, present must lie between today's minimum and the profile; the four benchmark types unchanged | E2-7 | proposal |
| 4 | Run takes a list of inputs | SubmitRequest.stdin is one bytes (D-96); _stdin(); _write_payload() writes one input.txt; files.payload(with_input) needs input.txt; Program.run_once(); write_result() writes one run (D-150) | section 7: at most 5 spooled inputs with optional sample numbers; one compile; AC or WA only for a byte-equal sample; result.json with runs[] | E2-7, E1-2 | proposal |
| 5 | a Run inside a problem | _problem(): problem_id must be empty for code_run | code_run takes an optional problem_id, required inside a sitting | E2-7 | proposal |
| 6 | time limit derived from cases, factor and compile | seed max_time_limit_s: code_run 10 (COMPILE_TIMEOUT_S alone is 10 s), code_eval 60; problems allow 60,000 ms by 100 cases; Java compiles in two steps of COMPILE_TIMEOUT_S each (judge.py:112, :117) | section 12's formula with the compile steps per language and EXEC_ALLOWANCE_S; seed maxima 300; problems above them refused when written and at submit | E2-7 | proposal |
| 7 | push per evaluation | plan 10.4: students get their own job_state, everyone capacity and admission, staff alerts; no evaluation scope | section 15's topics; sitting_id in job_state from transition() and E2's submit event; monitor rows coalesced once a second | E4-4, E4-8 | proposal |
| 8 | lockdown | plan 10.2 and 10.3: access by role only, every read route open to any login | section 19's access dependency and route classes, with a test over app.routes | E4-2+3, E4-8 | proposal |
| 9 | one active code and one active ML job per student, "under the per-student lock" | no per-student lock exists; E2's process lock already serializes every insert (D-125) | one query on a partial index of active jobs inside the insert transaction, under E2's lock: no new lock | E2-7 | proposal |
| 10 | rejudge after fixing cases | attempt_no 1 to 3, and released to queued only by requeue: a job cannot be judged again | new code_eval jobs with jobs.rejudge_of (section 13) | E2-8 | proposal |
| 11 | memory limit per problem | D-34 rejected the column; D-95 | the column part of D-34 is reversed; a memory kill still fails the job | E2-7 | owner decision |
| 12 | notebook override only | D-97's runtime panel sets CPU, RAM, GPU and time | section 12's CPU or GPU profile with the ml_profile override | E2-7, N-1 | owner decision |
| 13 | jobs gains the sitting | sitting_id determines lab_session_id inside jobs | keep the baseline column, tied by the composite foreign key (sitting_id, lab_session_id, user_id) to sittings, as M2 ties the audit, plus (lab_session_id, problem_id) to evaluation_problems | E2-8 | proposal |
| 14 | administrators run evaluation controls | plan 10.3: administrator 403 on lab sessions | administrators run every control; owning an evaluation stays faculty only (FA001) | E4-8 | owner decision |
| 15 | exam admission | seed session 7 is an exam open from now minus 1 h to now plus 12 h, so exam admission would be live in every seeded test database and on every development server | exam admission needs a published evaluation; seed 7 is a draft that tests and the demo script publish | E2-8, E2-9 | proposal |
| 16 | hidden cases shown after a bank Submit or a practice sitting | a problem reused from an unreleased lab evaluation would leak its cases | section 19's rules: a lab evaluation takes only private problems that no practice evaluation holds, and its problems stay out of practice evaluations and the bank while their cases are hidden | E2-8, E1-4 | owner decision |
| 17 | joins inside the window, early ends, invariant 3 | none: every event and push goes through after_commit, and the monitor feed runs outside transactions and never calls E2 (docs/NOTES.md, D-104, D-123) | stated as rules in sections 13 and 15 | E2-8, E4-8 | owner decision |
| 18 | a failed sandbox start ends its job | D-06 (plan 17.1) ends it cancelled with no requeue; D-72 tells E1-2 to "stop, confirm, release, requeue" | keep D-06, since the baseline requeues only lost workers; E1-2 corrects D-72's wording; the breaker of section 20 stops a cascade | E1-2 | proposal |

## 23. Baseline deviations

| # | Baseline | Change | Reason | Decision | Tag |
| --- | --- | --- | --- | --- | --- |
| 1 | context section 11: 15 tables, 17 foreign keys; CLAUDE.md's 15 tables and ownership table | 25 tables and 39 foreign keys, row 13's four tables included; CLAUDE.md has followed | evaluations and sittings need rows of their own, and multivalued attributes map to relations | D-161, D-178, D-388 | owner decision (the tables of the evaluation); proposal (problem_tags, evaluation_languages) |
| 2 | context section 11: lab sessions are exam or lab sessions | kind is exam or practice; 'lab' is retired | the modes of section 11 | D-178 | owner decision |
| 3 | context sections 7, 11 and 12: an open exam session named by the request gives class 1; code_eval's default class 2 | the class comes from the sitting (1 lab, 2 practice), else 3 | D-86's gap: anyone naming an open exam got class 1 | D-174 | owner decision; the seed proposal |
| 4 | FR-01 and its acceptance: no job overtaken past 60 s; the administrator switches the policy | while a lab evaluation is live, classes 2 and 3 may be overtaken past 60 s and the policy is need | a large ML job at the FIFO head would stop exam jobs | D-175 | owner decision |
| 5 | NFR-04 utilisation targets | measured with no live lab evaluation | the reserve idles capacity by design | D-175 | proposal |
| 6 | FR-02 and context section 12: the request carries the vector and the duration, and lab_session_id; the sample's need class 1 | vectors and time_limit_s are optional for code_eval, code_run and python_ml; sitting_id replaces lab_session_id; the sample needs an open lab sitting | no user enters resources; the class comes from the context | D-165, D-174 | owner decision |
| 7 | context section 11: problems hold created_by, title and time_limit_ms | they gain memory_limit_mib, difficulty and visibility | memory per problem and the bank | D-165, D-173 | owner decision |
| 8 | not baseline: plan 8.1, 10.2, 10.3, 10.4 and 11; D-86, D-96, D-97, D-102, D-150 | replaced as sections 7, 8, 9, 12, 15, 17, 18 and 19 say | the owner's decisions of 2026-11-27 | D-163, D-167, D-174, D-177, D-179, D-182 | owner decision |
| 9 | context section 11's delete rules: SET NULL for jobs.lab_session_id | RESTRICT | a job names a session only through its sitting, so SET NULL could only collide with jobs_sitting_session_ck | D-178 | proposal |
| 10 | FR-12 and NFR-08: a worker is lost after 6 s without heartbeats | after a stall of the sweep or of the database, the sweep marks nobody lost for LOST_AFTER_S more | a stall would otherwise mark every running worker lost at once and spend their retries | D-184 | proposal |
| 11 | FR-02: any user submits any workload type | students are refused the benchmark types (cpu_bound, mem_bound, gpu_bound, mixed) with 403; faculty and administrators keep them for the KPI runs | a student's benchmark job takes up to the whole server for 10 to 30 minutes, outside the per-student limits (E2-7's security review) | D-207 | owner decision |
| 12 | context section 11: jobs has no language, attempts no measured memory | jobs.language NOT NULL and attempts.peak_ram_mib (section 16) | the job log shows every job's language and its booked against its used memory, and no table held either | D-317 | owner decision |
| 13 | context section 11: users holds user_id, role and password_hash, with 15 tables | users gains name and status, and password_hash may be empty; classes, class_members, personal_codes and account_events are new | a product needs names, classes and accounts that people open themselves | D-357, D-374, D-381 | owner decision |

## 24. Bonus, after the demo

- B-1 to B-4 and B-6 are dropped until a college asks for one of them (D-369). (owner decision)
- B-5: moved up to section 9, For the product (D-356): the copy check of the final submissions after a lab evaluation.
  (owner decision)
