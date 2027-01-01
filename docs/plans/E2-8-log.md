# E2-8: log

The slice's record (docs/plans/E2-8.md), steps in order. Part 1, the database and the student's side: steps 0 to 4.

## Step 0, the records

The plan with the owner's five changes (R1 to R5), approved on 2026-12-31. Decisions D-387 to D-393; docs/SUMMARY.md has E4-10's merge commit; PRODUCT_SPEC section 21's row on answers nobody reads is corrected and its note is gone; docs/NOTES.md has the new note for C-5a.

## Step 1, the database and its evaluations

- Tests first. tests/schema/test_evaluations_ddl.py against section 16's draft as written: 45 failed, all for the plan's ten differences, 135 passed; then green, with P-1's 111 open cases under their numbers. create() and publish() against no module; the ninth invariant, the start's table list, the taken-over ID and the restart's alert: 4 failed; then green.
- tests/e2/test_evaluations.py 64 passed (16.5 s). tests/schema: test_capacity.py, test_evaluations_ddl.py and test_problems_ddl.py 236 passed and 2 failed, for case 22 and the active jobs query below; then all of the folder green. tests/e4 test_people.py, test_reconcile.py and test_hub_socket.py 179; test_accounts_races.py 25; the start and restart tests of tests/system 8; tests/e1/test_publish_problems.py and tests/system test_lab_exam_fake.py, test_add_problem_system.py and test_burst.py 8. ruff 0, pyright 0.
- **R2 seen red:** with publish_problems()'s FOR UPDATE both races log tx_retry (the reviewer's 40P01). With FOR NO KEY UPDATE and create() inserting by position the race with two problems logs it, the one with one problem passes. As planned: none, and the exam comes first in 27 and 28 of 100 turns. create() asks the database five things before its first lock, so the race's sides are up to 12 round trips apart, not 6.
- The tests of tests/e2 that name lab_session_id stay red until step 2, which replaces the field.

Settled here (each a ruling of mine, none changes a decision):
- Ruling: EV005 also refuses an evaluation that is made with its cases out: the row would hold what no teacher released.
- Ruling: sittings_reopen also fires for a later deadline, not only for ended_at going back to empty: a sitting whose time ran out and that the sweep has not closed yet would open again after the cases are out.
- Ruling: EV004 compares the status with IS DISTINCT FROM: an unknown evaluation is refused there, not by a foreign key after its deadline was computed from nothing.
- Ruling: lock_problem() holds EV003's advisory key once, for both guards. served_until is set for a published evaluation only.
- Ruling: restart_during_evaluation (recovery.py) moved here from step 6, since its test wrote rows that the new tables refuse. It names an exam inside its window and any evaluation that somebody sits now. The plan says "published evaluations that are open": a practice evaluation is open for years, and the alert would come at every start. If that is wrong, one condition goes.
- Ruling: create() refuses ip_range and results_held for a practice evaluation (sections 11 and 14 give it neither), a window with one end missing, and a time without its UTC offset. Another teacher's private problem is answered like one that does not exist.
- Ruling: publish() refuses an evaluation whose end has passed (409); an administrator may publish any.
- Ruling: `Start` and `together()` moved from tests/e4/test_accounts_races.py to tests/helpers.py, which also has make_evaluation() now.
- The demo no longer writes restart_during_evaluation at each start: exam 7 is a draft and nobody sits practice evaluation 8. docs/DEMO.md said two such lines were expected; the sentence is gone.
- Requests adapted, no assertion weakened: tests/system/support.py cancels the demo's draft exam before it puts problem 12 into the bank (EV003); tests/schema/test_problems_ddl.py's case 22 is of a problem of no exam, and problem 12 is refused; tests/system/test_watchdog_system.py starts with the demo as it is in place of closed sessions, and then publishes 7 and sits 8.
- tests/system/test_burst.py failed first (2 tests): it needs Submits and Runs in two classes to tell the policies apart, and code_eval's class in db/seed.sql is 3 now (PRODUCT_SPEC section 15). The test sets class 2 in its own database; its assertions stay.

## Step 2, a job and its sitting

