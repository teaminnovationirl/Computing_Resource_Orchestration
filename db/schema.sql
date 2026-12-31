-- db/schema.sql
-- PostgreSQL 16. Single source for tables, constraints, indexes, triggers and grants.
-- Run on an empty database, as its owner, after db/roles.sql:
--   psql -v ON_ERROR_STOP=1 -d orch -f db/schema.sql
-- 20 tables, 25 foreign keys. Integer units: millicores and MiB.

BEGIN;

CREATE DOMAIN job_state_t AS TEXT
    CHECK (VALUE IN ('queued','admitted','allocated','running',
                     'completed','failed','cancelled','released'));

-- ======================================================================
-- E4 Job Monitoring & Recovery: users, login_sessions, classes, class_members, personal_codes,
-- account_events (worker_liveness and job_state_history follow their parent tables below)
-- ======================================================================
CREATE TABLE users (
    user_id       TEXT PRIMARY KEY CHECK (user_id ~ '^[A-Za-z0-9._-]{3,32}$'),
    role          TEXT NOT NULL CHECK (role IN ('student','faculty','administrator')),
    password_hash TEXT CHECK (password_hash LIKE '$2%'),  -- empty until the person sets one (E4-10, D-374)
    name          TEXT CONSTRAINT users_name_ck           -- empty: nobody has given one
                  CHECK (length(name) BETWEEN 1 AND 100 AND name !~ '[[:cntrl:]]' AND name = btrim(name)),
    -- new: a class list or an administrator made it and nobody has set its password; waiting: signed up without being
    -- on the list, can do nothing until a teacher accepts; active works; blocked does not
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('new','waiting','active','blocked')),
    CONSTRAINT users_password_ck CHECK (status = 'blocked' OR (status = 'new') = (password_hash IS NULL))
);
-- One account however its ID is typed (D-376): new IDs are written in capitals, and a second spelling is refused here
CREATE UNIQUE INDEX users_one_spelling_uk ON users (upper(user_id COLLATE "C"));
CREATE INDEX users_waiting_idx ON users (user_id) WHERE status = 'waiting';

