-- db/schema.sql
-- PostgreSQL 16. Single source for tables, constraints, indexes, triggers and grants.
-- Run on an empty database, as its owner, after db/roles.sql:
--   psql -v ON_ERROR_STOP=1 -d orch -f db/schema.sql
-- 25 tables, 39 foreign keys. Integer units: millicores and MiB.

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
-- E2 Workload Scheduling: workload_types, lab_sessions (the evaluations' other tables and jobs below)
-- ======================================================================
CREATE TABLE workload_types (
    type_code          TEXT PRIMARY KEY CHECK (type_code ~ '^[a-z_]{3,20}$'),
    default_need_class SMALLINT NOT NULL CHECK (default_need_class BETWEEN 1 AND 3),
    max_time_limit_s   INTEGER  NOT NULL CHECK (max_time_limit_s BETWEEN 1 AND 3600)
);

-- An evaluation (PRODUCT_SPEC sections 11 to 16; E2-8, D-388): a lab one (exam) that a class sits together, or a practice
-- one that each student starts when they like. EV005 below holds its life: draft, published, cancelled
CREATE TABLE lab_sessions (
    lab_session_id    BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    faculty_id        TEXT NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    kind              TEXT NOT NULL CONSTRAINT lab_sessions_kind_ck CHECK (kind IN ('exam', 'practice')),
    title             TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    status            TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published', 'cancelled')),
    opens_at          TIMESTAMPTZ NOT NULL,
    closes_at         TIMESTAMPTZ NOT NULL,
    duration_s        INTEGER CHECK (duration_s BETWEEN 300 AND 21600),  -- of a practice sitting; an exam's is its window
    scoring           TEXT NOT NULL DEFAULT 'partial' CHECK (scoring IN ('partial', 'all_or_nothing')),
    roster_only       BOOLEAN NOT NULL DEFAULT false,  -- only students of its classes may join (evaluation_classes)
    ip_range          CIDR,
    results_held      BOOLEAN NOT NULL DEFAULT false,
    cases_released_at TIMESTAMPTZ,  -- the one fact that says its hidden cases are out: its teacher or SittingSweep sets it
    created_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    served_until      TIMESTAMPTZ,  -- the server was up then: written every 30 s of an exam, so that a restart knows
    down_from         TIMESTAMPTZ,  -- for how long it was gone. These two hold every outage that nobody has answered, from
    down_to           TIMESTAMPTZ,  -- the first one's start to the last one's end; each alone is a server_down event
    CONSTRAINT lab_sessions_window_ck CHECK (closes_at > opens_at),
    CONSTRAINT lab_sessions_duration_ck CHECK ((kind = 'practice') = (duration_s IS NOT NULL)),
    CONSTRAINT lab_sessions_finite_ck CHECK (isfinite(opens_at) AND isfinite(closes_at)),  -- psycopg loads no infinity
    CONSTRAINT lab_sessions_down_ck CHECK ((down_from IS NULL) = (down_to IS NULL)
                                           AND (down_to IS NULL OR down_to > down_from)),
    CONSTRAINT lab_sessions_kind_uk UNIQUE (lab_session_id, kind)  -- only the target of sittings_evaluation_fk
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
-- E2: evaluation_problems, evaluation_languages, evaluation_classes, sittings, evaluation_events (E2-8)
-- ======================================================================
CREATE TABLE evaluation_problems (
    lab_session_id BIGINT   NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE CASCADE,
    problem_id     BIGINT   NOT NULL REFERENCES problems (problem_id) ON DELETE RESTRICT,
    position       SMALLINT NOT NULL CHECK (position BETWEEN 1 AND 20),
    points         INTEGER  NOT NULL CHECK (points BETWEEN 1 AND 1000),
    PRIMARY KEY (lab_session_id, problem_id),
    CONSTRAINT evaluation_problems_position_uk UNIQUE (lab_session_id, position)
);
CREATE INDEX evaluation_problems_problem_idx ON evaluation_problems (problem_id);

CREATE TABLE evaluation_languages (
    lab_session_id BIGINT NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE CASCADE,
    language       TEXT   NOT NULL CHECK (language IN ('c', 'cpp', 'java', 'py')),
    PRIMARY KEY (lab_session_id, language)
);

-- The classes that sit it, not a copy of their students: who is in one at the moment of the join may join (EV004)
CREATE TABLE evaluation_classes (
    lab_session_id BIGINT NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE CASCADE,
    class_id       BIGINT NOT NULL REFERENCES classes (class_id) ON DELETE RESTRICT,
    PRIMARY KEY (lab_session_id, class_id)
);
CREATE INDEX evaluation_classes_class_idx ON evaluation_classes (class_id);

-- One student in one evaluation. Open: ended_at is empty and the deadline lies ahead
CREATE TABLE sittings (
    sitting_id       BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    lab_session_id   BIGINT      NOT NULL,
    kind             TEXT        NOT NULL,  -- a copy of lab_sessions.kind, pinned by sittings_evaluation_fk
    user_id          TEXT        NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    deadline         TIMESTAMPTZ NOT NULL,  -- set by EV004 at insert
    ended_at         TIMESTAMPTZ,
    end_reason       TEXT CHECK (end_reason IN ('student', 'deadline', 'faculty', 'evaluation_ended', 'replaced')),
    locked_at        TIMESTAMPTZ,
    bound_token_hash TEXT CHECK (bound_token_hash ~ '^[0-9a-f]{64}$'),
    client_ip        INET,
    CONSTRAINT sittings_evaluation_fk FOREIGN KEY (lab_session_id, kind)
        REFERENCES lab_sessions (lab_session_id, kind) ON DELETE RESTRICT,
    CONSTRAINT sittings_end_ck CHECK ((ended_at IS NULL) = (end_reason IS NULL)
                                      AND (ended_at IS NULL OR ended_at BETWEEN started_at AND deadline)),
    CONSTRAINT sittings_deadline_ck CHECK (deadline > started_at),
    CONSTRAINT sittings_exam_only_ck CHECK (kind = 'exam' OR (locked_at IS NULL AND bound_token_hash IS NULL)),
    CONSTRAINT sittings_replaced_ck CHECK (end_reason IS DISTINCT FROM 'replaced' OR kind = 'practice'),
    CONSTRAINT sittings_session_uk UNIQUE (sitting_id, lab_session_id),      -- only the target of the events' key
    CONSTRAINT sittings_job_uk UNIQUE (sitting_id, lab_session_id, user_id)  -- only the target of jobs_sitting_fk
);
CREATE UNIQUE INDEX sittings_one_open_uk ON sittings (user_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX sittings_one_exam_uk ON sittings (lab_session_id, user_id) WHERE kind = 'exam';
CREATE INDEX sittings_evaluation_idx ON sittings (lab_session_id, sitting_id);
CREATE INDEX sittings_user_idx ON sittings (user_id, sitting_id);
CREATE INDEX sittings_open_deadline_idx ON sittings (deadline) WHERE ended_at IS NULL;  -- SittingSweep

-- What happened in an evaluation (append-only); a control's row holds its request_id, so that a repeat applies once
CREATE TABLE evaluation_events (
    event_id       BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    lab_session_id BIGINT      NOT NULL REFERENCES lab_sessions (lab_session_id) ON DELETE RESTRICT,
    sitting_id     BIGINT,
    actor_id       TEXT        REFERENCES users (user_id) ON DELETE RESTRICT,  -- empty: the server
    kind           TEXT        NOT NULL CHECK (kind IN ('publish', 'join', 'start', 'end', 'extend', 'end_now',
                                   'undo_end_now', 'lock', 'unlock', 'reopen', 'move', 'bind', 'announce',
                                   'rejudge', 'rejudge_cancelled', 'results_held', 'results_released',
                                   'cases_released', 'flags', 'published_to_bank', 'reserve_changed',
                                   'reschedule', 'cancel', 'server_down', 'give_time_back')),
    detail         JSONB       NOT NULL DEFAULT '{}',
    request_id     UUID,
    at             TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT evaluation_events_sitting_fk FOREIGN KEY (sitting_id, lab_session_id)
        REFERENCES sittings (sitting_id, lab_session_id) ON DELETE RESTRICT,
    CONSTRAINT evaluation_events_request_uk UNIQUE (lab_session_id, request_id),
    -- extend is of one student or of all; each other kind is of one sitting or of the whole evaluation
    CONSTRAINT evaluation_events_scope_ck CHECK (
        (kind NOT IN ('join', 'start', 'end', 'lock', 'unlock', 'reopen', 'move', 'bind', 'flags')
            OR sitting_id IS NOT NULL)
        AND (kind NOT IN ('publish', 'end_now', 'undo_end_now', 'announce', 'rejudge', 'rejudge_cancelled',
                          'results_held', 'results_released', 'cases_released', 'published_to_bank',
                          'reserve_changed', 'reschedule', 'cancel', 'server_down', 'give_time_back')
            OR sitting_id IS NULL)),
    CONSTRAINT evaluation_events_actor_ck CHECK (actor_id IS NOT NULL OR kind IN ('end', 'server_down', 'cases_released')),
    CONSTRAINT evaluation_events_detail_ck CHECK (
        jsonb_typeof(detail) = 'object' AND octet_length(detail::text) <= 8192
        AND (kind <> 'extend' OR (detail ? 'seconds' AND jsonb_typeof(detail -> 'seconds') = 'number'
                                  AND (detail ->> 'seconds') ~ '^-?[0-9]{1,5}$'))
        AND (kind <> 'announce' OR (detail ? 'text' AND jsonb_typeof(detail -> 'text') = 'string'))
        AND (kind <> 'flags' OR (detail ?& ARRAY['tab', 'blur', 'paste']
                                 AND jsonb_typeof(detail -> 'tab') = 'number'
                                 AND jsonb_typeof(detail -> 'blur') = 'number'
                                 AND jsonb_typeof(detail -> 'paste') = 'number'
                                 AND (detail ->> 'tab') ~ '^([0-9]{1,3}|1000)$'
                                 AND (detail ->> 'blur') ~ '^([0-9]{1,3}|1000)$'
                                 AND (detail ->> 'paste') ~ '^([0-9]{1,3}|1000)$')))
);
CREATE INDEX evaluation_events_evaluation_idx ON evaluation_events (lab_session_id, event_id);
CREATE INDEX evaluation_events_sitting_idx ON evaluation_events (sitting_id, event_id) WHERE sitting_id IS NOT NULL;
-- The rows of the whole evaluation (announcements, End now, a rejudge), which up to 200 flags a student would else bury
CREATE INDEX evaluation_events_wide_idx ON evaluation_events (lab_session_id, event_id) WHERE sitting_id IS NULL;

-- ======================================================================
-- E2: jobs
-- ======================================================================
CREATE TABLE jobs (
    job_id         BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    user_id        TEXT        NOT NULL REFERENCES users (user_id) ON DELETE RESTRICT,
    type_code      TEXT        NOT NULL REFERENCES workload_types (type_code) ON DELETE RESTRICT,
    lab_session_id BIGINT               REFERENCES lab_sessions (lab_session_id) ON DELETE RESTRICT,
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
    -- E2-8: a job names an evaluation only through its sitting, with one of its problems and languages; a rejudge names
    -- the Submit that it judges again
    sitting_id     BIGINT,
    rejudge_of     BIGINT               REFERENCES jobs (job_id) ON DELETE RESTRICT,
    CONSTRAINT jobs_code_eval_problem_ck CHECK (type_code <> 'code_eval' OR problem_id IS NOT NULL),
    CONSTRAINT jobs_language_ck    CHECK (language IN ('c', 'cpp', 'java', 'py')),
    CONSTRAINT jobs_ml_language_ck CHECK (type_code <> 'python_ml' OR language = 'py'),
    CONSTRAINT jobs_sitting_fk FOREIGN KEY (sitting_id, lab_session_id, user_id)
        REFERENCES sittings (sitting_id, lab_session_id, user_id) ON DELETE RESTRICT,
    CONSTRAINT jobs_evaluation_problem_fk FOREIGN KEY (lab_session_id, problem_id)
        REFERENCES evaluation_problems (lab_session_id, problem_id) ON DELETE RESTRICT,
    CONSTRAINT jobs_evaluation_language_fk FOREIGN KEY (lab_session_id, language)
        REFERENCES evaluation_languages (lab_session_id, language) ON DELETE RESTRICT,
    CONSTRAINT jobs_sitting_session_ck CHECK ((sitting_id IS NULL) = (lab_session_id IS NULL)),
    CONSTRAINT jobs_sitting_type_ck CHECK (sitting_id IS NULL
                                           OR (type_code IN ('code_eval', 'code_run') AND problem_id IS NOT NULL)),
    CONSTRAINT jobs_rejudge_ck CHECK (rejudge_of IS NULL OR (type_code = 'code_eval' AND sitting_id IS NOT NULL
                                                             AND rejudge_of <> job_id))
);
CREATE INDEX jobs_state_idx  ON jobs (state);
CREATE INDEX jobs_user_idx   ON jobs (user_id, job_id DESC);
CREATE INDEX jobs_queued_idx ON jobs (need_class, submitted_at, job_id) WHERE state = 'queued';
-- The per-student limits (PRODUCT_SPEC section 15): one indexed query a submit. A rejudge is the teacher's and holds up no
-- Submit of the student.
CREATE INDEX jobs_active_user_idx ON jobs (user_id, type_code)
    WHERE state IN ('queued', 'admitted', 'allocated', 'running') AND rejudge_of IS NULL;
-- The owner's bound on results (2026-12-01): after each ending of a Run, a python_ml or a benchmark job, E1 reads
-- the user's jobs of that type ranked 6 to 10 by job_id with one range of this index, and removes their results.
CREATE INDEX jobs_user_type_idx ON jobs (user_id, type_code, job_id DESC);
-- A sitting's Submits of one problem (at most 30) without its Runs, which have no such limit
CREATE INDEX jobs_sitting_idx ON jobs (sitting_id, type_code, problem_id, job_id) WHERE sitting_id IS NOT NULL;
CREATE INDEX jobs_evaluation_problem_idx ON jobs (lab_session_id, problem_id) WHERE lab_session_id IS NOT NULL;
CREATE INDEX jobs_rejudge_idx ON jobs (rejudge_of) WHERE rejudge_of IS NOT NULL;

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
CREATE TRIGGER evaluation_events_append_only BEFORE UPDATE OR DELETE ON evaluation_events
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

-- 6. EV002: who is in a class or sits an evaluation is a student and stays one (as FA001 and FA002)
CREATE FUNCTION require_student() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM users WHERE user_id = NEW.user_id AND role = 'student') THEN
        RAISE EXCEPTION '%.user_id must be a student, got %', TG_TABLE_NAME, NEW.user_id USING ERRCODE = 'EV002';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER class_members_student BEFORE INSERT OR UPDATE OF user_id ON class_members
    FOR EACH ROW EXECUTE FUNCTION require_student();
CREATE TRIGGER sittings_student BEFORE INSERT ON sittings
    FOR EACH ROW EXECUTE FUNCTION require_student();

CREATE FUNCTION keep_student_role() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF OLD.role = 'student' AND NEW.role <> 'student' AND (
           EXISTS (SELECT 1 FROM class_members WHERE user_id = OLD.user_id)
        OR EXISTS (SELECT 1 FROM sittings      WHERE user_id = OLD.user_id)) THEN
        RAISE EXCEPTION 'user % is in a class or has a sitting and must stay a student', OLD.user_id
            USING ERRCODE = 'EV002';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER users_keep_student BEFORE UPDATE OF role ON users
    FOR EACH ROW EXECUTE FUNCTION keep_student_role();

-- 7. EV001: an evaluation's problems and languages stay as they are once it has a sitting; a class may still be added, but
-- none taken away. The lock makes a change and a join (EV004's FOR SHARE) take turns. It is FOR NO KEY UPDATE here and in
-- every control of E2: a Submit holds its sitting and then needs this row FOR KEY SHARE for its foreign key, so with FOR
-- UPDATE it and a control would wait for each other (as D-376)
CREATE FUNCTION freeze_evaluation() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v_ids BIGINT[];
BEGIN
    IF TG_OP = 'INSERT' THEN
        v_ids := ARRAY[NEW.lab_session_id];
    ELSIF TG_OP = 'DELETE' THEN
        v_ids := ARRAY[OLD.lab_session_id];
    ELSE
        v_ids := ARRAY[OLD.lab_session_id, NEW.lab_session_id];
    END IF;
    PERFORM 1 FROM lab_sessions WHERE lab_session_id = ANY(v_ids) ORDER BY lab_session_id FOR NO KEY UPDATE;
    IF EXISTS (SELECT 1 FROM sittings WHERE lab_session_id = ANY(v_ids)) THEN
        RAISE EXCEPTION 'evaluation % has sittings: its problems, languages and classes are fixed', v_ids
            USING ERRCODE = 'EV001';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER evaluation_problems_fixed BEFORE INSERT OR UPDATE OR DELETE ON evaluation_problems
    FOR EACH ROW EXECUTE FUNCTION freeze_evaluation();
CREATE TRIGGER evaluation_languages_fixed BEFORE INSERT OR UPDATE OR DELETE ON evaluation_languages
    FOR EACH ROW EXECUTE FUNCTION freeze_evaluation();
CREATE TRIGGER evaluation_classes_fixed BEFORE UPDATE OR DELETE ON evaluation_classes
    FOR EACH ROW EXECUTE FUNCTION freeze_evaluation();

-- 8. EV003: a lab evaluation's hidden cases are out once cases_released_at is set, never by the clock alone. Until then its
-- problems go into no practice evaluation and not into the bank, and it takes only private problems that no practice
-- evaluation holds. A cancelled evaluation counts for neither: nobody ever sat it
CREATE FUNCTION cases_hidden(p_problem_id BIGINT) RETURNS boolean LANGUAGE sql SET search_path = public, pg_temp AS $$
    SELECT EXISTS (SELECT 1 FROM evaluation_problems ep JOIN lab_sessions s USING (lab_session_id)
                   WHERE ep.problem_id = p_problem_id AND s.kind = 'exam' AND s.status <> 'cancelled'
                     AND s.cases_released_at IS NULL)
$$;
-- Two transactions at once would see nothing of each other's rows, and a bank problem would get into an exam. So both guards
-- first take one lock per problem, and whoever takes several takes them by problem_id (D-391): E2's create() and E1's
-- publish_problems(). The first key reads "EV03" in ASCII; nothing else uses the form with two keys
CREATE FUNCTION lock_problem(p_problem_id BIGINT) RETURNS void LANGUAGE sql SET search_path = public, pg_temp AS $$
    SELECT pg_advisory_xact_lock(1163276339, p_problem_id::integer)
$$;
CREATE FUNCTION guard_bank() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    PERFORM lock_problem(NEW.problem_id);
    IF cases_hidden(NEW.problem_id) THEN
        RAISE EXCEPTION 'problem % belongs to a lab evaluation whose cases are hidden', NEW.problem_id
            USING ERRCODE = 'EV003';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER problems_bank_guard BEFORE UPDATE OF visibility ON problems
    FOR EACH ROW WHEN (NEW.visibility = 'bank' AND OLD.visibility <> 'bank') EXECUTE FUNCTION guard_bank();
CREATE FUNCTION guard_evaluation_problem() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v_kind TEXT := (SELECT kind FROM lab_sessions WHERE lab_session_id = NEW.lab_session_id);
BEGIN
    PERFORM lock_problem(NEW.problem_id);
    IF v_kind = 'practice' AND cases_hidden(NEW.problem_id) THEN
        RAISE EXCEPTION 'problem % belongs to a lab evaluation whose cases are hidden', NEW.problem_id
            USING ERRCODE = 'EV003';
    END IF;
    IF v_kind = 'exam' AND (
           EXISTS (SELECT 1 FROM problems WHERE problem_id = NEW.problem_id AND visibility = 'bank')
        OR EXISTS (SELECT 1 FROM evaluation_problems ep JOIN lab_sessions s USING (lab_session_id)
                   WHERE ep.problem_id = NEW.problem_id AND s.kind = 'practice' AND s.status <> 'cancelled')) THEN
        RAISE EXCEPTION 'problem % is public: a lab evaluation takes only private problems no practice evaluation holds',
            NEW.problem_id USING ERRCODE = 'EV003';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER evaluation_problems_guard BEFORE INSERT OR UPDATE ON evaluation_problems
    FOR EACH ROW EXECUTE FUNCTION guard_evaluation_problem();

-- 9. EV004: a sitting needs a published evaluation, its window and, with roster_only, a student who is in one of its
-- classes at that moment, and no cases that are out: a clock that was set back may put its end ahead again. The database
-- sets its deadline. A sitting that opens again, reopened or with a later deadline,
-- needs time left and cases that are not out. FOR SHARE makes a join or a reopen take turns with every control, which locks
-- the evaluation's row first
CREATE FUNCTION sitting_rules() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v lab_sessions%ROWTYPE;
BEGIN
    SELECT * INTO v FROM lab_sessions WHERE lab_session_id = NEW.lab_session_id FOR SHARE;
    IF TG_OP = 'INSERT' THEN
        IF v.status IS DISTINCT FROM 'published' OR clock_timestamp() < v.opens_at OR clock_timestamp() >= v.closes_at
           OR v.cases_released_at IS NOT NULL THEN
            RAISE EXCEPTION 'evaluation % is not open for a new sitting', NEW.lab_session_id USING ERRCODE = 'EV004';
        END IF;
        IF v.roster_only AND NOT EXISTS (SELECT 1 FROM evaluation_classes ec JOIN class_members m USING (class_id)
                                         WHERE ec.lab_session_id = NEW.lab_session_id AND m.user_id = NEW.user_id) THEN
            RAISE EXCEPTION 'user % is in no class of evaluation %', NEW.user_id, NEW.lab_session_id
                USING ERRCODE = 'EV004';
        END IF;
        IF v.kind = 'exam' THEN
            NEW.deadline := v.closes_at;
        ELSE
            NEW.deadline := NEW.started_at + make_interval(secs => v.duration_s);
        END IF;
    ELSIF NEW.deadline <= clock_timestamp() THEN
        RAISE EXCEPTION 'sitting % would open again with no time left', NEW.sitting_id USING ERRCODE = 'EV004';
    ELSIF v.cases_released_at IS NOT NULL THEN
        RAISE EXCEPTION 'evaluation % has released its cases: no sitting opens again', NEW.lab_session_id
            USING ERRCODE = 'EV004';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER sittings_rules BEFORE INSERT ON sittings
    FOR EACH ROW EXECUTE FUNCTION sitting_rules();
CREATE TRIGGER sittings_reopen BEFORE UPDATE OF ended_at, deadline ON sittings
    FOR EACH ROW WHEN (NEW.ended_at IS NULL AND (OLD.ended_at IS NOT NULL OR NEW.deadline > OLD.deadline))
    EXECUTE FUNCTION sitting_rules();

-- 10. EV005: an evaluation's life. It is made as a draft, published with what it needs, never a draft again, and a draft or
-- a published one may be cancelled for good. Once it has a sitting it neither moves nor is cancelled, and its scoring is
-- fixed. Its cases come out once, with its window closed and nobody writing, and then nothing opens it again
CREATE FUNCTION evaluation_rules() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
DECLARE
    v_wrong TEXT := NULL;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'draft' OR NEW.cases_released_at IS NOT NULL THEN
            v_wrong := 'is made as a draft';
        END IF;
    ELSIF NEW.kind <> OLD.kind THEN
        v_wrong := 'keeps its kind';
    ELSIF NEW.status <> OLD.status
          AND (OLD.status, NEW.status) NOT IN (('draft', 'published'), ('draft', 'cancelled'), ('published', 'cancelled')) THEN
        v_wrong := format('cannot go from %s to %s', OLD.status, NEW.status);
    ELSIF NEW.status = 'published' AND OLD.status = 'draft' AND (
             NOT EXISTS (SELECT 1 FROM evaluation_problems  WHERE lab_session_id = NEW.lab_session_id)
          OR NOT EXISTS (SELECT 1 FROM evaluation_languages WHERE lab_session_id = NEW.lab_session_id)
          OR (NEW.roster_only
              AND NOT EXISTS (SELECT 1 FROM evaluation_classes WHERE lab_session_id = NEW.lab_session_id))) THEN
        v_wrong := 'needs a problem, a language and, when it is for its classes, a class to be published';
    ELSIF ((NEW.status = 'cancelled' AND OLD.status <> 'cancelled') OR NEW.opens_at <> OLD.opens_at
           OR NEW.scoring <> OLD.scoring)
          AND EXISTS (SELECT 1 FROM sittings WHERE lab_session_id = NEW.lab_session_id) THEN
        v_wrong := 'has sittings: it is not cancelled, does not move and keeps its scoring';
    ELSIF OLD.cases_released_at IS NOT NULL
          AND (NEW.cases_released_at IS DISTINCT FROM OLD.cases_released_at OR NEW.closes_at <> OLD.closes_at) THEN
        v_wrong := 'has released its cases: its end stays as it is';
    ELSIF NEW.cases_released_at IS NOT NULL AND OLD.cases_released_at IS NULL AND (
             NEW.closes_at > clock_timestamp()
          OR EXISTS (SELECT 1 FROM sittings WHERE lab_session_id = NEW.lab_session_id AND ended_at IS NULL
                                              AND deadline > clock_timestamp())) THEN
        v_wrong := 'is still open: its cases stay hidden';
    END IF;
    IF v_wrong IS NULL AND NEW.kind = 'exam' AND NEW.closes_at > NEW.opens_at + interval '6 hours'
       AND (NEW.status = 'draft' OR (TG_OP = 'UPDATE' AND NEW.opens_at IS DISTINCT FROM OLD.opens_at)) THEN
        v_wrong := 'spans at most 6 hours';  -- when it is set up or moved; an extension may go past them
    END IF;
    IF v_wrong IS NOT NULL THEN
        RAISE EXCEPTION 'evaluation % %', NEW.lab_session_id, v_wrong USING ERRCODE = 'EV005';
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.status = 'published' AND (OLD.status = 'draft' OR NEW.opens_at <> OLD.opens_at) THEN
        NEW.served_until := clock_timestamp();  -- an outage is counted from here at the earliest
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER lab_sessions_rules BEFORE INSERT OR UPDATE ON lab_sessions
    FOR EACH ROW EXECUTE FUNCTION evaluation_rules();

-- 11. EV006: a rejudge judges an original Submit again: the same sitting, problem, user, payload and language
CREATE FUNCTION rejudge_rules() RETURNS trigger LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM jobs o
                   WHERE o.job_id = NEW.rejudge_of AND o.type_code = 'code_eval' AND o.rejudge_of IS NULL
                     AND o.sitting_id = NEW.sitting_id AND o.problem_id = NEW.problem_id AND o.user_id = NEW.user_id
                     AND o.payload_path = NEW.payload_path AND o.language = NEW.language) THEN
        RAISE EXCEPTION 'job % must judge again an original Submit of its sitting, problem, user, payload and language',
            NEW.job_id USING ERRCODE = 'EV006';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER jobs_rejudge BEFORE INSERT ON jobs
    FOR EACH ROW WHEN (NEW.rejudge_of IS NOT NULL) EXECUTE FUNCTION rejudge_rules();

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
GRANT INSERT, UPDATE, DELETE ON evaluation_problems, evaluation_languages, evaluation_classes TO e2_role;
-- By column: nobody gives a sitting to another student or evaluation, backdates its start or an event, or deletes either
GRANT INSERT (lab_session_id, kind, user_id, bound_token_hash, client_ip) ON sittings TO e2_role;
GRANT UPDATE (deadline, ended_at, end_reason, locked_at, bound_token_hash, client_ip) ON sittings TO e2_role;
GRANT INSERT (lab_session_id, sitting_id, actor_id, kind, detail, request_id) ON evaluation_events TO e2_role;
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
