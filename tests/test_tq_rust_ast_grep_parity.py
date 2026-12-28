"""Slice 03: the regex Rust reader (rust.py, rust_guard.py) retires, and the legacy engine reads Rust through
the ast-grep Rust analysis (owner Q-32, "all rust parsing" moves off regexes).

How the parity list was settled: the whole suite ran on a remote sandbox with the legacy engine reading Rust through
`ast_grep_lint.parse` (a one-line patch in `source.scan_paths`, on a scratch copy of 37676cc). 27 existing
tests went red. Each is an original test with its full context (file names, Cargo.toml, sibling files), so
none is missing-context noise. Snippet-level differences that turned no original test red are discussed in
red.report.md (slice 03) and have no case here.

Those 27 tests already pin the expected rows under the default engine. `PARITY` re-runs each of them with
`--engine ast-grep` added to every lint/witness/catches call, so one expectation covers both engines: today
the ast-grep runs fail (the gap); after the slice legacy reads Rust through ast-grep, and both pass or fail
together.
"""
import importlib
import json
import subprocess
import sys
import unittest

from test_tq import ROOT, TqCase
from test_tq_source_reading_ast_grep import HAS_AST_GREP, WITHOUT_AST_GREP

ENGINE_COMMANDS = {"lint", "witness", "catches"}

# module.Class -> test methods whose Rust expectations the ast-grep engine misses on 37676cc.
# The trailing note is how the ast-grep run differs (remote sandbox, 2026-12-02); each test keeps its own WHY.
PARITY = {
    # no-assert: helpers, macros and setup calls as checks or non-checks.
    "test_tq_fix1.RustTestShapes": [
        "test_local_checking_helpers_count_but_empty_ones_do_not",         # flags uses_nested too
        "test_production_functions_outside_the_test_module_do_not_count",  # misses closes()
        "test_setup_guards_do_not_make_a_checking_helper",                 # misses reads()
    ],
    "test_tq_gating_r2.GatingRoundTwo": [
        "test_rust_imported_waiter",                    # flags line 4 too
        "test_rust_method_and_macro_evidence",          # flags 19 and 22 too
        "test_rust_only_setup_and_status_are_checked",  # misses 2, 9, 16
    ],
    "test_tq_gating_r3.GatingRoundThree": [
        "test_rust_status_checks_do_not_verify_effects",  # misses 13, 37
    ],
    "test_tq_noassert_round1.NoAssertRoundOne": [
        "test_rust_macro_calls_checking_helper",  # flags 9 too
        "test_rust_same_file_helpers",            # flags 19 too
    ],
    # guarded-assert: loop bounds proven non-empty, and ones that are not.
    "test_tq_install_review.InstallReview": [
        "test_deep_rust_import_adds_no_diagnostic",                # exits 0 with no rows
        "test_rust_loops_over_nonempty_bytes_and_positive_steps",  # flags 8 too
    ],
    "test_tq_loop_guards_r3.LoopGuardsRoundThree": [
        "test_rust_proptest_bounds_and_ignore",  # misses 13
        "test_rust_related_literal_bounds",      # misses 18
    ],
    # absence-no-control: writes through a closure or Cell that nothing reads.
    "test_tq_absence_selfcompare_r1.GatingRules": [
        "test_rust_unobserved_callbacks",  # finds 1 of 5
        # Added in the pivot red (golden table): S6, S7 and S8 rows, both engines.
        "test_rust_sibling_increment_is_not_a_read",
        "test_rust_check_inside_the_writing_callback_observes_the_recorder",
        "test_rust_read_outside_the_writing_callback_counts_without_a_check",
        "test_rust_mutable_arguments_can_observe_callback_recorders",
        "test_rust_macro_tokens_can_observe_callback_recorders",
        "test_rust_callback_state_is_read_in_another_statement",
        "test_rust_callback_writes_still_need_a_separate_read",
    ],
    # const-truth and parse-error: suffixed literals, an unclosed file.
    "test_tq_fix1.ParseErrors": [
        "test_literal_suffix_and_unparsable_files_do_not_stop_the_run",  # one const-truth of two; c_unclosed.rs recovered, not reported
    ],
    # nondistinguishing-literal: an order check through is_sorted().
    "test_tq_final_rounds.FinalRounds": [
        "test_rust_ordering",  # misses 17
    ],
    # missing-witness (tq witness): prop_assume! needs a witness or counter.
    "test_tq.WitnessTests": [
        "test_proptest_assume_requires_a_rust_witness_or_counter",  # no row
    ],
    # self-derived-expected: aliases, composition, constants and literal pins.
    "test_tq_sde_round1.SelfDerivedExpectedRound1": [
        "test_rust_aliases_and_test_local_extractors",  # 17 instead of 21
        "test_rust_composed_oracle",                    # misses 14
        "test_rust_constants_used_by_production",       # misses 18, 19
        "test_rust_transparent_accessors",              # misses 9
    ],
    "test_tq_sde_round2.SelfDerivedExpectedRound2": [
        "test_rust_composition_and_path_pins",          # misses 20, 33
        "test_rust_constant_pins_and_boundary_inputs",  # misses 22
        "test_rust_literal_identity",                   # misses 5, 7
    ],
    "test_tq_sde_round3.SelfDerivedExpectedRound3": [
        "test_rust_coupled_codec",            # misses 7
        "test_rust_empty_direct_parity",      # flags 16 too
        "test_rust_wrapper_and_literal_pin",  # misses 25, 35
    ],
}


