"""Reproducible performance benchmark harness for YANTRA's v1 candidates.

Submodules are kept import-light so child processes started with
``python -m yantra.devtools.benchmark.child`` do not pay for the harness or
workload imports before they begin their measured work.
"""
