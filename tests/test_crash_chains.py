"""Crash provenance must stay within a single exception's expanded trace."""
from pathlib import Path
import importlib.util
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_tq import TqCase
from tq_rules import gradle_adapter


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "requires JVM syntax")
class Chains(TqCase):
    def crash(self, trace):
        self.write("src/Product.kt", "package p\nfun product() = error(\"broken\")")
        candidate = dict(path="src/Product.kt", line=2, target="p.product")
        return gradle_adapter.crash_result(self.repo, Path("test/T.kt"), "p.T.check",
                                           candidate, "java.lang.RuntimeException", trace)[0]

    def test_cause_and_suppressed_have_their_own_shared_tails(self):
        outer = "at p.Wrapper.call(W.kt:1)\nat p.T.check(T.kt:8)\n"
        for label in ("Caused by: ", "\tSuppressed: "):
            with self.subTest(label=label):
                self.assertEqual(self.crash(outer + label + "java.lang.IllegalStateException\n"
                                            "\tat p.ProductKt.product(Product.kt:2)\n\t... 1 more"),
                                 "caught-crash")

    def test_siblings_do_not_share_each_others_frames(self):
        outer = "at p.Wrapper.call(W.kt:1)\n"
        sibling = "\tSuppressed: First\n\t\tat p.T.check(T.kt:8)\n"
        self.assertEqual(self.crash(outer + sibling + "\tSuppressed: Second\n"
                                    "\t\tat p.ProductKt.product(Product.kt:2)\n\t\t... 1 more"), "error")

    def test_custom_file_facade(self):
        self.write("src/Product.kt", '@file:JvmName("Products")\npackage p\nfun product() = error("broken")')
        candidate = dict(path="src/Product.kt", line=3, target="p.product")
        self.assertTrue(gradle_adapter.changed_frame(self.repo, candidate, ("p.Products", "product", "Product.kt", 3)))

    def test_invalid_shared_tail_cannot_reach_the_selected_test(self):
        self.assertEqual(self.crash("at p.T.check(T.kt:8)\nCaused by: Other\n"
                                    "at p.ProductKt.product(Product.kt:2)\n... 2 more"), "error")
