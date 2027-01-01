# A new machine for the server on Docker

A checklist for each machine that runs the server with SANDBOX_BACKEND=docker: the development laptop, the owner's
desktop, the lab PC (E1-3's design 14, D-273). Run the steps in order from the repository root, with a virtual
environment in .venv holding requirements.txt and requirements-dev.txt (the tests need the second). On Windows make it
with Python 3.13, any 3.13.x: `py -3.13 -m venv .venv`. With another version the server refuses to start there, and
server.log's python_refused line says so (D-347); Linux takes 3.11 or later. Each step gives its command and what success
prints. Commands are PowerShell; on Linux use `export NAME=value`, `./scripts/reset_db.sh` and `.venv/bin/python`.

The demo machine's database and service set-up are slice C-4's. Never give it docker-compose.yml's database, which
turns fsync, synchronous_commit and full_page_writes off.

## 1. Docker with cgroup v2

Windows: Docker Desktop with the WSL2 engine; its settings give the VM its CPUs and memory, so leave Windows and the
server enough outside it. Linux: Docker Engine on a cgroup v2 system (systemd's unified hierarchy), the server's user
able to run docker without sudo.

    docker info --format "{{.CgroupVersion}} {{.NCPU}} {{.MemTotal}}"

Success: `2`, then the CPUs and the bytes of memory Docker sees. Anything but 2 and the server refuses to start on
Docker. The laptop prints `2 8` and about 8329527296 bytes (7943 MiB; a few KiB more or less after Docker Desktop
restarts).

## 2. The judge image

    docker build -t judge-c:1 sandbox/

It pulls debian:bookworm-slim and about 300 MB of packages: 2 minutes on the laptop, possibly over 5 on a slow line.
Success: the build's last steps print `naming to docker.io/library/judge-c:1 done`, and
`docker image inspect judge-c:1 --format "{{.Id}}"` prints an id.

## 3. Settings

The server and the scripts read environment variables only, no file; .env.example lists each one with its default.
Set them in the terminal (or service) the server and the scripts start from:

- DATABASE_URL and ADMIN_DATABASE_URL: the defaults suit docker compose's database.
- DATA_DIR: a folder on a local drive that only the server's user can write.
- SANDBOX_BACKEND=docker and SANDBOX_IMAGE=judge-c:1: both the defaults.
- The four headrooms (design 13, D-272), taken off what docker info reports before the capacity is set:
  ENGINE_HEADROOM_MILLICORES=1000 and ENGINE_HEADROOM_MIB=1024 for Docker itself, HOST_HEADROOM_MILLICORES=1000 and
  HOST_HEADROOM_MIB=2048 for the server and the OS. The host's memory headroom applies only where Docker shares the
  server's OS (Linux): Docker Desktop's VM has memory of its own. Raise the CPU headroom if a full machine runs
  Submits too slowly (step 8).

Example: `$env:DATA_DIR = "D:\orch\data"`

## 4. The database

    docker compose up -d db
    powershell -ExecutionPolicy Bypass -File scripts\reset_db.ps1 -Demo

-Demo adds the demo's accounts, evaluations and problems 12 and 13, which steps 5 to 8 and docs/DEMO.md use. Their passwords
are in the repository, so leave it out on a server for students: that database holds no account, and the server's
window shows a setup code with which its first administrator is made (slice E4-10).

Success: `Database orch rebuilt from db\roles.sql, db\schema.sql, db\seed.sql and db\demo.sql.`, then
`Data folders ready under <DATA_DIR>, with the problems of seed_data\problems.`, then the capacity rows written. On
Docker the server replaces those rows from docker info at each start (step 7).

A database made before slice E4-10 (December 2026) must be rebuilt once with the same two commands: it lacks the names,
states and classes of the accounts. Until then the server refuses to start, and server.log's schema_mismatch line ends
with `rebuild it with scripts/reset_db`. The rebuild deletes every account and every job: make the demo students of
docs/DEMO.md again afterwards.

## 5. The tests on Docker

    .venv\Scripts\pytest -q -m docker

It creates a database for each test and starts many containers. Success: a last line of passed tests with none failed
and no error. A docker test fails, never skips, when Docker or the judge image is missing, and its message says which.
On the laptop (2026-12-08): `75 passed, 2242 deselected, 1 warning in 267.28s (0:04:27)`; the warning is Starlette's
deprecation notice and does no harm.

## 6. EXEC_ALLOWANCE_S

    .venv\Scripts\python -m scripts.measure_exec

It times 50 commands that do nothing through the server's DockerRunner, in a box of its own on a temporary DATA_DIR.
Success: one line with the p50, the p95 and the slowest, then `EXEC_ALLOWANCE_S=<value>`, the p95 rounded up to
0.05 s. Record both lines in the slice's log (docs/plans/<slice>-log.md). The setting stays 0.5 unless the value is
above it; then the owner decides first, since it moves the time limits of spec section 12. The laptop: p95 0.380 s,
value 0.4.

## 7. The server

    .venv\Scripts\python -m app.main --host 127.0.0.1 --port 8000

The lab PC passes `--host 0.0.0.0`. Success: `Uvicorn running on http://127.0.0.1:8000`, and in
DATA_DIR\logs\server.log one capacity_applied line to check against step 1:

- ncpu and mem_total_mib (MemTotal in MiB) as Docker reported them; shared false under Docker Desktop, true on Linux;
- the cpu row's total: NCPU x 1000 less both CPU headrooms;
- the ram row's total: mem_total_mib less ENGINE_HEADROOM_MIB, and less HOST_HEADROOM_MIB too when shared;
- each row's reserved: 10% of its total, rounded up.

The laptop: ncpu 8, mem_total_mib 7943, shared false, cpu total 6000 (reserved 600), ram total 6919 (reserved 692).
A machine too small for one judge job of every language is refused: the server exits with code 3 and server.log's
capacity_refused line gives the numbers. sandbox_unavailable names a Docker or image fault. An ml_profile_unfit
warning means only that the ML profiles cannot run here.

## 8. The smoke run and the Submit timing

With the server of step 7 running, in a second terminal:

    $env:SMOKE_PASSWORD = "demo-student"
    .venv\Scripts\python -m scripts.smoke --url http://127.0.0.1:8000 --user 01FE24BCS901

Success: five lines from `1 login: ok` to `5 result: ok, input 1 echoed`, then `smoke: every step passed`.

Then stop the server (Ctrl+C), so that it does not share the machine, and time a Submit of problem 12 in each
language, first on an idle machine, then with the queue full (design 15):

    .venv\Scripts\pytest -q -m docker tests\system\test_languages_docker.py -rP
    $env:BUSY_RUNS = "11"
    .venv\Scripts\pytest -q -m docker tests\system\test_languages_docker.py -rP
    Remove-Item Env:BUSY_RUNS

BUSY_RUNS is the number of judge slots less one: (cpu total less reserved) / 1000 from step 7's line, 11 on a 16-thread
desktop with the default headrooms, 4 on the laptop. Success: `4 passed` each time and one `submit_timing` line per
language, which says how many busy Runs ran beside it. Record the lines in the slice's log against the spec's p95 of
10 s for a Submit. The laptop, idle: C 5.28 s, C++ 5.78 s, Java 8.36 s, Python 5.57 s.
