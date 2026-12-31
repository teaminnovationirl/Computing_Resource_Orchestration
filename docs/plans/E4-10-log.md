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
- The automatic security review of 56df5d2, one finding (high): a teacher can put any student on a class list of their own and then make a personal code for them, which logs in as that student; a rename and the history come with it. **Pending, for the owner:** it follows from choice C as approved, so nothing was changed. The personal code and a changed name leave an event that names the teacher; joining the class and leaving it do not (code review, 1). Ways to close it: for a student who is also in another teacher's class, or whom this teacher neither created nor accepted, only an administrator makes the code.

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

### Code review (pr-review-toolkit:code-reviewer, Opus 5.6, effort high, one pass over the whole part)

Nothing critical or high; 14 findings, each checked in the code before it was judged. 3, 4, 10 and 14 reproduced with parse().

| | Finding | Severity, confidence | Judged | Status |
| --- | --- | --- | --- | --- |
| 1 | An account that exists joins or leaves a class without an event or a log line, so a teacher can read a student's history and leave no trace; step 7's entry said otherwise | medium, 90 | adapted: log lines now, that entry corrected; two event kinds (`joined`, `left`) are a change of an approved table, for the owner | fixed |
| 2 | Blocking a teacher ends neither the sign ups they opened nor the personal codes they made | low, 60 | for the owner, with choice C: the plan says what a block ends | for the owner |
| 3 | A header such as "USN No." or "Student's Name" is not known, and the refusal names line 1, not the headings | medium, 88 | adopted: it tells a teacher that a right list is wrong | fixed |
| 4 | Without a header, a roll number of 3 digits or more in the first column makes accounts 101, 102, named by their USNs, for good | low to medium, 82 | adopted: wrong accounts that nothing can delete | fixed |
| 5 | The first look of a sign up locks the class's row, against the plan's "one read" | low, 80 | adopted: a flood of refused sign ups would hold the pool's connections in one queue | fixed |
| 6 | No test notices the staff routes' missing class lock | low, 75 | adopted: a race for the 500th student | fixed |
| 7 | scripts/add_problem.py --owner fac001: "is not a faculty member" | low, 82 | adopted: false, and against D-376 | fixed |
| 8 | One student can fill a class's 100 waiting places | low, 65 | rejected: a student whom the teacher puts on the list needs no place; a note for the class's page | noted |
| 9 | A USN that waits for another class: its own teacher sees "waiting", but Accept and Refuse answer 404 | low, 60 | rejected: that teacher's personal code gives it back; a note for the class's page | noted |
| 10 | A heading with a line break in its cell makes the line named in a refusal one more than Excel's row | low, 80 | adopted: it names the wrong student | fixed |
| 11 | add_users --reset says "Reset" for an account that stays blocked | low, 70 | adopted: false for whoever hands the password over | fixed |
| 12 | add_users inserts in the file's order: a deadlock with an import ends the script | low, 60 | rejected: nothing is written then, and it can be run again | noted |
| 13 | GET /api/classes has no bound for an administrator | low, 55 | rejected: one row a class, counted from an index; a note for O-1, which ends old classes | noted |
| 14 | A name of joiners alone shows as nothing | low, 80 | rejected: only the teacher's own list can do it, and a new name mends it | noted |

Finding 6 was checked: with FOR NO KEY UPDATE taken from both of the staff routes' statements, test_classes.py and test_accounts_races.py still pass (55).

### Security review (backend-design:security-reviewer, Opus 5.6, effort high, one pass over the whole part)

13 findings: 1 high, 4 medium, 8 low.

