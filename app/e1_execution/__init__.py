"""E1 Process Execution & Control (plan 9). Its port is app.e1_execution.service.E1Service (dispatch, stop, cancel),
which main.py builds and installs (C-1).

This file imports nothing, on purpose: `python -m app.e1_execution.worker` imports the package first, and the
worker's child process must not load the database layer (worker.py).
"""
