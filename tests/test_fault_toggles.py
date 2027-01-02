"""Real JVM controls and fault sets. No build outside a throwaway fixture."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches, runtime_faults
from tq_rules.source_edit import edit_row


def edit(path, source, before, after):
    blob = source.encode()
    start = blob.index(before.encode())
    return edit_row("fixture", path, blob, start, start + len(before.encode()), after, "fixture", "value")


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "requires JVM syntax")
class ToggleTests(TqCase):
    def test_static_initializers_get_actionable_fallbacks(self):
        for path, source in (("V.kt", "const val N = 7"),
                             ("V.java", "class V { static int n = 7; }")):
            candidate = edit(path, source, "7", "8")
            guarded, refused = runtime_faults.guard(source, [candidate], self.scratch / "flags")
            self.assertEqual(guarded, source)
            self.assertIn("method", refused[candidate["id"]])

    def check_program(self, path, source, compiler, command, names=""):
        flags = self.scratch / "flags"
        candidates = [edit(path, source, str(i), str(i + 10)) for i in (3, 4, 5)]
        guarded, refused = runtime_faults.guard(source, candidates, flags)
        self.assertFalse(refused)

        def run(active):
            flags.write_text(active)
            return subprocess.check_output(command, cwd=self.repo, text=True, timeout=30).strip()

        def compile_program(text):
            self.write(path, text)
            subprocess.run(compiler, cwd=self.repo, check=True, timeout=90)

        compile_program(source)
        plain = run("")
        compile_program(guarded)
        self.assertEqual(run(""), plain)
        self.assertEqual(plain, "3,4,5" + names)
        a, b, c = [x["id"] for x in candidates]
        self.assertEqual(run(b), "3,14,5" + names)
        self.assertEqual(run(a + "," + c), "13,4,15" + names)
        self.assertEqual(run("all"), "13,14,15" + names)
        self.assertEqual(run(""), plain)

    @unittest.skipUnless(shutil.which("javac"), "needs a JDK")
    def test_java_lambda_and_anonymous_classes(self):
        self.check_program("V.java", """
            import java.util.function.IntSupplier;
            class V {
                static String value() {
                    IntSupplier a = () -> 3;
                    int b = 4;
                    Object obj = new Object() { public String toString() { return "" + 5; } };
                    return a.getAsInt() + "," + b + "," + obj + "," + obj.getClass().getName();
                }
                public static void main(String[] args) {
                    System.out.print(value() + "," + new Object() {}.getClass().getName());
                }
            }
        """, ["javac", "V.java"], ["java", "V"], ",V$1,V$2")

    @unittest.skipUnless(shutil.which("kotlinc"), "needs kotlinc")
    def test_kotlin_inferred_expression_and_lambda(self):
        self.check_program("V.kt", """
            fun number() = 3
            fun value() = listOf(4).flatMap { listOf(it, 5) }
            fun main() {
                val n: Int = number()
                val items: List<Int> = value()
                print("$n," + items.first() + "," + items.last())
            }
        """, ["kotlinc", "V.kt", "-d", "."], ["kotlin", "-classpath", ".", "VKt"])

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle and JUnit")
    def test_single_compile_and_fresh_jvm_per_set(self):
        self.check_gradle_set("pairs", crash=False)

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle and JUnit")
    def test_crashing_set_keeps_single_fault_results(self):
        for mode in ("pairs", "all"):
            with self.subTest(mode=mode):
                self.check_gradle_set(mode, crash=True)

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle and JUnit")
    def test_continue_preserves_each_crashed_set(self):
        self.check_gradle_set("all", crash=True, continuing=True)

    def check_gradle_set(self, mode, crash, continuing=False):
        self.write("settings.gradle", "rootProject.name = 'flags'")
        self.write("build.gradle", """
            plugins { id 'java' }
            repositories { mavenCentral() }
            dependencies {
                testImplementation platform('org.junit:junit-bom:5.11.4')
                testImplementation 'org.junit.jupiter:junit-jupiter'
            }
            test { useJUnitPlatform() }
            compileJava.doLast { file('count').append('1') }
        """)
        path = "src/main/java/example/V.java"
        source = "package example; class V { static int value() { return 3 + 4; } }"
        self.write(path, source)
        test = Path("src/test/java/example/VTest.java")
        self.write(str(test), """
            package example;
            import org.junit.jupiter.api.Test;
            import static org.junit.jupiter.api.Assertions.assertEquals;
            class VTest {
                @Test void value() {
                    if (V.value() == 9) Runtime.getRuntime().halt(42);
                    assertEquals(7, V.value());
                }
                @Test void later() {
                    assertEquals(7, V.value());
                }
            }
        """)
        selector = "example.VTest.value"
        a, b = [edit(path, source, old, new) for old, new in (("3", "4"), ("4", "5" if crash else "3"))]
        plan = runtime_faults.Plan(self.repo, self.scratch, os.environ.copy(),
                                   "gradle --offline :test --tests {test}" + (" --continue" if continuing else ""),
                                   None, mode)
        batch = plan.register(test, selector, [a, b])
        if continuing:
            plan.register(test, "example.VTest.later", [a, b])
        with patch.object(catches, "invoke", wraps=catches.invoke) as invoke:
            plan.prepare()
        self.assertEqual(invoke.call_count, 2, batch.refused)
        self.assertEqual(batch.guarded_compiles, 1)
        self.assertFalse(batch.refused)
        self.assertEqual((batch.directory / "count").read_text(), "1")
        self.assertTrue(batch.results, batch.refused)
        self.assertEqual(batch.control(selector).outcome, "pass")
        for candidate in (a, b):
            self.assertEqual(batch.result(selector, candidate["id"])["outcome"], "assertion")
        if continuing:
            later, = batch.sets("example.VTest.later")
            self.assertEqual(later["failed_tests"], ["example.VTest.later"])
            self.assertEqual(later["outcome"], "assertion")
        pair, = batch.sets(selector)
        self.assertEqual(set(pair["active"]), {a["id"], b["id"]})
        self.assertEqual(pair["failed_tests"], [selector] if crash else [])
        self.assertEqual(pair["outcome"], "crashed" if crash else "pass")
        self.assertEqual(pair["attribution"], "set")

    def test_inferred_return_cannot_widen_silently(self):
        source = "fun number() = 42\n"
        bad = edit("V.kt", source, "42", '"forty-two"')
        good = edit("V.kt", source, "42", "43")
        guarded, refused = runtime_faults.guard(source, [bad, good], self.scratch / "flags")
        self.assertEqual(set(refused), {bad["id"]})
        self.assertIn("type", refused[bad["id"]])
        self.assertIn(good["id"], guarded)

    def test_overlapping_choices_preserve_inner_sites_and_single_lambda(self):
        source = "fun ok(x: Int): Boolean = listOf(x).any { it >= 1 }\n"
        outer = edit("V.kt", source, "listOf(x).any { it >= 1 }", "false")
        inner = edit("V.kt", source, ">=", ">")
        guarded, refused = runtime_faults.guard(source, [inner, outer], self.scratch / "flags")
        self.assertFalse(refused)
        self.assertEqual(guarded.count("listOf(x)"), 1)
        self.assertIn("it > 1", guarded)
        self.assertIn("it >= 1", guarded)

    def test_fault_sets_do_not_mix_files_or_lose_the_global_switch(self):
        self.write("settings.gradle", "")
        test = Path("src/test/java/VTest.java")
        selector = "VTest.example"
        source = "class V { int a() {return 3 + 4;} }"
        a = edit("V.java", source, "3", "4")
        b = edit("V.java", source, "4", "7")
        c = edit("W.java", source, "3", "2")
        for mode, expected in (("pairs", [tuple(sorted((a["id"], b["id"])))]), ("all", ["all"])):
            plan = runtime_faults.Plan(self.repo, self.scratch, {}, "gradle :test --tests {test}", None, mode)
            batch = plan.register(test, selector, [a, b, c])
            self.assertEqual([ids for _, ids in batch.selections() if len(ids) > 1], expected)

    def test_one_guarded_build_plus_one_named_constant_fallback(self):
        from tq_rules.test_runner import Run, Runner

        self.write("settings.gradle", "")
        path = "src/main/kotlin/V.kt"
        source = "const val N = 3\nfun value() = 4\n"
        self.write(path, source)
        test = Path("src/test/kotlin/VTest.kt")
        self.write(str(test), "class VTest")
        selector = "example.VTest.value"
        a, b = [edit(path, source, old, new) for old, new in (("3", "1"), ("4", "2"))]
        cmd = "gradle :test --tests {test}"
        plan = runtime_faults.Plan(self.repo, self.scratch, {}, cmd, None, "all")
        batch = plan.register(test, selector, [a, b])
        calls = []

        def invoke(argv, directory, *args, **kwargs):
            import json
            if ":tqClasses" in argv:
                (batch.root / "clean.json").write_text("{}")
                return subprocess.CompletedProcess(argv, 0), ""
            calls.append(argv)
            self.assertIn(":tqReplay", argv)
            runs = json.loads((batch.root / "plan.json").read_text())["runs"]
            self.assertEqual([r["flags"] for r in runs], ["", b["id"], "all"])
            for i, run in enumerate(runs):
                (batch.root / f"status-{i}").write_text("SUCCESS")
                reports = batch.root / str(i)
                reports.mkdir()
                (reports / "TEST-VTest.xml").write_text(
                    '<testsuite><testcase classname="example.VTest" name="value"/></testsuite>')
            return subprocess.CompletedProcess(argv, 0), ""

        def fallback(runner, directory, *args, **kwargs):
            self.assertEqual((directory / path).read_text(), source.replace("3", "1"))
            calls.append(kwargs["compile_task"])
            return Run("junit", "pass", "")

        manifest = dict(operator_set="fixture", mutants=[a, b])
        with patch.object(catches, "invoke", invoke), patch.object(Runner, "run", fallback):
            plan.prepare()
            status, _, evidence = catches.derived_replay(self.repo, test, selector, manifest, {}, cmd, batch=batch)
        self.assertEqual(status, "green")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], ":testClasses")
        self.assertIn("method", evidence["mutants"][0]["fallback"])
        self.assertEqual(evidence["mutants"][1]["active"], [b["id"]])
        self.assertEqual(evidence["fault_sets"][0]["active"], [b["id"]])
        self.assertEqual(evidence["survivors"], 2)
        self.assertTrue(evidence["baseline"]["isolated"])

    def test_failed_guarded_control_blocks_credit(self):
        from tq_rules.test_runner import Run

        self.write("settings.gradle", "")
        test = Path("src/test/kotlin/VTest.kt")
        selector = "VTest.value"
        cmd = "gradle :test --tests {test}"
        plan = runtime_faults.Plan(self.repo, self.scratch, {}, cmd, None, "single")
        a = edit("V.kt", "fun f() = 1", "1", "2")
        batch = plan.register(test, selector, [a])
        batch.results[selector, ()] = Run("junit", "failure", "control failed"), {}
        batch.results[selector, (a["id"],)] = Run("junit", "assertion", "caught"), {}
        manifest = dict(operator_set="fixture", mutants=[a])
        status, _, evidence = catches.derived_replay(self.repo, test, selector, manifest, {}, cmd, batch=batch)
        self.assertEqual(status, "error")
        self.assertEqual(evidence["assertion_kills"], 0)
        self.assertEqual(evidence["mutants"], [])

    def test_new_anonymous_class_would_renumber_later_classes(self):
        source = "class V { Object x() { return null; } Object y() { return new Object() {}; } }"
        candidate = edit("V.java", source, "null", "new Object() {}")
        guarded, refused = runtime_faults.guard(source, [candidate], self.scratch / "flags")
        self.assertEqual(guarded, source)
        self.assertIn("class", refused[candidate["id"]])

    def test_patch_and_pin_register_on_same_build(self):
        from tq_rules import pinned_mutants

        self.write("settings.gradle", "")
        product = "src/main/java/example/V.java"
        source = self.write(product, """
            package example;
            class V {
                static int number() {
                    // tq-mutant M-1 constant assumes=A-1 killed-by=example.VTest.value
                    // | return 5;
                    return 3;
                }
            }
        """).read_text()
        self.write("increment.patch", """
            --- a/src/main/java/example/V.java
            +++ b/src/main/java/example/V.java
            @@ -5,3 +5,3 @@
                     // | return 5;
            -        return 3;
            +        return 4;
                 }
        """)
        pin, = pinned_mutants.parse_inline(Path(product), source)
        selector = "example.VTest.value"
        path = Path("src/test/java/example/VTest.java")
        plan = runtime_faults.Plan(self.repo, self.scratch, os.environ.copy(),
                                   "gradle :test --tests {test}", None, "single")
        plan.add_explicit(0, path, selector, patch="increment.patch")
        plan.add_explicit((pin.id, selector), path, selector, pin=pin)
        self.assertFalse(plan.reasons)
        batch, = plan.batches.values()
        self.assertEqual({c["after"] for c in batch.candidates.values()}, {"4", "5"})
        self.assertEqual(len(list(batch.selections())), 3)
        self.assertEqual((self.repo / product).read_text(), source)

    def test_selector_dependent_build_gets_a_fallback_reason(self):
        self.write("settings.gradle", "")
        test = Path("src/test/kotlin/VTest.kt")
        cmd = "gradle :test -Pcase={test} --tests {test}"
        candidate = edit("V.kt", "fun f() = 1", "1", "2")
        notes = [(test, 1, "VTest.value", "", None, None)]
        manifests = {0: dict(mutants=[candidate])}
        plan = runtime_faults.prepare(self.repo, self.scratch, {}, cmd, None, "single",
                                      notes, manifests, [], None)
        self.assertFalse(plan.batches)
        self.assertIn("--tests", manifests[0]["fallback"])

    def compare_variants(self, path, source, before, after, *, mode=None, reason):
        """Compile in separate directories so stale classes cannot mask a change."""
        flags = self.scratch / "flags"
        candidate = edit(path, source, before, after)
        guarded, refused = runtime_faults.guard(source, [candidate], flags)

        def compile_and_run(name, text, active=""):
            directory = self.repo / name
            directory.mkdir()
            (directory / path).write_text(text)
            flags.write_text(active)
            if path.endswith(".java"):
                compiler, command = ["javac", path], ["java", "V"]
            else:
                compiler = ["kotlinc", path, "-d", "."]
                if mode:
                    compiler.append("-Xlambdas=" + mode)
                command = ["kotlin", "-classpath", ".", "VKt"]
            subprocess.run(compiler, cwd=directory, check=True, timeout=90)
            return subprocess.check_output(command, cwd=directory, text=True, timeout=30)

        clean = compile_and_run("clean", source)
        mutant = compile_and_run("mutant", source.replace(before, after, 1))
        self.assertNotEqual(clean, mutant)
        if refused:
            self.assertEqual(guarded, source)
            self.assertIn(reason, refused[candidate["id"]])
        else:
            self.assertEqual(clean, compile_and_run("control", guarded))
            self.assertEqual(mutant, compile_and_run("active", guarded, candidate["id"]))

    @unittest.skipUnless(shutil.which("javac"), "needs a JDK")
    def test_java_inferred_local_resolves_same_overload_as_source(self):
        self.compare_variants("V.java", """
            class V {
                static String pick(CharSequence s) { return "pass"; }
                static String pick(StringBuilder s) { return "fail"; }
                public static void main(String[] args) {
                    var value = "clean";
                    System.out.print(pick(value));
                }
            }
        """, '"clean"', 'new StringBuilder("dirty")', reason="type")

    @unittest.skipUnless(shutil.which("kotlinc"), "needs kotlinc")
    def test_kotlin_inferred_local_resolves_same_overload_as_source(self):
        self.compare_variants("V.kt", """
            fun pick(s: CharSequence) = "pass"
            fun pick(s: StringBuilder) = "fail"
            fun main() {
                val value = "clean"
                print(pick(value))
            }
        """, '"clean"', 'StringBuilder("dirty")', reason="type")

    @unittest.skipUnless(shutil.which("kotlinc"), "needs kotlinc")
    def test_comparisons_preserve_compiler_generated_classes(self):
        source = """
            fun take(block: () -> Int): Int {
                val type = block.javaClass
                if (!type.isSynthetic) print(type.name + " ")
                return block()
            }
            fun f() = take(fun(): Int { return 3 }) < 3
            fun g() = take(object : Function0<Int> { override fun invoke() = 4 }) < 4
            fun h() = take { 5 } < 5
            fun i() = take(::six) < 6
            fun six() = 60 / 10
            fun main() { print(listOf(f(), g(), h(), i())) }
        """
        flags = self.scratch / "flags"
        edits = [dict(edit("V.kt", source, f"< {n}", f"<= {n}"), operator="comparison-boundary")
                 for n in range(3, 7)]
        safe = edit("V.kt", source, "60", "70")
        guarded, refused = runtime_faults.guard(source, [*edits, safe], flags)
        self.assertIn(safe["id"], guarded)

        def compile_and_run(mode, version, text):
            directory = self.repo / (mode + version)
            directory.mkdir()
            (directory / "V.kt").write_text(text)
            subprocess.run(["kotlinc", "V.kt", "-Xlambdas=" + mode, "-d", "."],
                           cwd=directory, check=True, timeout=90)
            flags.write_text("")
            output = subprocess.check_output(["kotlin", "-classpath", ".", "VKt"],
                                             cwd=directory, text=True, timeout=30)
            return output, sorted(path.name for path in directory.glob("VKt$*.class"))

        for mode in ("class", "indy"):
            with self.subTest(mode=mode):
                clean, names = compile_and_run(mode, "clean", source)
                changed, mutant_names = compile_and_run(mode, "mutant", source.replace(" < ", " <= "))
                off, guarded_names = compile_and_run(mode, "off", guarded)
                self.assertNotEqual(clean, changed)
                self.assertEqual(names, mutant_names)
                self.assertEqual(off, clean)
                self.assertEqual(guarded_names, names)
        for reason in refused.values():
            self.assertIn("class", reason)

    def test_set_timeout_preserves_every_selector_and_marks_unstarted_sets(self):
        import json

        self.write("settings.gradle", "")
        path = "src/main/java/V.java"
        source = "class V { int value() { return 3 + 4; } }"
        self.write(path, source)
        edits = [edit(path, source, a, b) for a, b in (("3", "4"), ("4", "5"))]
        plan = runtime_faults.Plan(self.repo, self.scratch, {}, "gradle :test --tests {test}", None, "all")
        selectors = ["VTest.first", "VTest.second"]
        for test in selectors:
            batch = plan.register(Path("src/test/java/VTest.java"), test, edits)

        def timeout(argv, *args, **kwargs):
            if ":tqClasses" in argv:
                (batch.root / "clean.json").write_text("{}")
                import subprocess
                return subprocess.CompletedProcess(argv, 0), ""
            runs = json.loads((batch.root / "plan.json").read_text())["runs"]
            for i, run in enumerate(runs):
                (batch.root / f"started-{i}").touch()
                if run["flags"] == "all":
                    return None, "Gradle timed out"
                (batch.root / f"status-{i}").write_text("SUCCESS")
                reports = batch.root / str(i)
                reports.mkdir()
                method = run["test"].split(".")[-1]
                (reports / "TEST-VTest.xml").write_text(
                    f'<testsuite><testcase classname="VTest" name="{method}"/></testsuite>')
            self.fail("No all-on execution")

        with patch.object(catches, "invoke", timeout):
            plan.prepare()
        self.assertFalse(batch.refused)
        for test in selectors:
            self.assertEqual(batch.control(test).outcome, "pass")
            for candidate in edits:
                self.assertEqual(batch.result(test, candidate["id"])["outcome"], "pass")
        crashed, = batch.sets(selectors[0])
        self.assertEqual(crashed["outcome"], "crashed")
        self.assertIn("timed out", crashed["detail"])
        self.assertEqual(crashed["failed_tests"], [selectors[0]])
        pending, = batch.sets(selectors[1])
        self.assertEqual(pending["outcome"], "not-run")
        self.assertEqual(pending["failed_tests"], [])

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE") and shutil.which("kotlinc"), "needs Gradle and kotlinc")
    def test_inline_reified_call_changes_emitted_classes(self):
        self.kotlin_build()
        self.check_inline_probe()

    def kotlin_build(self, options=""):
        self.write("settings.gradle", "")
        self.write("build.gradle", """
            plugins { id 'java' }
            repositories { mavenCentral() }
            dependencies {
                testImplementation platform('org.junit:junit-bom:5.11.4')
                testImplementation 'org.junit.jupiter:junit-jupiter'
                implementation 'org.jetbrains.kotlin:kotlin-stdlib:2.0.21'
            }
            def classesDir = file('build/classes/kotlin/main')
            def kotlin = tasks.register('compileKotlin', Exec) {
                inputs.dir 'src/main/kotlin'
                outputs.dir classesDir
                doFirst { delete classesDir }
                commandLine 'kotlinc', 'src/main/kotlin', '-d', classesDir%s
            }
            sourceSets.main.output.dir(classesDir, builtBy: kotlin)
            compileTestJava.dependsOn kotlin
            test { useJUnitPlatform() }
        """ % options)

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE") and shutil.which("kotlinc"), "needs Gradle and kotlinc")
    def test_kotlin_source_line_mapping_does_not_refuse_safe_edits(self):
        self.kotlin_build()
        path = "src/main/kotlin/V.kt"
        source = self.write(path, "fun value() = listOf(1).map { it + 6 }.first()").read_text()
        candidate = edit(path, source, "6", "8")
        test = Path("src/test/java/VTest.java")
        self.write(str(test), """
            import org.junit.jupiter.api.Test;
            import static org.junit.jupiter.api.Assertions.*;
            class VTest {
                @Test void value() { assertEquals(7, VKt.value()); }
            }
        """)
        selector = "VTest.value"
        plan = runtime_faults.Plan(self.repo, self.scratch, os.environ.copy(),
                                   "gradle --offline :test --tests {test}", None, "single")
        batch = plan.register(test, selector, [candidate])
        plan.prepare()
        self.assertIn("SourceDebugExtension", (batch.root / "clean.json").read_text())
        self.assertFalse(batch.refused)
        self.assertEqual(batch.guarded_compiles, 1)
        self.assertEqual(batch.control(selector).outcome, "pass")
        self.assertEqual(batch.result(selector, candidate["id"])["outcome"], "assertion")

    def check_inline_probe(self):
        unsafe = "src/main/kotlin/V.kt"
        source = self.write(unsafe, """
            inline fun <reified T> probe(t: T): Int {
                val result = object { val item = t; val type = T::class.java }
                println(result.javaClass.name)
                return result.item.hashCode()
            }
            fun value() = probe(0) < 3
        """).read_text()
        safe = "src/main/java/Safe.java"
        other = self.write(safe, "class Safe { static int value() { return 7; } }").read_text()
        test = Path("src/test/java/VTest.java")
        self.write(str(test), """
            import org.junit.jupiter.api.Test;
            import static org.junit.jupiter.api.Assertions.*;
            class VTest {
                @Test void value() {
                    assertTrue(VKt.value());
                    assertEquals(7, Safe.value());
                }
            }
        """)
        selector = "VTest.value"
        a = dict(edit(unsafe, source, "< 3", "<= 3"), operator="comparison-boundary")
        b = edit(safe, other, "7", "8")
        plan = runtime_faults.Plan(self.repo, self.scratch, os.environ.copy(),
                                   "gradle --offline :test --tests {test}", None, "single")
        batch = plan.register(test, selector, [a, b])
        plan.prepare()
        self.assertTrue(batch.results, batch.refused)
        self.assertEqual(batch.control(selector).outcome, "pass")
        self.assertIn(a["id"], batch.refused)
        self.assertIn("guard changed emitted classes", batch.refused[a["id"]])
        self.assertEqual((batch.directory / unsafe).read_text(), source)
        self.assertEqual(batch.result(selector, b["id"])["outcome"], "assertion")
        self.assertEqual(batch.guarded_compiles, 2)

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle and JUnit")
    def test_same_anonymous_class_name_in_another_method_is_a_mismatch(self):
        self.write("settings.gradle", "")
        self.write("build.gradle", "plugins { id 'java' }")
        path = "src/main/java/V.java"
        source = self.write(path, """
            class V {
                Object first() { return new Object() {}; }
                Object other() { return null; }
                int value() { return 3; }
            }
        """).read_text()
        candidate = edit(path, source, "3", "4")
        plan = runtime_faults.Plan(self.repo, self.scratch, os.environ.copy(),
                                   "gradle --offline :test --tests {test}", None, "single")
        batch = plan.register(Path("src/test/java/VTest.java"), "VTest.value", [candidate])
        rewrite = runtime_faults.guard

        def move_class(*args):
            guarded, refused = rewrite(*args)
            # javac still emits V$1.class. Only its EnclosingMethod changes.
            return guarded.replace("first()", "moved()"), refused

        with patch.object(runtime_faults, "guard", move_class):
            plan.prepare()
        self.assertIn("guard changed emitted classes", batch.refused[candidate["id"]])
        self.assertEqual(batch.guarded_compiles, 1)
        self.assertFalse(batch.results)

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE") and shutil.which("kotlinc"), "needs Gradle and kotlinc")
    def test_inventory_detects_renumbered_lambdas_and_sam_bootstraps(self):
        for mode in ("default", "class"):
            with self.subTest(mode=mode):
                self.kotlin_build("" if mode == "default" else ", '-Xlambdas=class'")
                self.check_lambda_inventory(mode)

    def check_lambda_inventory(self, mode):
        from tq_rules import fault_guards

        edits = {}
        for name, code in {
            "JavaProbe.java": """
                import java.util.function.IntSupplier;
                class JavaProbe {
                    static int take(IntSupplier f) { return f.getAsInt(); }
                    static boolean value() { return take(() -> 3) < 3; }
                    static IntSupplier later() { return () -> 4; }
                }
            """,
            "KotlinProbe.kt": """
                fun take(f: () -> Int) = f()
                fun value() = take { 3 } < 3
                fun later() = { 4 }
            """,
            "Sam.java": """
                import java.io.Serializable;
                import java.util.function.IntSupplier;
                class Sam {
                    static int three() { return 3; }
                    static int take(IntSupplier f) { return f.getAsInt(); }
                    static boolean value() {
                        return take((IntSupplier & Serializable) Sam::three) < 3;
                    }
                }
            """,
        }.items():
            lang = "java" if name.endswith(".java") else "kotlin"
            path = f"src/main/{lang}/{name}"
            source = self.write(path, code).read_text()
            edits[name] = dict(edit(path, source, "< 3", "<= 3"), operator="comparison-boundary")
        path = "src/main/java/Safe.java"
        safe = self.write(path, """
            import java.util.function.IntSupplier;
            class Safe {
                static int value() { return 7; }
                static int x() { return 3; }
                static int y() { return 4; }
                static IntSupplier ref() { return Safe::x; }
            }
        """).read_text()
        unchanged = edit(path, safe, "7", "8")
        test = Path("src/test/java/VTest.java")
        self.write(str(test), """
            import org.junit.jupiter.api.Test;
            import static org.junit.jupiter.api.Assertions.*;
            class VTest {
                @Test void value() {
                    assertFalse(JavaProbe.value());
                    assertFalse(KotlinProbeKt.value());
                    assertFalse(Sam.value());
                    assertEquals(3, Safe.ref().getAsInt());
                    assertEquals(7, Safe.value());
                }
            }
        """)
        plan = runtime_faults.Plan(self.repo, self.scratch, os.environ.copy(),
                                   "gradle --offline :test --tests {test}", None, "single")
        batch = plan.register(test, "VTest.value", [*edits.values(), unchanged])
        # Exercise the compiler gate independently of the cheap syntax pre-filter.
        # The real comparison rewrite now duplicates the call in its two arms.
        with patch.object(fault_guards, "_copyable", return_value=True):
            plan.prepare()
        self.assertTrue(batch.results, batch.refused)
        self.assertEqual(batch.control("VTest.value").outcome, "pass")
        self.assertEqual(batch.result("VTest.value", unchanged["id"])["outcome"], "assertion")
        for name, candidate in edits.items():
            with self.subTest(source=name):
                self.assertIn("guard changed emitted classes", batch.refused.get(candidate["id"], ""))
        self.assertEqual(batch.guarded_compiles, 2)
        # Verify the fixture exercised both the ordinary and serializable
        # metafactories and Kotlin's selected lowering on this compiler.
        for name, marker in (("java/main/JavaProbe", "lambda$value$"),
                             ("java/main/Sam", "LambdaMetafactory.altMetafactory"),
                             ("kotlin/main/KotlinProbeKt", "LambdaMetafactory.metafactory"
                              if mode == "default" else "KotlinProbeKt$value$1")):
            file = plan.cache.control / "build/classes" / (name + ".class")
            dump = subprocess.check_output(["javap", "-p", "-v", str(file)], text=True, timeout=30)
            self.assertIn(marker, dump)

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle")
    def test_same_indy_count_but_different_implementation_handle(self):
        self.write("settings.gradle", "")
        self.write("build.gradle", "plugins { id 'java' }")
        path = "src/main/java/Probe.java"
        source = self.write(path, """
            import java.util.function.IntSupplier;
            class Probe {
                static int one() { return 1; }
                static int two() { return 2; }
                static IntSupplier get() { return Probe::one; }
            }
        """).read_text()
        candidate = edit(path, source, "1", "3")
        plan = runtime_faults.Plan(self.repo, self.scratch, os.environ.copy(),
                                   "gradle --offline :test --tests {test}", None, "single")
        batch = plan.register(Path("src/test/java/VTest.java"), "VTest.value", [candidate])
        candidates = [candidate]
        changes = {
            "FieldFlags": ("static int data;", "static volatile int data;"),
            "MethodFlags": ("static int f()", "static synchronized int f()"),
            "FieldType": ("static int data;", "static long data;"),
            "MethodType": ("static int f()", "static long f()"),
        }
        for name in changes:
            path = f"src/main/java/{name}.java"
            text = self.write(path, f"class {name} {{ static int data; static int f() {{ return 1; }} }}").read_text()
            candidates.append(edit(path, text, "1", "3"))
        plan.register(Path("src/test/java/VTest.java"), "VTest.value", candidates[1:])
        rewrite = runtime_faults.guard

        def redirect(source, edits, flags):
            guarded, refused = rewrite(source, edits, flags)
            name = Path(edits[0]["path"]).stem
            before, after = changes.get(name, ("Probe::one", "Probe::two"))
            return guarded.replace(before, after), refused

        with patch.object(runtime_faults, "guard", redirect):
            plan.prepare()
        for item in candidates:
            with self.subTest(source=item["path"]):
                self.assertIn("guard changed emitted classes", batch.refused.get(item["id"], ""))
        self.assertEqual(batch.guarded_compiles, 1)

    def test_retry_limit_falls_back_instead_of_testing_an_unverified_copy(self):
        import json
        import subprocess

        self.write("settings.gradle", "")
        edits = []
        for name in ("A", "B", "C"):
            path = f"src/main/java/{name}.java"
            source = self.write(path, f"class {name} {{ int value() {{ return 3; }} }}").read_text()
            edits.append(edit(path, source, "3", "4"))
        plan = runtime_faults.Plan(self.repo, self.scratch, {}, "gradle :test --tests {test}", None, "all")
        batch = plan.register(Path("src/test/java/VTest.java"), "VTest.value", edits)
        changes = iter(["src/main/java/A.java", "src/main/java/B.java"])

        def invoke(argv, *args, **kwargs):
            if ":tqClasses" in argv:
                (batch.root / "clean.json").write_text("{}")
                return subprocess.CompletedProcess(argv, 0), ""
            (batch.root / "changed.json").write_text(json.dumps([next(changes)]))
            return subprocess.CompletedProcess(argv, 1), ""

        with patch.object(catches, "invoke", invoke):
            plan.prepare()
        self.assertEqual(batch.guarded_compiles, 2)
        self.assertEqual(set(batch.refused), {e["id"] for e in edits})
        self.assertIn("retry limit", batch.refused[edits[-1]["id"]])
        self.assertFalse(batch.results)

    def test_interrupted_single_replays_unconfirmed_work_per_selector(self):
        import json
        from tq_rules.test_runner import Run, Runner

        self.write("settings.gradle", "")
        path = "src/main/java/V.java"
        text = self.write(path, "class V { static int value() { return 3 + 4; } }").read_text()
        edits = [edit(path, text, a, b) for a, b in (("3", "1"), ("4", "2"))]
        test = Path("src/test/java/VTest.java")
        self.write(str(test), "class VTest {}")
        cmd = "gradle :test --tests {test}"
        plan = runtime_faults.Plan(self.repo, self.scratch, {}, cmd, None, "single")
        selectors = ["VTest.first", "VTest.second"]
        for selector in selectors:
            batch = plan.register(test, selector, edits)
        plan.explicit["pin"] = batch, edits[1]["id"]

        def hang(argv, *args, **kwargs):
            if ":tqClasses" in argv:
                (batch.root / "clean.json").write_text("{}")
                return subprocess.CompletedProcess(argv, 0), ""
            for i, run in enumerate(json.loads((batch.root / "plan.json").read_text())["runs"]):
                (batch.root / f"started-{i}").touch()
                if i == 2:
                    return None, "Gradle timed out"
                (batch.root / f"status-{i}").write_text("SUCCESS")
                reports = batch.root / str(i)
                reports.mkdir()
                (reports / "TEST-VTest.xml").write_text(
                    '<testsuite><testcase classname="VTest" name="first"/></testsuite>')

        replayed = []

        def source_run(runner, directory, path, selector, **kwargs):
            replayed.append((selector, kwargs.get("baseline", False)))
            return Run("junit", "pass", "")

        with patch.object(catches, "invoke", hang), patch.object(Runner, "run", source_run):
            plan.prepare()
            for selector in selectors:
                status, _, row = catches.derived_replay(
                    self.repo, test, selector, dict(operator_set="fixture", mutants=edits), {}, cmd,
                    batch=batch, cache=plan.cache)
                self.assertEqual(status, "green", row)
                self.assertTrue(row["baseline"]["isolated"])
                self.assertIn("fallback", row["mutants"][1])
                self.assertEqual("active" in row["mutants"][0], selector == selectors[0])
            self.assertIsNone(plan.replay("pin", selectors[0]))
            annotation = {}
            plan.annotate(annotation, "pin", selectors[0])
            self.assertIn("fallback", annotation)
        self.assertEqual(replayed, [(selectors[0], False), (selectors[1], True),
                                    (selectors[1], False), (selectors[1], False)])

    def java_batch(self, files, *, timeout="120"):
        self.write("settings.gradle", "")
        self.write("build.gradle", """
            plugins { id 'java' }
            repositories { mavenCentral() }
            dependencies {
                testImplementation platform('org.junit:junit-bom:5.11.4')
                testImplementation 'org.junit.jupiter:junit-jupiter'
            }
            test { useJUnitPlatform() }
        """)
        test = Path("src/test/java/VTest.java")
        self.write(str(test), """
            import org.junit.jupiter.api.Test;
            import static org.junit.jupiter.api.Assertions.*;
            class VTest {
                @Test void first() throws Exception {
                    if (V.value() == 4) Thread.sleep(90000);
                    if (V.value() == 5) Runtime.getRuntime().halt(42);
                    assertEquals(3, V.value());
                }
                @Test void later() { assertEquals(3, V.value()); }
            }
        """)
        plan = runtime_faults.Plan(self.repo, self.scratch, dict(os.environ, TQ_GRADLE_TIMEOUT=timeout),
                                   "gradle --offline :test --tests {test}", None, "single")
        edits = []
        for name, source, changes in files:
            path = f"src/main/java/{name}.java"
            text = self.write(path, source).read_text()
            edits.extend(edit(path, text, "3", change) for change in changes)
        for name in ("VTest.first", "VTest.later"):
            batch = plan.register(test, name, edits)
        return batch, edits

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle and JUnit")
    def test_each_task_gets_a_deadline_and_later_results_survive(self):
        batch, edits = self.java_batch([("V", "class V { static int value() { return 3; } }",
                                         ["4", "5", "6"])], timeout="20")
        batch.prepare()
        self.assertFalse(batch.refused)
        for candidate in edits[:2]:
            self.assertIn("single unconfirmed", batch.fallback("VTest.first", candidate["id"]))
        self.assertEqual(batch.control("VTest.later").outcome, "pass")
        for candidate in edits:
            self.assertEqual(batch.result("VTest.later", candidate["id"])["outcome"], "assertion")
        self.assertEqual(batch.result("VTest.first", edits[2]["id"])["outcome"], "assertion")
        self.assertEqual(batch.guarded_compiles, 1)

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle and JUnit")
    def test_diagnostic_removes_only_the_uncompilable_guard(self):
        batch, edits = self.java_batch([
            ("Bad", "class Bad { byte n() { return 3; } }", ["2"]),
            ("V", "class V { static int value() { return 3; } }", ["6"])])
        batch.prepare()
        self.assertEqual(set(batch.refused), {edits[0]["id"]})
        self.assertIn("compile", batch.refused[edits[0]["id"]])
        self.assertEqual(batch.guarded_compiles, 2)
        self.assertEqual(batch.result("VTest.first", edits[1]["id"])["outcome"], "assertion")

    def test_inline_and_smart_cast_sites_have_explicit_fallbacks(self):
        for visibility in ("public", "internal"):
            with self.subTest(visibility=visibility):
                src = f"{visibility} inline fun f() = listOf(3).first()"
                candidate = edit("V.kt", src, "3", "4")
                _, refused = runtime_faults.guard(src, [candidate], self.scratch / "flags")
                self.assertIn("inline", refused.get(candidate["id"], ""))
        for before, code in [
                ("x is String", "if (x is String) return x.length"),
                ("x !is String", "if (x !is String) return 0; return x.length"),
                ("null == x", "if (null == x) return 0; consume(x)"),
                ("require(x != null)", "require(x != null); consume(x)"),
                ("check(x is String)", "check(x is String); return x.length"),
                ("requireNotNull(x)", "requireNotNull(x); consume(x)")]:
            with self.subTest(before=before):
                src = "fun f(x: Any?): Int { " + code + "; return 0 }"
                call = before.startswith(("require", "check"))
                candidate = dict(edit("V.kt", src, before, "Unit" if call else f"!({before})"),
                                 operator="drop-call" if call else "negate-condition")
                _, refused = runtime_faults.guard(src, [candidate], self.scratch / "flags")
                self.assertIn("smart cast", refused.get(candidate["id"], ""))

    @unittest.skipUnless(os.getenv("TQ_RUNTIME_GRADLE"), "needs offline Gradle and JUnit")
    def test_inventory_rejects_changed_signatures_parents_and_annotations(self):
        changes = {
            "Generic": ("java.util.List<String> xs;", "java.util.List<Long> xs;"),
            "Parent": ("extends java.util.ArrayList", "extends java.util.LinkedList"),
            "Contract": ("implements java.io.Serializable", "implements Cloneable"),
            "Annotated": ('@Mark(value={"a","b"})', '@Mark(value={"b","a"})'),
            "Parameter": ('@Mark("first")', '@Mark("second")'),
            "TypeUse": ('@Use("before")', '@Use("after")'),
        }
        self.write("src/main/java/Mark.java", """
            @interface Mark { String[] value(); }
            @java.lang.annotation.Target(java.lang.annotation.ElementType.TYPE_USE)
            @interface Use { String value(); }
        """)
        files = [("V", "class V { static int value() { return 3; } }", ["6"])]
        for name, (before, _) in changes.items():
            parent = before if name in ("Parent", "Contract") else ""
            field = before if name == "Generic" else ""
            annotation = before if name == "Annotated" else ""
            parameter = before if name in ("Parameter", "TypeUse") else ""
            files.append((name, f"{annotation} class {name} {parent} {{ {field} "
                          f"int f({parameter} String s) {{ return 3; }} }}", ["6"]))
        batch, edits = self.java_batch(files)
        rewrite = runtime_faults.guard

        def drift(source, candidates, flags):
            guarded, refused = rewrite(source, candidates, flags)
            change = changes.get(Path(candidates[0]["path"]).stem)
            return (guarded.replace(*change) if change else guarded), refused

        with patch.object(runtime_faults, "guard", drift):
            batch.prepare()
        self.assertEqual(set(batch.refused), {e["id"] for e in edits[1:]}, batch.refused)
        self.assertEqual(batch.guarded_compiles, 2)
        self.assertEqual(batch.result("VTest.first", edits[0]["id"])["outcome"], "assertion")

    def test_membership_and_safe_calls_do_not_establish_smart_casts(self):
        for src, before, after, op in [
                ("fun inSet(x: Int, ids: Set<Int>) = x !in ids", "x !in ids", "false", "negate-condition"),
                ("fun f(x: String?) { if (x == null) print(1); x?.trim() }",
                 "x == null", "x != null", "negate-condition")]:
            candidate = dict(edit("V.kt", src, before, after), operator=op)
            _, refused = runtime_faults.guard(src, [candidate], self.scratch / "flags")
            self.assertFalse(refused)