| | Finding | Severity, confidence | Judged | Status |
| --- | --- | --- | --- | --- |
| 1 | make_code(), block(), unblock() and rename() ask reach() before the row's lock and not after it: a teacher whose request waits while an administrator takes the ID over gets the new administrator's personal code | high, 85 (60 that it is hit) | adopted | fixed |
| 2 | A wrong personal or setup code costs no hash but makes a key of the login's throttle: 10,000 of them push out a victim's delay, and the password guesses go on | medium, 90 | adopted: codes get a throttle of their own (D-379, against the plan's "counted as a failed login") | fixed |
| 3 | One PC with a class code takes every USN of the list that has not signed up; with another class's code it parks up to 100 of them, whose own teacher cannot accept or refuse them | medium, high in an exam, 90 | the first half is what the plan accepts (choice F, question 6); the second for the owner: refuse a USN that is on another class's list | for the owner |
| 4 | A wrong code for an ID nobody has writes an INFO line each time, without a login and without a limit: server.log is turned over in an hour or two | medium, 85 | adapted: such a line is DEBUG, as the throttle's own are; the limits on log lines are X-5's | fixed |
| 5 | A teacher cannot give a waiting USN back safely: Refuse opens it to the same class code, the single add accepts the stranger's password | medium, 80 | for the owner: the class's teacher makes a personal code for one who waits; until then an administrator does | for the owner |
| 6 | An account blocked while its upload runs still submits that job | low, 85 | rejected: one job, which staff can cancel; the same with a logout before this slice | noted |
| 7 | A minute at an unlocked administrator's PC makes a lasting administrator | low to medium, 75 | rejected: a change of the plan (the caller's own password before it); the event names it | noted |
| 8 | A new password ends the other logins, not a copied token of this one | low, 80 | rejected: the plan's rule; a logout ends it | noted |
| 9 | A student's page shows a teacher the other teachers' classes, and the staff's addresses | low, 70 | the plan's "its classes and last 50 events"; for the owner, with choice C | for the owner |
| 10 | A sweep of refused sign ups with a class code tells who has an account, and leaves no trace | low, 85 | rejected: the plan accepts the answers; counting refusals is X-5's | noted |
| 11 | The setup code is in a file when the server's output goes to one | low, 75 | rejected: whoever sends the window to a file reads the code there, or could not set up at all; a note for W-2 | noted |
| 12 | A database error's text could hold a password hash or a class code | low, 60 | rejected: no way to one was found; a note for X-5 | noted |
| 13 | scripts/add_users.py takes a password of one character | low, 75 | rejected: whoever runs it owns the server; the plan leaves its rules as they were | noted |

### The fixes

- Tests first: 19 failed. Security finding 1 is real, not only traced: the teacher's request got the new administrator's personal code. The race for the 500th student passed at once, as the lock was there; without it both ways fail (2 failed).
- The first run of the touched files: 1 failed, 527 passed, 1 skipped. The fix of security finding 4 had taken the wrong setup codes out of the log too, and test_setup.py asks for them; only wrong personal codes for nobody's ID are DEBUG now. 1fa69ba was committed before that result was read, so that commit alone is red.
- The automatic security review of 249dc2d, one finding (medium), adopted: wrong setup codes were counted by the ID typed, so a new ID each time went past the delay, with a line of server.log each. They are counted for the address now, whatever the ID; seen red first. The full suite had begun: stopped at 9 % and started again on the final code.
- reach() is asked again under the account's lock, in a statement of its own. An account whose role changed while an administrator waited is a 409 to look at again, since the administrators' lock must come before the row's.
- Assertions changed with the behaviour, none weakened: five wrong codes now delay the next code, not the login (D-379); a refusal of a list without headings ends with what to do.

### The close of part 1, at a8b9c3d

- `pytest -q`: 3342 passed, 15 skipped, 88 deselected in 1626 s. `pytest -q -m docker tests/system`: 8 passed in 126 s; E1's other Docker tests were not run, E1's execution is unchanged. ruff 0, pyright 0, also for .claude/hooks.
- The hand check of the plan's section 9 on a clean checkout with database orch_e410 and a DATA_DIR of its own, on Docker: every answer as planned, driven by a script over HTTP and the live socket. The list was written byte by byte as Excel's CSV UTF-8 is, not by Excel itself. db/invariants.sql: no rows. `reset_db.ps1 -Demo`: the demo accounts log in, the smoke passes, scripts.demo_burst makes its 40 students.
- Removed: orch_e410 and the checkout. Three data folders of 43 KB in all stay in this chat's temporary folder: the guard hook refuses a recursive delete there. The owner's orch and ./data are as before (rows, tables, files and times compared).

