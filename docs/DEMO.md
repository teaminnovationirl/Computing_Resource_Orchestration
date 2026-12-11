# The review demo

One student's Runs in the playground, the system monitor beside it, then a burst of Runs from a terminal that fills
the CPU and queues the rest (D-302). Everything runs on Docker in real containers.

## Before (once)

1. docs/NEW_MACHINE.md steps 1 to 7: Docker with cgroup v2, the judge image, the settings, the database, the tests,
   EXEC_ALLOWANCE_S and the server. Leave the server of step 7 running. For 12 hours after a database reset, each
   start writes two restart_during_evaluation ERROR lines to server.log: the seed opens lab sessions 7 and 8, and a
   restart during an open session is logged (decision 8). They are expected and change nothing in this demo.
2. In a second terminal, with the settings of step 3, make the demo students once (it needs DATABASE_URL, as
   scripts.add_users does). Keep the single quotes: in double quotes PowerShell replaces a `$` and the word after it.

       $env:BURST_PASSWORD = '<a password for the demo students>'
       .venv\Scripts\python -m scripts.demo_burst students

   Success: `0 of the 40 demo students exist already; hashing 40 passwords at cost 12: about 14 s.`, then
   `Wrote 40 demo students; 01FE24BCS903 to 01FE24BCS942 can log in with BURST_PASSWORD.` Running it again skips
   the students that exist, and they keep the password they were made with. The password is never printed.

## On the day

After the laptop or Docker Desktop was restarted, or the laptop slept, start again what no longer runs, in this order:

1. Docker Desktop, then `docker compose up -d db`. Leave out the reset (the second command of NEW_MACHINE.md step 4):
   it deletes the demo students and every job.
2. The server, in its terminal: the settings of NEW_MACHINE.md step 3, then the command of step 7.
3. In the second terminal, `$env:BURST_PASSWORD` again, with the password the demo students were made with.

This database trades crash safety for speed. If it does not come up after a crash or a power cut, run the reset and
make the demo students again.

## Tab 1: a student's playground

Open Edge at http://127.0.0.1:8000/ and log in as 01FE24BCS901 (password demo-student). The playground opens; the
status line says Live.

- **C**: the starter reads one line and prints it. Type `hello` in Input and press Run. The job line moves through
  queued, admitted, allocated and running to completed; the verdict is "Ran 1 input", and the result shows `hello`,
  exit code 0, the time and the memory.
- **Java** and **Python**: choose the language (the starter replaces the code while the box holds a starter) and Run.
- **A compile error**: in C, delete a semicolon and Run. The verdict is "Compilation error", in amber, with the
  compiler's output under it.
- **An endless loop**: in C, `int main(void) { for (;;) {} }`. The Run is stopped at C's limit of 5 s and the verdict
  is "Time limit exceeded", in amber.
- **A crash**: in C, `int main(void) { int *p = 0; return *p; }`. The verdict is "Runtime error (SIGSEGV)", in amber. In
  Python, `print(1 / 0)` gives "Runtime error (exit code 1)", with the traceback under Error output.
- **Too much memory**: in Python, `print(len(b"x" * 10**9))`. The Run is stopped at its container's memory limit: the
  job line says "failed", in red, and the reason is "memory limit exceeded".
- **HTML is text**: in Python, `print("<b>bold</b><script>alert(1)</script>")`. The output shows the tags as typed;
  nothing is bold and nothing runs.

## Tab 2: the monitor

Open a second tab at http://127.0.0.1:8000/ and log in as ADM001 (password demo-admin). A tab is one login, so both
tabs stay signed in side by side. The system monitor shows:

- one bar each for CPU and memory: blue is in use, the amber hatching at the end is the reserve (10% of the total,
  never allocated), white is free, with the numbers beside each bar;
- Admission: admitting or paused (with the reason), the policy, and the switch;
- the queue in the order admission tries it, and the running jobs.

## The burst

In the second terminal:

    .venv\Scripts\python -m scripts.demo_burst run --url http://127.0.0.1:8000

It prints how many Runs fit now and sends three times that many at once (on the laptop: `5 Runs fit now: sending
15.`), one line a Run, then `15 of 15 Runs accepted.` Each Run sleeps 3 s and prints a line, in C, C++, Java and
Python in turn; the laptop needs about 25 s for the 15. On the monitor:

- the CPU bar fills until no further Run fits, and never enters the reserve: on the laptop five Runs of 1,000
  millicores hold 5,000 of the 5,400 that may be given, and the 400 left are too few for a sixth;
- the Runs that do not fit wait in the queue, in order;
- each release frees its share of the bar and admits the next Run in the queue.

Before the next burst, wait until the monitor says both "No job is waiting" and "No job is running". When the queue
empties, the last Runs still hold the CPU: a burst sent then is smaller, and a student whose Run is still active gets
a 409, reported and skipped.

`--hold S` (1 to 4 s) and `--runs N` (1 to 60) change the burst. More than 40 Runs need more students: make them once
with `students --count 60` and the same BURST_PASSWORD, then add `--students 60` to the run.

## The policy switch

On the monitor, choose "By need class" under Policy and press Apply. The status line says `Policy set: by need
class.` and the admission line shows the new policy. Need class 1 belongs to the jobs of an open exam; outside a
sitting every Run has the same need class, so a burst keeps its order under either policy. Switch back to "First
come, first served" afterwards.

## The status line

- **Live**: the page has its live connection; states, capacity and the queue change as they happen. The monitor
  also reads the queue and the running jobs every 5 s while it is visible (D-304).
- **Live updates lost. Trying again in N s.**: the connection dropped (the server restarted, or the network). The
  page reconnects by itself, waiting at most 8 s between tries, then reads everything again. Nothing is lost: while
  the network is down a Run keeps running on the server, and a server that stopped or crashed queues its running jobs
  again when it starts (at most twice a job), so the page ends at the new run's result.
- **Paused: this account opened a newer page.**: the same user opened a fourth page, and the oldest gives way. Click
  in that page or switch back to its tab to resume it.