CREATE TABLE login_sessions (
    token_hash TEXT PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    user_id    TEXT NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX login_sessions_user_idx ON login_sessions (user_id);

-- A teacher's class (E4-10). signup_code opens sign up until signup_ends_at; nobody misreads its 31 characters
CREATE TABLE classes (
    class_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    faculty_id     TEXT NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    name           TEXT NOT NULL
                   CHECK (length(name) BETWEEN 1 AND 100 AND name !~ '[[:cntrl:]]' AND name = btrim(name)),
    signup_code    TEXT UNIQUE CHECK (signup_code ~ '^[A-HJKMNP-Z2-9]{8}$'),
    signup_ends_at TIMESTAMPTZ,
    CONSTRAINT classes_signup_ck CHECK ((signup_code IS NULL) = (signup_ends_at IS NULL)),
    CONSTRAINT classes_name_uk UNIQUE (faculty_id, name)  -- its index also serves faculty_id
);

CREATE TABLE class_members (
    class_id BIGINT NOT NULL REFERENCES classes (class_id) ON DELETE CASCADE,
    user_id  TEXT   NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    PRIMARY KEY (class_id, user_id)
);
CREATE INDEX class_members_user_idx ON class_members (user_id);

-- At most one open personal code a person; a used or replaced one's row goes. The code itself is stored nowhere
CREATE TABLE personal_codes (
    user_id    TEXT PRIMARY KEY REFERENCES users (user_id) ON DELETE CASCADE,
    code_hash  TEXT NOT NULL CHECK (code_hash ~ '^[0-9a-f]{64}$'),
    expires_at TIMESTAMPTZ NOT NULL
);

-- Who did what to whose account, when and from which address (append-only)
CREATE TABLE account_events (
    event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id  TEXT NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,       -- to whom
    actor_id TEXT REFERENCES users (user_id) ON DELETE RESTRICT,                -- who; empty: a script on the server
    kind     TEXT NOT NULL CHECK (kind IN ('created','signed_up','accepted','refused','named','blocked','unblocked',
                                           'code_made','code_used','password_reset','joined','left')),
    class_id BIGINT REFERENCES classes (class_id) ON DELETE RESTRICT,           -- whose code was used; joined or left (D-381)
    -- 'server' for a script; not INET, which refuses the zone of a Windows IPv6 address (fe80::1%12)
    address  TEXT NOT NULL CHECK (length(address) BETWEEN 1 AND 64),
    at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT account_events_class_ck CHECK ((kind IN ('signed_up','joined','left')) = (class_id IS NOT NULL))
);
CREATE INDEX account_events_user_idx ON account_events (user_id, event_id DESC);

-- ======================================================================
-- E2 Workload Scheduling: workload_types, lab_sessions (jobs below)
-- ======================================================================
CREATE TABLE workload_types (
    type_code          TEXT PRIMARY KEY CHECK (type_code ~ '^[a-z_]{3,20}$'),
    default_need_class SMALLINT NOT NULL CHECK (default_need_class BETWEEN 1 AND 3),
    max_time_limit_s   INTEGER  NOT NULL CHECK (max_time_limit_s BETWEEN 1 AND 3600)
);

CREATE TABLE lab_sessions (
    lab_session_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    faculty_id     TEXT NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    kind           TEXT NOT NULL CHECK (kind IN ('exam','lab')),
    opens_at       TIMESTAMPTZ NOT NULL,
    closes_at      TIMESTAMPTZ NOT NULL,
    CONSTRAINT lab_sessions_window_ck CHECK (closes_at > opens_at)
);
CREATE INDEX lab_sessions_faculty_idx ON lab_sessions (faculty_id);

-- ======================================================================
-- E1 Process Execution & Control: problems, problem_tags, test_cases (attempts
-- and test_results below)
-- ======================================================================
CREATE TABLE problems (
    problem_id    BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    created_by    TEXT NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    title         TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    time_limit_ms INTEGER NOT NULL CHECK (time_limit_ms BETWEEN 100 AND 60000),
    -- PRODUCT_SPEC sections 12 and 16 (D-165, D-173): a Submit's ram_mib, 128 so that a JVM starts
    memory_limit_mib INTEGER NOT NULL DEFAULT 256 CHECK (memory_limit_mib BETWEEN 128 AND 2048),
    difficulty       TEXT    NOT NULL DEFAULT 'medium' CHECK (difficulty IN ('easy', 'medium', 'hard')),
    visibility       TEXT    NOT NULL DEFAULT 'private' CHECK (visibility IN ('bank', 'private'))
);
CREATE INDEX problems_created_by_idx ON problems (created_by);

-- Topic tags of the bank (D-173): a relation, so 4NF holds; at most 8 a problem, checked by E1's writer
CREATE TABLE problem_tags (
    problem_id BIGINT NOT NULL REFERENCES problems (problem_id) ON DELETE CASCADE,
    tag        TEXT   NOT NULL CHECK (tag ~ '^[a-z0-9-]{1,24}$'),
    PRIMARY KEY (problem_id, tag)
);
CREATE INDEX problem_tags_tag_idx ON problem_tags (tag, problem_id);

CREATE TABLE test_cases (
    problem_id    BIGINT  NOT NULL REFERENCES problems (problem_id) ON DELETE CASCADE,
    case_no       INTEGER NOT NULL CHECK (case_no BETWEEN 1 AND 100),
    input_path    TEXT    NOT NULL,
    expected_path TEXT    NOT NULL,
    PRIMARY KEY (problem_id, case_no)
);

-- ======================================================================
-- E2: jobs
-- ======================================================================
CREATE TABLE jobs (
    job_id         BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    user_id        TEXT        NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    type_code      TEXT        NOT NULL REFERENCES workload_types (type_code) ON DELETE RESTRICT,
    lab_session_id BIGINT               REFERENCES lab_sessions (lab_session_id) ON DELETE SET NULL,
    problem_id     BIGINT               REFERENCES problems (problem_id) ON DELETE RESTRICT,
    cpu_millicores INTEGER     NOT NULL CHECK (cpu_millicores > 0),
    ram_mib        INTEGER     NOT NULL CHECK (ram_mib >= 64),
    vram_mib       INTEGER     NOT NULL DEFAULT 0 CHECK (vram_mib >= 0),
    time_limit_s   INTEGER     NOT NULL CHECK (time_limit_s > 0),
    need_class     SMALLINT    NOT NULL CHECK (need_class BETWEEN 1 AND 3),
    state          job_state_t NOT NULL DEFAULT 'queued',
    retry_count    SMALLINT    NOT NULL DEFAULT 0 CHECK (retry_count BETWEEN 0 AND 2),
    submitted_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    payload_path   TEXT        NOT NULL,
    -- D-317: E2 writes it at submit, from the stored file's name
    language       TEXT        NOT NULL,
    CONSTRAINT jobs_code_eval_problem_ck CHECK (type_code <> 'code_eval' OR problem_id IS NOT NULL),
    CONSTRAINT jobs_language_ck    CHECK (language IN ('c', 'cpp', 'java', 'py')),
    CONSTRAINT jobs_ml_language_ck CHECK (type_code <> 'python_ml' OR language = 'py')
);
CREATE INDEX jobs_state_idx  ON jobs (state);
CREATE INDEX jobs_user_idx   ON jobs (user_id, job_id DESC);
CREATE INDEX jobs_queued_idx ON jobs (need_class, submitted_at, job_id) WHERE state = 'queued';
-- The per-student limits (PRODUCT_SPEC section 15): one indexed query a submit. E2-8 adds
-- "AND rejudge_of IS NULL" with the column.
CREATE INDEX jobs_active_user_idx ON jobs (user_id, type_code)
    WHERE state IN ('queued', 'admitted', 'allocated', 'running');
-- The owner's bound on results (2026-12-01): after each ending of a Run, a python_ml or a benchmark job, E1 reads
-- the user's jobs of that type ranked 6 to 10 by job_id with one range of this index, and removes their results.
CREATE INDEX jobs_user_type_idx ON jobs (user_id, type_code, job_id DESC);

-- ======================================================================
-- E4: job_state_history (append-only, written only by the state trigger)
-- ======================================================================
CREATE TABLE job_state_history (
    event_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id     BIGINT      NOT NULL REFERENCES jobs (job_id) ON DELETE RESTRICT,
    from_state job_state_t,
    to_state   job_state_t NOT NULL,
    reason     TEXT        NOT NULL,
    actor      TEXT        NOT NULL CHECK (actor IN ('E1','E2','E3','E4')),
    at         TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX history_job_idx ON job_state_history (job_id, event_id);
CREATE INDEX history_at_idx  ON job_state_history (at);
-- The job log's filter on a rare ending (C-3, D-337): without it, one probe of every job ever run
CREATE INDEX history_ended_idx ON job_state_history (to_state, job_id DESC) WHERE to_state IN ('failed', 'cancelled');

-- ======================================================================
-- E1: attempts, test_results;  E4: worker_liveness
-- ======================================================================
CREATE TABLE attempts (
    attempt_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id       BIGINT   NOT NULL REFERENCES jobs (job_id) ON DELETE RESTRICT,
    attempt_no   SMALLINT NOT NULL CHECK (attempt_no BETWEEN 1 AND 3),
    sandbox_name TEXT,
    started_at   TIMESTAMPTZ,
    ended_at     TIMESTAMPTZ,
    end_reason   TEXT CHECK (end_reason IN ('completed','timeout','memory_limit','crash',
                                            'cancelled','worker_lost','not_started')),
    verdict      TEXT,
    -- D-317: whole MiB, rounded up, at most the booking; E1 writes it in the UPDATE that ends the attempt
    peak_ram_mib INTEGER,
    CONSTRAINT attempts_job_no_uk UNIQUE (job_id, attempt_no),
    CONSTRAINT attempts_end_ck CHECK ((ended_at IS NULL) = (end_reason IS NULL)),
    CONSTRAINT attempts_peak_ck CHECK (peak_ram_mib IS NULL OR (peak_ram_mib >= 0 AND ended_at IS NOT NULL))
);
CREATE UNIQUE INDEX attempts_one_open_uk ON attempts (job_id) WHERE ended_at IS NULL;

CREATE TABLE worker_liveness (
    attempt_id   BIGINT PRIMARY KEY REFERENCES attempts (attempt_id) ON DELETE CASCADE,
    last_beat_at TIMESTAMPTZ NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('alive','lost','closed'))
);
CREATE INDEX liveness_alive_idx ON worker_liveness (last_beat_at) WHERE status = 'alive';
-- The console's read of the workers lost lately (C-3, D-337)
CREATE INDEX liveness_lost_idx  ON worker_liveness (last_beat_at) WHERE status = 'lost';

CREATE TABLE test_results (
    attempt_id BIGINT  NOT NULL REFERENCES attempts (attempt_id) ON DELETE CASCADE,
    case_no    INTEGER NOT NULL,
    verdict    TEXT    NOT NULL CHECK (verdict IN ('AC','WA','TLE','RE')),
    time_ms    INTEGER NOT NULL CHECK (time_ms >= 0),
    PRIMARY KEY (attempt_id, case_no)
);

-- ======================================================================
-- E3 Transaction-Safe Resource Allocation
-- ======================================================================
CREATE TABLE resources (
    resource_id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    kind        TEXT     NOT NULL CHECK (kind IN ('cpu','ram','gpu')),
    gpu_index   SMALLINT CHECK (gpu_index >= 0),
    total       INTEGER  NOT NULL CHECK (total > 0),     -- cpu: millicores; ram, gpu: MiB
    reserved    INTEGER  NOT NULL,
    allocated   INTEGER  NOT NULL DEFAULT 0,             -- stored derived value (M3)
    CONSTRAINT resources_gpu_index_ck CHECK ((kind = 'gpu') = (gpu_index IS NOT NULL)),
    CONSTRAINT resources_reserve_ck   CHECK (reserved = (total + 9) / 10),   -- ceil(10% of total)
    CONSTRAINT resources_allocated_ck CHECK (allocated >= 0 AND allocated <= total - reserved),
    CONSTRAINT resources_kind_gpu_uk  UNIQUE NULLS NOT DISTINCT (kind, gpu_index)
);

CREATE TABLE allocations (
    allocation_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id        BIGINT NOT NULL REFERENCES jobs (job_id) ON DELETE RESTRICT,
    status        TEXT   NOT NULL DEFAULT 'open' CHECK (status IN ('open','released')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    released_at   TIMESTAMPTZ,
    CONSTRAINT allocations_released_ck CHECK ((status = 'released') = (released_at IS NOT NULL)),
    CONSTRAINT allocations_id_job_uk UNIQUE (allocation_id, job_id)
);
CREATE UNIQUE INDEX allocations_one_open_uk ON allocations (job_id) WHERE status = 'open';

CREATE TABLE allocation_items (
    allocation_id BIGINT  NOT NULL REFERENCES allocations (allocation_id) ON DELETE CASCADE,
    resource_id   INTEGER NOT NULL REFERENCES resources (resource_id) ON DELETE RESTRICT,
    amount        INTEGER NOT NULL CHECK (amount > 0),
    PRIMARY KEY (allocation_id, resource_id)
);
CREATE INDEX allocation_items_resource_idx ON allocation_items (resource_id);

CREATE TABLE allocation_audit (
    audit_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id        BIGINT NOT NULL REFERENCES jobs (job_id) ON DELETE RESTRICT,
    allocation_id BIGINT,
    action        TEXT   NOT NULL CHECK (action IN ('allocate','release')),
    outcome       TEXT   NOT NULL CHECK (outcome IN ('committed','refused')),
    at            TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    -- M2: an audit row can never name a different job than its allocation
    CONSTRAINT audit_allocation_fk FOREIGN KEY (allocation_id, job_id)
        REFERENCES allocations (allocation_id, job_id) ON DELETE RESTRICT,
    CONSTRAINT audit_refused_ck CHECK ((outcome = 'refused') = (allocation_id IS NULL)),
    CONSTRAINT audit_refused_allocate_ck CHECK (outcome = 'committed' OR action = 'allocate')
);
CREATE INDEX audit_job_idx ON allocation_audit (job_id, audit_id);
CREATE INDEX audit_allocation_idx ON allocation_audit (allocation_id);

-- ======================================================================
-- Triggers. Every function that reads or writes a table pins search_path with pg_temp
-- last, so a session's temporary tables cannot stand in for these tables (D-40).
-- ======================================================================

-- 1. Append-only audit and history
CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'AO001';
END $$;
CREATE TRIGGER job_state_history_append_only BEFORE UPDATE OR DELETE ON job_state_history
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER allocation_audit_append_only BEFORE UPDATE OR DELETE ON allocation_audit
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER account_events_append_only BEFORE UPDATE OR DELETE ON account_events
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- 2. CONDUCTS, AUTHORS and TEACHES link only users whose role is faculty
CREATE FUNCTION require_faculty() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    uid TEXT := to_jsonb(NEW) ->> TG_ARGV[0];
BEGIN
    IF NOT EXISTS (SELECT 1 FROM users WHERE user_id = uid AND role = 'faculty') THEN
        RAISE EXCEPTION '%.% must be a faculty user, got %', TG_TABLE_NAME, TG_ARGV[0], uid
            USING ERRCODE = 'FA001';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER lab_sessions_faculty BEFORE INSERT OR UPDATE OF faculty_id ON lab_sessions
    FOR EACH ROW EXECUTE FUNCTION require_faculty('faculty_id');
CREATE TRIGGER problems_faculty BEFORE INSERT OR UPDATE OF created_by ON problems
    FOR EACH ROW EXECUTE FUNCTION require_faculty('created_by');
CREATE TRIGGER classes_faculty BEFORE INSERT OR UPDATE OF faculty_id ON classes
    FOR EACH ROW EXECUTE FUNCTION require_faculty('faculty_id');

-- 3. A faculty member's role stays fixed while they own sessions, problems or classes
CREATE FUNCTION keep_faculty_role() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF OLD.role = 'faculty' AND NEW.role <> 'faculty' AND (
           EXISTS (SELECT 1 FROM lab_sessions WHERE faculty_id = OLD.user_id)
        OR EXISTS (SELECT 1 FROM problems     WHERE created_by = OLD.user_id)
        OR EXISTS (SELECT 1 FROM classes      WHERE faculty_id = OLD.user_id)) THEN
        RAISE EXCEPTION 'user % owns sessions, problems or classes and must stay faculty', OLD.user_id
            USING ERRCODE = 'FA002';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER users_keep_faculty BEFORE UPDATE OF role ON users
    FOR EACH ROW EXECUTE FUNCTION keep_faculty_role();

-- 4. State tracker: allowed transitions (section 9 of the baseline) and one history row per change
CREATE FUNCTION job_transition_allowed(from_s TEXT, to_s TEXT) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT (from_s, to_s) IN (
        ('queued','admitted'),     ('queued','cancelled'),
        ('admitted','allocated'),  ('admitted','queued'),
        ('allocated','running'),   ('allocated','cancelled'),
        ('running','completed'),   ('running','failed'),   ('running','cancelled'),
        ('completed','released'),  ('failed','released'),  ('cancelled','released'),
        ('released','queued'))
$$;

CREATE FUNCTION job_state_track() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_actor  TEXT := nullif(current_setting('app.actor',  true), '');
    v_reason TEXT := nullif(current_setting('app.reason', true), '');
    v_from   TEXT := NULL;
BEGIN
    IF v_actor IS NULL OR v_reason IS NULL THEN
        RAISE EXCEPTION 'job %: state written without transition()', NEW.job_id
            USING ERRCODE = 'JT002';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'queued' THEN
            RAISE EXCEPTION 'job % must start as queued, not %', NEW.job_id, NEW.state
                USING ERRCODE = 'JT001';
        END IF;
    ELSE
        v_from := OLD.state;
        IF NOT job_transition_allowed(OLD.state, NEW.state) THEN
            RAISE EXCEPTION 'illegal transition % to % for job %', OLD.state, NEW.state, NEW.job_id
                USING ERRCODE = 'JT001';
        END IF;
    END IF;
    INSERT INTO job_state_history (job_id, from_state, to_state, reason, actor, at)
    VALUES (NEW.job_id, v_from, NEW.state, v_reason, v_actor, clock_timestamp());
    RETURN NULL;
END $$;
CREATE TRIGGER jobs_state_track AFTER INSERT OR UPDATE OF state ON jobs
    FOR EACH ROW EXECUTE FUNCTION job_state_track();

-- 5. M1: a test result's case must belong to the problem of its attempt's job
CREATE FUNCTION test_result_case_check() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM attempts a
        JOIN jobs j       ON j.job_id = a.job_id
        JOIN test_cases t ON t.problem_id = j.problem_id AND t.case_no = NEW.case_no
        WHERE a.attempt_id = NEW.attempt_id) THEN
        RAISE EXCEPTION 'case % is not a case of the problem of attempt %', NEW.case_no, NEW.attempt_id
            USING ERRCODE = 'TR001';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER test_results_case BEFORE INSERT OR UPDATE ON test_results
    FOR EACH ROW EXECUTE FUNCTION test_result_case_check();

-- 6. EV002: a class member is a student and stays one (as FA001 and FA002). E2-8 extends both to rosters and sittings
CREATE FUNCTION require_student() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM users WHERE user_id = NEW.user_id AND role = 'student') THEN
        RAISE EXCEPTION '%.user_id must be a student, got %', TG_TABLE_NAME, NEW.user_id USING ERRCODE = 'EV002';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER class_members_student BEFORE INSERT OR UPDATE OF user_id ON class_members
    FOR EACH ROW EXECUTE FUNCTION require_student();