### For the owner

1. Choice C (step 7's entry): any teacher reaches any student by putting them on a class list. Recommended: for a student who is also in another teacher's class, only an administrator makes a personal code; and a teacher's page of a student shows that teacher's classes only (security 9).
2. Two more kinds of event, `joined` and `left` (code review 1). Recommended: yes, now, while no database holds real accounts. Until then server.log has them.
3. A USN on another class's list signs up with this class's code (security 3). Recommended: refuse it with "use your own class's code".
4. The teacher of the class that was asked makes a personal code for one who waits (security 5). Recommended: yes.
5. Blocking a teacher also ends the sign ups of their classes (code review 2). Recommended: yes; the personal codes they made stay, and their events name them.

### Notes for later (to docs/NOTES.md when the slice closes)

- C-6, the class's page: while strangers fill the 100 waiting places, put the student on the list, who then needs none; a member who waits for another class needs a personal code. account.html: a new password ends the other logins, a logout this one.
- X-5: one alert for an address with many refused sign ups; a database error's DETAIL can hold a row's values, a password hash included, so log its primary message only.
- O-1: GET /api/classes gives an administrator every class at once. W-2: the setup code goes to the server's stdout, so to a file when that is one.
- No slice yet: the administrator's own password before a new administrator is made; the token checked again after a long upload; scripts/add_users.py takes a password of any length and writes in the file's order.

## Step 9b, the owner's five answers (2026-12-27; D-380 to D-384)

- Tests first: 27 failed and 264 passed in test_accounts_ddl.py, test_classes.py, test_people.py, test_signup.py and test_accounts_races.py, each for the missing behaviour; then 291 passed. tests/schema, test_codes.py, test_roles.py, test_setup.py, test_add_users.py, test_spelling.py, test_auth.py and test_startup_checks.py: 370 passed. ruff 0, pyright 0.
- One race more, a block of a teacher beside their request to open a sign up, 100 turns, the sign up first in 59 of them. Each of its two bugs was planted once and put back: without the look at the teacher under the class's lock a sign up stays open (turn 8), without the classes' lock before the teacher's row it deadlocks (turn 7).
- The import's statement count is now measured with students who wait with the class's own code, so that every statement of an import runs: 8, and 9 with the route's own check, for 1 row as for 500.
- Assertions that changed with the behaviour, none weakened: lists of events name `joined` too; a student of another class is refused, not left waiting; the page of an account is compared whole as an administrator reads it, and a test of its own says what a teacher reads.

## Part 2, the pages (C-6)

### Steps 10 to 12

- Tests first for each page: the pages before login and the account (Node 267 to 296 passed), the class pages (329), the people pages (350, 0 failed). tests/web/test_pages.py: 47 passed; it now also compares the words of every event kind and the copied limits with the server's. ruff 0.
- Shared parts: form.js (a form that sends itself, with the 429 retry the login page had), ask.js (the question before what ends something, and the one box that shows a personal code). Every personal code is asked for in the same words on the class page and on a person's page.
- The log's notes for C-6 are on the pages: at 100 waiting the class page says that the class list needs no place there; a student who waits with another class's code is told apart, with the way back; the account page says that a new password ends the other logins and not this one.
- Seen in Edge at 1280 and 360 px on a server of its own (orch_e410, 562 accounts): no page scrolls sideways, no console error. Found by looking and put right: the buttons of a student's row broke into single letters on a phone, the button of the sign up form was under the fold.
- Changed while writing the tests: the history's times carry their day, since a history spans weeks; the ids of the people filters have a prefix, since `status` is the page's status line.

### Step 13, names in the lists of jobs

- Tests first: the name stands beside the USN in the job log, on a job's page and in the queue and the running jobs of the console and the monitor; a missing name is never "null", a hidden student has none, a hostile name is text. The job log's line about capitals is gone (D-376: an ID is matched in any capitals).
- Found in the pictures: a name broke in the middle ("1RV23CS056 Farhan", with "Hegde" under it). The name is now a box of its own (table.js, whole(); app.css, .whole): beside the USN where both fit, else under it in one piece, and wrapped only when it is wider than its column. Five tests first, red, then green. Measured in Edge at 1280 and 360 px on the console, the monitor, the job log and a job's page, 40 jobs running and waiting: of the names only the one of 100 characters stands in more than one line.
- Node 354 passed; tests/web/test_pages.py 48 passed.

### Step 14, the close of part 2

The planted bugs, one at a time, each put back:

| | Planted | Failed |
| --- | --- | --- |
| 9 | the personal code stays in the page after Done (ask.js) | class.test.mjs 1, people.test.mjs 1 |
| 9, a second way | it stays when the page is left (ask.js) | class.test.mjs 1, person.test.mjs 1, people.test.mjs 1 |
| 10 | signup.js sends 12 characters to the sign up route | signup.test.mjs 1 |
| 11 | a missing name is shown as "null" (words.js, isName()) | jobs.test.mjs 1, job.test.mjs 3, system.test.mjs 1, table.test.mjs 1, class.test.mjs 3, people.test.mjs 1 |

The pages in Edge, on a server of their own:

- shots/ (kept out of git) has every page at 1280 and 360 px: login, sign up, setup on a new server and on one that is set up, one's own account, classes, a class with 500 students, an open sign up and two waiting, every question of a class, the box with a personal code, people, a person with a name of 100 characters, with none and waiting, the job log, a job's page, the console and the monitor. No page scrolls sideways, and none logs an error.
- A walk through the pages of a brand new server (orch_e410new), driven in Edge, every step as planned: the setup code makes the administrator; a new teacher's personal code sets their password; a list as Excel writes it (byte order mark, semicolons, a serial number) joins two students; one signs up in small letters with spaces and works at once, one on no list waits, cannot log in, is accepted with a name and logs in; a personal code ends the student's login and old password, closes the USN to the class code, stays through the 5 s refresh, goes with Done, is not there after Back, and works once; a block is said at the login; the class code is worth nothing once the sign up ends.

### Code review of part 2 (pr-review-toolkit:code-reviewer, Opus 5.6, effort high, one pass over step 9b and all the pages, 7467028..12dce2e)

Nothing critical, no hole, race or lock error in step 9b; 17 findings, all but one in the pages. The reviewer also noted that its brief named the older recommendation in place of D-380; the code follows D-380, and so do the records. Fixed is what tells somebody something false or opens a hole (D-368); any other is a line here.

| # | Conf. | Finding | Judged | Status |
| --- | --- | --- | --- | --- |
| 1 | 95 | a class list corrected in Excel and sent again without choosing it again: "The server did not answer", though nothing was sent (class.js) | adopted: false | fixed |
| 2 | 92 | the status line of a class keeps a failure or a success that a later action made untrue (class.js) | adopted, and the same after a personal code on person.html: false | fixed |
| 3 | 92 | the question before a personal code says "in no class" of a member who waits with another class's code, and "add the student to yours" to an administrator (ask.js) | adopted: false | fixed |
| 4 | 75 | a personal code still on the page goes on the projector when the sign up is opened (class.js) | adapted: it is taken off once the sign up is open, and the page says so, since the code may not have been noted: a hole | fixed |
| 5 | 70 | after a lost answer the page says only "Try again", and the second try's refusal does not say that the first one worked | rejected: not false; NOTES has it for a later slice | none |
| 6 | 85 | Take out tells an administrator that they no longer see the account | adopted: false | fixed |
| 7 | 75 | "signed up" counts an account that was blocked before it had a password, which classes.html does not | adapted: a blocked account counts when it has a time of its own; one whose password a script set is then missing: false | fixed |
| 8 | 75 | a 201 that breaks off shows no code | rejected: a new code can be made; nothing false is said | none |
| 9 | 65 | Back shows a class as it was read before | rejected: a page read earlier, as everywhere; Reload reads it again | none |
| 10 | 80 | the focus leaves a row's button when the student's state changes | rejected: no loss | none |
| 11 | 45 | Accept does not check that it is still the sign up the question named | rejected: needs a Refuse and a new sign up of the same USN while an older question is open; a change of the route, so in NOTES | none |
| 12 | 45 | a password change whose answer was lost: the second try refuses the old password | rejected: true, if terse | none |
| 13 | 40 | the forms before login have no time limit of their own | rejected: older than the slice; NOTES has it under C-5a | none |
| 14 | 40 | Cancel while a request runs: a refusal is not shown | rejected: nothing was done then, and a success is said | none |
| 15 | 35 | a second personal code replaces one still shown | rejected: made on purpose, after a question | none |
| 16 | 35 | a screen reader may read only the title of the code box | rejected: the code is the next thing in the box; not verified with one | none |
| 17 | 30 | a personal code for a teacher whose account was taken leaves the sign ups open that were opened with it | for the owner: D-384 speaks of a block only | open |

Gaps in the tests, found by taking pieces out (all 97 tests of the pages stayed green): the guard against a double press in ask.js and on Open and End the sign up, an older read that comes late, the 30 s limit, the focus on Cancel, the read after a personal code and after Refuse. None is a bug today. The words for an account that waits get their test with 3.

The six fixes, tests first: ten tests, nine new and one adapted (the class list now goes as the file's bytes, which the page reads first), each seen red for its own finding, then Node 363 passed. The same stale line on people.html went with 2. In Edge: a list corrected and saved again asks to be chosen again, and is added once it was; the personal code leaves the page when the class code comes onto it.
### The close of part 2

- The full suite, once, at 79ff78b: 3365 passed, 1 failed, 15 skipped, 88 deselected in 1592 s. The Docker system tests: 8 passed in 123 s. Node: 363 passed.
- The failure: tests/system/test_edge.py, test_unread_answers_stay_within_their_budget: at most 8 MiB held, 64 KiB too many. The slice changed neither app/edge.py nor app/connections.py nor the test (all from C-1a, 902374a). It is a race in the test:
  - The edge cuts only answers that wait for their reader. Twelve clients that never read asked at once, and until the kernel is full such an answer is between two pieces now and then and waits for no one. Three of them held the whole budget (6 MiB), one of those had just written its next piece (64 KiB), and a fourth came (2 MiB). The same steps given to Connections alone, without a clock, make the same 8,454,144 bytes.
  - With the event loop held for random moments of up to 10 ms, as a busy machine does, the old test failed in 1 of 25 rounds with 8.0625 MiB and in 1 of 60 because the honest reader had become the one that waited longest (D-351's order by age).
  - Fixed: each client asks once the answers before it are stuck; the assertions are the same three. 95 of 95 rounds passed under the same holds, the peak 6.125 MiB each time. Planted again, each caught: a budget never checked (26.8 MiB), and one that counts the transports' buffers alone (0.8 MiB).
  - Rejected as a fault of the edge: what is over the budget is cut as soon as another answer waits, and an answer being read is never cut (D-346). But PRODUCT_SPEC section 23 says "256 MiB and one answer", which holds only for answers that wait; told to the owner, and in NOTES for C-1d.
- After the fix, at 70c8a3a: tests/system/test_edge.py and tests/common/test_connections.py 125 passed in 63 s. The full suite was not run a second time: only that one test changed after it.
- A clean checkout of 70c8a3a (a worktree, its own database orch_e410b and DATA_DIR): reset_db.ps1 -Demo, app.main on Docker, smoke.py's five steps, all 13 pages served, db/invariants.sql 0 rows, no error in its log but the two alerts for the demo's open lab sessions. Database and worktree removed again.
- pyright and ruff: 0. The owner's orch and ./data: the same fingerprint as before the slice's hand checks.