class AstGrepEngine:
    """Runs every lint/witness/catches call of the original test under `--engine ast-grep`."""

    def tq(self, *args, **options):
        if args and args[0] in ENGINE_COMMANDS and "--engine" not in args:
            args = (args[0], "--engine", "ast-grep", *args[1:])
        return super().tq(*args, **options)


def original_class(qualified):
    module_name, class_name = qualified.rsplit(".", 1)
    return getattr(importlib.import_module(module_name), class_name)


def parity_cases():
    suite = unittest.TestSuite()
    for qualified, methods in PARITY.items():
        original = original_class(qualified)
        case = unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")(
            type(f"AstGrep{original.__name__}", (AstGrepEngine, original), {"__module__": __name__}))
        suite.addTests(case(method) for method in methods)
    return suite


def load_tests(loader, tests, pattern):
    # WHY: one expectation for both engines on every Rust behaviour the engines split on today (brief item 3).
    # catches: the regex reader's Rust findings lost or changed when legacy reads Rust through ast-grep.
    tests.addTests(parity_cases())
    return tests


class ParityTableTests(unittest.TestCase):
    # WHY: PARITY is data; a renamed original or a typo would only surface as an error at run time, and an
    #      entry whose class bypasses TqCase.tq would run under legacy and prove nothing.
    # catches: a stale or misspelled entry; an engine switch that leaves the command line unchanged.
    def test_every_parity_entry_is_a_tq_test_and_the_switch_adds_the_engine(self):
        for qualified, methods in PARITY.items():
            original = original_class(qualified)
            self.assertTrue(issubclass(original, TqCase), qualified)
            for method in methods:
                with self.subTest(test=f"{qualified}.{method}"):
                    self.assertTrue(callable(getattr(original, method, None)))

        class Recorder:
            def tq(self, *args, **options):
                return args

        class Switched(AstGrepEngine, Recorder):
            pass

        switched = Switched()
        self.assertEqual(switched.tq("lint", "a.rs", "--json"), ("lint", "--engine", "ast-grep", "a.rs", "--json"))
        self.assertEqual(switched.tq("witness", "a.rs"), ("witness", "--engine", "ast-grep", "a.rs"))
        self.assertEqual(switched.tq("lint", "--engine", "legacy", "a.rs"), ("lint", "--engine", "legacy", "a.rs"))
        self.assertEqual(switched.tq("risk", "--repo", "."), ("risk", "--repo", "."))


