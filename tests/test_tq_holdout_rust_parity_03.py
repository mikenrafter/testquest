"""Slice 03 holdouts: Rust behaviour of the regex reader that the ast-grep reader must keep, on inputs the
implementer has not seen. Each runs under both engines and expects the legacy rows of 37676cc."""
import json
import unittest

from test_tq import TqCase
from test_tq_source_reading_ast_grep import ENGINES, HAS_AST_GREP


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class RustParityHoldouts(TqCase):
    def assert_rows(self, name, source, rule, expected):
        path = self.write(name, source)
        for engine in ENGINES:
            with self.subTest(engine=engine):
                report = json.loads(self.tq("lint", "--engine", engine, path.name, "--json", code=(0, 1)))
                rows = [row["line"] for row in report["findings"] + report["suppressed"] if row["rule"] == rule]
                self.assertEqual(rows, expected, report)

    def test_closure_counter_nobody_reads_is_an_absence(self):
        # WHY: a callback's write that the test never reads cannot tell the callback ran.
        # catches: the ast-grep reader missing a `+=` inside a closure body block, or flagging a read RefCell log.
        self.assert_rows("absence.rs", """
            use std::cell::RefCell;
            use std::rc::Rc;

            #[test]
            fn read_shared_log() {
                let log = Rc::new(RefCell::new(Vec::new()));
                let sink = log.clone();
                accept(move |item| sink.borrow_mut().push(item));
                assert_eq!(log.borrow().len(), 1);
            }

            #[test]
            fn unread_counter_in_closure() {
                let mut seen = 0usize;
                let ok = reject(|_| { seen += 2; });
                assert!(ok);
            }
        """, "absence-no-control", [15])

    def test_setup_helper_is_not_a_check_but_a_checking_helper_is(self):
        # WHY: a same-file helper counts as a check only when it asserts.
        # catches: every local helper call counted as a check, or a checking helper ignored.
        self.assert_rows("noassert.rs", """
            fn prepare_fixture() -> Vec<u8> {
                vec![1, 2, 3]
            }

            fn check_total(values: &[u8]) {
                assert_eq!(values.iter().sum::<u8>(), 6);
            }

            #[test]
            fn only_prepares() {
                let values = prepare_fixture();
                let _ = values.len();
            }

            #[test]
            fn checks_through_helper() {
                let values = prepare_fixture();
                check_total(&values);
            }
        """, "no-assert", [10])

    def test_nested_identity_without_edge_whitespace_is_self_derived(self):
        # WHY: squash(squash(x)) equals squash(x) for any trim; only an input with trailing space distinguishes.
        # catches: the nested identity missed, or the distinguishing input flagged too.
        self.assert_rows("codec.rs", """
            fn squash(value: &str) -> &str { value.trim_end() }

            #[test]
            fn squashed() {
                assert_eq!(squash("done"), squash(squash("done")));
                assert_eq!(squash("done  "), squash(squash("done  ")));
            }
        """, "self-derived-expected", [5])


if __name__ == "__main__":
    unittest.main()
