-- docs/drafts/p1_ddl_cases.sql
-- P-1's cases for the DDL draft of docs/PRODUCT_SPEC.md section 16 (D-191). No test runs this file: E2-7 and E2-8 turn
-- its cases into tests under tests/schema/ when they fold the draft into db/schema.sql.
--
-- How P-1 ran them: a scratch database built from db/schema.sql and then the section 16 draft; the fixtures and the
-- setup below as the database owner; then each case in a transaction of its own, rolled back after. "expect: ok"
-- means every statement of the case succeeds; otherwise a statement of the case raises that SQLSTATE. "role" is taken
-- with SET LOCAL ROLE first ("owner" takes none); "actor: yes" sets app.actor and app.reason first, which the state
-- trigger demands for a jobs insert. :s1, :j1 and :j2 stand for the ids the setup returns.
--
-- Result on 2026-11-30: 119 cases, every one as expected.

-- Fixtures
INSERT INTO users VALUES ('S001', 'student', '$2b$x'), ('S002', 'student', '$2b$x'), ('S003', 'student', '$2b$x'),
                         ('F001', 'faculty', '$2b$x'), ('F002', 'faculty', '$2b$x'), ('A001', 'administrator', '$2b$x');
INSERT INTO workload_types VALUES ('code_eval', 3, 300), ('code_run', 3, 300), ('python_ml', 3, 3600);
INSERT INTO problems (problem_id, created_by, title, time_limit_ms)
VALUES (1, 'F001', 'P1', 1000), (2, 'F001', 'P2', 1000), (3, 'F001', 'P3', 1000), (4, 'F001', 'P4', 1000);
INSERT INTO lab_sessions (lab_session_id, faculty_id, kind, title, opens_at, closes_at, duration_s, roster_only) VALUES
    (10, 'F001', 'exam', 'Exam', now() - interval '1 hour', now() + interval '5 hours', NULL, true),
    (11, 'F001', 'practice', 'Practice', now() - interval '1 hour', now() + interval '3650 days', 3600, false),
    (12, 'F001', 'exam', 'Draft', now(), now() + interval '1 hour', NULL, false),
    (13, 'F001', 'exam', 'Later', now() + interval '1 day', now() + interval '1 day 2 hours', NULL, false),
    (15, 'F001', 'practice', 'Draft practice', now(), now() + interval '30 days', 600, false);
INSERT INTO evaluation_problems VALUES (11, 3, 1, 100);
INSERT INTO evaluation_problems VALUES (10, 1, 1, 100), (12, 1, 1, 100), (13, 2, 1, 100);
INSERT INTO evaluation_languages VALUES (10, 'c'), (10, 'py'), (11, 'c'), (12, 'c'), (13, 'c');
INSERT INTO evaluation_roster VALUES (10, 'S001');
UPDATE lab_sessions SET status = 'published' WHERE lab_session_id IN (10, 11, 13);

-- Setup
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (10, 'exam', 'S001') RETURNING sitting_id;  -- :s1
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_eval', 10, 1, 1000, 256, 0, 48, 1, 'p', :s1, NULL) RETURNING job_id;  -- :j1
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S002', 'code_eval', NULL, 3, 1000, 256, 0, 48, 3, 'p', NULL, NULL) RETURNING job_id;  -- :j2
COMMIT;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'join', '{}');

-- Case 1: rejudge job in the sitting
-- expect: ok; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_eval', 10, 1, 1000, 256, 0, 48, 3, 'p', :s1, :j1);
ROLLBACK;

-- Case 2: bank job, no sitting
-- expect: ok; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S002', 'code_eval', NULL, 3, 1000, 256, 0, 48, 3, 'p', NULL, NULL);
ROLLBACK;

-- Case 3: join, publish and an actorless end
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'join', '{}'); INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'publish', '{}'); INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, NULL, 'end', '{"reason": "deadline"}');
ROLLBACK;

-- Case 4: announcement of 1,000 Kannada characters
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'announce', jsonb_build_object('text', repeat(U&'\0C95', 1000)));
ROLLBACK;

-- Case 5: extend and flags events
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'extend', '{"seconds": 600}'); INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'flags', '{"tab": 1, "blur": 0, "paste": 2}');
ROLLBACK;

-- Case 6: practice deadline is started_at + duration
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (11, 'practice', 'S002'); DO $$ BEGIN IF (SELECT deadline - started_at FROM sittings WHERE user_id = 'S002' AND ended_at IS NULL) <> interval '3600 seconds' THEN RAISE EXCEPTION 'wrong practice deadline'; END IF; END $$;
ROLLBACK;

