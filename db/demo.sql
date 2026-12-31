-- db/demo.sql
-- The demo's data, for development, the tests and docs/DEMO.md only: scripts/reset_db -Demo loads it after seed.sql, as
-- the database owner. Its passwords are in this repository, so never load it on a server that students use.
-- Capacity rows here are the S0 benchmark profile (32 vCPU, 128 GB RAM, 2 GPUs of 16 GB).
-- On the demo machine, scripts/capacity.py --profile host rewrites the resources rows.
-- Demo passwords (change before the demo): demo-student, demo-faculty, demo-admin.

BEGIN;

-- Demo users (bcrypt, cost 12)
INSERT INTO users (user_id, role, name, password_hash) VALUES
    ('01FE24BCS901', 'student',       'Demo Student One', '$2b$12$Atgu5qfd5zIyj8ZhilQB/Op8JC8JhNjdyTVe3sMXwnSDtkiZkheZ2'),
    ('01FE24BCS902', 'student',       'Demo Student Two', '$2b$12$Atgu5qfd5zIyj8ZhilQB/Op8JC8JhNjdyTVe3sMXwnSDtkiZkheZ2'),
    ('FAC001',       'faculty',       'Demo Teacher',     '$2b$12$30Bt1m1CzAu1qSL/fNxCw..qDZsPJFNNEhOz76/zJbDu8yVPpnw92'),
    ('ADM001',       'administrator', 'Demo Admin',       '$2b$12$TUETnZzHa5R42Q7tc7jUeuLXKm7u1eKgZlRNTnrDC062NIzr6HDXK');

-- Problem 12 with 10 test cases and 13 with 5; files live under DATA_DIR/problems/<id>/. Problem 12 stays private for lab
-- evaluation 7 (EV003), 13 is in the bank; memory_limit_mib keeps its 256
INSERT INTO problems (problem_id, created_by, title, time_limit_ms, difficulty, visibility) VALUES
    (12, 'FAC001', 'Sum of N integers',     1000, 'easy', 'private'),
    (13, 'FAC001', 'Maximum of N integers', 1000, 'easy', 'bank');
INSERT INTO problem_tags (problem_id, tag) VALUES (12, 'arrays'), (12, 'math'), (13, 'arrays');
INSERT INTO test_cases (problem_id, case_no, input_path, expected_path)
SELECT p.problem_id, n, format('problems/%s/%s.in', p.problem_id, lpad(n::text, 2, '0')),
                        format('problems/%s/%s.out', p.problem_id, lpad(n::text, 2, '0'))
FROM (VALUES (12, 10), (13, 5)) AS p (problem_id, cases), generate_series(1, p.cases) AS n;

-- Evaluation 7, the lab one of the baseline's API sample, stays a draft: exam admission is for published ones. Evaluation 8
-- is a practice one that every student may start (PRODUCT_SPEC section 16). Each is made as a draft, given its problems
-- and languages, then published, as EV005 asks
INSERT INTO lab_sessions (lab_session_id, faculty_id, kind, title, opens_at, closes_at, duration_s) VALUES
    (7, 'FAC001', 'exam',     'Lab test: arrays', now() - interval '1 hour', now() + interval '5 hours',  NULL),
    (8, 'FAC001', 'practice', 'Practice: arrays', now(),                     now() + interval '10 years', 3600);
INSERT INTO evaluation_problems (lab_session_id, problem_id, position, points) VALUES (7, 12, 1, 100), (8, 13, 1, 100);
INSERT INTO evaluation_languages (lab_session_id, language)
SELECT s.lab_session_id, l.language FROM lab_sessions s, (VALUES ('c'), ('cpp'), ('java'), ('py')) AS l (language);
UPDATE lab_sessions SET status = 'published' WHERE lab_session_id = 8;

-- Capacity, S0 profile. Lock order follows resource_id: 1 CPU, 2 RAM, 3 and 4 GPUs.
INSERT INTO resources (resource_id, kind, gpu_index, total, reserved) VALUES
    (1, 'cpu', NULL,  32000,  3200),    -- millicores
    (2, 'ram', NULL, 131072, 13108),    -- MiB; allocatable 117964
    (3, 'gpu', 0,     16384,  1639),    -- VRAM MiB; allocatable 14745
    (4, 'gpu', 1,     16384,  1639);
-- Move the identity counters past the fixed ids used above
DO $$
BEGIN
    PERFORM setval(pg_get_serial_sequence('lab_sessions', 'lab_session_id'), 100);
    PERFORM setval(pg_get_serial_sequence('problems', 'problem_id'), 100);
    PERFORM setval(pg_get_serial_sequence('resources', 'resource_id'), 4);
END $$;

-- The first submitted job gets Job ID 1042, as in the baseline scenario
ALTER TABLE jobs ALTER COLUMN job_id RESTART WITH 1042;

COMMIT;
