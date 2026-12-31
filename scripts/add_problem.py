"""Add a problem from a folder, all of it or nothing (slice E1-4, D-201, D-371).

    python -m scripts.add_problem FOLDER --owner FAC001        (from the repository root, with the server's settings)

The folder holds:

    problem.toml          title = "Sum of N integers"        required, 1 to 200 characters
                          time_limit_ms = 1000               required, 100 to 60000, for one case of a C program;
                                                             Java gets twice and Python three times as much
                          memory_limit_mib = 256             optional, 128 to 2048
                          difficulty = "easy"                optional: easy, medium (the default) or hard
                          visibility = "private"             optional: private (the default) or bank
                          tags = ["arrays", "math"]          optional, at most 8
    statement.md          what the student reads
    01.in, 01.out         the first hidden case: what the program reads and what it must print; up to 100 cases
    samples/1.in, 1.out   optional: up to 5 samples, shown with the statement and never judged

The problem belongs to the faculty member --owner names. A mistake is named with its file and the reason, and nothing is
added; so is a problem that the judge could not run in one of the four languages. A private problem shows to nobody but
staff, which is what an exam needs; a bank problem shows to every student at once. The server may be running, and
DATA_DIR and DATABASE_URL must be the server's.

Exit 0 when added; 1 when the database or the disk refuses or cannot be reached; 2 for a bad argument, setting or folder.
Nothing is added unless the exit is 0, except when the message says that nobody can know. DATABASE_URL is never printed
(D-137).
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.common.db import close_pool, init_pool
from app.config import Config
from app.e1_execution.problems import OutcomeUnknown, ProblemError, add_problem, read_problem


def _refused(reason: str, code: int, *, nothing: bool = True) -> int:
    print(f"add_problem.py: {reason}{'. Nothing was added.' if nothing else '.'}", file=sys.stderr)
    return code


def _counted(count: int, what: str) -> str:
    return f"{count} {what}{'' if count == 1 else 's'}"


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.add_problem",
                                     description="Add a problem from a folder, all of it or nothing.")
    parser.add_argument("folder", type=Path, help="problem.toml, statement.md, the cases 01.in, 01.out, ... and samples/")
    parser.add_argument("--owner", required=True, help="the user_id of the faculty member it belongs to")
    args = parser.parse_args(argv)
    try:
        config = Config.from_env() if env is None else Config.from_env(env)
    except ValueError as exc:
        return _refused(str(exc), 2)
    try:
        database = conninfo_to_dict(config.database_url).get("dbname")
    except psycopg.ProgrammingError:  # psycopg may quote the URL, password and all (D-137)
        return _refused("DATABASE_URL is not a valid connection string", 2)
    try:
        problem = read_problem(args.folder, config)
        init_pool(config.database_url, min_size=1, max_size=1)
        try:
            added = add_problem(problem, args.owner, config)
        finally:
            close_pool()
    except ProblemError as exc:
        return _refused(str(exc), 2)
    except OutcomeUnknown as exc:
        return _refused(str(exc), 1, nothing=False)
    except psycopg.OperationalError as exc:
        return _refused(f"database {database}: {' '.join(str(exc).split())}", 1)
    except psycopg.Error as exc:  # privileges, a constraint: its primary message only, never a row's values
        return _refused(f"database {database}: {exc.diag.message_primary or type(exc).__name__}", 1)
    except OSError as exc:
        return _refused(f"the files cannot be written under {config.data_dir}: {exc.strerror or exc}", 1)
    print(f"Added problem {added.problem_id}, {problem.title}, to the database {database}: "
          f"{_counted(len(problem.cases), 'case')}, {_counted(len(problem.samples), 'sample')}, {problem.visibility}.")
    if problem.converted:
        print(f"Windows line endings were stored as Linux ones in {', '.join(problem.converted[:10])}"
              f"{' and others' if len(problem.converted) > 10 else ''}.")
    if added.same_title:
        print(f"{added.owner} already has a problem with this title: {', '.join(map(str, added.same_title))}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
