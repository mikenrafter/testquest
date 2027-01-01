"""One active JVM mutation per execution, with a conservative compile fallback."""
import hashlib
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches, gradle_adapter, runtime_faults
from tq_rules.test_runner import Run, Runner


def edit(path, source, before, after):
    blob = source.encode()
    start = blob.index(before.encode())
    return dict(path=path, source_hash=hashlib.sha256(blob).hexdigest(),
                id=hashlib.sha256(after.encode()).hexdigest(), start=start,
                end=start + len(before.encode()), before=before, after=after)


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "requires JVM syntax")
class RuntimeFaults(TqCase):
    def test_nested_mutations_are_independent_versions_of_the_original(self):
        source = 'fun value(x: Int): Boolean = x >= 1\n'
        outer = edit("Value.kt", source, "x >= 1", "false")
        inner = edit("Value.kt", source, ">=", ">")
        text, lines, refused = runtime_faults.guard(source, [outer, inner], self.scratch)
        self.assertFalse(refused)
        self.assertEqual(set(lines.values()), {inner["id"], outer["id"]})
        self.assertEqual(text.count("x >= 1"), 1)
        self.assertEqual(text.count("x > 1"), 1)
        self.assertEqual(text.count('java.io.File'), 2)

    def test_java_method_is_guarded_but_static_initializers_and_signatures_fall_back(self):
        source = "class V { static int v = 1; int f() { return 3; } }"
        edits = [edit("V.java", source, old, new) for old, new in
                 (("1", "2"), ("int f", "long f"), ("3", "4"))]
        text, _, refused = runtime_faults.guard(source, edits, self.scratch)
        self.assertEqual(set(refused), {item["id"] for item in edits[:2]})
        self.assertIn("return 3;", text)
        self.assertIn("return 4;", text)
        self.assertIn(edits[2]["id"], text)
        source = "const val N = 7"
        constant = edit("V.kt", source, "7", "8")
        self.assertIn(constant["id"], runtime_faults.guard(source, [constant], self.scratch)[2])

    def test_batch_compiles_once_and_retries_rejected_guards_individually(self):
        self.git("init", "-q")
        self.write("settings.gradle", "")
        self.write("src/test/kotlin/VTest.kt", """
            import org.junit.Test
            import org.junit.Assert.assertEquals
            class VTest {
                @Test fun value() {
                    // catches: wrong value
                    assertEquals(37, product())
                }
            }
        """)
        product = self.write("src/main/kotlin/V.kt", "fun product(): Int = if (true) 37 else 1\n")
        self.commit("Overlapping edits")
        for reject in (False, True):
            compiles, switches = [], []

            def compile_set(argv, directory, *args, **kwargs):
                source = (directory / product.relative_to(self.repo)).read_text()
                compiles.append(source)
                if reject and "java.io.File" in source:
                    return "rejected", "compiler rejected guarded code"
                return "pass", ""

            def run(runner, directory, *args, **kwargs):
                if not kwargs.get("baseline"):
                    switches.append([part for part in runner.template if part.startswith("-Dtq.fault=")])
                return Run("junit", "pass", "")

            with patch.object(gradle_adapter, "compile_source_set", side_effect=compile_set), \
                    patch.object(Runner, "run", run):
                row, = catches.run(self.repo, False, "./gradlew :test --tests {test}",
                                   candidate_budget=2, runtime_flags=True)
            mutants = row["derived"]["mutants"]
            self.assertEqual(len(mutants), 2)
            self.assertEqual(row["derived"]["survivors"], 2)
            self.assertEqual(len([s for s in compiles if "java.io.File" in s]), 1)
            if reject:
                self.assertEqual(switches, [[], []])
                self.assertTrue(all(m.get("fallback") for m in mutants))
                self.assertEqual(sum(s != product.read_text() for s in compiles), 3)
            else:
                self.assertEqual(switches, [["-Dtq.fault=" + m["id"]] for m in mutants])
        self.assertIn("--runtime-flags", self.tq("catches", "--help"))

    def test_java_patch_and_inline_pin_share_the_guarded_build(self):
        self.git("init", "-q")
        self.write("settings.gradle", "")
        self.write("src/test/java/example/VTest.java", """
            package example;
            import org.junit.Test;
            import static org.junit.Assert.assertEquals;
            public class VTest {
                @Test public void value() {
                    // catches: off by one [patch: increment.patch]
                    assertEquals(3, V.number());
                }
            }
        """)
        self.write("src/main/java/example/V.java", """
            package example;
            class V {
                static int number() {
                    // tq-mutant M-1 constant assumes=A-1 killed-by=example.VTest.value
                    // | return 5;
                    return 3;
                }
            }
        """)
        self.write("increment.patch", """
            --- a/src/main/java/example/V.java
            +++ b/src/main/java/example/V.java
            @@ -5,3 +5,3 @@
                     // | return 5;
            -        return 3;
            +        return 4;
                 }
        """)
        self.commit("Java patch and pin")
        switches = []

        def run(runner, directory, *args, **kwargs):
            if kwargs.get("baseline"):
                return Run("junit", "pass", "")
            switches.append([value for value in runner.template if value.startswith("-Dtq.fault=")])
            return Run("junit", "assertion", "caught")

        with (patch.object(gradle_adapter, "compile_source_set", return_value=("pass", "")) as compile_set,
              patch.object(Runner, "run", run)):
            rows = catches.run(self.repo, False, "./gradlew :test --tests {test}", runtime_flags=True)
        self.assertEqual([row["status"] for row in rows], ["red", "red"], rows)
        self.assertEqual(compile_set.call_count, 1)
        self.assertEqual([len(values) for values in switches], [1, 1])
        self.assertNotEqual(*switches)

    def test_missing_flag_acknowledgement_is_not_a_survivor(self):
        import subprocess
        path = Path("src/test/java/example/VTest.java")

        def invoke(*args, **kwargs):
            self.write("build/test-results/test/TEST-V.xml",
                       '<testsuite><testcase classname="example.VTest" name="value"/></testsuite>')
            return subprocess.CompletedProcess([], 0, "", ""), ""

        with patch.object(catches, "invoke", invoke):
            outcome, detail = gradle_adapter.run(["gradle", ":test", "--tests", "example.VTest.value"],
                                                  self.repo, path, "example.VTest.value", {}, fault="abc")
        self.assertEqual(outcome, "error")
        self.assertIn("confirm", detail)

    def test_compiler_diagnostic_ejects_only_the_bad_arm(self):
        source = "fun value(): Int = 1\n"
        self.write("V.kt", source)
        bad = edit("V.kt", source, "1", "null")
        good = edit("V.kt", source, "1", "2")
        batch = runtime_faults.Batch(self.repo, self.scratch, "./gradlew :test --tests {test}",
                                     Path("src/test/kotlin/VTest.kt"), "example.VTest.value", {}, None)
        batch.candidates = {item["id"]: item for item in (bad, good)}

        def compile_set(argv, directory, *args, **kwargs):
            product = directory / "V.kt"
            for line, text in enumerate(product.read_text().splitlines(), 1):
                if "null" in text:
                    return "rejected", f"e: file://{product}:{line}:1 Wrong type"
            return "pass", ""

        with patch.object(gradle_adapter, "compile_source_set", side_effect=compile_set) as compile_mock:
            batch.prepare()
        self.assertEqual(compile_mock.call_count, 2)
        self.assertEqual(set(batch.refused), {bad["id"]})
        self.assertIn(good["id"], (batch.directory / "V.kt").read_text())

    def test_parallel_unexpressible_pins_restore_isolated_sources(self):
        from threading import Barrier
        self.git("init", "-q")
        self.write("src/test/java/example/VTest.java", """
            package example;
            import org.junit.Test;
            import static org.junit.Assert.assertEquals;
            public class VTest {
                @Test public void value() {
                    assertEquals(3, V.a + V.b);
                }
            }
        """)
        path = Path("src/main/java/example/V.java")
        self.write(str(path), """
            package example;
            class V {
                // tq-mutant M-1 constant assumes=A-1 killed-by=example.VTest.value
                // | static int a = 90;
                static int a = 1;
                // tq-mutant M-2 constant assumes=A-2 killed-by=example.VTest.value
                // | static int b = 90;
                static int b = 2;
            }
        """)
        self.commit("Static field pins")
        rendezvous, directories = Barrier(2, timeout=4), set()

        def run(runner, directory, *args, **kwargs):
            source = (directory / path).read_text()
            active = [line for line in source.splitlines() if "//" not in line and "90" in line]
            if not active:
                return Run("junit", "pass", "")
            self.assertEqual(len(active), 1)
            directories.add(directory)
            rendezvous.wait()
            self.assertEqual(source, (directory / path).read_text())
            return Run("junit", "assertion", "caught")

        with patch.object(Runner, "run", run):
            rows = catches.run(self.repo, False, "./gradlew :test --tests {test}", jobs=2, runtime_flags=True)
        self.assertEqual([(row["pin"], row["status"]) for row in rows], [("M-1", "red"), ("M-2", "red")])
        self.assertEqual(len(directories), 2)

    def test_kotlin_type_diagnostics_have_one_return_per_arm(self):
        source = "fun value(x: Int): Int? = if (x > 0) x else null\n"
        good = edit("Value.kt", source, ">", ">=")
        bad = edit("Value.kt", source, ") x else", ") Unit else")
        text, lines, refused = runtime_faults.guard(source, [good, bad], self.scratch)
        self.assertFalse(refused)
        returns = [n for n, line in enumerate(text.splitlines(), 1) if "return (" in line]
        self.assertEqual([lines.get(line) for line in returns], [good["id"], bad["id"], None])

    def test_synthetic_names_in_original_or_replacement_force_source_replay(self):
        for path, template, variants in (
            ("V.java", "class V { Object f() { %s return null; } }", [
                "class Local {}", "Object x = new Object() {};",
                "Runnable x = () -> {};", "Runnable x = V::call;",
                "switch (state) { case A: break; }",
            ]),
            ("V.kt", "fun f(): Int { %s; return 1 }", [
                "class Local", "val o = object {}", "fun local() = 2",
                "val l = { 1 }", "val r = ::f", "val r = x::f",
                "val fn = fun() = 1", "when (state) { State.A -> 1 }",
            ]),
        ):
            plain = "int x = 1;" if path.endswith(".java") else "val x = 1"
            for variant in variants:
                for before, after in ((plain, variant), (variant, plain)):
                    with self.subTest(path=path, before=before, after=after):
                        source = template % before
                        candidate = edit(path, source, before, after)
                        text, _, refused = runtime_faults.guard(source, [candidate], self.scratch)
                        self.assertEqual(text, source)
                        self.assertIn(candidate["id"], refused)
