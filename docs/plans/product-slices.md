# Product slices: what the plan still lacked for a product we can sell

The owner, 2026-12-26: add sign up and sign in, and do whatever a working, shippable and sellable product needs. By that
word the slices, their order and the rules below are the owner's decision; every number and mechanism in them is a
proposal, which the slice's own plan settles and shows the owner first. Section 5 says where step 0 of C-1c puts all of
this. C-1c builds none of it.

## 1. What was missing, checked on main 29fbb3e

| Missing | Seen in |
| --- | --- |
| Nobody can sign up, change a password or get a forgotten one reset in the browser | the account routes are login, logout and me; accounts come only from scripts/add_users.py, run on the server |
| No name and no class: a teacher sees USNs only | users holds user_id, role and password_hash |
| Every new database holds demo accounts, an administrator among them, whose passwords stand in the same file | db/seed.sql, which both reset scripts load |
| A new version that changes a table wipes the data | D-321 |
| Backups are one Linux script, and nothing restores them but a runbook | PRODUCT_SPEC sections 9 (C-4) and 20 |
| The problem bank starts empty | db/seed.sql holds one problem, a private one |
| No version number, licence, README or guides, and a name fixed in two scripts | web/js/login.js and page.js show CROsystem; the rest is not in the repository, and C-4 writes a README |
| The copy check is an extra after the end | PRODUCT_SPEC section 24, B-5 |

## 2. The slices

| Slice | Builds | Needs | Size | Rigor | Reads |
| --- | --- | --- | --- | --- | --- |
| E4-10 | accounts, server side, by section 3's rules: names and classes; sign up, change of password, personal codes; the staff routes with the class list's import; the first administrator of a new install; db/seed.sql split into what every install needs and the demo data, which is loaded only when asked for | C-1c | L | full | 16, 17, 19, 21, 23 |
| C-6 | the pages for it: sign up, first setup, my account, people and classes; names beside the USN in the job log, the console and a job's page | E4-10 | M | full | 18, 19 |
| K-1 | the starter problems: about 40 original ones over the usual topics, each with a statement, samples, hidden cases, limits, tags, a difficulty and a reference solution in every language, all of them run through the judge | X-3 | M | light | 6, 12 |
| B-5 | the copy check after a lab evaluation, moved up from section 24: pairs of similar final submissions side by side for the evaluation's faculty to judge; it never marks anyone by itself | C-5b, X-3 | M | full | 13, 19, 21, 24 |
| O-1 | backup, restore and updates: a backup every night and before each update, to a second disk or a USB drive; a restore that a test proves; numbered changes of the schema, applied at the start after a backup, so that a new version keeps the data; a server older than its database refuses to start | C-4 | L | full | 16, 20 |
| R-1 | the release: the product's name and logo set in one place, and a version number on the pages and in the log; short guides for a student, a teacher and an administrator; our licence and the notices of the open source parts we ship; a support file with logs, version and settings and never a password, a token or a student's code; a demo mode with sample classes, problems and a finished evaluation, for a pitch | O-1, W-2 | M | light | 1, 18 |

## 3. Rules for accounts

- Sign in stays as it is built: a user ID, the USN for a student, and a password. There is no email, since a lab may have
  no Internet.
- Only students sign up. An administrator makes every teacher's and administrator's account.
- A teacher makes a class, gives it the class list (a CSV file of USN and name) and opens its sign up, which shows a class
  code for the projector. It ends after 2 hours, or when the teacher ends it.
- To sign up, a student gives the USN, the class code and a password of their own, of 8 characters to 72 bytes. A USN on
  the class list gets a working account at once, with the list's name. Any other waits until a teacher of the class or an
  administrator accepts it, and can do nothing until then.
- A sign up never takes over a USN that has an account. The teacher sees who signed up, when and from which address, so a
  classmate who took someone's USN is found, and the account reset.
- A personal code, for one student and one use, covers the rest: a forgotten password, a taken USN, and a class whose
  teacher wants something stricter than one code for all. Staff never see or choose a student's password.
- A change of password asks for the old one and ends the user's other login sessions. Blocking an account ends all of
  them; its jobs and marks stay.
- What staff do to an account is kept: who, what, to whom and when.
- While no administrator exists, the server shows a one-time setup code in its own window only, and the setup page asks
  for it. So nobody on the network can claim a new server first.
- Sign up is public, so it gets its own rows in PRODUCT_SPEC section 21: 300 students behind one address can sign up within
  a few minutes; its password hashes share the login's 4 places; waiting accounts have a cap.

## 4. Rules for shipping

- The shipped server runs on Docker Engine, on Linux or inside WSL2, and never needs Docker Desktop, whose licence makes
  larger organisations and government bodies pay (docs.docker.com/subscription/desktop-license, read 2026-12-26). Docker
  Desktop stays for development.
- A shipped install holds no demo account and no default database password: its setup makes its own.
- HTTPS (X-5) comes before the first college, since sign up and login send passwords. Until then a pilot uses passwords
  made for the pilot.
- Everything works without the Internet, and no student's data leaves the college's server unless staff export it.
- Statements, test cases and pictures are our own work, never copied from another site.
- Not planned: licence keys, payments, email, several servers for one college.

## 5. Where step 0 of C-1c puts this

- PRODUCT_SPEC section 9: section 2's rows, and section 24's B-5 points to its row. Section 10: section 6's order, in place
  of D-316's. Section 19: section 3's rules, under "Accounts". Section 1: section 4's rules.
- docs/decisions.md: one entry for the slices and their order, one for the account rules, one for the shipping rules.
- docs/SUMMARY.md: the build order.
- docs/NOTES.md, a group for each new slice, and these notes:
  - E4-10: users gains columns and there are new tables, a change to the baseline. Its plan shows the exact columns and
    tables to the owner before anything is built, with the row for PRODUCT_SPEC section 23; the ER diagram is the owner's.
    The plan also says what becomes of a student's data when they leave: block, export or erase.
  - E2-8: a class fills evaluation_roster.
  - E4-8 and C-5b: the name stands beside the USN in the live monitor and in results.csv, where a text cell never starts a
    formula (D-326). A reset or a block during a lab sitting ends the login session the sitting is bound to, so it goes
    through the move of section 13.
  - C-4: the pilot starts from an install without the demo data, on Docker Engine.
  - W-2: shows the setup code, and has O-1's backup, restore and update as buttons, so it needs O-1 as well.

## 6. The order from here

C-1c, E1-3b, E1-4, **E4-10, C-6**, E2-8, E4-8, the rest of C-5a, C-5b, E2-9, C-4, X-1, E4-9, C-2, I-1, X-3, **K-1, B-5**, N-1,
N-2, X-7, X-2, X-5, **O-1**, W-1, W-2, **R-1**, X-4+6, Q-3. Then L-1 to L-3, B-1 to B-4 and B-6.

Accounts come before E2-8 because evaluations need classes and names: built after them, the exam pages, the monitor and the
export would all be opened again. X-4+6 and Q-3 stay last, so that they cover everything.

## 7. Corrections (approved by the owner on 2026-12-26, with C-1c's plan)

- D-321 (no upgrade script) holds until O-1, which ends it with its numbered changes of the schema.
- With B-5 moved up, PRODUCT_SPEC section 9's row for the bonus reads B-1 to B-4 and B-6.
- E2-8 also needs E4-10, since a class fills evaluation_roster. E4-10 itself needs C-1c and C-1d (D-359).
