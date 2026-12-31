-- db/seed.sql
-- What every install starts with: the workload types. Run as the database owner after schema.sql. There is no account in
-- it: the server's first administrator claims it with the setup code (E4-10), and scripts/capacity.py or the server
-- itself writes the capacity. The demo's people, evaluations, problems and S0 capacity are in db/demo.sql.

BEGIN;

-- Workload types (proposal: names from the five S0 workload kinds; need classes and limits are proposals)
INSERT INTO workload_types (type_code, default_need_class, max_time_limit_s) VALUES
    ('code_eval', 3,  300),  -- PRODUCT_SPEC section 12: derived limits up to 300 s (D-166); class 1 or 2 in a sitting (E2-8)
    ('cpu_bound', 3,  600),
    ('mem_bound', 3,  600),
    ('gpu_bound', 3, 1800),
    ('mixed',     3,  600),
    ('python_ml', 3, 3600),  -- D-85: 14,400 s is a proposal the CHECK does not allow yet
    ('code_run',  3,  300);  -- Run (D-163): up to 5 inputs; a Python playground Run of 5 derives 90 s (D-166)

COMMIT;