- Tests first: tests/e2/test_sitting_submit.py, 20 tests, 20 red with only the new field in SubmitRequest, each for its missing rule; then green. D-335's line came before its test, so it was taken out once: 9 of 18 red, then put back byte for byte.
- **The count of Submits, seen with EXPLAIN:** with the plan's LIMIT 31 PostgreSQL read the whole table (5,260 rows) or its primary key from the start (5,231 rows for 31), since a scan that may stop early looks cheap. Without the LIMIT it reads the sitting's own range of jobs_sitting_idx, 60 rows for 30 Submits and 30 rejudges, and none of 200 Runs. The bound is the rule itself: an exam's sitting never holds a 31st Submit.
- Adapted, requests first (before 65feee1, now): test_validation.py 95 and 95, test_v1_batch.py 1 and 1, test_spooled_submit.py 36 and 36, test_zip_parity.py 180 and 180, tests/e4/test_uploads.py 50 and 50, test_profiles.py 87 and 95 (new: two Runs of a problem, five servers for D-335, a Run on less than a slot), tests/system/test_burst.py 2 and 2.
- Assertions that changed, each because its rule did: a Submit outside a sitting has class 3 (section 15); who names a sitting must own it, 404, and it must be open, 409, where an open lab session gave anybody class 1; the benchmark types and python_ml belong to no sitting; the sitting is checked before the problem; D-80's pin is D-392's rule now (the sitting ends while the payload is written: it counts, the next one does not); a sitting's event names it; a playground Run has 4,213 MiB on S0, and the burst test sums the 28 largest jobs in place of 60 equal ones.
- Runs: tests/e2, tests/e4/test_uploads.py and tests/common/test_ports.py 722 passed, 3 skipped, 1 failed (239 s): a case I had added to test_uploads.py, wrong because the API answers a sitting_id with 404 until E4-8; taken back, 50 passed. test_burst.py 2 passed (45 s). The next chat ran what was missing, test_sitting_submit.py again and, for transition()'s event, tests/e4 test_transition.py, test_hub_flow.py, test_reconcile.py and test_lost_worker.py, with tests/system test_lab_exam_fake.py, test_add_problem_system.py, test_demo_burst.py and test_restart.py: 170 passed, 1 deselected (Docker), 138 s. ruff 0, pyright 0.

