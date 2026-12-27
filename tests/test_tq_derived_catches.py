"""Compile-gated Kotlin replay contracts, exercised through catches and fresh XML."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches
if importlib.util.find_spec("ast_grep_py"):
    from tq_rules.ast_grep_lint import parse


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class DerivedCatchesTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.product = Path("app/src/main/kotlin/example/Product.kt")
        self.test_path = Path("app/src/test/kotlin/example/ValueTest.kt")
        self.original = b"package example\nfun product(): Int = 37\n"
        self.write(str(self.product), self.original.decode())
        self.write(str(self.test_path), """package example
import org.junit.Test
import org.junit.Assert.assertEquals
class ValueTest {
    @Test fun value() {
        // catches: incorrect product value
        assertEquals(37, product())
    }
}
""")
        self.observations = self.scratch / "observations.jsonl"
        script = self.write("gradlew", """
            import json
            from pathlib import Path
            import sys
            import time
            from xml.sax.saxutils import escape
            args = sys.argv[1:]
            product = Path('app/src/main/kotlin/example/Product.kt').read_bytes()
            broken = product != ORIGINAL
            mode = Path('mode').read_text().strip() if Path('mode').exists() else 'assertion'
            with OBSERVATIONS.open('a') as stream:
                stream.write(json.dumps({'args': args, 'broken': broken}) + '\\n')
            if '--tests' not in args:
                sys.exit(1 if broken and mode == 'reject' else 0)
            if mode == 'timeout' and broken:
                time.sleep(3)
            if mode == 'missing' and broken:
                sys.exit(0)
            selector = args[args.index('--tests') + 1]
            owner, method = selector.rsplit('.', 1)
            if mode == 'wrong-test' and broken:
                method = 'other'
            failure = ''
            failing = (broken and mode not in {'survive', 'skipped', 'wrong-test'}) or mode == 'baseline'
            if failing:
                kind = 'java.lang.IllegalStateException' if mode == 'runtime' else 'java.lang.AssertionError'
                site = 'Product.kt:2' if mode == 'away' else 'ValueTest.kt:7'
                detail = 'expected 37\\n\\tat ' + owner + '.' + method + '(' + site + ')'
                failure = '<failure type="' + kind + '">' + escape(detail) + '</failure>'
            if mode == 'skipped' and broken:
                failure = '<skipped/>'
            task = next(part for part in args if part.startswith(':') and not part.startswith('--'))
            parts = task.strip(':').split(':')
            report = Path(*parts[:-1], 'build', 'test-results', parts[-1], 'TEST-value.xml')
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text('<testsuite><testcase classname="' + owner + '" name="' + method + '">' + failure + '</testcase></testsuite>')
            sys.exit(1 if failing else 0)
        """)
        script.write_text("#!" + sys.executable + "\nfrom pathlib import Path\nORIGINAL = "
                          + repr(self.original) + "\nOBSERVATIONS = Path(" + repr(str(self.observations))
                          + ")\n" + script.read_text())
        script.chmod(0o755)
        self.commit("Add Kotlin replay fixture")

    def replay(self, mode="assertion"):
        self.write("mode", mode)
        self.commit("Select replay outcome")
        rows = catches.run(self.repo, False, None, parser=parse)
        self.assertEqual(len(rows), 1)
        self.assertEqual((self.repo / self.product).read_bytes(), self.original)
        return rows[0]

    def test_no_patch_note_catches_a_compiled_source_fault(self):
        # why: a written fault note can provide sensitivity evidence without a maintained patch.
        # catches: leaving all no-patch Kotlin notes unreplayable.
        # reaches: a compiled changed return makes the named written assertion fail.
        row = self.replay()
        self.assertEqual(row["status"], "red")
        self.assertEqual(row["strategy"], "derived-source-v1")
        self.assertEqual(row["note_relation"], "unverified")
        self.assertGreater(row["derived"]["assertion_kills"], 0)

    def test_survivors_are_reported_without_a_gate(self):
        # why: an unvalidated candidate budget cannot establish that a test is weak.
        # catches: turning a no-kill source sample into a new failing gate.
        # reaches: valid compiled faults all survive the exact named test.
        from tq_rules.cli import print_replays
        from contextlib import redirect_stdout
        import io
        row = self.replay("survive")
        self.assertEqual(row["status"], "green")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(print_replays([row], True), 0)

    def test_rejected_compilation_never_runs_the_mutant_test(self):
        # why: compiler rejection says nothing about a test's assertions.
        # catches: running or counting a rejected source fault as caught.
        # reaches: mutant compilation fails after a passing baseline.
        row = self.replay("reject")
        self.assertTrue(self.observations.exists(), "A clean baseline must run before any mutant")
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        self.assertFalse(any(call["broken"] and "--tests" in call["args"] for call in calls))
        self.assertEqual(row["status"], "inconclusive")
        self.assertGreater(row["derived"]["compile"]["rejected"], 0)
        self.assertEqual(row["derived"]["executed"], 0)

    def test_failed_baseline_prevents_mutation(self):
        # why: an already failing test cannot be credited for catching a new fault.
        # catches: applying mutants before verifying a clean named baseline.
        # reaches: the clean source fails the named test.
        row = self.replay("baseline")
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["derived"]["attempted"], 0)

    def test_no_candidate_is_visible_and_non_gating(self):
        # why: unresolved calls need an explicit result instead of fabricated mutants.
        # catches: inventing source faults for external functions or silently dropping notes.
        # reaches: no production declaration matches the asserted call.
        (self.repo / self.product).unlink()
        self.original = b""
        self.git("add", "-u")
        self.git("commit", "-qm", "Use external product")
        rows = catches.run(self.repo, False, None, parser=parse)
        self.assertEqual([row["status"] for row in rows], ["inconclusive"])
        self.assertEqual([(row["status"], row["derived"]["candidate_count"]) for row in rows],
                         [("inconclusive", 0)])

    def test_timeout_does_not_count_as_a_kill(self):
        # why: a timeout provides no attributable assertion evidence.
        # catches: classifying an interrupted Gradle command as a caught source fault.
        # reaches: a changed source makes the named runner exceed its timeout.
        from unittest.mock import patch
        import os
        with patch.dict(os.environ, {"TQ_GRADLE_TIMEOUT": "1"}):
            self.assertEqual(self.replay("timeout")["status"], "inconclusive")

    def test_skipped_named_test_is_inconclusive(self):
        # why: skipped results do not execute the assertion.
        # catches: treating successful Gradle exit as execution evidence.
        # reaches: a compiled fault produces a skipped named JUnit case.
        self.assertEqual(self.replay("skipped")["status"], "inconclusive")

    def test_absent_fresh_report_is_inconclusive(self):
        # why: the clean baseline report must not be reused for a mutant.
        # catches: crediting stale XML when a changed source emits no report.
        # reaches: compilation passes but the named replay writes no XML.
        self.assertEqual(self.replay("missing")["status"], "inconclusive")

    def test_different_named_test_is_inconclusive(self):
        # why: results must belong to precisely the selected method.
        # catches: accepting another method's result for a source replay.
        # reaches: the runner writes one case for an unselected method.
        self.assertEqual(self.replay("wrong-test")["status"], "inconclusive")

    def test_exception_away_from_the_written_assertion_is_inconclusive(self):
        # why: arbitrary production exceptions do not prove assertion sensitivity.
        # catches: treating any failing source mutation as an assertion kill.
        # reaches: the failure's first user frame points into production code.
        for mode in ("away", "runtime"):
            with self.subTest(mode=mode):
                self.assertEqual(self.replay(mode)["status"], "inconclusive")
