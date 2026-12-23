"""Slice C-3's two columns (D-317): jobs.language, which E2 writes at submit, and attempts.peak_ram_mib, which E1
writes as an attempt ends. On the seeded orch_test."""
import pytest

TYPES = ["code_eval", "code_run", "python_ml", "cpu_bound", "mem_bound", "gpu_bound", "mixed"]
NEW_ATTEMPT = "INSERT INTO attempts (job_id, attempt_no) VALUES (%s, 1) RETURNING attempt_id"
END = ("UPDATE attempts SET ended_at = clock_timestamp(), end_reason = 'completed', peak_ram_mib = %s "
       "WHERE attempt_id = %s")


@pytest.mark.parametrize("type_code", TYPES)
def test_no_job_type_may_leave_its_language_empty(owner_tx, type_code):
    """D-319: the benchmark types store a program file too."""
    problem = 12 if type_code == "code_eval" else None
    with owner_tx.refused("23502"):
        owner_tx.new_job(type_code=type_code, problem_id=problem, language=None)
    owner_tx.new_job(type_code=type_code, problem_id=problem, language="py")


@pytest.mark.parametrize("language", ["rust", "", "C", "python"])
def test_a_language_is_one_of_four(owner_tx, language):
    with owner_tx.refused("23514", "jobs_language_ck"):
        owner_tx.new_job(language=language)


@pytest.mark.parametrize("language", ["c", "cpp", "java"])
def test_a_python_ml_job_is_in_python(owner_tx, language):
    owner_tx.new_job(language=language)
    with owner_tx.refused("23514", "jobs_ml_language_ck"):
        owner_tx.new_job(type_code="python_ml", language=language)


def test_only_an_ended_attempt_has_a_peak_from_0(owner_tx):
    (attempt,) = owner_tx.one(NEW_ATTEMPT, (owner_tx.new_job(),))
    with owner_tx.refused("23514", "attempts_peak_ck"):
        owner_tx.run("UPDATE attempts SET peak_ram_mib = 5 WHERE attempt_id = %s", (attempt,))
    with owner_tx.refused("23514", "attempts_peak_ck"):
        owner_tx.run(END, (-1, attempt))
    owner_tx.run(END, (0, attempt))
    owner_tx.run("UPDATE attempts SET peak_ram_mib = NULL WHERE attempt_id = %s", (attempt,))


def test_the_language_is_e2s_and_the_peak_is_e1s_alone(app_tx):
    app_tx.role("e2_role")
    job = app_tx.new_job(language="cpp")
    app_tx.role("e1_role")
    (attempt,) = app_tx.one(NEW_ATTEMPT, (job,))
    app_tx.run(END, (35, attempt))
    for role in ("e1_role", "e3_role", "e4_role"):
        with app_tx.refused("42501"):
            app_tx.role(role)
            app_tx.run("UPDATE jobs SET language = 'c' WHERE job_id = %s", (job,))
    for role in ("e2_role", "e3_role", "e4_role"):
        with app_tx.refused("42501"):
            app_tx.role(role)
            app_tx.run("UPDATE attempts SET peak_ram_mib = 1 WHERE attempt_id = %s", (attempt,))
    assert app_tx.one("SELECT j.language, a.peak_ram_mib FROM jobs j JOIN attempts a USING (job_id) "
                      "WHERE j.job_id = %s", (job,)) == ("cpp", 35)
