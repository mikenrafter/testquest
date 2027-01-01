"""Compile-gated Kotlin replay contracts, exercised through catches and fresh XML."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches
if importlib.util.find_spec("ast_grep_py"):
    from tq_rules.ast_grep_lint import parse


@unittest.skipUnless(os.environ.get("TQ_JQWIK_GRADLE"), "set TQ_JQWIK_GRADLE=1 with Gradle and a JDK on PATH")
class JqwikGradleTests(TqCase):
    def test_gradle_runs_only_the_selected_property(self):
        # why: a jqwik property has parameters but its Gradle selector is still Class.method.
        # catches: running the failing sibling or losing the property assertion in the XML report
        self.git("init", "-q")
        self.write("settings.gradle", "rootProject.name = 'numbers'")
        self.write("build.gradle", """
            plugins { id 'java' }
            repositories { mavenCentral() }
            dependencies {
                testImplementation platform('org.junit:junit-bom:5.11.4')
                testImplementation 'org.junit.jupiter:junit-jupiter-api'
                testImplementation 'net.jqwik:jqwik:1.9.2'
                testRuntimeOnly 'org.junit.platform:junit-platform-launcher'
            }
            test { useJUnitPlatform() }
        """)
        self.write("src/main/java/example/Number.java", """
            package example;
            class Number {
                static int identity(int n) { return n; }
            }
        """)
        self.write("fault.patch", """
            --- a/src/main/java/example/Number.java
            +++ b/src/main/java/example/Number.java
            @@ -1,4 +1,4 @@
             package example;
             class Number {
            -    static int identity(int n) { return n; }
            +    static int identity(int n) { return n + 1; }
             }
        """)
        self.write("src/test/java/example/NumberTest.java", """
            package example;
            import net.jqwik.api.*;
            import static org.junit.jupiter.api.Assertions.assertEquals;
            class NumberTest {
                @Example void sibling() { throw new AssertionError(); }
                // catches: off by one [patch: fault.patch]
                @Property(tries = 5) void identity(@ForAll int n) {
                    assertEquals(n, Number.identity(n));
                }
            }
        """)
        self.commit("Add jqwik property and fault")
        selector = "example.NumberTest.identity"
        rows = catches.run(self.repo, False, "gradle :test --max-workers=1 --tests {test}",
                           parser=parse, selectors=[selector])
        self.assertEqual([(row["test"], row["status"]) for row in rows], [(selector, "red")], rows)


@unittest.skipUnless(os.environ.get("TQ_KOTLIN_GRADLE"), "set TQ_KOTLIN_GRADLE=1 with Gradle and a JDK on PATH")
class StatefulGradleTests(TqCase):
    def test_inline_lambda_crash_at_the_edited_comparison(self):
        self.git("init", "-q")
        self.write("settings.gradle", "rootProject.name = 'lambda'")
        self.write("build.gradle", """
            plugins { id 'org.jetbrains.kotlin.jvm' version '2.0.21' }
            repositories { mavenCentral() }
            dependencies { testImplementation 'junit:junit:4.13.2' }
        """)
        self.write("src/main/kotlin/example/Product.kt", """
            package example
            fun product(n: Int) {
                listOf(n).forEach { check(it >= 1) }
            }
        """)
        self.write("src/test/kotlin/example/ValueTest.kt", """
            package example
            import org.junit.Test
            class ValueTest {
                @Test fun boundary() {
                    // catches: rejecting the boundary
                    product(1)
                }
            }
        """)
        self.commit("Inline a precondition in a Kotlin lambda")
        row, = catches.run(self.repo, False, "gradle --console=plain --max-workers=2 :test --tests {test}",
                           parser=parse)
        self.assertEqual(row["status"], "caught-crash", row)
        crash, = [m for m in row["derived"]["mutants"] if m["outcome"] == "caught-crash"]
        self.assertEqual(crash["operator"], "comparison-boundary")
        self.assertIn("example.ProductKt.product(Product.kt:3)", crash["detail"])

    def test_static_state_from_a_sibling_cannot_earn_a_kill(self):
        # The clean suite passes in name order. B alone always fails at its own assertion.
        self.git("init", "-q")
        self.write("settings.gradle", "rootProject.name = 'stateful'")
        self.write("build.gradle", """
            plugins { id 'org.jetbrains.kotlin.jvm' version '2.0.21' }
            repositories { mavenCentral() }
            dependencies { testImplementation 'junit:junit:4.13.2' }
        """)
        self.write("src/main/kotlin/example/Product.kt", "package example\nfun product(): Int = 37\n")
        self.write("src/test/kotlin/example/StateTest.kt", """
            package example
            import org.junit.Test
            import org.junit.Assert.assertEquals
            import org.junit.FixMethodOrder
            import org.junit.runners.MethodSorters

            @FixMethodOrder(MethodSorters.NAME_ASCENDING)
            class StateTest {
                companion object { var ready = false }

                @Test fun a() {
                    // catches: product value
                    ready = true
                    assertEquals(37, product())
                }
                @Test fun b() {
                    // catches: observed product
                    assertEquals(37, if (ready) product() else -1)
                }
            }
        """)
        self.commit("B requires A's static state")
        rows = catches.run(self.repo, False, "gradle --console=plain --max-workers=2 :test --tests {test}",
                           parser=parse)
        self.assertEqual([r["status"] for r in rows], ["red", "error"], rows)
        self.assertEqual(rows[1]["derived"]["baseline"]["outcome"], "failure")
        self.assertEqual(rows[1]["derived"]["assertion_kills"], 0)


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class DerivedCatchesTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.product = Path("app/src/main/kotlin/example/Product.kt")
        self.test_path = Path("app/src/test/kotlin/example/ValueTest.kt")
        self.original = b"package example\nfun product(): Int = 37\n"
        self.write(str(self.product), self.original.decode())
        self.write("product-original.txt", self.original.decode())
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
            observations = [json.loads(line) for line in OBSERVATIONS.read_text().splitlines()] if OBSERVATIONS.exists() else []
            compiled_changes = sum(row['broken'] for row in observations)
            with OBSERVATIONS.open('a') as stream:
                stream.write(json.dumps({'args': args, 'broken': broken, 'directory': str(Path.cwd())}) + '\\n')
            if broken and mode in {'reject', 'unrelated'}:
                task = ':app:compileKotlin' if mode == 'reject' else ':app:processResources'
                print("Execution failed for task '" + task + "'.", file=sys.stderr)
                sys.exit('e: file:///fixture/Product.kt:2:1 Type mismatch')
            if broken and mode == 'compile-flaky' and compiled_changes:
                print('Gradle daemon disappeared', file=sys.stderr)
                sys.exit(137)
            if '--tests' not in args:
                if mode == 'missing-task':
                    sys.exit("Task 'compileDebugUnitTestSources' not found in project ':app'.")
                if mode == 'build-script':
                    sys.exit('e: file:///fixture/build.gradle.kts:6:1 Unresolved reference nonsense')
                if mode == 'baseline-reject':
                    sys.exit('e: file:///fixture/Product.kt:2:1 Type mismatch')
                sys.exit(0)
            if mode == 'old-gradle' and '--rerun' in args:
                sys.exit("Unknown command-line option '--rerun'.")
            if mode == 'timeout' and broken:
                time.sleep(3)
            if mode == 'missing' and broken:
                sys.exit(0)
            selector = args[args.index('--tests') + 1]
            owner, method = selector.rsplit('.', 1)
            if mode == 'wrong-test' and broken:
                method = 'other'
            failure = ''
            failing = (broken and mode not in {'survive', 'skipped', 'wrong-test', 'compile-flaky'}) or mode in {'baseline', 'baseline-runtime'}
            if mode in {'stateful', 'stateful-mixed', 'stateful-crash'}:
                # The first method initializes state required by the second in this JVM.
                failing = method == 'second' and args.count('--tests') == 1
                if mode == 'stateful-mixed' and b'if' not in product:
                    failing = False
            if failing:
                kind = 'java.lang.IllegalStateException' if mode in {'runtime', 'baseline-runtime'} else 'java.lang.AssertionError'
                test_lines = Path('app/src/test/kotlin/example/ValueTest.kt').read_text().splitlines()
                start = next(i for i, line in enumerate(test_lines) if 'fun ' + method + '(' in line)
                number = next(i for i, line in enumerate(test_lines, 1) if i > start and line.strip().startswith('assertEquals('))
                site = 'Product.kt:2' if mode == 'away' else 'ValueTest.kt:' + str(number)
                detail = 'expected 37\\n\\tat ' + owner + '.' + method + '(' + site + ')'
                if mode in {'crash', 'stateful-crash', 'other-package', 'off-by-one', 'setup',
                            'timed-out', 'dump', 'ordinary-timeout', 'split', 'wrong-owner', 'setup-product'}:
                    kind = 'java.lang.IllegalStateException'
                    site = 'example.ProductKt.product(Product.kt:2)'
                    if mode == 'other-package':
                        site = 'other.ProductKt.product(Product.kt:2)'
                    if mode == 'off-by-one':
                        site = 'example.ProductKt.product(Product.kt:3)'
                    if mode == 'wrong-owner':
                        site = 'example.Helper.product(Product.kt:2)'
                    if mode == 'split':
                        detail = 'Suppressed: another failure' + chr(10) + detail
                    if mode in {'setup', 'setup-product'}:
                        if mode == 'setup':
                            site = 'example.Helper.start(Helper.kt:2)'
                        detail = 'at example.ValueTest.setup(ValueTest.kt:4)'
                    if mode in {'timed-out', 'dump', 'ordinary-timeout'}:
                        kind = 'java.util.concurrent.TimeoutException'
                        if mode == 'dump':
                            detail = '"Test worker" #1 RUNNABLE\\n\\tat ' + site + '\\n' + detail
                        elif mode == 'ordinary-timeout':
                            detail = 'at ' + site + '\\n' + detail
                    else:
                        detail = 'at app//example.Helper.fail(Helper.kt:9)\\n\\tat app//' + site + '\\n' + detail
                if mode == 'loader-prefix':
                    detail = 'at app//org.junit.Assert.fail(Assert.java:88)' + chr(10) + detail.replace('at ', 'at app//')
                failure = '<failure type="' + kind + '">' + escape(detail) + '</failure>'
            if mode == 'skipped' and broken:
                failure = '<skipped/>'
            task = next(part for part in reversed(args) if part.startswith(':') and not part.startswith('--'))
            parts = task.strip(':').split(':')
            report = Path(*parts[:-1], 'build', 'test-results', parts[-1], 'TEST-value.xml')
            report.parent.mkdir(parents=True, exist_ok=True)
            case_name = 'display name' if mode == 'display-name' else method
            case = '<testcase classname="' + owner + '" name="' + case_name + '">' + failure + '</testcase>'
            if args.count('--tests') > 1 and not broken:
                assert args.count('--tests') == 2
                second = args[args.index('--tests', args.index('--tests') + 1) + 1]
                second_owner, second_method = second.rsplit('.', 1)
                sibling = '<testcase classname="' + second_owner + '" name="' + second_method + '()"/>'
                if mode == 'batch-missing':
                    sibling = ''
                if mode == 'batch-duplicate':
                    sibling = case
                if mode == 'batch-extra':
                    sibling += case
                if mode == 'batch-skipped':
                    sibling = sibling.replace('/>', '><skipped/></testcase>')
                case = sibling + case
            report.write_text('<testsuite>' + case * (2 if mode in {'parameterized', 'repeated'} else 1) + '</testsuite>')
            sys.exit(1 if failing else 0)
        """)
        script.write_text("#!" + sys.executable + "\nfrom pathlib import Path\n"
                          + "ORIGINAL = Path('product-original.txt').read_bytes()\n"
                          + "OBSERVATIONS = Path(" + repr(str(self.observations))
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

    def shared_edit(self, mode):
        source = (self.repo / self.test_path).read_text().replace("\n}\n", """
    @Test fun second() {
        // catches: also observes the same return
        assertEquals(37, product())
    }
}
""")
        self.write(str(self.test_path), source)
        self.write("mode", mode)
        self.commit("Two selectors reach one source edit")

    def test_crash_requires_the_exact_production_site_and_named_test(self):
        for mode in ("other-package", "off-by-one", "setup", "setup-product", "wrong-owner", "split", "runtime"):
            with self.subTest(mode=mode):
                row = self.replay(mode)
                self.assertEqual(row["status"], "inconclusive")
                self.assertIn("no frame on the changed line", row["detail"])
        row = self.replay("crash")
        self.assertEqual(row["status"], "caught-crash")
        evidence = row["derived"]
        self.assertEqual((evidence["crash_kills"], evidence["assertion_kills"]), (1, 0))
        self.assertEqual((evidence["executed"], evidence["execution_errors"]), (1, 0))
        self.assertTrue(evidence["baseline"]["isolated"])
        self.assertEqual(evidence["mutants"][0]["outcome"], "caught-crash")

    def test_same_package_and_filename_in_another_module_is_ambiguous(self):
        self.write("second/src/main/kotlin/example/Product.kt", self.original.decode())
        self.assertEqual(self.replay("crash")["status"], "inconclusive")

    def test_only_a_timeout_dump_can_earn_a_crash_kill(self):
        for mode in ("timed-out", "ordinary-timeout"):
            with self.subTest(mode=mode):
                row = self.replay(mode)
                self.assertEqual(row["status"], "inconclusive")
                self.assertIn("timeout, no frame on the changed line", row["detail"])
        self.assertEqual(self.replay("dump")["status"], "caught-crash")

    def test_mixed_catches_keep_separate_counts(self):
        evidence = catches.source_evidence({"operator_set": "test"}, "C.f", None, None)
        evidence["baseline"] = dict(outcome="pass", isolated=True)
        mutants = [dict(compiled=True, outcome=outcome) for outcome in ("pass", "caught-crash", "assertion")]
        status, _, result = catches.summarize(evidence, mutants)
        self.assertEqual(status, "red")
        self.assertEqual((result["survivors"], result["crash_kills"], result["assertion_kills"]), (1, 1, 1))

    def test_batched_control_cannot_credit_a_crash_that_fails_alone(self):
        self.shared_edit("stateful-crash")
        events = []
        _, second = catches.run(self.repo, False, None, parser=parse, emit=events.append)
        self.assertEqual(second["status"], "error")
        self.assertEqual(second["derived"]["baseline"]["outcome"], "failure")
        self.assertEqual(second["derived"]["crash_kills"], 0)
        self.assertEqual([e["mutant"]["outcome"] for e in events if e["event"] == "fault"],
                         ["pass", "error"])

    def test_shared_edit_reuses_clean_compile_and_rejection_only_within_run(self):
        self.shared_edit("reject")
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                self.observations.unlink(missing_ok=True)
                rows = catches.run(self.repo, False, None, parser=parse, jobs=jobs)
                calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
                self.assertEqual([call["broken"] for call in calls if "--tests" not in call["args"]],
                                 [False])
                controls = [call["args"][i + 1] for call in calls if not call["broken"]
                            for i, arg in enumerate(call["args"]) if arg == "--tests"]
                self.assertCountEqual(controls, ["example.ValueTest.value", "example.ValueTest.second"])
                self.assertEqual(len(calls), 3)
                # Restoring source bytes does not restore the worker's compiled classes.
                controls = {call["directory"] for call in calls if not call["broken"]}
                self.assertEqual(len(controls), 1)
                self.assertTrue(controls.isdisjoint(call["directory"] for call in calls if call["broken"]))
                mutants = [row["derived"]["mutants"][0] for row in rows]
                self.assertEqual(sum(m.get("reused_compile", False) for m in mutants), 1)
                for row, mutant in zip(rows, mutants):
                    self.assertEqual(mutant["selector"], row["test"])
                    self.assertEqual(mutant["outcome"], "compile-rejected")
                    self.assertEqual(row["derived"]["compile"]["rejected"], 1)

    def test_combined_call_runs_the_compile_gate_and_one_named_test_per_edit(self):
        row = self.replay("assertion")
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        edits = [c["args"] for c in calls if c["broken"]]
        self.assertEqual(len(edits), 1)
        self.assertLess(edits[0].index(":app:compileDebugUnitTestSources"), edits[0].index(":app:testDebugUnitTest"))
        self.assertEqual(edits[0].count("--tests"), 1)
        self.assertIn("--rerun", edits[0])
        self.assertIn("--no-build-cache", edits[0])
        self.assertEqual(row["status"], "red")
        self.assertEqual(row["derived"]["mutants"][0]["report"],
                         dict(selector=row["test"], exactly_one=True, fresh_xml=True))

    def test_diagnostic_without_failed_compiler_is_not_a_cached_rejection(self):
        self.shared_edit("unrelated")
        rows = catches.run(self.repo, False, None, parser=parse)
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        self.assertEqual(sum(c["broken"] for c in calls), 2)
        self.assertEqual([r["derived"]["compile"]["errors"] for r in rows], [1, 1])
        self.assertTrue(all(r["status"] == "inconclusive" for r in rows))

    def test_shared_edit_still_executes_both_mutant_tests(self):
        self.shared_edit("survive")
        rows = catches.run(self.repo, False, None, parser=parse)
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        self.assertEqual(sum(not c["broken"] and "--tests" not in c["args"] for c in calls), 1)
        for broken in (False, True):
            selectors = [c["args"][i + 1] for c in calls if c["broken"] == broken
                         for i, arg in enumerate(c["args"]) if arg == "--tests"]
            self.assertCountEqual(selectors, ["example.ValueTest.value", "example.ValueTest.second"])
        self.assertEqual([r["status"] for r in rows], ["green", "green"])

    def test_controls_batch_exact_cases_but_faults_stay_separate(self):
        self.shared_edit("survive")
        rows = catches.run(self.repo, False, "./gradlew :app:test --tests {test}", parser=parse)
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        self.assertEqual([(c["broken"], c["args"].count("--tests")) for c in calls],
                         [(False, 0), (False, 2), (True, 1), (True, 1)])
        for row in rows:
            self.assertEqual(row["derived"]["baseline"]["test"], row["test"])
            self.assertEqual(row["derived"]["baseline"]["outcome"], "pass")
            self.assertEqual(row["status"], "green")

    def test_batched_control_cannot_credit_an_assertion_that_fails_alone(self):
        self.shared_edit("stateful")
        events = []
        rows = catches.run(self.repo, False, None, parser=parse, emit=events.append)
        first, second = rows
        self.assertEqual(first["status"], "green")
        self.assertEqual(second["status"], "error")
        self.assertIn("isolated", second["detail"].lower())
        evidence = second["derived"]
        self.assertEqual(evidence["baseline"]["outcome"], "failure")
        self.assertEqual(evidence["assertion_kills"], 0)
        self.assertEqual(evidence["mutants"][0]["outcome"], "error")
        faults = [e["mutant"] for e in events if e["event"] == "fault"]
        self.assertEqual([m["outcome"] for m in faults], ["pass", "error"])
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        self.assertEqual([(c["broken"], c["args"].count("--tests")) for c in calls],
                         [(False, 0), (False, 2), (True, 1), (True, 1), (False, 1)])
        self.assertIn(second["test"], calls[-1]["args"])

    def test_rejected_isolated_baseline_excludes_earlier_survivors_from_ledger(self):
        from tq_rules import ledger
        self.shared_edit("stateful-mixed")
        original = "package example\nfun product(): Int = if (true) 37 else 1\n"
        self.write(str(self.product), original)
        self.write("product-original.txt", original)
        self.commit("One edit masks the baseline failure")
        rows, events = ledger.kill(self.repo, "fixture", False, "./gradlew :app:test --tests {test}")
        self.assertTrue(events)
        self.assertTrue(any(m["outcome"] == "pass" for m in rows[1]["derived"]["mutants"]))
        for event in events:
            self.assertNotIn(rows[1]["test"], event["green"] + event["red"])

    def test_parallel_kills_verify_each_batched_selector_once(self):
        self.shared_edit("assertion")
        original = "package example\nfun product(): Int = if (true) 37 else 1\n"
        self.write(str(self.product), original)
        self.write("product-original.txt", original)
        self.commit("Two faults on each selector")
        rows = catches.run(self.repo, False, None, parser=parse, jobs=4, candidate_budget=2)
        self.assertEqual([r["derived"]["assertion_kills"] for r in rows], [2, 2])
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        isolated = [c["args"] for c in calls if not c["broken"] and c["args"].count("--tests") == 1]
        self.assertCountEqual([args[args.index("--tests") + 1] for args in isolated],
                              [r["test"] for r in rows])

    def test_incomplete_or_failing_batch_rechecks_each_control_individually(self):
        self.shared_edit("batch-missing")
        for mode in ("batch-missing", "batch-duplicate", "batch-extra", "batch-skipped", "baseline"):
            with self.subTest(mode=mode):
                self.observations.unlink(missing_ok=True)
                self.write("mode", mode)
                rows = catches.run(self.repo, True, None, parser=parse)
                calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
                self.assertEqual([c["args"].count("--tests") for c in calls if not c["broken"]],
                                 [0, 2, 1, 1])
                if mode == "baseline":
                    self.assertFalse(any(c["broken"] for c in calls))
                    self.assertEqual([r["status"] for r in rows], ["error", "error"])
                else:
                    self.assertTrue(all(r["derived"]["baseline"]["outcome"] == "pass" for r in rows))

    def test_shared_edit_with_selector_specific_compile_input_is_not_reused(self):
        self.shared_edit("reject")
        rows = catches.run(self.repo, False, "./gradlew :app:test -Pcase={test} --tests {test}", parser=parse)
        calls = [json.loads(line) for line in self.observations.read_text().splitlines()]
        self.assertEqual(sum("--tests" not in c["args"] for c in calls), 2)
        self.assertEqual(sum(c["broken"] for c in calls), 2)
        self.assertTrue(all(c["args"].count("--tests") <= 1 for c in calls))
        self.assertEqual([r["derived"]["compile"]["rejected"] for r in rows], [1, 1])

    def test_source_mismatch_and_survivor_are_inconclusive(self):
        from tq_rules import kotlin_mutants
        selector = "example.ValueTest.value"
        self.write("mode", "survive")
        manifest = kotlin_mutants.plan(self.repo, self.test_path, selector)
        candidate = manifest["mutants"][0]
        manifest["mutants"].append(dict(candidate, id="mismatch", source_hash="wrong"))
        status, _, evidence = catches.derived_replay(
            self.repo, self.test_path, selector, manifest, os.environ.copy())
        self.assertEqual(status, "inconclusive")
        self.assertEqual(evidence["survivors"], 1)
        self.assertEqual(evidence["execution_errors"], 1)
        self.assertEqual(evidence["mutants"][1]["outcome"], "error")

    def test_parallel_faults_use_separate_copies_and_keep_manifest_order(self):
        from threading import Barrier
        from unittest.mock import patch
        from tq_rules import gradle_adapter
        from tq_rules.test_runner import Run, Runner

        self.write(str(self.product), "package example\nfun product(): Int = if (true) 37 else 1\n")
        self.commit("Several faults on one test")
        rendezvous = Barrier(2, timeout=5)
        copies = set()
        original = (self.repo / self.product).read_bytes()

        def run_test(directory, *args, **kwargs):
            product = directory / self.product
            data = product.read_bytes()
            if data != original:
                copies.add(directory)
                rendezvous.wait()
                self.assertEqual(product.read_bytes(), data)
            return Run("junit", "pass", "")

        with patch.object(Runner, "run", return_value=Run("junit", "pass", "")) as run_mock, \
                patch.object(gradle_adapter, "compile_source_set", return_value=("pass", "")):
            serial = catches.run(self.repo, False, None, parser=parse, candidate_budget=2)
            run_mock.side_effect = run_test
            parallel = catches.run(self.repo, False, None, parser=parse, candidate_budget=2, jobs=2)
        self.assertEqual(len(copies), 2)
        self.assertEqual(parallel, serial)
        self.assertEqual(parallel[0]["derived"]["survivors"], 2)
        self.assertIn("--jobs", self.tq("catches", "--help"))
        self.tq("catches", "--jobs", "0", code=(2,))

    def test_jsonl_streams_each_candidate_before_its_note(self):
        output = self.tq("catches", "--jsonl", "--path", "app")
        fault, note = map(json.loads, output.splitlines())
        self.assertEqual((fault["event"], note["event"]), ("fault", "note"))
        self.assertEqual(fault["mutant"], note["row"]["derived"]["mutants"][0])
        self.assertEqual(fault["mutant"]["outcome"], "assertion")
        self.assertEqual(note["row"]["status"], "red")

    def test_jqwik_property_replays_its_own_fault(self):
        # why: a provider next to the property must not receive its note or selector.
        # catches: dropping jqwik notes or running the whole test class
        self.write(str(self.test_path), """
            package example
            import net.jqwik.api.Property
            import net.jqwik.api.Provide
            import net.jqwik.api.ForAll
            import org.junit.Assert.assertEquals
            class ValueTest {
                @Provide fun numbers() = arbitrary()
                // catches: incorrect product value
                @Property fun value(@ForAll("numbers") n: Int) {
                    assertEquals(37, product())
                }
            }
        """)
        row = self.replay()
        self.assertEqual((row["test"], row["status"]), ("example.ValueTest.value", "red"))
        self.assertGreater(row["derived"]["assertion_kills"], 0)

    def test_no_patch_note_catches_a_compiled_source_fault(self):
        # why: a written fault note can provide sensitivity evidence without a maintained patch.
        # catches: leaving all no-patch Kotlin notes unreplayable.
        # reaches: a compiled changed return makes the named written assertion fail.
        row = self.replay()
        self.assertEqual(row["status"], "red")
        self.assertEqual(row["strategy"], "derived-source-v1")
        self.assertEqual(row["note_relation"], "unverified")
        self.assertGreater(row["derived"]["assertion_kills"], 0)

    def test_class_loader_frames_preserve_derived_assertion_kills(self):
        # why: Gradle versions may prefix both framework and test frames with a class loader.
        # catches: losing valid named assertion kills when JUnit emits app// frame owners.
        # reaches: fresh XML includes a prefixed JUnit frame followed by the written assertion.
        row = self.replay("loader-prefix")
        self.assertEqual(row["status"], "red")
        self.assertGreater(row["derived"]["assertion_kills"], 0)
        self.assertTrue(all(mutant["report"]["fresh_xml"] for mutant in row["derived"]["mutants"] if mutant["compiled"]))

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
        self.assertEqual(sum(call["broken"] for call in calls), 1)
        self.assertFalse(row["derived"]["mutants"][0]["compiled"])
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
            row = self.replay("timeout")
        self.assertIn("timeout, no frame on the changed line", row["detail"])
        self.assertEqual(row["status"], "inconclusive")
        self.assertTrue(all(not mutant["report"]["fresh_xml"] for mutant in row["derived"]["mutants"]))

    def test_skipped_named_test_is_inconclusive(self):
        # why: skipped results do not execute the assertion.
        # catches: treating successful Gradle exit as execution evidence.
        # reaches: a compiled fault produces a skipped named JUnit case.
        row = self.replay("skipped")
        self.assertEqual(row["status"], "inconclusive")
        self.assertTrue(all(mutant["report"]["fresh_xml"] for mutant in row["derived"]["mutants"]))

    def test_absent_fresh_report_is_inconclusive(self):
        # why: the clean baseline report must not be reused for a mutant.
        # catches: crediting stale XML or claiming fresh XML when a changed source emits none.
        # reaches: compilation passes but the named replay writes no XML.
        row = self.replay("missing")
        self.assertEqual(row["status"], "inconclusive")
        self.assertTrue(row["derived"]["mutants"])
        self.assertTrue(all(not mutant["report"]["fresh_xml"] for mutant in row["derived"]["mutants"]))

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
                        self.repo, self.test_path, "example.ValueTest.value", manifest, {}, compile_task=":app:customCompile")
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
        missing = json.loads(self.tq("catches", "--test", "example.ValueTest.absent", "--json", code=(3,)))
        self.assertEqual([(row["test"], row["status"]) for row in missing],
                         [("example.ValueTest.absent", "inconclusive")])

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
                self.repo, self.test_path, "example.ValueTest.value", manifest, {}, compile_task=":app:customCompile")
        self.assertEqual(status, "inconclusive")
        self.assertEqual(evidence["compile"], dict(passed=0, rejected=0, errors=1))
        self.assertEqual(evidence["execution_errors"], 0)
        self.assertEqual(run_test.call_count, 1)
        self.assertEqual((self.repo / self.product).read_bytes(), self.original)

    def test_non_gradle_ledger_commands_remain_unresolved(self):
        # why: explicit runner templates cannot silently select a different build system.
        # catches: replacing a supplied Python command with the default Gradle runner.
        # reaches: non-Gradle ledger commands leave Kotlin sensitivity unresolved without executing Gradle.
        from tq_rules import ledger
        for command in (ledger.DEFAULT_COMMAND, "python3 -m pytest {test}"):
            with self.subTest(command=command):
                rows, events = ledger.kill(self.repo, "fixture", False, command)
                self.assertEqual([row["status"] for row in rows], ["inconclusive"])
                self.assertEqual(events, [])
        self.assertFalse(self.observations.exists())

    def cli_replay(self, mode="assertion", *, command=None, code=(0,), worktree=False):
        self.write("mode", mode)
        if self.git("status", "--porcelain").strip():
            self.commit("Select named replay evidence")
        arguments = ["catches", "--json"]
        if command is not None:
            arguments.extend(("--cmd", command))
        if worktree:
            arguments.append("--worktree")
        return json.loads(self.tq(*arguments, code=code))

    def test_unattributable_healthy_baselines_do_not_gate_cli(self):
        # why: unsupported JUnit names and task options are not failing clean tests.
        # catches: making healthy parameterized, repeated, displayed or older Gradle tests exit two.
        # reaches: each clean run lacks one attributable named result and remains informational.
        original = (self.repo / self.test_path).read_text()
        sources = {
            "parameterized": original.replace("org.junit.Test", "org.junit.jupiter.params.ParameterizedTest")
                                      .replace("@Test", "@ParameterizedTest"),
            "repeated": original.replace("org.junit.Test", "org.junit.jupiter.api.RepeatedTest")
                                 .replace("@Test", "@RepeatedTest(2)"),
            "display-name": original.replace("@Test", '@org.junit.jupiter.api.DisplayName("display name") @Test'),
            "old-gradle": original,
        }
        for mode, source in sources.items():
            with self.subTest(mode=mode):
                self.write(str(self.test_path), source)
                rows = self.cli_replay(mode)
                self.assertEqual([row["status"] for row in rows], ["inconclusive"])
                self.assertEqual(rows[0]["derived"]["attempted"], 0)

    def test_missing_gradle_wrapper_does_not_gate_cli(self):
        # why: adding a note cannot require a previously absent build tool.
        # catches: converting an unbuildable replay adapter into a failing test verdict.
        # reaches: the repository has Kotlin notes but no Gradle wrapper or project.
        (self.repo / "gradlew").unlink()
        rows = self.cli_replay()
        self.assertEqual([row["status"] for row in rows], ["inconclusive"])
        self.assertEqual(rows[0]["derived"]["attempted"], 0)

    def test_plain_jvm_missing_android_task_does_not_gate_cli(self):
        # why: a plain Kotlin JVM project has no Android debug compilation task.
        # catches: reporting a missing inferred task as rejected clean Kotlin source.
        # reaches: Gradle reports that the default Android task is absent.
        self.write("app/build.gradle.kts", 'plugins { kotlin("jvm") }')
        rows = self.cli_replay("missing-task")
        self.assertEqual([row["status"] for row in rows], ["inconclusive"])
        self.assertEqual(rows[0]["derived"]["baseline"]["outcome"], "compile-error")

    def test_explicit_non_gradle_commands_are_preserved_as_unresolved(self):
        # why: an explicitly supplied build command must never be replaced.
        # catches: invoking Gradle after the caller selected Maven or Python.
        # reaches: exact Maven and Python templates leave derived Kotlin notes unresolved.
        for command in ("mvn -q test -Dtest={test}", "python3 -m unittest {test}"):
            with self.subTest(command=command):
                rows = self.cli_replay(command=command)
                self.assertEqual([row["status"] for row in rows], ["inconclusive"])
        self.assertFalse(self.observations.exists())

    def test_proven_clean_baseline_failures_remain_gating(self):
        # why: a failing named clean test or compiler rejection is a real baseline failure.
        # catches: making all baseline problems informational or losing the evidence distinction.
        # reaches: exact named failures and actual compiler diagnostics still exit two.
        for mode, outcome in (("baseline", "failure"), ("baseline-runtime", "failure"),
                              ("baseline-reject", "compile-rejected")):
            with self.subTest(mode=mode):
                rows = self.cli_replay(mode, code=(2,))
                self.assertEqual([row["status"] for row in rows], ["error"])
                self.assertEqual(rows[0]["derived"]["baseline"]["outcome"], outcome)
                self.assertEqual(rows[0]["derived"]["attempted"], 0)

    def test_broken_build_script_keeps_clean_baseline_inconclusive(self):
        # why: build configuration errors do not establish a clean source compiler rejection.
        # catches: gating a no-patch note because a Gradle script diagnostic resembles Kotlin source.
        # reaches: Gradle rejects build.gradle.kts before compiling the unit-test source set.
        rows = self.cli_replay("build-script", code=(0,))
        self.assertEqual(rows[0]["status"], "inconclusive")
        self.assertEqual(rows[0]["derived"]["baseline"]["outcome"], "compile-error")
        self.assertEqual(rows[0]["derived"]["attempted"], 0)

    def test_infrastructure_compile_failure_prevents_a_survivor_verdict(self):
        # why: an uncompleted compile cannot establish that all selected faults survive.
        # catches: counting daemon death as compiler rejection and calling the row green.
        # reaches: one candidate survives before later compile processes exit 137.
        self.original = b"package example\nfun product(): Int = if (true) 37 else 9\n"
        self.write(str(self.product), self.original.decode())
        self.write("product-original.txt", self.original.decode())
        row = self.cli_replay("compile-flaky")[0]
        self.assertEqual(row["status"], "inconclusive")
        self.assertGreater(row["derived"]["survivors"], 0)
        self.assertGreater(row["derived"]["compile"]["errors"], 0)
        self.assertEqual(row["derived"]["compile"]["rejected"], 0)

    def test_explicit_patch_copies_never_inherit_derived_build_outputs(self):
        # why: explicit replay must start from the same clean snapshot as before derived notes existed.
        # catches: copying earlier derived JUnit reports and locks into later patch replays.
        # reaches: a derived note sorts before an explicit patch note in the same test source.
        from unittest.mock import patch
        source = (self.repo / self.test_path).read_text().replace("\n}\n", """
    @Test fun zed() {
        // catches: explicit fault [patch: fault.patch]
        assertEquals(37, product())
    }
}
""")
        self.write(str(self.test_path), source)
        self.write("fault.patch", "explicit fault fixture")
        self.commit("Add explicit replay after a derived note")
        def replay(base, *args, **kwargs):
            self.assertFalse((base / ".tq-gradle.lock").exists())
            self.assertFalse((base / "app/build").exists())
            return "red", ""
        with patch.object(catches, "replay", replay):
            rows = catches.run(self.repo, False, None, parser=parse)
        self.assertEqual([row["status"] for row in rows], ["red", "red"])

    def test_read_only_source_does_not_drop_other_note_rows(self):
        # why: snapshot file permissions are not evidence against a test.
        # catches: restoring an unwritten read-only file and aborting every replay row.
        # reaches: one read-only Kotlin target coexists with a readable Python note.
        import stat
        source = self.repo / self.product
        self.write("other_test.py", "def test_other():\n    # catches: another fault\n    assert True\n")
        self.commit("Add an independent readable note")
        source.chmod(0o444)
        self.addCleanup(source.chmod, 0o644)
        rows = json.loads(self.tq("catches", "--worktree", "--json"))
        self.assertEqual({(row["path"], row["status"]) for row in rows},
                         {(str(self.test_path), "inconclusive"), ("other_test.py", "unreplayable")})
        self.assertEqual(source.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o444)

    def test_missing_named_placeholder_is_an_inconclusive_row(self):
        # why: a malformed derived runner must not abort unrelated replay inventory.
        # catches: constructing the runner outside the per-row error boundary.
        # reaches: a direct Gradle command lacks the named-test placeholder.
        rows = self.cli_replay(command="./gradlew :app:testDebugUnitTest")
        self.assertEqual([row["status"] for row in rows], ["inconclusive"])

    def test_derived_events_never_recommend_deletion_or_credit_unique_kills(self):
        # why: a bounded generated fault sample does not justify deleting a test.
        # catches: treating derived survivors or shared kills as validated unique-kill evidence.
        # reaches: derived survivors, unique kills and shared kills stay outside deletion recommendations.
        from tq_rules import ledger, ledger_report
        command = "./gradlew :app:testDebugUnitTest --tests {test}"
        for mode in ("survive", "assertion"):
            with self.subTest(mode=mode):
                self.write("mode", mode)
                self.commit("Select derived ledger evidence")
                _, events = ledger.kill(self.repo, "fixture", False, command)
                result = ledger_report.summarize(events)
                self.assertEqual(result["deletion_candidates"], [])
                self.assertTrue(all(test["unique_kills"] == 0 for test in result["tests"].values()))
        shared = dict(events[0], red=[*events[0]["red"], "second_test::value"])
        result = ledger_report.summarize([shared])
        self.assertEqual(result["deletion_candidates"], [])
        self.assertTrue(all(test["unique_kills"] == 0 for test in result["tests"].values()))

    def test_interrupt_kills_the_gradle_process_group_before_unwinding(self):
        # why: interrupted builds must not outlive the disposable replay directory.
        # catches: handling only timeouts while SIGINT leaves the build process group running.
        # reaches: KeyboardInterrupt during communication kills and drains the Gradle process group.
        import signal
        from unittest.mock import MagicMock, patch
        process = MagicMock()
        process.pid = 12345
        process.communicate.side_effect = [KeyboardInterrupt(), ("", "")]
        context = MagicMock()
        context.__enter__.return_value = process
        context.__exit__.return_value = False
        with patch.object(catches.subprocess, "Popen", return_value=context), \
                patch.object(catches.os, "killpg") as kill:
            with self.assertRaises(KeyboardInterrupt):
                catches.invoke(["./gradlew", ":app:test"], self.repo, {})
        kill.assert_called_once_with(12345, signal.SIGKILL)
        self.assertEqual(process.communicate.call_count, 2)
