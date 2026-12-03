import importlib.util
import json
import shlex
import sys
import unittest

from test_tq import TqCase


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class JavaReplay(TqCase):
    def test_catches_requires_named_junit_evidence(self):
        # why: A short selector can hit another test, and a compile error
        # or zero executed tests cannot prove a Java test caught its fault.
        self.write("RangeTest.java", """
            package checks;
            import org.junit.Test;
            import static org.junit.Assert.assertEquals;

            public class RangeTest {
                @Test public void includesBoundary() {
                    // catches: boundary omitted [patch: boundary.patch]
                    assertEquals(9, Range.boundary());
                }
            }
        """)
        self.write("Range.java", "class Range { static int boundary() { return 9; } }\n")
        self.git("init", "-q")
        self.commit("Add baseline")
        source = self.write("Range.java", "class Range { static int boundary() { return 8; } }\n")
        self.write("boundary.patch", self.git("diff", "--", source.name))
        self.git("restore", "--", source.name)
        self.write("runner.py", """
            import pathlib
            import sys
            mode, selector = sys.argv[1:]
            if selector != "checks.RangeTest.includesBoundary":
                sys.exit("No tests found")
            if "return 9" in pathlib.Path("Range.java").read_text():
                print("OK (1 test)")
                sys.exit(0)
            if mode == "assertion":
                sys.exit("java.lang.AssertionError: expected:<9> but was:<8>")
            if mode == "compile-error":
                sys.exit("Compilation failed")
            print("OK (0 tests)")
        """)
        self.commit("Add boundary fault and runner")
        for scenario, exit_code, outcome in (
            ("assertion", 0, "red"),
            ("compile-error", 2, "error"),
            ("zero-tests", 2, "error"),
        ):
            with self.subTest(scenario=scenario):
                command = shlex.join([sys.executable, "runner.py", scenario, "{test}"])
                rows = json.loads(self.tq("catches", "--engine", "ast-grep", "--cmd", command,
                                          "--json", code=(exit_code,)))
                self.assertEqual([(row["test"], row["status"]) for row in rows],
                                 [("checks.RangeTest.includesBoundary", outcome)])
