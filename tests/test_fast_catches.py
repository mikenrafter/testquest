"""Replay selection and incremental evidence contracts."""
import importlib.util
from pathlib import Path
import unittest
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import catches


class FastCatchesTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        for module in ("app", "model", "other"):
            self.write(f"{module}/test_example.py", f"""
                def test_{module}():
                    # catches: wrong {module}
                    assert True
            """)
        self.write("other/Bad.kt", "// catches: unreadable outside scope")
        self.commit("Three modules")

    def test_scope_filters_scan_inputs_and_unions_overlapping_roots(self):
        with patch.object(catches, "scan_paths", wraps=catches.scan_paths) as scan:
            rows = catches.run(self.repo, False, None,
                               paths=["app", "app/test_example.py", "model/test_example.py"])
        self.assertEqual([row["description"] for row in rows], ["wrong app", "wrong model"])
        self.assertEqual(set(scan.call_args.args[0]),
                         {Path("app"), Path("app/test_example.py"), Path("model/test_example.py")})

    def test_scope_rejects_missing_or_escaping_paths(self):
        for path in ["missing", "..", "/", "../other"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                catches.run(self.repo, False, None, paths=[path])

    def test_help_explains_worker_cost_and_removes_runtime_switch(self):
        help_text = " ".join(self.tq("catches", "--help").split())
        self.assertNotIn("--runtime-flags", help_text)
        self.assertIn("slower", help_text)
        self.assertIn("small modules", help_text)

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "requires JVM syntax")
    def test_parallel_pins_restore_isolated_sources(self):
        from threading import Barrier
        from tq_rules.test_runner import Run, Runner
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
            rows = catches.run(self.repo, False, "./gradlew :test --tests {test}", jobs=2, paths=["src"])
        self.assertEqual([(row["pin"], row["status"]) for row in rows], [("M-1", "red"), ("M-2", "red")])
        self.assertEqual(len(directories), 2)
