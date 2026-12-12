import json
import os
import subprocess
import sys

from test_tq import ROOT, TqCase


class LedgerEvidenceTests(TqCase):
    def setUp(self):
        super().setUp()
        self.env = {key: value for key, value in os.environ.items()
                    if key not in {"TQ_LEDGER", "TQ_GLOBAL_LEDGER"}}
        self.env.update(HOME=str(self.scratch), XDG_CONFIG_HOME=str(self.scratch / "config"))
        self.ledger = self.scratch / "evidence.jsonl"
        cache = self.scratch / "verdicts.jsonl"
        cache.write_text("".join(json.dumps(dict(
            repo="evidence", path="test_cases.py", rule="const-truth",
            hash="body-" + str(index), offset=1, verdict=verdict,
            why="Literal assertion" if verdict == "real" else "Runner self-test",
        )) + "\n" for index, verdict in enumerate(("real", "false", "false", "intended"))))
        self.tq("log", "--ledger", self.ledger, "--global-ledger", "none",
                "import-verdicts", cache, env=self.env)
        self.imported = [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def test_valid_negative_and_unjudged_evidence_remain_distinct(self):
        # WHY: rejecting damaged evidence must preserve legitimate negative and absent judgments.
        # catches: counting false as real, dropping unjudged, or counting repeated lint twice
        real, false = self.imported[:2]
        self.assertEqual((real["verdict"], false["verdict"]), ("real", "false"))
        lint = dict(event="lint", id="lint-control", repo="evidence", row="unjudged-row",
                    rule="const-truth", rule_version=real["rule_version"],
                    path="test_cases.py", line=2, test="test_cases.py::test_literal",
                    hash="unjudged-body", offset=1, run="lint-run", level="error")
        with self.ledger.open("a") as stream:
            for entry in (lint, lint | {"id": "lint-again", "run": "second-run"}):
                stream.write(json.dumps(entry) + "\n")
        before = self.ledger.read_bytes()
        report = json.loads(self.tq("log", "--ledger", self.ledger, "--global-ledger", "none",
                                    "report", "--json", env=self.env))
        # One real / five observations; loose excludes intended and unjudged.
        self.assertEqual(report["precision"], {"const-truth": {real["rule_version"]: {
            "real": 1, "false": 2, "intended": 1, "unjudged": 1,
            "strict": 1 / 5, "loose": 1 / 3,
        }}})
        self.assertEqual(self.ledger.read_bytes(), before)

    def test_report_rejects_malformed_verdict_evidence_atomically(self):
        # WHY: damaged external ledgers must not earn precision credit or hide category counts.
        # catches: accepting verdict events without a known verdict and a nonblank reason
        real, false = self.imported[:2]
        variants = [
            ("missing-why", {key: value for key, value in real.items() if key != "why"}),
            ("blank-why", real | {"why": " \t "}),
            ("null-why", real | {"why": None}),
            ("missing-verdict", {key: value for key, value in real.items() if key != "verdict"}),
            ("null-verdict", real | {"verdict": None}),
            ("unknown-verdict", real | {"verdict": "unjudged-error"}),
        ]
        for field in ("row", "rule", "rule_version"):
            variants.extend([
                ("missing-" + field, {key: value for key, value in real.items() if key != field}),
                ("null-" + field, real | {field: None}),
                ("blank-" + field, real | {field: " 	 "}),
            ])
        for name, malformed in variants:
            with self.subTest(case=name):
                self.ledger.write_text(json.dumps(false) + "\n" + json.dumps(malformed) + "\n")
                before = self.ledger.read_bytes()
                for command in (("report", "--json"),
                                ("import-verdicts", str(self.scratch / "verdicts.jsonl"))):
                    result = subprocess.run(
                        [sys.executable, "-I", str(ROOT / "tq"), "log", "--ledger", str(self.ledger),
                         "--global-ledger", "none", *command],
                        cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=45,
                    )
                    self.assertEqual(self.ledger.read_bytes(), before)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    # The diagnostic identifies the supplied ledger's second record.
                    self.assertIn(f"{self.ledger}:2:", result.stderr)
                    self.assertEqual(result.stdout, "", "No partial successful output is allowed")
