"""Run `tq lint` over the frozen Rust golden inputs and compare rows (shared by the test and the regenerator).

Each case runs alone as `tests/case.rs` in an empty directory, through the CLI, so the same code reads the
golden at base 0cd97c3 (where `--engine legacy` was the regex reader) and at HEAD.
"""
import concurrent.futures
import json
import subprocess
import sys
import tempfile
from pathlib import Path

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "tq" / "rust_golden" / "legacy_0cd97c3.json"
ROOT_CHECKOUT = Path(__file__).resolve().parent.parent
PLACEMENT = "tests/case.rs"
LABELS = ("lost", "gained", "intentional")


def load_golden():
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def case_rows(checkout, source, engine):
    """Sorted [rule, line] rows (findings and suppressed) for one Rust source, or ["crash", detail]."""
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch, PLACEMENT)
        target.parent.mkdir(parents=True)
        target.write_text(source, encoding="utf-8")
        proc = subprocess.run([sys.executable, "-I", str(Path(checkout, "tq")), "lint", "--engine", engine,
                               "--json", PLACEMENT], cwd=scratch, capture_output=True, text=True, timeout=120)
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return [["crash", f"exit {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}"]]
    rows = data["findings"] + data.get("suppressed", []) if isinstance(data, dict) else data
    return sorted({(row["rule"], row["line"]) for row in rows})


def all_rows(checkout, cases, engine):
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        futures = {case: pool.submit(case_rows, checkout, body["source"], engine) for case, body in cases.items()}
        return {case: [list(row) for row in future.result()] for case, future in futures.items()}


def differences(golden_rows, head_rows):
    """(case, rule, line, direction) for every row only one side has; direction is lost or gained."""
    out = []
    for case, expected in golden_rows.items():
        before = {tuple(row) for row in expected}
        after = {tuple(row) for row in head_rows[case]}
        out += [(case, rule, line, "lost") for rule, line in sorted(before - after)]
        out += [(case, rule, line, "gained") for rule, line in sorted(after - before)]
    return out


def unexplained(diffs, labels):
    """Differences with no matching label, and labels that match no difference (stale)."""
    table = {(row["case"], row["rule"], row["line"]): row["label"] for row in labels}
    bad = []
    for case, rule, line, direction in diffs:
        label = table.get((case, rule, line))
        if label is None:
            bad.append(f"unlabelled {direction}: {case} {rule} line {line}")
            continue
        kind, _, reason = label.partition(": ")
        if kind not in LABELS or not reason.strip():
            bad.append(f"label {label!r} needs a lost, gained or intentional prefix followed by ': <reason>': "
                       f"{case} {rule} line {line}")
        elif kind != "intentional" and kind != direction:
            bad.append(f"label {kind} but row is {direction}: {case} {rule} line {line}")
    seen = {(case, rule, line) for case, rule, line, _ in diffs}
    bad += [f"stale label {label!r}: {key[0]} {key[1]} line {key[2]}" for key, label in table.items()
            if key not in seen]
    return bad
