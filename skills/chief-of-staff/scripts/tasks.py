#!/usr/bin/env python3
"""Entry of the task ledger. The program is tasks_impl.py; this file runs it in its own namespace.

Python never caches the bytecode of a script it runs, so every command used to compile the whole program.
The loader below keeps tasks_impl's bytecode in __pycache__ as an import does. Running the code object here,
instead of importing tasks_impl, keeps every way of loading tasks.py as it was: this module is __main__, `tasks`
or whatever name a path loader chose, owns all the program's names (a test patches them on it) and is one
instance per load."""
import importlib.machinery
import os

exec(importlib.machinery.SourceFileLoader(
    "tasks_impl", os.path.join(os.path.dirname(os.path.realpath(__file__)), "tasks_impl.py")
).get_code("tasks_impl"), globals())
