"""Exercise C check ownership and compiled fault replay through the CLI."""

import importlib.util
import json
import os
import shutil
import unittest

from test_tq import FIXTURES, TqCase


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "C requires ast-grep-py")
class AstGrepC(TqCase):
    def findings_for(self, filename, *, macros=""):
        path = self.copy(FIXTURES / "c" / filename)
        rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", path.name,
                                  env=dict(os.environ, TQ_C_ASSERT_MACROS=macros)))
        self.assertEqual(rows["findings"], [])
        return [(row["line"], row["rule"]) for row in rows["suppressed"]]

    def test_const_truth(self):
        # why: lint must distinguish literal/reflexive truth from real repeated evaluations.
        # catches: folding every same-looking call, or missing a parenthesized operand or forced truth
        self.assertEqual(self.findings_for("checks_test.c"), [
            (12, "const-truth"), (13, "const-truth"), (14, "const-truth"), (15, "const-truth"),
        ])

    def test_absence_requires_a_reachable_matching_control(self):
        # why: lint must match the actual detector and arguments on a guaranteed path.
        # catches: giving credit to another channel or a control that can be skipped
        self.assertEqual(self.findings_for("absence_test.c"), [
            (9, "absence-no-control"), (14, "absence-no-control"),
        ])

    def test_flow_distinguishes_optional_and_exhaustive_paths(self):
        # why: lint must detect unchecked exits, not just assertions with an if ancestor.
        # catches: treating both arms or do-while as optional, ignoring return or short-circuit paths
        self.assertEqual(self.findings_for("flow_test.c"), [
            (7, "guarded-assert"), (17, "guarded-assert"), (23, "guarded-assert"),
            (33, "guarded-assert"), (38, "guarded-assert"),
        ])

    def test_header_macros(self):
        # why: lint applies C rules in headers and honors explicitly configured macro names.
        # catches: counting an unrelated name prefix or ignoring the custom macro
        defaults = [(12, "no-assert"), (17, "no-assert"),
                    (22, "const-truth"), (23, "const-truth"), (24, "const-truth")]
        self.assertEqual(self.findings_for("macros_test.h"), defaults)
        self.assertEqual(self.findings_for("macros_test.h", macros="VERIFY_SCORE"),
                         [defaults[0], *defaults[2:]])

    @unittest.skipUnless(shutil.which("cc"), "compiled replay requires cc")
    def test_compiled_replay(self):
        # why: catches must distinguish actual runtime evidence from a compiler rejection.
        # catches: treating SIGABRT like an infrastructure error, or counting a build failure as a kill
        self.git("init", "-q")
        self.copy(FIXTURES / "c" / "replay_test.c")
        self.write("product.c", "int calibrate(void) { return 7; }\nint self_check(void) { return 0; }\n")
        self.commit("working C program")
        for patch, source in [
            ("wrong-value.patch", "int calibrate(void) { return 11; }\nint self_check(void) { return 0; }\n"),
            ("broken-build.patch", "int calibrate(void) { return ; }\nint self_check(void) { return 0; }\n"),
            ("exit-seven.patch", "int calibrate(void) { return 7; }\nint self_check(void) { return 7; }\n"),
        ]:
            self.write("product.c", source)
            self.write(patch, self.git("diff", "--", "product.c"))
        self.git("restore", "product.c")
        self.commit("pin named faults")
        rows = json.loads(self.tq(
            "catches", "--engine", "ast-grep", "--repo", self.repo, "--json",
            "--build-cmd", "cc -std=c11 -Werror -DSELECTED={test} replay_test.c product.c -o {test}",
            "--cmd", "./{test}", code=(1,),
        ))
        self.assertEqual([(row["test"], row["description"], row["status"]) for row in rows], [
            ("test_live", "wrong calibration", "red"),
            ("test_live", "compiler rejects the mutant", "error"),
            ("test_hollow", "hollow calibration", "green"),
            ("test_status", "hardware check fails", "red"),
        ])