-- Case 7: exam deadline is closes_at
-- expect: ok; role: owner; actor: no
BEGIN;
DO $$ BEGIN IF (SELECT s.deadline <> l.closes_at FROM sittings s JOIN lab_sessions l USING (lab_session_id) WHERE s.sitting_id = :s1) THEN RAISE EXCEPTION 'wrong exam deadline'; END IF; END $$;
ROLLBACK;

-- Case 8: practice sitting after the exam sitting ended
-- expect: ok; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = least(now(), deadline), end_reason = 'student' WHERE sitting_id = :s1; INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (11, 'practice', 'S001');
ROLLBACK;

-- Case 9: reopen with time left
-- expect: ok; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = least(now(), deadline), end_reason = 'student' WHERE sitting_id = :s1; UPDATE sittings SET ended_at = NULL, end_reason = NULL WHERE sitting_id = :s1;
ROLLBACK;

-- Case 10: extend past 6 h once published
-- expect: ok; role: owner; actor: no
BEGIN;
UPDATE lab_sessions SET closes_at = closes_at + interval '3 hours' WHERE lab_session_id = 10;
ROLLBACK;

-- Case 11: draft lab evaluation of exactly 6 hours
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) VALUES ('F001', 'exam', 't', now(), now() + interval '6 hours');
ROLLBACK;

-- Case 12: draft evaluation: problems change
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (12, 2, 2, 50);
ROLLBACK;

-- Case 13: draft evaluation deleted with its rows
-- expect: ok; role: owner; actor: no
BEGIN;
DELETE FROM lab_sessions WHERE lab_session_id = 12;
ROLLBACK;

-- Case 14: draft published with a problem and a language
-- expect: ok; role: owner; actor: no
BEGIN;
UPDATE lab_sessions SET status = 'published' WHERE lab_session_id = 12;
ROLLBACK;

-- Case 15: practice evaluation takes a problem of no lab evaluation
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (15, 3, 1, 50);
ROLLBACK;

-- Case 16: a student with no rows changes role
-- expect: ok; role: owner; actor: no
BEGIN;
UPDATE users SET role = 'faculty' WHERE user_id = 'S003';
ROLLBACK;

-- Case 17: e2_role writes a sitting
-- expect: ok; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (11, 'practice', 'S002');
ROLLBACK;

-- Case 18: e2_role locks and moves an exam sitting
-- expect: ok; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
UPDATE sittings SET locked_at = now(), bound_token_hash = NULL WHERE sitting_id = :s1;
ROLLBACK;

-- Case 19: e2_role changes a draft's problems
-- expect: ok; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
INSERT INTO evaluation_problems VALUES (12, 2, 2, 50);
ROLLBACK;

-- Case 20: e2_role writes an event
-- expect: ok; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'announce', '{"text": "hi"}');
ROLLBACK;

-- Case 21: e1_role writes a tag
-- expect: ok; role: e1_role; actor: no
BEGIN;
SET LOCAL ROLE e1_role;
INSERT INTO problem_tags VALUES (1, 'dp');
ROLLBACK;

-- Case 22: e1_role publishes a problem of no lab evaluation
-- expect: ok; role: e1_role; actor: no
BEGIN;
SET LOCAL ROLE e1_role;
UPDATE problems SET visibility = 'bank' WHERE problem_id = 3;
ROLLBACK;

-- Case 23: a control with a request_id
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, actor_id, kind, detail, request_id) VALUES (10, 'F001', 'extend', '{"seconds": 60}', '00000000-0000-0000-0000-000000000001');
ROLLBACK;

-- Case 24: a lab evaluation closed 20 min ago releases its cases
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (lab_session_id, faculty_id, kind, title, opens_at, closes_at) VALUES (18, 'F001', 'exam', 't', now() - interval '2 hours', now() - interval '20 minutes'); INSERT INTO evaluation_problems VALUES (18, 4, 1, 100); UPDATE problems SET visibility = 'bank' WHERE problem_id = 4;
ROLLBACK;

-- Case 25: a flag count of 1000 and a negative extension
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'flags', '{"tab": 1000, "blur": 0, "paste": 0}'); INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'extend', '{"seconds": -600}');
ROLLBACK;

-- Case 26: e2_role writes a control with a request_id
-- expect: ok; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
INSERT INTO evaluation_events (lab_session_id, actor_id, kind, detail, request_id) VALUES (10, 'F001', 'extend', '{"seconds": 60}', '00000000-0000-0000-0000-000000000001');
ROLLBACK;