CREATE FUNCTION keep_student_role() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF OLD.role = 'student' AND NEW.role <> 'student'
       AND EXISTS (SELECT 1 FROM class_members WHERE user_id = OLD.user_id) THEN
        RAISE EXCEPTION 'user % is in a class and must stay a student', OLD.user_id USING ERRCODE = 'EV002';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER users_keep_student BEFORE UPDATE OF role ON users
    FOR EACH ROW EXECUTE FUNCTION keep_student_role();

-- ======================================================================
-- Grants: reads are open to every engine; writes only to the owner (section 7)
-- ======================================================================
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO orch_app, e1_role, e2_role, e3_role, e4_role;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO orch_app, e1_role, e2_role, e3_role, e4_role;
-- No sequence grants: identity columns need none, and USAGE would let an engine burn
-- another engine's ids with nextval() (D-40).

GRANT INSERT, UPDATE, DELETE ON problems, problem_tags, test_cases, test_results   TO e1_role;
-- No DELETE on attempts: worker_liveness (E4) follows an attempt ON DELETE CASCADE, so an E1 delete
-- would remove E4's rows around E4's grants (D-138).
GRANT INSERT, UPDATE         ON attempts                                            TO e1_role;
GRANT INSERT, UPDATE, DELETE ON jobs, workload_types, lab_sessions                  TO e2_role;
GRANT INSERT, UPDATE, DELETE ON resources, allocations, allocation_items           TO e3_role;
GRANT INSERT                 ON allocation_audit                                    TO e3_role;
GRANT INSERT, UPDATE, DELETE ON users, login_sessions, worker_liveness, personal_codes TO e4_role;
GRANT INSERT, UPDATE         ON classes                                             TO e4_role;
GRANT INSERT, DELETE         ON class_members                                       TO e4_role;
GRANT INSERT                 ON account_events                                      TO e4_role;
-- transition(): the one cross-table write. Column-level, so nothing else on jobs.
GRANT UPDATE (state) ON jobs TO e1_role, e3_role, e4_role;
-- job_state_history: no grant at all. Only the SECURITY DEFINER trigger writes it.
-- Nobody may call it or attach it to another table; firing a trigger needs no EXECUTE (D-40).
REVOKE EXECUTE ON FUNCTION job_state_track() FROM PUBLIC;

COMMIT;
