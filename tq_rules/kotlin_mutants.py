"""Deterministic source candidates using the existing JVM syntax and inventory."""

OPERATOR_SET = "kotlin-source-v1"
DEFAULT_BUDGET = 4


def plan(directory, path, selector, *, budget=DEFAULT_BUDGET):
    return {"operator_set": OPERATOR_SET, "candidate_count": 0, "mutants": [],
            "targets": [], "gaps": []}