-- Case 27: undo, rejudge cancel and reserve events
-- expect: ok; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'undo_end_now', '{}'); INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'rejudge_cancelled', '{}'); INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'A001', 'reserve_changed', '{"on": false}');
ROLLBACK;

-- Case 28: a repeated request_id
-- expect: 23505; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, actor_id, kind, detail, request_id) VALUES (10, 'F001', 'extend', '{"seconds": 60}', '00000000-0000-0000-0000-000000000001'); INSERT INTO evaluation_events (lab_session_id, actor_id, kind, detail, request_id) VALUES (10, 'F001', 'extend', '{"seconds": 60}', '00000000-0000-0000-0000-000000000001');
ROLLBACK;

-- Case 29: reserve_changed with a sitting
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'A001', 'reserve_changed', '{}');
ROLLBACK;

-- Case 30: memory 64
-- expect: 23514; role: owner; actor: no
BEGIN;
UPDATE problems SET memory_limit_mib = 64 WHERE problem_id = 1;
ROLLBACK;

-- Case 31: difficulty expert
-- expect: 23514; role: owner; actor: no
BEGIN;
UPDATE problems SET difficulty = 'expert' WHERE problem_id = 1;
ROLLBACK;

-- Case 32: visibility public
-- expect: 23514; role: owner; actor: no
BEGIN;
UPDATE problems SET visibility = 'public' WHERE problem_id = 1;
ROLLBACK;

-- Case 33: tag with spaces
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO problem_tags VALUES (1, 'Dynamic Programming');
ROLLBACK;

-- Case 34: tag twice
-- expect: 23505; role: owner; actor: no
BEGIN;
INSERT INTO problem_tags VALUES (1, 'dp'), (1, 'dp');
ROLLBACK;

-- Case 35: a live lab evaluation's problem to the bank
-- expect: EV003; role: owner; actor: no
BEGIN;
UPDATE problems SET visibility = 'bank' WHERE problem_id = 1;
ROLLBACK;

-- Case 36: a later lab evaluation's problem to the bank
-- expect: EV003; role: owner; actor: no
BEGIN;
UPDATE problems SET visibility = 'bank' WHERE problem_id = 2;
ROLLBACK;

-- Case 37: e1_role publishes a hidden problem
-- expect: EV003; role: e1_role; actor: no
BEGIN;
SET LOCAL ROLE e1_role;
UPDATE problems SET visibility = 'bank' WHERE problem_id = 1;
ROLLBACK;

-- Case 38: a live lab evaluation's problem into a practice one
-- expect: EV003; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (15, 1, 1, 50);
ROLLBACK;

-- Case 39: a bank problem into a lab evaluation
-- expect: EV003; role: owner; actor: no
BEGIN;
UPDATE problems SET visibility = 'bank' WHERE problem_id = 4; INSERT INTO evaluation_problems VALUES (12, 4, 2, 50);
ROLLBACK;

-- Case 40: a practice problem into a lab evaluation
-- expect: EV003; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (12, 3, 2, 50);
ROLLBACK;

-- Case 41: a lab evaluation closed 5 min ago keeps its cases
-- expect: EV003; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (lab_session_id, faculty_id, kind, title, opens_at, closes_at) VALUES (17, 'F001', 'exam', 't', now() - interval '2 hours', now() - interval '5 minutes'); INSERT INTO evaluation_problems VALUES (17, 4, 1, 100); UPDATE problems SET visibility = 'bank' WHERE problem_id = 4;
ROLLBACK;

-- Case 42: reopen after the cases were released
-- expect: EV004; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = least(now(), deadline), end_reason = 'student' WHERE sitting_id = :s1; UPDATE lab_sessions SET cases_released_at = now() WHERE lab_session_id = 10; UPDATE sittings SET ended_at = NULL, end_reason = NULL WHERE sitting_id = :s1;
ROLLBACK;

-- Case 43: a negative flag count
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'flags', '{"tab": -5, "blur": 0, "paste": 0}');
ROLLBACK;

-- Case 44: a flag count of 1e30
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'flags', '{"tab": 1e30, "blur": 0, "paste": 0}');
ROLLBACK;

-- Case 45: a flag count of 1001
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'flags', '{"tab": 1001, "blur": 0, "paste": 0}');
ROLLBACK;

-- Case 46: fractional extension seconds
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'extend', '{"seconds": 1.5}');
ROLLBACK;

