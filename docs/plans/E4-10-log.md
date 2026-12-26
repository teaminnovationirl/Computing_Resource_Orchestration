# E4-10: log

The slice's record (docs/plans/E4-10.md), steps in order. Part 1, the server: steps 0 to 9.

## Step 0, the records

The plan with the owner's six changes (R1 to R6) approved on 2026-12-26. Decisions D-373 to D-377; docs/SUMMARY.md has E1-4's merge commit.

## Step 1, the database

- Tests first: 52 failed and 151 passed before the tables, for the missing tables, names and counts; then green.
- The four tables, two columns, triggers and grants as planned. PostgreSQL 16 answers a refused ON DELETE RESTRICT with 23503, not 23001 (18's): the new tests say so.
- db/demo.sql is new; `reset_db -Demo` (`--demo`) loads it and copies seed_data/problems, tested by running the script on a database of its own, with and without it.
- Beyond the plan: an older database lacks the four tables too, and the start's answer listed them without a fix. The missing columns are now looked at first, whose answer says to rebuild with scripts/reset_db.
- tests/schema, tests/system/test_startup.py, tests/common/test_startup_checks.py and tests/e3/test_placement.py: 245 passed, 1 skipped. ruff 0, pyright 0.
- The automatic security review of 37b8544, two findings (both medium), both adopted, both the plan's step 2: (1) nothing reads users.status yet, (2) a NULL password_hash reaches login's check, a 500 that tells such an account from an unknown one. Fixed in step 2.

## Step 2, login and one spelling

- Tests first, against stubs: 15 failed, 11 passed and 41 errors; then green. tests/e4/test_auth.py, test_spelling.py and test_job_log.py: 171 passed; test_add_users.py, test_accounts_races.py and test_throttle.py: 53 passed; the other users of the login (test_roles, test_hub_flow, test_hub_socket, test_api_reads, test_login_burst, tests/system/test_demo_burst.py, test_smoke_script.py): 110 passed, the 300 logins in 32 s. ruff 0, pyright 0.
- canonical() cuts spaces, tabs and no-break spaces only: a line break in a user ID stays the 400 it was. Only ASCII text is turned into capitals, since Python makes an ASCII letter of a few others.
- R3 seen red once: with FOR UPDATE in lock_accounts() the job of a locked student failed with LockNotAvailable; with FOR NO KEY UPDATE it commits. The part with 500 accounts comes with step 4.
- Requests adapted, no assertion weakened: make_accounts() makes its IDs in capitals, since the export's log line names the filter as the server counts it; test_add_users.py's IDs likewise.

## Step 3, the class list

- tests/e4/test_classlist.py: 47 passed. ruff 0, pyright 0. Its tests were written first but not run before the parser existed, against the plan's order; run afterwards against a naive parser (split at line ends and commas), 46 of the 47 fail.
- .xls is refused with the same words as .xlsx, and UTF-16 (Excel's "Unicode Text") as text that cannot be read.

## Step 4, classes

- Tests first against a skeleton: 37 failed. Then tests/e4/test_classes.py 37 passed; test_accounts_races.py, test_spelling.py and test_roles.py 30 passed. ruff 0, pyright 0.
- R3 with 500 accounts and race 8 passed at once, so each was run once with its bug: FOR UPDATE gives LockNotAvailable (2 tests fail), an import without its ORDER BY a deadlock in the 2nd of 100 turns.
- An import runs 8 statements at most, with the route's own check 9 (the plan's bound is 10), for 1 row as for 500.
- Settled here: a name that a list changes or gives is an event too (`named`), written with the others in one statement. An account that has no name (scripts/add_users.py made it) gets the list's; nothing is lost. Names that differ in capitals alone are not listed as different, or a list in capitals would show 60 of them and hide the wrong one.
- tests/e4/test_roles.py: nine rows more; the walk over create_app()'s routes puts a 1 for every path parameter, not for two named ones (request only).

## Step 5, sign up, personal codes, one's own password

- Tests first, without the routes: 71 failed; one passed for the wrong reason (every answer was a 404) and now also names the answer it expects. Then tests/e4/test_signup.py, test_codes.py, test_accounts_races.py, test_auth.py and test_login_burst.py: 140 passed; test_roles.py passed with the four races. ruff 0, pyright 0.
- 300 sign ups behind one address: the last in at 30.7 s with 4 hashes at once, a hash held for 0.4 s as in the login's burst (31.5 s).
- Races, each run once with its bug: 7 (the class read without its lock) let in 101; 2 (a code read, not deleted) logged in both. Race 9 first passed even without R1: the sign up always came last, after its hash. Both sides now meet after the hash, the sign up is first in about 50 of 100 turns, which the test asserts to be neither 0 nor 100, and without R1 it fails.
- Sign up asks for a digit in the USN, as the class list does, so that no account can wait which no list could name.
- Auth.login()'s check is now Auth.confirm(), which the change of one's own password uses too.
- The automatic security review of 09cfb99, one finding (medium), adopted: once a personal code has expired, whoever took the USN could take it again with the class code. Seen in a test first, then fixed: a personal code that nobody has used refuses the class code, expired or not. A block ended the code by deleting its row, which left the same way in after an unblock: it now expires it. Fixed in step 6 (D-378).

## Step 6, people

- Tests first, without the routes: 95 failed and 23 passed, those that expect a 404. Then tests/e4/test_people.py, test_signup.py, test_codes.py, test_classes.py and test_roles.py: 235 passed; test_accounts_races.py's races of steps 5 and 6 passed. ruff 0, pyright 0.
- Races 4, 5 and 9: with both sides let go at the hash, one of them still came first in 99 or 100 of 100 turns. Now one side, and then the other, is late by 0 to 6 round trips to the database; each comes first in 41 to 65 of 100 turns, and the tests assert that neither order is missing. Race 6 without the administrators' lock left none, for a block and for a new code (2 failed).
- Settled here: an account that waits is in no class yet, so its class's teacher accepts or refuses it and sees no page of it; a teacher does not reach their own account through /api/people. A new personal code for the last administrator who can log in is refused as a block is.

## Step 7, the setup code

- Tests first, against a set_up() that checks nothing: 16 failed and 2 passed; then tests/e4/test_setup.py 18 passed. An earlier red run of that file did not count: a fixture named `setup` is taken by pytest as its own, so all 18 were errors.
- tests/system/test_setup_code.py, tests/common/test_log_routing.py, test_logging.py, tests/e4/test_roles.py and race 3: 36 passed. tests/system/test_startup.py, test_server_options.py, test_restart.py and tests/common/test_startup_checks.py: 76 passed, 1 skipped. ruff 0, pyright 0.
- The start has one step more, `setup`, after `instance_lock`: tests/system/test_startup.py's list of steps names it. When the window cannot take the line, a warning says so (`setup_code_not_shown`), without the code.
- The automatic security review of 56df5d2, one finding (high): a teacher can put any student on a class list of their own and then make a personal code for them, which logs in as that student; a rename and the history come with it. **Pending, for the owner:** it follows from choice C as approved, so nothing was changed. Each step leaves an event that names the teacher. Ways to close it: for a student who is also in another teacher's class, or whom this teacher neither created nor accepted, only an administrator makes the code.

## Step 8, names in the job answers

- Tests first: 10 failed for the missing name, 117 passed; then tests/e4/test_job_log.py and test_api_reads.py: 127 passed. test_roles.py, test_spelling.py, test_api_errors.py and tests/system/test_lab_exam_fake.py passed with them. ruff 0, pyright 0.
- A page of the job log looks a name up at most once a job (counted in the plan's nodes). The queue's names are one statement for each refresh of the shared view, after E2's lock is let go.
- Adapted: a job of the list has 19 fields, the export a column `name` after `student`, so three tests count one column further. No assertion weakened.

## Step 9, the close of part 1

### The planted bugs, one at a time, each put back

| | Caught by | |
| --- | --- | --- |
| 1 | test_accounts_races.py, race 1 with two classes on the list, race 4 with a personal code | 2 failed |
| 2 | test_spelling.py | 1 failed, at the second attempt, see below |
| 3 | test_classlist.py | 1 failed |
| 4 | test_accounts_races.py, race 5, a block and a new code | 2 failed, in turns 5 and 4 of 100 |
| 5 | test_signup.py | 3 failed |
| 6 | test_people.py | 7 failed |
| 7 | tests/system/test_setup_code.py | 1 failed, see below |
| 8 | test_signup.py | 2 failed |

- Bug 2 planted in the throttle alone was not caught (18 passed): typed_id() has made the ID canonical before, and either of the two is enough. With the ID as typed all the way into the throttle, the sixth guess logs in and the test fails.
- Bug 7 first failed for another reason: the code was in the window twice. The test now takes the code from the window once, however often it is there, and fails on server.log.
- The automatic security review reported bug 6 (high) while it was planted. Not a finding: the committed reach() asks for the class.
