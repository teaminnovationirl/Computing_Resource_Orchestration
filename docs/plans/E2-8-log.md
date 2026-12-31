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