-- Case 47: kind lab
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) VALUES ('F001', 'lab', 't', now(), now() + interval '1 hour');
ROLLBACK;

-- Case 48: practice without duration
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) VALUES ('F001', 'practice', 't', now(), now() + interval '1 day');
ROLLBACK;

-- Case 49: exam with duration
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at, duration_s) VALUES ('F001', 'exam', 't', now(), now() + interval '1 hour', 600);
ROLLBACK;

-- Case 50: draft lab evaluation of 7 hours
-- expect: EV005; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) VALUES ('F001', 'exam', 't', now(), now() + interval '7 hours');
ROLLBACK;

-- Case 51: exam without end
-- expect: 23514, EV005; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) VALUES ('F001', 'exam', 't', now(), 'infinity');
ROLLBACK;

-- Case 52: practice with an infinite window
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at, duration_s) VALUES ('F001', 'practice', 't', '-infinity', 'infinity', 600);
ROLLBACK;

-- Case 53: empty title
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at) VALUES ('F001', 'exam', '', now(), now() + interval '1 hour');
ROLLBACK;

-- Case 54: no title
-- expect: 23502; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, opens_at, closes_at) VALUES ('F001', 'exam', now(), now() + interval '1 hour');
ROLLBACK;

-- Case 55: created published
-- expect: EV005; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (faculty_id, kind, title, opens_at, closes_at, status) VALUES ('F001', 'exam', 't', now(), now() + interval '1 hour', 'published');
ROLLBACK;

-- Case 56: published with no problem
-- expect: EV005; role: owner; actor: no
BEGIN;
INSERT INTO lab_sessions (lab_session_id, faculty_id, kind, title, opens_at, closes_at) VALUES (16, 'F001', 'exam', 't', now(), now() + interval '1 hour'); UPDATE lab_sessions SET status = 'published' WHERE lab_session_id = 16;
ROLLBACK;

-- Case 57: back to draft
-- expect: EV005; role: owner; actor: no
BEGIN;
UPDATE lab_sessions SET status = 'draft' WHERE lab_session_id = 10;
ROLLBACK;

-- Case 58: scoring changed under sittings
-- expect: EV005; role: owner; actor: no
BEGIN;
UPDATE lab_sessions SET scoring = 'all_or_nothing' WHERE lab_session_id = 10;
ROLLBACK;

-- Case 59: draft stretched past 6 h
-- expect: EV005; role: owner; actor: no
BEGIN;
UPDATE lab_sessions SET closes_at = opens_at + interval '7 hours' WHERE lab_session_id = 12;
ROLLBACK;

-- Case 60: kind changed under sittings
-- expect: 23503; role: owner; actor: no
BEGIN;
UPDATE lab_sessions SET kind = 'practice', duration_s = 600 WHERE lab_session_id = 10;
ROLLBACK;

-- Case 61: evaluation with sittings deleted
-- expect: 23503, EV001; role: owner; actor: no
BEGIN;
DELETE FROM lab_sessions WHERE lab_session_id = 10;
ROLLBACK;

-- Case 62: position 21
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (12, 2, 21, 50);
ROLLBACK;

-- Case 63: points 0
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (12, 2, 2, 0);
ROLLBACK;

-- Case 64: position twice
-- expect: 23505; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (12, 2, 1, 50);
ROLLBACK;

-- Case 65: language rust
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_languages VALUES (12, 'rust');
ROLLBACK;

-- Case 66: problem added under sittings
-- expect: EV001; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_problems VALUES (10, 2, 2, 50);
ROLLBACK;

-- Case 67: problem removed under sittings
-- expect: EV001; role: owner; actor: no
BEGIN;
DELETE FROM evaluation_problems WHERE lab_session_id = 10;
ROLLBACK;

-- Case 68: points changed under sittings
-- expect: EV001; role: owner; actor: no
BEGIN;
UPDATE evaluation_problems SET points = 5 WHERE lab_session_id = 10;
ROLLBACK;

-- Case 69: language added under sittings
-- expect: EV001; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_languages VALUES (10, 'java');
ROLLBACK;

-- Case 70: faculty on a roster
-- expect: EV002; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_roster VALUES (10, 'F002');
ROLLBACK;

-- Case 71: faculty sitting
-- expect: EV002; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (11, 'practice', 'F002');
ROLLBACK;

-- Case 72: sitting in a draft
-- expect: EV004; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (12, 'exam', 'S002');
ROLLBACK;

