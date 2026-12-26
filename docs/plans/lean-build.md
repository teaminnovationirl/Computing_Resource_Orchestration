# A leaner build: fewer slices, and reviews only where they pay

The owner, 2026-12-26: reviews only where they are needed (engines, sandbox, Docker, database, scheduling, recovery and
the like), none for small page fixes or a question bank, nothing in the plan that is totally unnecessary, and no loss in
performance, efficiency or quality of the product. Everything below is the owner's decision by that word. Section 6 says
where step 0 of E1-4 puts it. It replaces D-225's rule for merged slices, the rigor of PRODUCT_SPEC section 9 and the
order of D-356 and D-359.

## 1. What the logs show

| Slice | Building | Reviews and their fixes | Closing checks |
| --- | --- | --- | --- |
| C-3 | about 70 min | 54 min | 26 min |
| C-1a | about 60 min | 56 min | about 60 min |
| C-1c | about 120 min | 52 min | 52 min |

- C-1c's six passes gave 97 findings. 17 were important, and all of them were fixed. Of the 80 minor ones 56 were fixed
  as well: that is where the time went.
- On C-1c's console the second reviewer found four important faults, and the first reviewer's fixes had made three of them.

## 2. The review rules

| Kind | What it covers | Reviewers (Opus 5.6, effort high, one after the other) | Planted bugs |
| --- | --- | --- | --- |
| Core | engines, sandbox, Docker, database, scheduling, recovery, login, exam rules, limits, HTTPS, backup | two, one pass each over the whole slice: pr-review-toolkit:code-reviewer, then the one that fits: backend-design:security-reviewer, backend-design:schema-reviewer or pr-review-toolkit:silent-failure-hunter | 5 to 8 |
| Middle | pages of an exam, and pages that come with new routes | one, one pass: pr-review-toolkit:code-reviewer, or the security reviewer where files are uploaded or downloaded | 2 or 3 |
| Light | problems, reference programs, guides, scripts for the owner, measurements, any small fix | none | none |

- A review is one pass over the whole slice, never one for each part, and the fixes get no second review: each fix has a
  test seen failing first.
- Fix only what can lose data, break an exam, open a hole, stop the server or tell a user something false. Every other
  finding is one line in the log and is not fixed. It becomes a note only when a later slice has to know it.
- "Any small fix" in the light row means a fix outside the core. If a light slice finds a real bug in the engines, the
  sandbox or the judging, its fix counts as core: pr-review-toolkit:code-reviewer (Opus 5.6, effort high) goes over the
  fix once before the slice closes.
- What stays for every slice: tests first, ruff and pyright at 0, a look in a real browser for a page, and my reviewer's
  check before the merge. Q-3 audits the whole code once at the end.
- The full suite and the Docker system tests run once, at the close of a slice that changes app/, db/ or scripts/. A slice
  of pages or content alone runs the tests it touches, tests/web and the Node tests.
- A plan is as long as its slice needs: at most 300 lines for core, 150 for middle, 60 for light. A light slice writes its
  plan and builds it in the same chat without waiting for my approval; it stops only for a decision that is mine.

## 3. The order from here: 22 steps

| Step | Slices | Kind | What it gives |
| --- | --- | --- | --- |
| 1 | E1-4 | light | reference programs, statements, the script that adds a problem |
| 2 | E4-10 with C-6 | core (the pages: middle) | accounts and sign up |
| 3 | E2-8 | core | the rules of an evaluation in the database |
| 4 | E4-8 | core | the server side of an evaluation |
| 5 | C-5a | middle | the student's exam page |
| 6 | C-5b | middle | the teacher's live exam screen |
| 7 | E2-9 | core | exam jobs first |
| 8 | C-4 | middle; core for what it changes in app/ | the lab PC, a whole exam on real containers |
| 9 | X-3 | middle | teachers make problems and exams in the browser |
| 10 | X-1 with X-2 | core | cancel, and the pause when the host is not well |
| 11 | E4-9 with C-2 | middle | the problem bank, practice, my jobs |
| 12 | K-1 | light | the starter problems |
| 13 | B-5 | middle | the copy check |
| 14 | I-1 | core | the live terminal |
| 15 | E1-3b with X-7 | core | the ML image, zip projects, the GPU if the lab PC has one |
| 16 | N-1 with N-2 | middle | the notebook |
| 17 | X-5 with C-1d | core | HTTPS, the limits on requests and on log lines |
| 18 | O-1 | core | backup, restore, updates that keep the data |
| 19 | W-2 | middle | the Windows server program |
| 20 | R-1 | light | the release |
| 21 | X-4+6 | light | the final measurements |
| 22 | Q-3 | the audit | every reviewer once over the whole code, mainly security |

- Slices joined by "with" share one plan, one branch and one close. Every Needs column holds in this order.
- C-1d waits for X-5. C-1a and C-1c bound connections, bytes, logins, Runs and Submits already, and an alert names the
  address of a flood. What C-1d adds has to be there before the first college, not before the exam pages. Its plan stands
  (docs/plans/C-1c.md, tasks 7 to 9). It then covers every route that exists, sign up included, so E4-10 needs C-1c only.
- E1-3b moves from before E1-4 (D-345) to before the notebook, the first slice that needs it.

## 4. Dropped

Not planned any more. Each can come back when a college asks for it.
- L-1 to L-3, the agent on each lab PC and its discovery of the server: students open an address in the browser.
- W-1, the Windows client: a window around the same pages that the browser shows.
- B-1 to B-4 and B-6: charts of time and memory, a runtime percentile, mock tests made by students.

## 5. The owner's answers

- D-366: yes, Resume also tries to write a small file. It is built with X-2, which watches the disk anyway.
- D-367: no. A program that a sleep carried past its time limit ends as it does today. A server's PC must never sleep: C-4
  turns the sleep off on the lab PC and its guide says so, and W-2 checks it.
- D-365: accepted as built.

## 6. Where step 0 of E1-4 puts this

- CLAUDE.md, still at most 130 lines: the rule for merged slices under "Planning and records" and the line on reviewers
  under "Skills and reviewers" become section 2 in short; "approved by me once" does not hold for a light slice; the full
  suite as section 2 says; the product line names the browser version and one Windows program, the server.
- PRODUCT_SPEC: section 9 gets the kinds in place of full and light, its dropped rows leave, and E4-10 needs C-1c only;
  section 10 gets section 3's order in place of the last one; sections 1, 18 and 24 lose W-1 and the dropped extras.
- docs/decisions.md: one entry each for the review rules, for the order with what is dropped, and for the three answers.
- docs/NOTES.md: C-1d's group joins X-5's; the notes for L and W-1 leave, except what W-2 needs (D-241's note stays for it
  if its window is a WebView); D-366 goes to X-2, D-367 to C-4 and W-2.
- docs/SUMMARY.md: C-1c's merge commit and the build order.
