"""B-011 execution receipts distinguish wrong answers, success and missing evidence."""
import shlex
import subprocess
import sys
from pathlib import Path
from test_tq import ROOT, TqCase

sys.path.insert(0, str(ROOT))
from tq_rules.test_runner import Runner


class ProofReceiptTests(TqCase):
    def test_wrong_answer_is_assertion_and_skip_is_error(self):
        # why: B-011 requires actual wrong answers to fail rather than disappear into a skip class.
        # catches: a runner accepts a nonzero wrong answer or treats skipped execution as passing evidence
        fixture = ROOT / "tests/fixtures/proof_receipt/wrong_answer.py"
        path = self.copy(fixture)
        selector = "wrong_answer.AnswerTest.test_width"
        command = f"{shlex.quote(sys.executable)} -m unittest {{test}}"
        runner = Runner(command)
        process = subprocess.run([sys.executable, "-m", "unittest", selector], cwd=self.repo,
                                 capture_output=True, text=True, timeout=15)
        self.assertEqual(process.returncode, 1, process.stderr)
        wrong = runner.run(self.repo, path, selector).row(selector)
        self.assertEqual((wrong["classifier"], wrong["outcome"]), ("unittest", "assertion"))
        self.assertIn("4 != 5", wrong["detail"])
        self.assertNotIn("skipped", wrong["detail"])
        source = path.read_text()
        path.write_text(source.replace("return right - left - 1", "return right - left"))
        correct = runner.run(self.repo, path, selector).row(selector)
        self.assertEqual((correct["classifier"], correct["outcome"], correct["detail"]),
                         ("unittest", "pass", ""))
        path.write_text(source.replace("self.assertEqual(span_width(4, 9), 5)",
                                       'self.skipTest("unsupported execution")'))
        skipped = runner.run(self.repo, path, selector).row(selector)
        self.assertEqual((skipped["classifier"], skipped["outcome"]), ("unittest", "error"))
        self.assertIn("skipped=1", skipped["detail"])