-- Case 73: sitting before the window
-- expect: EV004; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (13, 'exam', 'S002');
ROLLBACK;

-- Case 74: sitting off the roster
-- expect: EV004; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (10, 'exam', 'S002');
ROLLBACK;

-- Case 75: kind not the evaluation's
-- expect: 23503; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = least(now(), deadline), end_reason = 'student' WHERE sitting_id = :s1; INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (10, 'practice', 'S001');
ROLLBACK;

-- Case 76: two open sittings
-- expect: 23505; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (11, 'practice', 'S001');
ROLLBACK;

-- Case 77: two exam sittings
-- expect: 23505; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = least(now(), deadline), end_reason = 'student' WHERE sitting_id = :s1; INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (10, 'exam', 'S001');
ROLLBACK;

-- Case 78: deadline before start
-- expect: 23514; role: owner; actor: no
BEGIN;
UPDATE sittings SET deadline = started_at - interval '1 hour' WHERE sitting_id = :s1;
ROLLBACK;

-- Case 79: ended without reason
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id, ended_at) VALUES (11, 'practice', 'S002', now());
ROLLBACK;

-- Case 80: practice sitting bound
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id, bound_token_hash) VALUES (11, 'practice', 'S002', repeat('a', 64));
ROLLBACK;

-- Case 81: bad token hash
-- expect: 23514; role: owner; actor: no
BEGIN;
UPDATE sittings SET bound_token_hash = 'xyz' WHERE sitting_id = :s1;
ROLLBACK;

-- Case 82: practice sitting locked
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (11, 'practice', 'S002'); UPDATE sittings SET locked_at = now() WHERE user_id = 'S002';
ROLLBACK;

-- Case 83: exam sitting replaced
-- expect: 23514; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = now(), end_reason = 'replaced' WHERE sitting_id = :s1;
ROLLBACK;

-- Case 84: ended after the deadline
-- expect: 23514; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = deadline + interval '1 hour', end_reason = 'student' WHERE sitting_id = :s1;
ROLLBACK;

-- Case 85: reopened with no time left
-- expect: EV004; role: owner; actor: no
BEGIN;
UPDATE sittings SET ended_at = least(now(), deadline), end_reason = 'student' WHERE sitting_id = :s1; UPDATE sittings SET ended_at = NULL, end_reason = NULL, deadline = clock_timestamp() WHERE sitting_id = :s1;
ROLLBACK;

-- Case 86: a student with a sitting promoted
-- expect: EV002; role: owner; actor: no
BEGIN;
UPDATE users SET role = 'faculty' WHERE user_id = 'S001';
ROLLBACK;

-- Case 87: e4_role promotes a student with a sitting
-- expect: EV002; role: e4_role; actor: no
BEGIN;
SET LOCAL ROLE e4_role;
UPDATE users SET role = 'faculty' WHERE user_id = 'S001';
ROLLBACK;

-- Case 88: event updated
-- expect: AO001; role: owner; actor: no
BEGIN;
UPDATE evaluation_events SET kind = 'end';
ROLLBACK;

-- Case 89: event deleted
-- expect: AO001; role: owner; actor: no
BEGIN;
DELETE FROM evaluation_events;
ROLLBACK;

-- Case 90: join without a sitting
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'S001', 'join', '{}');
ROLLBACK;

-- Case 91: publish with a sitting
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'F001', 'publish', '{}');
ROLLBACK;

-- Case 92: join without an actor
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, NULL, 'join', '{}');
ROLLBACK;

-- Case 93: detail over 8 KiB
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'announce', jsonb_build_object('text', repeat('a', 9000)));
ROLLBACK;

-- Case 94: detail an array
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'publish', '[1, 2]');
ROLLBACK;

-- Case 95: extend without seconds
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'extend', '{}');
ROLLBACK;

-- Case 96: announce without text
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'announce', '{}');
ROLLBACK;

-- Case 97: flags with a text count
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'flags', '{"tab": "1", "blur": 0, "paste": 0}');
ROLLBACK;

-- Case 98: flags with a count missing
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, :s1, 'S001', 'flags', '{"tab": 1, "blur": 0}');
ROLLBACK;

-- Case 99: sitting of another evaluation
-- expect: 23503; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (11, :s1, 'S001', 'flags', '{"tab": 0, "blur": 0, "paste": 0}');
ROLLBACK;

-- Case 100: unknown kind
-- expect: 23514; role: owner; actor: no
BEGIN;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'chat', '{}');
ROLLBACK;

