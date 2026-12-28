"""Compile the selected unit-test source set before a fresh named-test replay."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import gradle_adapter


class GradleCompilationTests(TqCase):
    def setUp(self):
        super().setUp()
        self.path = Path("app/src/test/kotlin/example/ValueTest.kt")
        self.selector = "example.ValueTest.value"
        self.argv = ["./gradlew", ":app:testDebugUnitTest", "--no-daemon", "--tests", self.selector]

    def test_android_variants_compile_the_whole_unit_test_source_set(self):
        # why: compiling Kotlin alone can leave test Java sources invalid.
        # catches: mapping every module or variant to app debug Kotlin compilation.
        # reaches: each selected module and variant maps to its aggregate source compilation task.
        for module, variant in (("app", "Debug"), ("other", "Release"), ("app", "PaidDebug")):
            with self.subTest(module=module, variant=variant):
                argv = ["./gradlew", f":{module}:test{variant}UnitTest", "--tests", self.selector]
                path = Path(module) / "src/test/kotlin/example/ValueTest.kt"
                self.assertEqual(gradle_adapter.compilation_task(argv, path, self.selector),
                                 f":{module}:compile{variant}UnitTestSources")

    def test_jvm_task_and_explicit_custom_mapping(self):
        # why: JVM and custom test tasks need an explicit safe source-set boundary.
        # catches: assuming Android tasks for JVM projects or guessing custom compile tasks.
        # reaches: a standard JVM task maps automatically and a custom task requires an override.
        argv = ["./gradlew", ":app:test", "--tests", self.selector]
        self.assertEqual(gradle_adapter.compilation_task(argv, self.path, self.selector), ":app:testClasses")
        argv[1] = ":app:contractCheck"
        with self.assertRaises(ValueError):
            gradle_adapter.compilation_task(argv, self.path, self.selector)
        self.assertEqual(gradle_adapter.compilation_task(argv, self.path, self.selector,
                                                       explicit=":app:compileContractSources"),
                         ":app:compileContractSources")

    def test_compilation_mapping_rejects_other_modules_and_unsafe_overrides(self):
        # why: a successful build of unrelated sources is not a compile gate.
        # catches: allowing a foreign module, a mismatched source variant or injected task arguments.
        # reaches: an invalid mapping is rejected before any Gradle process starts.
        for task, explicit, source in ((":other:testDebugUnitTest", None, self.path),
                                        (":app:testDebugUnitTest", ":other:testClasses", self.path),
                                        (":app:testDebugUnitTest", ":app:testClasses --offline", self.path),
                                        (":app:testReleaseUnitTest", None,
                                         Path("app/src/testDebug/kotlin/example/ValueTest.kt"))):
            with self.subTest(task=task, explicit=explicit, source=source):
                argv = ["./gradlew", task, "--tests", self.selector]
                with self.assertRaises(ValueError):
                    gradle_adapter.compilation_task(argv, source, self.selector, explicit=explicit)

    def test_compile_gate_removes_test_filter_and_never_invokes_a_test_task(self):
        # why: the gate must validate the entire test source set without replaying any test.
        # catches: reusing a filtered named-test command as a fake compilation gate.
        # reaches: compiling one selected module invokes its aggregate compilation task only.
        def invoke(argv, directory, environment, **kwargs):
            self.assertEqual(argv, ["./gradlew", ":app:compileDebugUnitTestSources", "--no-daemon",
                                    "--no-build-cache"])
            return subprocess.CompletedProcess(argv, 0, "", ""), ""
        with patch.object(gradle_adapter.catches, "invoke", invoke):
            self.assertEqual(gradle_adapter.compile_source_set(self.argv, self.repo, self.path,
                                                              self.selector, {})[0], "pass")

    def test_compiler_rejects_and_timeouts_remain_separate(self):
        # why: an invalid source fault and a missing compiler verdict have different evidence.
        # catches: merging compilation timeout into rejection or treating either as an assertion kill.
        # reaches: a compile process fails or returns no completed process.
        for result, error, expected in ((subprocess.CompletedProcess([], 1, "", "e: file:///source/Product.kt:2:1 Type mismatch"), "", "rejected"),
                                         (None, "timed out", "error")):
            with self.subTest(expected=expected):
                with patch.object(gradle_adapter.catches, "invoke", return_value=(result, error)):
                    self.assertEqual(gradle_adapter.compile_source_set(self.argv, self.repo, self.path,
                                                                      self.selector, {})[0], expected)

    def test_source_changes_are_compiled_again(self):
        # why: a source candidate cannot inherit a previous build's successful verdict.
        # catches: caching compiler success by task or test selector without source inputs.
        # reaches: two distinct source blobs invoke the compilation gate separately.
        path = self.write("app/src/main/kotlin/Product.kt", "fun product() = 37")
        observed = []
        def invoke(argv, directory, environment, **kwargs):
            observed.append(path.read_bytes())
            return subprocess.CompletedProcess(argv, 0, "", ""), ""
        with patch.object(gradle_adapter.catches, "invoke", invoke):
            first = gradle_adapter.compile_source_set(self.argv, self.repo, self.path, self.selector, {})
            path.write_text("fun product() = 0")
            second = gradle_adapter.compile_source_set(self.argv, self.repo, self.path, self.selector, {})
        self.assertEqual((first[0], second[0]), ("pass", "pass"))
        self.assertEqual(observed, [b"fun product() = 37", b"fun product() = 0"])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_verified_compile_reruns_only_the_selected_test_and_refreshes_xml(self):
        # why: rerunning every Gradle task after compilation doubles build cost.
        # catches: retaining --rerun-tasks or reusing a baseline JUnit report after a verified gate.
        # reaches: a compiled test runs twice and the second invocation emits no report.
        self.write(str(self.path), "package example\nimport org.junit.Test\nimport org.junit.Assert.assertEquals\nclass ValueTest { @Test fun value() { assertEquals(37, product()) } }\n")
        report = self.repo / "app/build/test-results/testDebugUnitTest/TEST-value.xml"
        calls = []
        def invoke(argv, directory, environment, **kwargs):
            calls.append(argv)
            if len(calls) == 1:
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text('<testsuite><testcase classname="example.ValueTest" name="value"/></testsuite>')
            return subprocess.CompletedProcess(argv, 0, "", ""), ""
        import inspect
        self.assertIn("compiled", inspect.signature(gradle_adapter.run).parameters)
        with patch.object(gradle_adapter.catches, "invoke", invoke):
            first = gradle_adapter.run(self.argv, self.repo, self.path, self.selector, {}, compiled=True)
            second = gradle_adapter.run(self.argv, self.repo, self.path, self.selector, {}, compiled=True)
        self.assertEqual((first[0], second[0]), ("pass", "error"))
        self.assertTrue(all("--rerun-tasks" not in argv and "--rerun" in argv for argv in calls))

    def test_build_infrastructure_failures_are_not_compiler_rejections(self):
        # why: compile-rate denominators must distinguish invalid source from unavailable builds.
        # catches: counting daemon death, signals, cache locks or dependency failures as compiler rejects.
        # reaches: unsuccessful Gradle processes without compiler diagnostics remain errors.
        failures = ((137, "Gradle daemon disappeared"), (-9, "killed"),
                    (1, "Timeout waiting to lock file hash cache"),
                    (1, "Could not resolve com.example:lib"),
                    (1, "Task compileDebugUnitTestSources not found"),
                    (1, "e: file:///source/build.gradle.kts:6:1 Unresolved reference nonsense"),
                    (1, "e: FileAnalysisException: While analysing /x/P.kt:4:5: java.lang.OutOfMemoryError"),
                    (1, "> java.lang.IllegalArgumentException: error: release version 25 not supported"),
                    (1, "e: [ksp] FileAnalysisException: While analysing /x/P.kt:4:5: crash"),
                    (1, "e: file:///source/Product.kt: error: compiler crashed"),
                    (1, "build.gradle.kts:6: error: unresolved reference"))
        for code, detail in failures:
            with self.subTest(code=code, detail=detail):
                result = subprocess.CompletedProcess([], code, "", detail)
                with patch.object(gradle_adapter.catches, "invoke", return_value=(result, "")):
                    self.assertEqual(gradle_adapter.compile_source_set(
                        self.argv, self.repo, self.path, self.selector, {})[0], "error")
        for detail in ("e: file:///source/Product.kt:2:1 Type mismatch",
                       "e: [ksp] /source/Product.kt:2:1 Type mismatch",
                       "Product.java:2: error: incompatible types"):
            with self.subTest(diagnostic=detail):
                result = subprocess.CompletedProcess([], 1, "", detail)
                with patch.object(gradle_adapter.catches, "invoke", return_value=(result, "")):
                    self.assertEqual(gradle_adapter.compile_source_set(
                        self.argv, self.repo, self.path, self.selector, {})[0], "rejected")
