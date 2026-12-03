"""Recompute the golden rows at a base checkout, keeping the cases and labels.

python3 -I tests/fixtures/tq/rust_golden/regenerate.py <checkout of 0cd97c3>
Needs ast-grep-py only if the base needs it; run it where ast-grep-py is installed. The rows-pinning tests in
test_tq_absence_selfcompare_r1 (S6, S7, S8) keep their rules if a regenerated file drops them.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
import rust_golden  # noqa: E402

golden = rust_golden.load_golden()
rows = rust_golden.all_rows(Path(sys.argv[1]).resolve(), golden["cases"], golden["engine"])
for case, body in golden["cases"].items():
    body["rows"] = rows[case]
rust_golden.GOLDEN.write_text(json.dumps(golden, indent=1) + "\n", encoding="utf-8")
print(len(rows), "cases,", sum(map(len, rows.values())), "rows")
