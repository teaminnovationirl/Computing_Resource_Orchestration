# E1-4: log

The slice's record (docs/plans/E1-4.md), steps in order.

## Step 0, the leaner build

1447ba2: docs/plans/lean-build.md put into CLAUDE.md (130 lines), PRODUCT_SPEC, NOTES, SUMMARY and decisions (D-368 to D-370), with the owner's addition on small fixes.

## Step 1, R1

- bench/r1: 8 Accepted, 4 Wrong Answer, 3 Time Limit Exceeded, 2 Runtime Error, 2 Compilation Error, 1 over its memory; 8 in C, 4 in C++, 5 in Java, 3 in Python.
- First run, one program at a time: 19 of 20 in 163 s. re_c_segmentation_fault.c got WA. Root cause (compiled and disassembled in judge-c:1): gcc -O2 left the write through the null pointer out, so the program ended with 0 and printed nothing; the judge was right. The pointer's target is volatile now, and the program ends with 139. No fault of the engine, so no review.
- Then four at a time inside the one pytest process. Its first try failed in a test helper: make_job's _allocate() loads the capacity when there is none, and four threads did so at once; the test loads it first.
- Three runs on real Docker: 20 of 20 in 50 s, 20 of 20 in 43 s, 20 of 20 in 41 s. No bug in the engine, the sandbox or the judging was found.

## Step 2, the statements

Problems 12 and 13, two samples each. The tests work the answers out again and check that no sample is a hidden case.

## Steps 3 and 4, add_problem and publish_problems

- Tests seen failing first (the module and the method were missing), then green: 73 in tests/e1/test_add_problem.py, 4 in test_publish_problems.py, 2 in tests/system/test_add_problem_system.py (the command beside a running server, on FakeRunner and on Docker: the sample's Run AC, the Submit Accepted 3/3).
- Found on reading the code again: after a connection lost in the middle of a COMMIT, a SELECT does not see a COMMIT still under way, and the files would have gone from under rows that stand. A test showed it; the check now writes a row of the same number and takes it back, which waits.
- The automatic security review of 6344e67, one finding (medium): read_problem() followed links. Adopted: harmless in the script, where the owner reads their own folder, but X-3 will read uploaded folders with it. Links and Windows junctions are refused by name, OneDrive's files are not; the test failed with the check switched off. Fixed.

## Step 5, the close

- On ac2f69b: pytest -q 2900 passed, 15 skipped in 1321 s (one process: a session rebuilds the shared test database); Docker system tests 8 passed in 116 s; R1 once more, 20 of 20 in 44 s; ruff and pyright 0; Node 267 of 267 (on 6344e67, no page changed).
- A clean checkout with a database and a DATA_DIR of its own: reset_db.ps1, app.main on Docker, smoke.py's five steps, add_problem.py beside the running server (problem 101, exit 0), the same folder with a stray 09.ot refused by name (exit 2), db/invariants.sql 0 rows. The database was dropped again.
- No reviewer ran (light, D-368): no bug in the engine, the sandbox or the judging was found.
