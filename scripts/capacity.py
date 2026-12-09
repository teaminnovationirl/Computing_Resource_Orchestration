"""Write a capacity profile into the resources table (plan 6.5, slice A-3).

    python -m scripts.capacity [--profile s0|host]        (from the repository root)

s0 is the S0 benchmark machine: 32,000 millicores, 131,072 MiB of RAM and two GPUs of 16,384 MiB.
host reads this machine: os.cpu_count(), MemTotal from /proc/meminfo, and the GPUs that GPU_MODE
names (none; two simulated GPUs of 16,384 MiB; or nvidia-smi). The profile defaults to
CAPACITY_PROFILE. Every row gets reserved = ceil(10% of total), as resources_reserve_ck requires.

The script refuses to run while any allocation is open, and never removes a GPU row that allocation
history still names. Run it while the server is stopped, so that no job holds an allocation; E3 reads
the resource ids in every transaction and keeps no cache (D-68). On SANDBOX_BACKEND=docker the server
sets the capacity itself at every start, from docker info (E1-3's design 13, D-272).

The rows, the reserve and apply() live in app/e3_allocation/capacity.py, which E3 owns (D-272); this
script keeps the command line and write(), which opens a pool of its own.
"""
import argparse
import sys
from collections.abc import Mapping

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.common.db import close_pool, init_pool, tx
from app.config import CHOICES, Config
from app.e3_allocation.capacity import CapacityError, Free, Row, apply, host_rows, reserve, s0_rows

__all__ = ["CapacityError", "Free", "Row", "apply", "host_rows", "main", "reserve", "s0_rows", "write"]


def write(database_url: str, rows: list[Row]) -> list[Free]:
    """Apply rows in one tx("E3") on a pool of one connection to database_url (D-41): the
    transaction rolls back on any exception, and nothing runs outside it. This process opens and
    closes that pool, so write() refuses to run where a pool is already open, as in the server."""
    init_pool(database_url, min_size=1, max_size=1)
    try:
        with tx("E3") as cur:
            return apply(cur, rows)
    finally:
        close_pool()


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.capacity",
                                     description="Write a capacity profile into the resources table.")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--profile", choices=CHOICES["capacity_profile"],
                      help="s0: the S0 benchmark machine; host: this machine (default: CAPACITY_PROFILE)")
    what.add_argument("--check-database", metavar="NAME",
                      help="write nothing; exit 2 unless DATABASE_URL names the database NAME. "
                           "The reset scripts run this first with DB_NAME (D-46).")
    args = parser.parse_args(argv)
    try:
        cfg = Config.from_env() if env is None else Config.from_env(env)
    except ValueError as exc:  # a bad setting is a usage error, like a bad argument
        print(f"capacity.py: {exc}", file=sys.stderr)
        return 2
    try:
        database = conninfo_to_dict(cfg.database_url).get("dbname")
    except psycopg.ProgrammingError:  # a bad setting too; psycopg may quote the URL, password and all (D-137)
        print("capacity.py: DATABASE_URL is not a valid connection string. Nothing was changed.", file=sys.stderr)
        return 2
    if args.check_database is not None:
        if database == args.check_database:
            return 0
        named = f"the database {database}" if database else "no database"
        print(f"capacity.py: the reset rebuilds the database {args.check_database} (DB_NAME), but "
              f"DATABASE_URL names {named}; set both to the same database. Nothing was changed.",
              file=sys.stderr)
        return 2
    profile = args.profile or cfg.capacity_profile
    try:
        rows = s0_rows() if profile == "s0" else host_rows(cfg.gpu_mode)
        free = write(cfg.database_url, rows)
    except CapacityError as exc:
        print(f"capacity.py: {exc}. Nothing was changed.", file=sys.stderr)
        return 1
    except psycopg.OperationalError as exc:
        print(f"capacity.py: database {database}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    print(f"Capacity profile {profile} written to the database {database}:")
    for row in free:
        name = row.kind if row.gpu_index is None else f"gpu {row.gpu_index}"
        unit = "millicores" if row.kind == "cpu" else "MiB"
        print(f"  resource {row.resource_id} {name}: total {row.total}, reserved {row.reserved}, "
              f"free {row.free} {unit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