-- Case 101: sitting without session
-- expect: 23514; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_eval', NULL, 1, 1000, 256, 0, 48, 1, 'p', :s1, NULL);
ROLLBACK;

-- Case 102: session without sitting
-- expect: 23514; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_eval', 10, 1, 1000, 256, 0, 48, 1, 'p', NULL, NULL);
ROLLBACK;

-- Case 103: another user's sitting
-- expect: 23503; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S002', 'code_eval', 10, 1, 1000, 256, 0, 48, 1, 'p', :s1, NULL);
ROLLBACK;

-- Case 104: problem outside the evaluation
-- expect: 23503; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_eval', 10, 3, 1000, 256, 0, 48, 1, 'p', :s1, NULL);
ROLLBACK;

-- Case 105: python_ml in a sitting
-- expect: 23514; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'python_ml', 10, 1, 1000, 256, 0, 48, 1, 'p', :s1, NULL);
ROLLBACK;

-- Case 106: code_run without a problem in a sitting
-- expect: 23514; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_run', 10, NULL, 1000, 256, 0, 48, 1, 'p', :s1, NULL);
ROLLBACK;

-- Case 107: rejudge as a code_run
-- expect: 23514, EV006; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_run', NULL, NULL, 1000, 256, 0, 48, 3, 'p', NULL, :j1);
ROLLBACK;

-- Case 108: rejudge of itself
-- expect: 23514, EV006; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of, job_id) VALUES ('S001', 'code_eval', NULL, 2, 1000, 256, 0, 48, 3, 'p', NULL, 9999, 9999);
ROLLBACK;

-- Case 109: rejudge with another payload
-- expect: EV006; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_eval', 10, 1, 1000, 256, 0, 48, 3, 'q', :s1, :j1);
ROLLBACK;

-- Case 110: rejudge of a rejudge
-- expect: EV006; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of, job_id) VALUES ('S001', 'code_eval', 10, 1, 1000, 256, 0, 48, 3, 'p', :s1, :j1, 5000); INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S001', 'code_eval', 10, 1, 1000, 256, 0, 48, 3, 'p', :s1, 5000);
ROLLBACK;

-- Case 111: rejudge outside a sitting
-- expect: 23514, EV006; role: owner; actor: yes
BEGIN;
SELECT set_config('app.actor', 'E2', true), set_config('app.reason', 'test', true);
INSERT INTO jobs (user_id, type_code, lab_session_id, problem_id, cpu_millicores, ram_mib, vram_mib, time_limit_s, need_class, payload_path, sitting_id, rejudge_of) VALUES ('S002', 'code_eval', NULL, 3, 1000, 256, 0, 48, 3, 'p', NULL, :j2);
ROLLBACK;

-- Case 112: e4_role writes a sitting
-- expect: 42501; role: e4_role; actor: no
BEGIN;
SET LOCAL ROLE e4_role;
INSERT INTO sittings (lab_session_id, kind, user_id) VALUES (11, 'practice', 'S002');
ROLLBACK;

-- Case 113: e2_role writes a tag
-- expect: 42501; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
INSERT INTO problem_tags VALUES (1, 'dp');
ROLLBACK;

-- Case 114: e2_role updates an event
-- expect: 42501; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
UPDATE evaluation_events SET kind = 'end';
ROLLBACK;

-- Case 115: e2_role backdates an event
-- expect: 42501; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
INSERT INTO evaluation_events (lab_session_id, actor_id, kind, at) VALUES (10, 'F001', 'publish', now() - interval '1 day');
ROLLBACK;

-- Case 116: e3_role writes an event
-- expect: 42501; role: e3_role; actor: no
BEGIN;
SET LOCAL ROLE e3_role;
INSERT INTO evaluation_events (lab_session_id, sitting_id, actor_id, kind, detail) VALUES (10, NULL, 'F001', 'announce', '{"text": "x"}');
ROLLBACK;

-- Case 117: e2_role deletes a sitting
-- expect: 42501; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
DELETE FROM sittings;
ROLLBACK;

-- Case 118: e2_role gives a sitting to another user
-- expect: 42501; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
UPDATE sittings SET user_id = 'S002' WHERE sitting_id = :s1;
ROLLBACK;

-- Case 119: e2_role backdates a sitting's start
-- expect: 42501; role: e2_role; actor: no
BEGIN;
SET LOCAL ROLE e2_role;
INSERT INTO sittings (lab_session_id, kind, user_id, started_at) VALUES (11, 'practice', 'S002', now() - interval '1 day');
ROLLBACK;