Settled here:
- Ruling: no LIMIT in the count of Submits (above; the plan's section 5 says LIMIT 31).
- Ruling: sitting_id is checked before problem_id (the plan's order; D-193 had the lab session after it), since the sitting says which problems there are. The Submits left are checked after the file's name, so a wrong file is named first.
- Ruling: a Run is never judged by its arrival: it needs its sitting open at the insert. It counts for nothing, and one that ran after the end would only hold a place.
- Ruling: sitting_id and rejudge_of are in an event only when the job has them; D-237 has them "as null until E2-8", and the hub sends what is there. A page must read a missing key as none.
- Ruling: a Submit's arrival becomes a moment of the database's clock once, before any lock; the time that this one answer takes counts for the student.
- Ruling: the problem and the language are not judged again under the lock: EV001 freezes them once an evaluation has a sitting.
- Ruling: the 30 are counted for an exam's Submits only, cancelled ones included. A practice sitting has no cap (section 15 gives it none).
- Ruling: the class comes from the evaluation's kind (1 and 2) in E2's code, not from a table.
- For the close: PRODUCT_SPEC section 12's table gets the playground's memory (D-335), which the plan's list of sections leaves out.

## Step 3, a sitting's life

- Tests first: tests/e2/test_sittings.py (20 tests), R4 through join() and start() in test_evaluations.py, R1 in tests/e4/test_auth.py, two in test_hub.py, the five new calls in test_ports.py. With the interfaces and stubs alone 49 failed, 8 passed, 1 error (the teardown of a failed hub test), each for the missing code; then 56 passed and 1 failed: make_evaluation() opened every evaluation to all, also one that names classes, so R4 let everybody in. The helper was wrong, not the code.
- **Planted bug, EV004 does not ask class_members** (db/schema.sql, `IF false AND NOT EXISTS`): caught, 3 failed and 5 passed: the class test of test_sittings.py and R4's cases for an exam and for a practice evaluation. Put back byte for byte.
- Adapted, requests first (tests before, now): test_evaluations.py 16 and 16, test_auth.py 28 and 29, test_hub.py 26 and 28, test_liveness.py 17 and 17, test_lost_worker.py 5 and 5, test_ports.py 5 and 5. No assertion changed; E4Service takes the hub's close_users as its third argument. school_class() moved to tests/helpers.py, login_of() is new there.
- Runs: tests/e2 test_sittings.py, test_evaluations.py and test_sitting_submit.py, tests/e4 test_auth.py, test_hub.py, test_hub_flow.py, test_hub_socket.py, test_liveness.py, test_lost_worker.py and test_people.py, test_ports.py and tests/system/test_startup.py: 438 passed, 1 skipped, 1 failed (286 s). The one is left from step 1, whose demo writes no restart_during_evaluation any more: test_startup.py still expected that alert. It expects no alert at all now, and the three watchdog tests pass (21 s). ruff 0, pyright 0.

Settled here:
- Ruling: EV004 alone decides who may sit. join() asks only after a refusal why, in this order: cancelled, over, not open yet, another class (403). It is not tried again (CLAUDE.md's retry rule); a second sitting at the same moment (23505 of either one-sitting key) is, and writes no tx_retry line.
- Ruling: join() of a practice evaluation and start() of an exam are 404. A draft answers 409 "has not opened yet", like one that opens later, so a student cannot tell that a draft exists by another answer.
- Ruling: a repeated join() follows bind()'s rule: the same login gets the same sitting, a new one takes it once the bound one is gone, any other is 409. The address range is asked at every join, a repeat included.
- Ruling: bind() is False once the sitting has ended or its time is up, and True without a write for a practice sitting.
- Ruling: record_flags(): counts that are no such counts are 400 before any transaction; all zero, a practice or ended sitting, too soon and past the 200th are False. A clock that was set back holds up no later flags.
- Ruling: `sitting` events go out for a join, a start and an end, not for bind(). `Extended` comes with step 5, its first user.
- For E4-8: end a student's logins by the sitting that has ended, never by the student: an old exam sitting that is closed late can share the login just bound to the next exam. Close the student's sockets after a join and a start as well, since what they may see changes. The 4401 close usually overtakes the event of the end.
- For step 6: queued Runs of a sitting that has ended stay until SittingSweep takes them; the end of a sitting should wake it.

## Step 4, a Submit that arrives in time (D-209, R3)

- Tests first: tests/e2/test_receipts.py (9 tests, the receipts alone: caps, ages, bytes read) and 15 cases in test_sitting_submit.py: all 15 failed and the module was missing; then 42 passed and 2 failed, both wrong in the test: it counted the queue's own entries into E2's lock, and it expected a late answer before the deadline had come.
- **Planted bug, a Submit is judged by when it is stored:** caught, by the 4 s hold over the deadline and by the busy server's retry. Four more of mine, each put back byte for byte: 120 s from the refusal behind a job (2 failed), no receipt for a refusal under E2's lock (3), a receipt that is not used up (1). The fourth, a retry that loses its receipt's moment, passed 11 tests: a retry that waits 10 s can outlast its own receipt, and nothing tested it. A test was added and now catches it; the code was right.
- Adapted: wait_for_waiters() moved from test_student_limits.py to tests/helpers.py. No assertion changed.
- Runs: all of tests/e2, tests/e4/test_uploads.py, test_ports.py and tests/system/test_lab_exam_fake.py: 788 passed, 3 skipped (259 s). After it two small changes, old receipts dropped before the resync's read (a database that is down ended the cycle first; seen red) and a docstring: test_receipts.py, test_sitting_submit.py, test_cycle.py and test_admission.py 72 passed (47 s). ruff 0, pyright 0.

Settled here:
- Ruling: 20 receipts a student, not a sitting (the plan's section 5), and the key names the student too: while the database is down nobody can say whose a sitting is, and a student who makes up sittings would push out others.
- Ruling: the SHA-256 is worked out for every Submit of a sitting, not only for a refused one: one read of at most 64 KiB more, since the database may fail before anything else is known. A longer file is not read.
- Ruling: every refusal starts the 120 s again and keeps the first arrival; no receipt is older than 15 min, counted from that arrival. Else a student who tries again faithfully would lose the claim while the server stays busy.
- Ruling: behind another Submit the end is read from job_state_history, one indexed read, and only for a file that has such a receipt. A lost worker's job that runs again counts as active again.
- Ruling: a lost COMMIT answer leaves a receipt too. If the job is there, the same file is answered with its number.
- Ruling: a full disk or another error of the server's own leaves no receipt: the plan names a 503, a database error and an active Submit's 409. To be weighed by the reviewer: the student loses that Submit if the deadline passes first.
- Ruling: the cycle's resync drops old receipts every 30 s, so none waits for a later Submit. The 11 s hold is tested with the wait set to 0.1 s and the 10.0 pinned; the 4 s hold is real.
- For C-5a: the same bytes must be sent again, within 120 s of a 503, or within 120 s of the end of the job that a 409 names. For E4-8: E2 no longer bounds how many Submits of sittings wait, E4's 16 upload places do.
- For step 6: a receipt lets a Submit in for up to 15 min after the end. Its file is the one that came in time, but cases that staff release by hand before that are out when it is judged.
- For X-4+6: sitting_submit_turned_away has why: busy, database (both WARNING, target 0) or active_submit (INFO), and receipt.

# Part 2, the teacher's side: steps 5 to 10

## Before step 5, the owner's answers on part 1 (2027-01-01)

- Part 1 is accepted, with the limit of 20 receipts a student and the 15 minutes at most. The development database is not reset; the owner rebuilds it once after the merge.
- **A full disk leaves a receipt (D-394):** the test first, with the payload's folder and its file refused (ENOSPC): 2 failed, both with "has ended" for the same file sent again; then green. test_sitting_submit.py, test_receipts.py and test_spooled_submit.py 80 passed, 3 skipped. ruff 0, pyright 0. Any OSError of submit() counts, not only ENOSPC: each is the server's own.
- For E4-8 and C-5a: E4 answers a full disk with 507 and another disk error with 500, so the page sends the same file again after those too, not only after a 503. When E4 itself cannot write the upload into the spool, E2 never sees the file and leaves no receipt.

## Step 5, the controls

- Tests first: tests/e2/test_power_cut.py (20 cases) and test_controls.py (63), with the port's entries in test_ports.py: 84 failed, 7 passed, 81 of them for want of the code. Then app/e2_scheduling/controls.py: 90 passed, 1 failed (the test opened a login inside its own transaction). Then green.
- **Planted bugs, both caught, each put back byte for byte:** give_time_back adds the lost time to the old end, not to the later of now and that end: 9 of test_power_cut.py failed. A control writes its event in a second transaction: 14 of test_controls.py failed, every control of the lost COMMIT answer among them.
- Adapted: time_passes() in tests/helpers.py also moves the moments inside the events server_down and end_now. sittings.py's one_a_student(), tell(), push() and close_sockets() are public now, and evaluations.py's record() takes a request_id. No assertion changed.
- Runs: test_power_cut.py, test_controls.py, test_sittings.py, test_evaluations.py, test_sitting_submit.py, test_ports.py and tests/e4/test_alerts.py: 265 passed (105 s). ruff 0, pyright 0.

Settled here:
- Ruling: the port's names are lock_sitting() and unlock_sitting(), because E2Service.lock is E2's lock, and release_evaluation(), because release() is E3's in the same tables of calls. The events keep the plan's kinds. If wrong: a rename.
- Ruling: give_time_back adds up the outages one by one from their events; down_from and down_to only say from when to when nobody has answered. With the two columns alone, two cuts with an hour of work between them would give that hour too.
- Ruling: an outage ends at the last end of somebody who was writing, and the 90 s are counted in that part: a cut from 11:59 to 14:00 of an exam until 12:00 is one minute, no outage.
- Ruling: whoever goes on has 60 s at least: after End now's undo, after give_time_back and under a shorter time for the class, where nobody is left less than that, or less than they had.
- Ruling: undo_end_now stays possible until the cases are out (B), and the class's end moves only if it still lay ahead when End now was pressed.
- Ruling: reopen() counts from the later of the student's own end and the class's, works after End now, and frees the login. Any other open sitting of that student is a 409, a practice one too: one student is no class, so the teacher can ask them to end it.
- Ruling: lock, unlock and move always write an event, also when nothing changes. Otherwise a lock that is sent a second time late would lock a student who was unlocked meanwhile.
- Ruling: the controls are for lab evaluations; a practice one can only move and be cancelled, else 409 "this is for a lab evaluation only".
- Ruling: an announcement may hold newlines and every character of a script, but no control character and no half of a surrogate pair (400).
- Ruling: what EV004 or EV005 still refuses inside a control is a 409 in the trigger's words, never a 500.
- Done early from step 6: the words of evaluation_downtime, evaluation_ended_now and evaluation_extended, since test_alerts.py asks for the words of every kind that is raised.
- For E4-8: the pages of reopened students learn it by the sitting event; their sockets close only at the hub's own check of the login, up to 60 s later. move() frees the sitting, so end the student's logins before it. Evaluation ids in a path: 404 for an unknown one comes from E2, whose evaluation it is from E4.

## Step 6, SittingSweep

- Tests first: tests/e2/test_sitting_sweep.py (20 tests) and two rows of test_watchdog.py, red for want of sweep.py. Then app/e2_scheduling/sweep.py, E2Service.cancel_ended_runs() and sitting_ended, the thread in app/main.py (after the admission loop, before E4's sweep, at the start and at the stop), two checks in app/watchdog.py and their words. 118 passed and 10 failed at the first run, all ten wrong in the tests: a miscounted tick, a comparison of times that the test had moved, and a call without the new argument.
- **Planted bugs, both caught, each put back byte for byte:** the 15 minutes run on the database's clock from closes_at: 8 failed. The sweep cancels only the Runs of sittings whose time it ended itself: 4 failed.
- Found while writing it: a stop that came between the loop's look at its flag and the clearing of its wake-up would have waited 30 s for the next tick, 25 s past the stop's own limit. The wake-up is cleared first now, and a test holds it.
- Adapted: later() and crowd() moved from test_controls.py to tests/helpers.py. test_startup.py: the order of the start and the stop has "sittings" (the rule itself changed); test_watchdog.py's _watchdog() gets one more loop. No other assertion changed.
- Runs: test_sitting_sweep.py and test_watchdog.py 128 passed (34 s); test_sittings.py, test_controls.py, test_alerts.py, test_startup.py and test_watchdog_system.py 169 passed, 1 skipped (130 s). ruff 0, pyright 0.

Settled here:
- Ruling: a tick whose read fails, and an evaluation whose own transaction fails, begin the 15 minutes again, as a restart does: the plan says 15 minutes in which the server was up. One evaluation that fails holds up no other.
- Ruling: an exam counts as over once its window has passed, somebody sat it and nobody can write, and while no outage waits for an answer. Before the cases come out all of that is asked again under the evaluation's lock.
- Ruling: end_sitting() and End now wake the sweep, if they ended something. A practice sitting that a join or an extension ends waits for the next tick, 30 s at most: 500 joins in a minute would else be 500 ticks.
- Ruling: the sweep's one read also says whether expired practice sittings or queued Runs of ended sittings exist, so a tick with nothing to do is one statement and never takes E2's lock.
- Ruling: the event of cases that come out by themselves is cases_released without an actor, and the line in server.log cases_released.

## Step 7, the rejudge

- Tests first: tests/e2/test_rejudge.py (14 tests) and the port's two entries, red for want of rejudge.py. Then app/e2_scheduling/rejudge.py (class Rejudge, which E2Service inherits), judge_profile() in validation.py, which a Submit uses too. First run: one slip of mine, an archive's name among the four source names, and 2 tests that moved a job on without taking it out of E2's queue. Then green.
- **Planted bug, rejudges count as the student's active jobs:** caught by the student who submits beside a rejudge; put back byte for byte.
- Runs: test_rejudge.py, test_ports.py, test_controls.py, test_sitting_submit.py and test_validation.py: 218 passed (89 s). ruff 0, pyright 0. No assertion adapted; controls.py's run_control(), earlier(), did(), only_lab() and only_published() are public now.

Settled here:
- Ruling: a Submit is judged again if it had been allocated when the rejudge began, by the jobs' history: one whose sandbox failed to start or that was cancelled while it ran counts too, one that was taken back while it waited does not. The event keeps the last line of the history, not a time, so a clock that is set back changes nothing, and a repeat after a stop finds the same Submits.
- Ruling: no Submit judged yet, more than 2,000, an earlier rejudge under way and limits that no Submit would get either are 409, a problem that is not in the evaluation 404, all before the first insert. Lab evaluations only, also once they are over or their cases are out.
- Ruling: after a cancel a job that runs is judged to its end, and the next rejudge waits for it. The newest rejudge's verdict counts (section 13), so the old one's does no harm.
- Ruling: the event keeps the first new job's number; one rejudge's jobs are those up to the next one's first, so a repeat that comes late neither answers with nor cancels the next one's.
- Ruling: 100 jobs are one INSERT, not 100: E2's lock is held for some 20 statements, whatever the batch's size (a test counts them).
- For E4-8: rejudge() and cancel_rejudge() send no `evaluation` event, only each job's job_state with rejudge_of; the staff page reads the count from the event. A 202 for a class of 2,000 comes after 20 transactions.

## Step 8, scripts/add_evaluation.py

- Tests first: tests/e2/test_add_evaluation.py (37 tests), red for want of the script. Then scripts/add_evaluation.py: 37 passed (29.5 s). ruff 0, pyright 0.

Settled here:
- Ruling: the file is refused before it is parsed when it holds more than 64 KiB, which 20 problems and 20 classes never reach; the values then pass the same checks as a control's, in create().
- Ruling: classes are named by their number, which the class's page shows, since two terms may hold classes of the same name. A number outside BIGINT is refused like an unknown one.
- Ruling: a practice evaluation may leave its window out; a lab one may not.
- Ruling: exit 2 for a file, an option or a rule that refuses it, 1 for the database. When the answer to a COMMIT is lost the script says what may have happened: a draft that nobody can join, or a publication that a second run leaves as it is.

## After step 8, a hole in step 7 (found by the automatic security review of its commit, HIGH; adopted, fixed)

- A rejudge's job has the student as its user, so the student could cancel it with POST /api/jobs/{id}/cancel and keep the marks that wrong cases gave. Test first, queued and running: 2 failed with 202. Now 403 for everybody but an administrator; the teacher has cancel_rejudge(). The student's own original Submit is as before.
- For E4-8: a student's job list and job page show a rejudge as any job of theirs; before the results are released they must not show its verdict.

## Step 9, the races

- tests/e2/test_evaluation_races.py: 26 tests, every row of the plan's question 6, 100 turns each, real threads on connections of their own, a barrier. Each turn is judged whole, both orders are seen in every race (45 to 76 of 100 turns for the first side), no tx_retry line, assert_invariants().
- **A bug of step 3, found by the first run and fixed:** the second of two joins of one student (a double click, two PCs) could be told "your sitting of this evaluation has ended" while it was open. join() first looks for an open sitting and then whether the student had sat; the first join committed in between. It now asks only for a sitting that has ended, so the insert meets the other one (23505) and the join goes round again. Red in turns 1 and 3, then green.
- **Planted bug, the controls lock the evaluation FOR UPDATE:** caught by the extension, the sweep and End now beside a Submit, 3 failed, all by the tx_retry line alone: every outcome was right, since the retry hid the deadlock. Put back byte for byte.
- The other failures of the first run were the tests': a Submit reads, judges and writes its payload before its first lock, so it never came first until its rival started up to 40 round trips late. The file took 317 s, then 120 s: a race's 100 exams are made and moved in time at one go.
- Adapted: time_passes() takes several evaluations; judged() moved from test_rejudge.py to tests/helpers.py. No assertion changed.

Settled here:
- Ruling: of one control sent twice the order is read from the event's actor (two teachers send it), of two joins with one login from the address that was kept: both got the same answer, so nothing else tells them apart.
- Ruling: the sweep's side is what a tick does for one exam (_settle, _release), not a whole tick, which would look at the exams of all earlier turns too.
- Runs: test_evaluation_races.py 22 passed of 26 (120 s), then the 4 corrected tests 4 passed (43 s); test_sittings.py, test_rejudge.py, test_power_cut.py, test_sitting_sweep.py, test_sitting_submit.py and test_controls.py 194 passed (126 s). ruff 0, pyright 0.

## Step 10, the close

### Review pass 1: pr-review-toolkit:code-reviewer (Opus 5.6, effort high), once over main...3c0a097

18 findings, none critical; the number in brackets is its confidence. Fixed is only what the owner named: lost data, a broken exam, a hole, a stopped server, something false told to a user.

| # | Finding | Status |
| --- | --- | --- |
| 1 (80) | an outage is not counted once everybody who had joined has ended, though others could still come, and give_time_back then says "the server was not gone", which is false | adapted: the words are fixed (fixed); the rule is the approved plan's (question 1), so the owner decides it |
| 2 (80) | the sweep does Runs before exams, and waits for E2's lock without limit: a lock held for over 90 s stops every settle(), and the next one notes an outage that never was | adopted, fixed. That a Run of a sitting closed by the same tick goes at the next one, 30 s later: accepted, it costs capacity only |
| 3 (78) | a cancel of a rejudge that is cut off after its event cannot be finished by a new press: 409 "no rejudge is under way" while its jobs wait | adopted, fixed |
| 4 (85) | a disk error while the file is hashed leaves no receipt and no line | adapted, fixed: hashed once more when the Submit is turned away |
| 5 (85) | undo and End now again between two ticks: the 15 minutes do not begin anew, and the cases come out early, for good | adopted, fixed |
| 6 (65) | a clock set back during an unanswered outage: down_to before down_from, and every look at that exam fails | adopted, fixed |
| 7 (75) | add_evaluation.py with the year 3027 or 9999: a traceback after the draft was added, against its own words | adopted, fixed: years outside 2000 to 2100 are a 400 |
| 8 (80) | a number of over 4,300 digits in that file is a traceback | rejected: nothing is written, and staff wrote the file |
| 9 (75) | ip_range "10.1.0.0/255.255.0.0" passes the check and PostgreSQL refuses it | rejected here, a note for X-3: nothing is stored and the script says so |
| 10 (60) | a Submit that arrived before the teacher locked the sitting is refused and not remembered | rejected: the plan lists the 409, and a lock is the teacher's will; told to the owner |
| 11 (60) | after a lost COMMIT answer the same file may become a second job once the first was judged | rejected: no verdict is lost, one of 30 Submits is |
| 12 (70) | the schema lets a published evaluation lose its last problem before the first sitting | rejected here, a note for X-3: no code does it |
| 13 (50) | "it is over" when the class is shortened while one student with more time writes | rejected: the refusal is right |
| 14 (55) | two controls of two exams with shared students may take the sittings in opposite orders | rejected: 40P01 runs again, and nothing was sent before |
| 15 (50) | nothing watches a sweep that hangs | rejected: E2's lock and the database have their own alerts, and 2 bounds the wait |
| 16 (35) | a login that is just being bound can be dropped by another login of the same student | a note for E4-8 |
| 17 (40) | a rejudge's job of a lost worker counts as ended for a moment | rejected: double work at most |
| 18 (70) | until E2-9 a large rejudge goes ahead of an exam's Submits once it has waited 60 s | a note for E2-9 and C-4: no large rejudge during an exam |

- The fixes of pass 1, each with its test first: 22 failed for the findings' reasons, then the six files 204 passed (128 s), ruff 0, pyright 0. 1: the 409's words name what is not counted. 2: exams first, Runs last, and 10 s at most for E2's lock, then the tick counts as failed. 3: the next press finishes a cancel that was cut off. 4: hashed once more, and the line in any case. 5: the 15 minutes belong to one end. 6: the smaller start, the larger end. 7: years 2000 to 2100.

### Review pass 2: backend-design:schema-reviewer (Opus 5.6, effort high), once over main...3c0a097

15 findings; no lost data, no deadlock, no stopped server.

| # | Finding | Status |
| --- | --- | --- |
| 1 (90, that it happens 35) | EV004 lets a student join an exam whose cases are out, once the clock went back behind its end; nothing closes that sitting | adopted, fixed: EV004 and the words of the refusal |
| 2 (80) | record_publication() writes that the problems went into the bank when EV003 then refuses, because another exam still hides one of them | adopted, fixed: a 409 before the event |
| 3 (90) | a draft whose end has passed: publish says its end has passed, reschedule says publish it first | adapted, fixed: publish's words name the way out; that a draft may move is not in the plan, a note for X-3 |
| 4 (92) | "End now ends it" for a practice evaluation, which has no End now | adopted, fixed: the words; that nothing closes a practice evaluation somebody has started is a question for the owner |
| 5 (75) | after bind() from another computer client_ip still names the old one | a note for E4-8: nothing reads it yet, and bind() needs the address in its port |
| 6 (50) | an exam takes a problem whose cases another class has seen, and nobody is told | a question for the owner, a note for X-3: one line in the script's and the page's summary |
| 7 (90) | EV006 watches INSERT alone, so an UPDATE could make a rejudge of a Submit | rejected: no code does it, jobs are E2's own |
| 8 (70) | roster_only is false by default, the open side | a note for X-3: create() always sets it |
| 9 (80) | shortening an exam after the clock went back by an hour can be a 500 | rejected: nothing is written |
| 10 (45) | no index gives a rejudge's batches their order | a note for C-4, to be measured |
| 11 (60) | three reads take the clock before they wait for the lock | rejected: 5 s at most, and no Submit |
| 12 (85) | demo.sql publishes evaluation 8 without its event | a note for E4-8, which shows the history |
| 13 (65) | evaluation_events_evaluation_idx serves no query yet | a note for E4-8 |
| 14 (45) | a student can start and end practice sittings without a limit | a note for E4-8: the per-user rate on both routes |
| 15 (60) | EV003 has no check among the invariants | a note for X-3 |

- The fixes of pass 2, each with its test first: 4 failed for the findings' reasons, then test_evaluations_ddl, test_sittings, test_controls, test_evaluations and test_add_evaluation 390 passed (107 s), ruff 0, pyright 0 on the whole project.

### The close

- The hand check of the plan's section 8, first run, on a clean checkout of 3c0a097: the demo, the smoke and 12 Runs on Docker passed. The server was killed 78 s before the exam's end, which by the rule of step 5 (90 s of exam time) is no outage: nothing was noted, and give_time_back said "the server was not gone during this evaluation". The same false words as in finding 1.
- The hand check again, on a clean checkout of 5abbc61 with a new database and data folder: reset_db.ps1 -Demo (25 tables, 39 foreign keys), the server on Docker, smoke's five steps, 12 of 12 Runs; scripts.add_evaluation added and published an exam of 4 minutes, one student sat it. The server was killed 130 s before the end and came back 62 s after it: 137 s of exam time noted, the alert evaluation_downtime on the console, the sitting closed at its deadline, the cases hidden. give_time_back() opened it again with 2 min 17 s left. Events: publish, server_down, end, give_time_back. Invariant query 0 rows; the one ERROR line is evaluation_downtime. The database orch_e28 is dropped; the checkout and its data stay in the session's scratchpad, since the guard refuses recursive deletes outside the project.
- At 5abbc61: the full suite 3917 passed, 15 skipped, 88 deselected (1914 s; 3365 at the last close, when it took 1592 s), no failure. The Docker system tests 8 passed (115 s). No further system test expected the old demo's exam. Not run: E1's other Docker tests and R1 (the slice changes none of E1's sandbox code), Node (web/ is unchanged). ruff 0, pyright 0 on the whole project and the hooks.
- The owner's orch (still its 20 tables) and ./data (last written 2026-12-31) are untouched. No test database is left.
