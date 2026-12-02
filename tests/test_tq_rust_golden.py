"""The regex Rust reader, frozen: HEAD under both engines against base 0cd97c3's `--engine legacy` rows.

b246d97 deleted the regex reader, so "legacy and ast-grep agree" now compares the ast-grep reader with itself.
The golden file keeps the regex reader's answers as an oracle. A difference is fine only when the golden file
labels it with `lost: <reason>`, `gained: <reason>`, or `intentional: <reason>`. An unlabelled difference
fails, as does a label that no longer matches a difference.
"""
import unittest

import rust_golden
from rust_golden import ROOT_CHECKOUT, differences, load_golden, unexplained
from test_tq_source_reading_ast_grep import HAS_AST_GREP


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class RegexReaderGolden(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.golden = load_golden()
        golden_rows = {case: body["rows"] for case, body in cls.golden["cases"].items()}
        cls.diffs = {engine: differences(golden_rows, rust_golden.all_rows(ROOT_CHECKOUT, cls.golden["cases"], engine))
                     for engine in ("legacy", "ast-grep")}

    # tq: allow guarded-assert self.diffs always holds both engines (setUpClass)
    def test_every_difference_from_the_regex_reader_is_labelled(self):
        # WHY: S8 entered at b246d97 with the suite green because nothing remembered what the regex reader said.
        #      Every row HEAD loses or gains against it must be a recorded decision.
        # catches: the S6 sibling `+=` read (r3/s6 lost 5, 15), the S7 check inside the writing callback
        #          (r3/s7 gained 5, 34) and the S8 read-outside-a-check rows (r3/s8 gained 4, 12, 20) at 2d4277b;
        #          any future Rust rule change that moves a row without a label.
        for engine, diffs in self.diffs.items():
            with self.subTest(engine=engine):
                self.assertEqual(unexplained(diffs, self.golden["labels"]), [])

    def test_both_engines_give_the_same_rows(self):
        # WHY: invariant: --engine legacy and --engine ast-grep give the same Rust findings.
        # catches: one engine keeping a Rust path the other lost.
        self.assertEqual(self.diffs["legacy"], self.diffs["ast-grep"])


class GoldenLabelRules(unittest.TestCase):
    # WHY: the comparison is only as strict as `unexplained`; a lenient matcher would let every diff through.
    # catches: accepting a missing label, a label for the wrong direction, free-text labels, or stale labels.
    def test_labels_must_match_a_difference_in_direction_and_form(self):
        diffs = [("c", "absence-no-control", 5, "lost"), ("c", "absence-no-control", 6, "gained"),
                 ("c", "no-assert", 7, "gained"), ("c", "no-assert", 8, "lost"), ("c", "no-assert", 9, "gained")]
        labels = [{"case": "c", "rule": "absence-no-control", "line": 5, "label": "lost: the check reads the recorder"},
                  {"case": "c", "rule": "absence-no-control", "line": 6, "label": "lost: the check reads the recorder"},
                  {"case": "c", "rule": "no-assert", "line": 7, "label": "intentional: a reason"},
                  {"case": "c", "rule": "no-assert", "line": 8, "label": "fine"},
                  {"case": "c", "rule": "no-assert", "line": 9, "label": "intentional: "},
                  {"case": "c", "rule": "guarded-assert", "line": 1, "label": "gained: a check can be skipped"},
                  {"case": "c", "rule": "no-assert", "line": 10, "label": "gained: the test has no check"}]
        self.assertEqual(unexplained(diffs + [("c", "no-assert", 10, "gained"), ("d", "no-assert", 1, "lost")], labels), [
            "label lost but row is gained: c absence-no-control line 6",
            "label 'fine' needs a lost, gained or intentional prefix followed by ': <reason>': c no-assert line 8",
            "label 'intentional: ' needs a lost, gained or intentional prefix followed by ': <reason>': c no-assert line 9",
            "unlabelled lost: d no-assert line 1",
            "stale label 'gained: a check can be skipped': c guarded-assert line 1",
        ])

    def test_directional_labels_require_a_reason(self):
        # WHY: a bare direction records a change without explaining why it is acceptable.
        # catches: accepting a bare direction or treating whitespace as a reason.
        diffs = [("c", "no-assert", 1, "lost"), ("c", "no-assert", 2, "gained"),
                 ("c", "no-assert", 3, "gained")]
        labels = [{"case": "c", "rule": "no-assert", "line": 1, "label": "lost"},
                  {"case": "c", "rule": "no-assert", "line": 2, "label": "gained"},
                  {"case": "c", "rule": "no-assert", "line": 3, "label": "gained:  "}]
        self.assertEqual(unexplained(diffs, labels), [
            "label 'lost' needs a lost, gained or intentional prefix followed by ': <reason>': c no-assert line 1",
            "label 'gained' needs a lost, gained or intentional prefix followed by ': <reason>': c no-assert line 2",
            "label 'gained:  ' needs a lost, gained or intentional prefix followed by ': <reason>': c no-assert line 3",
        ])

    def test_every_label_names_a_golden_case(self):
        # WHY: a label on a renamed or dropped case would sit there as an unused exemption until it went stale.
        # catches: typos in case ids that hide behind the stale check only when HEAD happens to differ.
        golden = load_golden()
        self.assertEqual([row["case"] for row in golden["labels"] if row["case"] not in golden["cases"]], [])


if __name__ == "__main__":
    unittest.main()