class MissingAstGrepRustTests(TqCase):
    """Without ast-grep-py the legacy engine has no Rust reader left; every Rust file must say it was not
    checked. Python keeps working (pinned in test_tq_source_reading_ast_grep)."""

    def run_without_ast_grep(self, *args):
        return subprocess.run([sys.executable, "-I", "-c", WITHOUT_AST_GREP, str(ROOT / "tq"), *args],
                              cwd=self.repo, capture_output=True, text=True, timeout=60)

    def test_catches_reports_missing_rust_parser(self):
        self.git("init", "-q")
        self.write("tests/results.rs", """#[test]
            fn result() {
                // catches: wrong result [patch: result.patch]
                assert_eq!(calculate(), 4);
            }
        """)
        self.commit("Add replay note")
        result = self.run_without_ast_grep("catches", "--repo", ".", "--json")
        self.assertEqual(result.returncode, 3, result)
        rows = json.loads(result.stdout)
        self.assertEqual([(row["path"], row["status"]) for row in rows],
                         [("tests/results.rs", "inconclusive")])
        self.assertIn("ast-grep", rows[0]["detail"])
        self.assertNotIn("Traceback", result.stderr)

    def test_log_lint_reports_missing_rust_parser_without_writing_entries(self):
        self.git("init", "-q")
        self.write("tests/results.rs", "#[test]\nfn result() { assert_eq!(calculate(), 4); }\n")
        self.commit("Add Rust test")
        self.write("tests/results.rs", "#[test]\nfn result() { assert_eq!(calculate(), 5); }\n")
        ledger = self.repo / "lint.jsonl"
        result = self.run_without_ast_grep("log", "lint", "--since", "HEAD", "--ledger", str(ledger),
                                           "tests/results.rs")
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("ast-grep", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(ledger.exists())

    def test_every_rust_file_fails_loudly_without_ast_grep(self):
        # WHY: brief item 4 (slice 03): once rust.py is gone, a missing package must not turn any Rust rule into
        #      a silent pass. HEAD already reports source-reading as unable to run (owner Q-31) but runs every
        #      other rule through the regex reader, so empty.rs gets a no-assert row and clean.rs only a
        #      source-reading error. After the slice no reader is left: each Rust file must carry only errors
        #      naming ast-grep, and one of them must cover more than source-reading.
        # catches: a regex fallback kept for the other rules (a no-assert row on empty.rs); Rust files skipped
        #          (exit 0, no row); only source-reading saying it could not run; a traceback instead of rows.
        self.write("tests/clean.rs", """
            #[test]
            fn adds() {
                assert_eq!(widgets::add(2, 3), 5);
            }
        """)
        self.write("tests/empty.rs", """
            #[test]
            fn renders() {
                let _ = widgets::render();
            }
        """)
        self.write("test_add.py", """
            from add import add

            def test_adds():
                assert add(2, 3) == 5
        """)
        result = subprocess.run([sys.executable, "-I", "-c", WITHOUT_AST_GREP, str(ROOT / "tq"), "lint", ".",
                                 "--json"], cwd=self.repo, capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.strip(), result.stderr)
        rows = json.loads(result.stdout)["findings"]
        for path in ("tests/clean.rs", "tests/empty.rs"):
            with self.subTest(path=path):
                said = [row for row in rows if row["path"] == path]
                self.assertTrue(said, result.stdout)
                self.assertEqual([row for row in said if row["level"] != "error" or not (
                    "ast-grep" in row["message"].lower() or "ast_grep" in row["message"])], [], result.stdout)
                self.assertNotEqual({row["rule"] for row in said}, {"source-reading"}, result.stdout)
        self.assertEqual([row for row in rows if row["path"] == "test_add.py"], [], result.stdout)


if __name__ == "__main__":
    unittest.main()
