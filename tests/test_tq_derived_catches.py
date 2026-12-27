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
                test_lines = Path('app/src/test/kotlin/example/ValueTest.kt').read_text().splitlines()
                number = next(i for i, line in enumerate(test_lines, 1) if line.strip().startswith('assertEquals('))
                site = 'Product.kt:2' if mode == 'away' else 'ValueTest.kt:' + str(number)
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

    def test_multiple_notes_share_one_replay_and_one_ledger_kill(self):
        # why: separate prose notes on one test describe one sensitivity measurement.
        # catches: compiling and counting the same generated mutant once per note.
        # reaches: two notes on one test share a single baseline and mutant result.
        from tq_rules import ledger
        source = (self.repo / self.test_path).read_text().replace(
            "// catches: incorrect product value",
            "// catches: incorrect product value\n        // catches: changed return")
        self.write(str(self.test_path), source)
        self.commit("Add another fault note")
        rows, events = ledger.kill(self.repo, "fixture", False,
                                   "./gradlew :app:testDebugUnitTest --tests {test}")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["status"], "red")
        self.assertEqual(rows[0]["derived"], rows[1]["derived"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["strategy"], "derived-source-v1")
        self.assertEqual(events[0]["red"], [str(self.test_path) + "::ValueTest::value"])
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        self.assertEqual(sum(not call["broken"] and "--tests" in call["args"] for call in calls), 1)

    def test_replay_errors_take_precedence_over_surviving_patch(self):
        # why: derived baseline errors must be visible without changing existing explicit replay exits.
        # catches: a new derived baseline error being hidden or changing legacy C error precedence.
        # reaches: mixed replay rows distinguish derived errors from the existing explicit status rules.
        from tq_rules.cli import print_replays
        from contextlib import redirect_stdout
        import io
        base = dict(path="test.kt", line=1, test="Test.value", description="fault", detail="")
        for rows, expected in (([dict(base, status="green"), dict(base, status="error")], 1),
                               ([dict(base, status="green"),
                                 dict(base, status="error", strategy="derived-source-v1")], 2),
                               ([dict(base, status="green")], 1),
                               ([dict(base, status="inconclusive")], 3),
                               ([dict(base, status="green", strategy="derived-source-v1")], 0),
                               ([dict(base, status="inconclusive", strategy="derived-source-v1")], 0)):
            with self.subTest(expected=expected):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(print_replays(rows, True), expected)

    def test_restore_source_after_raised_compile_or_test_runner(self):
        # why: replay copies are reused and a raised error must not contaminate the next baseline.
        # catches: restoring only successful candidates or only process timeouts.
        # reaches: a changed source is restored after a compiler or runner raises an exception.
        from unittest.mock import patch
        from tq_rules import gradle_adapter, kotlin_mutants
        from tq_rules.test_runner import Run, Runner
        manifest = kotlin_mutants.plan(self.repo, self.test_path, "example.ValueTest.value")
        self.assertTrue(manifest["mutants"])
        for at_compile in (True, False):
            calls = []
            def compile_source_set(*args, **kwargs):
                calls.append("compile")
                if at_compile and len(calls) > 1:
                    self.assertNotEqual((self.repo / self.product).read_bytes(), self.original)
                    raise RuntimeError("compiler failed")
                return "pass", ""
            results = [Run("junit", "pass", ""), RuntimeError("runner failed")]
            with self.subTest(at_compile=at_compile):
                with patch.object(gradle_adapter, "compile_source_set", side_effect=compile_source_set), \
                        patch.object(Runner, "run", side_effect=results):
                    status, _, evidence = catches.derived_replay(
                        self.repo, self.test_path, "example.ValueTest.value", manifest, {})
                self.assertEqual(status, "inconclusive")
                self.assertEqual(evidence["assertion_kills"], 0)
                self.assertEqual((self.repo / self.product).read_bytes(), self.original)

    def test_cli_budget_and_exact_test_selection(self):
        # why: users need a bounded experiment on selected methods without replaying the repository.
        # catches: accepting budget flags but applying them after unselected tests run.
        # reaches: an exact selector emits only its note and applies at most one candidate.
        self.tq("catches", "--candidate-budget", "0", code=(2,))
        rows = json.loads(self.tq("catches", "--candidate-budget", "1", "--test",
                                 "example.ValueTest.value", "--json"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "red")
        self.assertEqual(rows[0]["derived"]["attempted"], 1)
        self.assertEqual(json.loads(self.tq("catches", "--test", "example.ValueTest.absent", "--json")), [])

    def test_raised_compiler_error_keeps_compile_and_execution_counts_separate(self):
        # why: compilation and test-execution failures have different denominators.
        # catches: reporting a raised compiler error as a named-test execution failure.
        # reaches: a passing baseline is followed by a compiler exception before any mutant test.
        from unittest.mock import patch
        from tq_rules import gradle_adapter, kotlin_mutants
        from tq_rules.test_runner import Run, Runner
        manifest = kotlin_mutants.plan(self.repo, self.test_path, "example.ValueTest.value")
        self.assertTrue(manifest["mutants"])
        with patch.object(gradle_adapter, "compile_source_set",
                          side_effect=[("pass", ""), RuntimeError("compiler unavailable")]), \
                patch.object(Runner, "run", return_value=Run("junit", "pass", "")) as run_test:
            status, _, evidence = catches.derived_replay(
                self.repo, self.test_path, "example.ValueTest.value", manifest, {})
        self.assertEqual(status, "inconclusive")
        self.assertEqual(evidence["compile"], dict(passed=0, rejected=0, errors=1))
        self.assertEqual(evidence["execution_errors"], 0)
        self.assertEqual(run_test.call_count, 1)
        self.assertEqual((self.repo / self.product).read_bytes(), self.original)

    def test_ledger_default_and_other_languages_use_the_module_gradle_runner(self):
        # why: the default ledger command is Python even when Kotlin notes need Gradle.
        # catches: dropping derived ledger evidence when no explicit Gradle command was supplied.
        # reaches: Python runner templates coexist with Kotlin source notes in one replay inventory.
        from tq_rules import ledger
        for command in (ledger.DEFAULT_COMMAND, "python3 -m pytest {test}"):
            with self.subTest(command=command):
                rows, events = ledger.kill(self.repo, "fixture", False, command)
                self.assertEqual([row["status"] for row in rows], ["red"])
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["strategy"], "derived-source-v1")
                self.assertEqual(events[0]["red"], [str(self.test_path) + "::ValueTest::value"])
