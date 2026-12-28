"""Exercise the optional parser through lint and changed-test inventory."""
import importlib.util
import json
import subprocess
import sys
import unittest

from test_tq import ROOT, TqCase


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class AstGrepLint(TqCase):
    def lint_rows(self, *paths):
        rows = self.tq("lint", "--engine", "ast-grep", "--json", *paths, code=(0, 1))
        return [(row["line"], row["rule"]) for row in json.loads(rows)["findings"]]

    def rust_tree(self, path):
        result = subprocess.run([sys.executable, "-c", """
import json
import sys
from pathlib import Path
from tq_rules.ast_grep import Syntax, query, syntax_errors

source = Path(sys.argv[1]).read_text()
syntax = Syntax.parse(source, "rust")

def body_text(closure):
    span = closure.field("body").range()
    return syntax.source[span.start.index:span.end.index]

print(json.dumps({
    "errors": syntax_errors(syntax.root, missing=True),
    "bodies": [body_text(node) for node in query(syntax.root, "closure_expression")],
    "comments": [[comment.line, comment.column, comment.text] for comment in syntax.comments()],
    "strings": [node.text() for node in query(syntax.root, "raw_string_literal")],
}))
""", str(path)], cwd=ROOT, check=True, capture_output=True, text=True)
        return json.loads(result.stdout)

    def test_dart_uses_the_configured_grammar_when_ast_grep_bundles_one(self):
        # why: The configured Dart grammar has a sibling-based expression shape used by the adapter.
        # catches: A newly bundled Dart grammar shadowing the explicitly registered library.
        import os
        if not os.environ.get("TQ_DART_GRAMMAR"):
            self.skipTest("Dart requires TQ_DART_GRAMMAR")
        sys.path.insert(0, str(ROOT))
        from tq_rules.ast_grep import Syntax
        from tq_rules.ast_grep_dart_syntax import register_grammar
        register_grammar()
        root = Syntax.parse("void main() { work(); }", "dart").root
        self.assertEqual(root.kind(), "source_file")
        self.assertEqual([node.kind() for node in root.children()],
                         ["function_signature", "function_body"])

    def test_queries_filter_only_kinds_known_in_another_supported_grammar(self):
        # why: Shared query alternatives may name a valid kind absent from the current grammar.
        # catches: New ast-grep releases rejecting a cross-language query or hiding a misspelt kind.
        sys.path.insert(0, str(ROOT))
        from ast_grep_py import SgRoot
        from tq_rules.ast_grep import query
        root = SgRoot("def value():\n    return 37\n", "python").root()
        nodes = query(root, "function_definition", "function_item")
        self.assertEqual([node.kind() for node in nodes], ["function_definition"])
        self.assertEqual(query(root, "function_item"), [])
        with self.assertRaisesRegex(ValueError, "Unknown syntax kind: function_definitoin"):
            query(root, "function_definition", "function_definitoin")

    def test_literal_query_kinds_exist_in_a_supported_grammar(self):
        # why: Dead alternatives and typos must not silently disappear from shared queries.
        # catches: Filtering a kind that no supported grammar understands.
        import ast
        sys.path.insert(0, str(ROOT))
        from tq_rules.ast_grep import supported_kind
        checked = 0
        for path in (ROOT / "tq_rules").glob("*.py"):
            for call in ast.walk(ast.parse(path.read_text())):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id == "query"):
                    continue
                for argument in call.args[1:]:
                    pending = [argument]
                    while pending:
                        part = pending.pop()
                        if isinstance(part, ast.IfExp):
                            pending.extend((part.body, part.orelse))
                        elif isinstance(part, ast.Constant) and isinstance(part.value, str):
                            checked += 1
                            self.assertTrue(supported_kind(part.value),
                                            f"{path.name}:{call.lineno}: {part.value}")
                        else:
                            pending.extend(ast.iter_child_nodes(part))

        self.assertGreater(checked, 0, "the queries must contain at least one literal kind")
    def test_rust_operand_reparse_and_template_locations(self):
        # WHY: the commas in turbofish and closures belong to the first operand.
        # catches: splitting macro arguments at a generic parameter or closure comma
        path = self.write("checks.rs", '''
            #[cfg(test)]
            mod tests {
                use proptest::prelude::*;
                proptest! {
                    #[test]
                    fn two_strategies(a in 0..4, b in 1..5) {
                        let _emoji = "🧪";
                        prop_assert_eq!(project::<A, B>(a, |x, y| x + y), project::<A, B>(a, |x, y| x + y));
                        prop_assert_eq!(project::<A, B>(a, |x, y| x + y), project::<A, B>(b, |x, y| x + y));
                    }
                }
            }
        ''')
        self.assertEqual(self.lint_rows(path.name), [(8, "self-compare")])

    def test_rust_closure_parameters_and_body_keep_their_boundaries(self):
        # why: The Rust grammar can read a closing pipe as the start of an or-pattern
        # and lose later tests or report spurious syntax errors.
        # catches: Ignoring errors or repairing only explicitly typed block closures.
        source = self.write("closures.rs", '''
            fn exercise() {
                let typed = move |
                    (left, right): (u32, u32),
                    bias: u32, // 🦀 Keep this comment and its source range.
                | -> u32 {
                    left + right + bias
                };
                let applied = use_two(1, || 2);
                let nested = apply(1, |x,| move |y,| x + y);
                let bits = |x,| x | 1;
                let pattern = |(1 | 2, y),| y;
                let untouched = r#",| and ||"#;
            }

            #[test]
            fn checks_the_next_function() {
                assert_eq!(sum(2, 3), sum(2, 3));
            }

            #[test]
            fn checks_inside_a_closure() {
                run(|value,| assert_eq!(value, value));
            }
        ''')
        tree = self.rust_tree(source)
        self.assertEqual(tree["errors"], [])
        self.assertEqual(tree["bodies"], [
            "{\n        left + right + bias\n    }",
            "2", "move |y,| x + y", "x + y", "x | 1", "y", "assert_eq!(value, value)",
        ])
        self.assertEqual(tree["comments"], [[4, 19, "🦀 Keep this comment and its source range."]])
        self.assertEqual(tree["strings"], ['r#",| and ||"#'])
        self.assertEqual(self.lint_rows(source.name), [(17, "self-compare"), (22, "self-compare")])

    def test_rust_repairs_every_trailing_comma_closure_in_one_expression(self):
        # why: Repairing one closure can expose the next one in the same call, chain or macro.
        # catches: Collecting repair candidates only once, or rejecting the `_` parameter.
        source = self.write("chains.rs", '''
            fn exercise() {
                let chain = v.iter().map(|x,| x + 1).filter(|y,| *y > 0);
                let call = foo(|a,| a, |b,| b + 1, |c| c);
                let pair = (|p,| p, |q,| q);
                let wild = |_,| 1;
                let typed = |a: i32, _,| a;
            }
        ''')
        tree = self.rust_tree(source)
        self.assertEqual(tree["errors"], [])
        self.assertEqual(tree["bodies"], ["x + 1", "*y > 0", "a", "b + 1", "c", "p", "q", "1", "a"])
        tests = self.write("chain_tests.rs", '''
            #[test]
            fn second_closure_in_a_call() {
                foo(|a,| a, |b,| assert_eq!(b, b), |c| c);
            }

            #[test]
            fn closures_in_both_operands() {
                assert_eq!(apply(|x,| x + 1), apply(|x,| x + 1));
            }

            #[test]
            fn wildcard_closure_in_a_call() {
                foo(|_,| assert_eq!(x, x), |y| y);
            }

            #[test]
            fn wildcard_closures_in_both_operands() {
                assert_eq!(apply(|_,| 1), apply(|_,| 1));
            }
        ''')
        self.assertEqual(self.lint_rows(tests.name), [
            (3, "self-compare"), (8, "self-compare"), (13, "self-compare"), (18, "self-compare"),
        ])

    def test_rust_malformed_closures_stay_syntax_errors(self):
        # why: Padding a comma must not turn invalid closure syntax into a valid tree.
        # catches: Repairing a closure that ends without a parameter, or reading swallowed code as
        # parameters without an error.
        for closure in ("|,| 1", "|x,,| x", "|x, ,| x", "|mut,| 1", "|ref,| 1", "|x, mut,| x",
                        "|,| a(x, x), |y| y", "foo(|mut,| a(x, x), |y| y)"):
            with self.subTest(closure=closure):
                source = self.write("malformed.rs", "fn f() { let c = " + closure + "; }\n")
                self.assertEqual(self.rust_tree(source)["errors"], [1])
                self.assertEqual(self.lint_rows(source.name), [(1, "parse-error")])

    def test_rust_closure_commas_keep_every_call_argument(self):
        # why: A trailing parameter comma must not change how many arguments a call has.
        # catches: Removing an argument separator and hiding the assertion in a later argument.
        source = self.write("arguments.rs", '''
            fn f<A: Fn(i32) -> i32, B: Fn(i32) -> C, C: Fn(i32), D: Fn(i32)>(a: A, b: B, d: D) {
                a(1);
                b(2)(3);
                d(4);
            }
            fn ready() -> bool { true }

            #[test]
            fn t() {
                f(|x,| x, move |x,| move |y,| assert_eq!(y,y), |z| assert_eq!(z,z));
                assert!(ready());
            }
        ''')
        tree = self.rust_tree(source)
        self.assertEqual(tree["errors"], [])
        self.assertEqual(tree["bodies"], ["x", "move |y,| assert_eq!(y,y)", "assert_eq!(y,y)", "assert_eq!(z,z)"])
        self.assertEqual(self.lint_rows(source.name), [(10, "self-compare")])

    def test_rust_three_trailing_comma_closures_in_one_call(self):
        # why: Each closure in a call can end with a trailing parameter comma.
        # catches: Stopping after the first closure and reporting valid Rust as a parse error.
        source = self.write("three.rs", '''
            fn take3(a: impl Fn(i32) -> i32, b: impl Fn(i32) -> i32, c: impl Fn(i32) -> i32) -> i32 {
                a(1) + b(2) + c(3)
            }
            fn ready() -> bool { true }
            #[test]
            fn t() {
                take3(|x,| x, |x,| x, |x,| x);
                assert!(ready());
                assert_eq!(take3(|x,| x, |x,| x, |x,| x), take3(|x,| x, |x,| x, |x,| x));
            }
        ''')
        tree = self.rust_tree(source)
        self.assertEqual(tree["errors"], [])
        self.assertEqual(tree["bodies"], ["x"] * 3)
        self.assertEqual(self.lint_rows(source.name), [(9, "self-compare"), (9, "self-derived-expected")])

    def test_rust_expression_assertion_that_cannot_reparse_is_a_parse_error(self):
        # why: An assertion whose operands tq cannot read must not pass lint silently.
        # catches: Recording an unreadable assert_eq! as incomplete without a gating finding.
        for macro in ("assert!", "assert_eq!", "assert_ne!", "debug_assert!", "debug_assert_eq!",
                      "debug_assert_ne!", "prop_assert!", "prop_assert_eq!", "prop_assert_ne!"):
            with self.subTest(macro=macro):
                source = self.write("unreadable.rs", f'''
                    #[test]
                    fn t() {{
                        assert!(ready());
                        {macro}(count(&[1, 2]) 2, 2);
                    }}
                ''')
                self.assertEqual(self.lint_rows(source.name), [(4, "parse-error")])

    def test_rust_pattern_operand_assertions_are_not_parse_errors(self):
        # why: The second operand of assert_matches! is a pattern, which call arguments cannot hold.
        # catches: Turning every unreadable assertion into a parse error, including valid patterns.
        source = self.write("patterns.rs", '''
            macro_rules! assert_matches {
                ($value:expr, $pat:pat) => { assert!(matches!($value, $pat)) };
            }
            struct Foo { n: i32 }
            #[test]
            fn t() {
                let x = Foo { n: 1 };
                assert_matches!(x, Foo { .. });
                debug_assert_matches!(x, Foo { n: 1 | 2 });
                prop_assert_matches!(x, Foo { .. } if x.n > 0);
                assert_eq!(x.n, x.n);
            }
        ''')
        self.assertEqual(self.lint_rows(source.name), [(11, "self-compare")])

    def lint_findings(self, name, code=(0,)):
        """Findings as (line, rule, level, message). The exit status must be one of `code`."""
        rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", name, code=code))["findings"]
        return [(row["line"], row["rule"], row["level"], row["message"]) for row in rows]

    def test_rust_let_form_assertions_get_one_advisory_and_do_not_gate(self):
        # why: tq does not read assert2's `let` form, so it says so instead of vouching for or rejecting it.
        # catches: Parsing the let condition by hand, which gates valid forms and passes malformed ones silently.
        advisory = (3, "let-form-unchecked", "advisory", "advisory: assert2 let-form not checked")
        forms = (
            "assert2::assert!(let _);", "assert2::assert!(let _ = );", "assert2::assert!(let);",
            "assert2::assert!(let Some(x) = Some(1) || x > 0);",
            "assert2::assert!(let Flags { ready: true, .. } = Flags { ready: checked && enabled, text: \"\" });",
            "assert2::assert!(let Flags { text: \"&&\", .. } = flags(), \"operator\");",
            "assert2::assert!(let Flags { ready, .. } = Flags { ready: enabled, text: \"\" } && ready);",
            "assert!(let Some(x) = foo());", "debug_assert!(let Ok(_) = foo());",
            "assert2::assert!(let [a, ..] = items());",
            "assert!(let Some(x) = foo(), \"no value from {}\", \"foo\");",
            "assert2::assert!(let Some(x) = Some(1), /* no message */);",
            "assert2::assert!(let Some(x) = Some(42) && let Some(y) = Some(x + 1));",
            "assert!(let Some(x) = foo() && x > 1, \"chained {}\", x);",
            "assert2::assert!(let true = (true || false));",
            "prop_assert!(let Some(x) = foo());", "std::assert!(let _);", "core::debug_assert!(let Some(x) = foo());",
            "assert_eq!(let, let);", "assert!(let == 1);", "debug_assert!(let = foo());",
            "assert2::assert!(let Some(x): Option<i32> = Some(1));",
            "assert2::assert!(let Some(x) = Some(1) else { return; });",
            "assert2::assert!(let Some(x) = Some(1), ,);",
        )
        for form in forms:
            with self.subTest(form=form):
                source = self.write("let_form.rs", f"#[test]\nfn t() {{\n    {form}\n}}\n")
                self.assertEqual(self.lint_findings(source.name), [advisory])

    def test_rust_let_form_advisory_names_each_assertion_and_leaves_other_assertions_alone(self):
        # why: Each unchecked assertion is reported at its own line, and a name that merely starts with `let` is not one.
        # catches: Combining advisories from different lines or treating `letter()` as a let condition.
        source = self.write("let_forms.rs", '''
            #[test]
            fn t() {
                assert2::assert!(let Some(x) = foo());
                assert!(letter() == letter());
                assert2::assert!(let _);
            }
        ''')
        message = "advisory: assert2 let-form not checked"
        self.assertEqual(self.lint_findings(source.name, code=(1,)), [
            (3, "let-form-unchecked", "advisory", message),
            (4, "self-compare", "error", "Assertion compares the same expression on both sides."),
            (5, "let-form-unchecked", "advisory", message)])
        self.assertIn("let_forms.rs:3 let-form-unchecked advisory: assert2 let-form not checked",
                      self.tq("lint", "--engine", "ast-grep", source.name, code=(1,)))

    def test_rust_recovered_zero_width_leaves_are_parse_errors(self):
        # why: Error recovery fills a missing type or semicolon with a zero-width leaf and leaves no ERROR node.
        # catches: Accepting a zero-width leaf by its kind instead of by the valid context it sits in.
        statements = ("assert!(accepts(|x: &,| true));", "assert!(ready::<,>());", "assert!({ let _ = 1 });",
                      "assert!(ready::<u8,>() && size::<Vec<,>>() > 0);", "let r: & = &1;",
                      "let v: Vec<,> = Vec::new();", "let _ = 1")
        for statement in statements:
            with self.subTest(statement=statement):
                source = self.write("recovered.rs", f"#[test]\nfn t() {{\n    assert!(ready());\n    {statement}\n}}\n")
                self.assertEqual(self.lint_rows(source.name), [(4, "parse-error")])
        for item in ("struct S<,>;", "fn g(x: &) {}", "fn g() -> & { &1 }", "fn g<,>() {}", "impl S<,> {}",
                     "fn g<T>() where (,): Into<()> {}"):
            with self.subTest(item=item):
                source = self.write("recovered.rs", f"{item}\n#[test]\nfn t() {{\n    assert!(ready());\n}}\n")
                self.assertEqual(self.lint_rows(source.name), [(1, "parse-error")])

    def test_rust_names_that_only_later_editions_reserve_are_readable(self):
        # why: `async`, `await` and `dyn` are plain identifiers in Rust 2015, and tq has no edition input.
        # catches: Reporting every strict keyword read as a name as a parse error, which rejects valid 2015 code.
        for word in ("async", "await", "dyn"):
            with self.subTest(word=word):
                source = self.write(f"edition_2015_{word}.rs",
                                    f"#[test]\nfn counts() {{\n    let {word} = true;\n    assert!({word});\n}}\n")
                self.assertEqual(self.lint_rows(source.name), [])

    def test_rust_root_qualified_callee_keeps_its_root_for_helper_lookup(self):
        # why: `::std::dbg!` names the standard macro even when the file defines its own `mod std`.
        # catches: Dropping the leading `::`, which lets a local `std::dbg!` helper's assertion count for the call.
        source = self.write("shim.rs", '''
            mod std {
                macro_rules! dbg {
                    ($x:expr) => { assert!($x != 0) };
                }
            }
            #[test]
            fn observed() {
                ::std::dbg!(0);
            }
        ''')
        self.assertEqual(self.lint_rows(source.name), [(7, "no-assert")])

    @unittest.expectedFailure
    def test_rust_root_qualified_standard_assertion_is_a_known_gap(self):
        # why: `::std::assert_eq!` is a real assertion, but tq reads the leading root as part of an unknown path.
        # catches: Nothing yet. This marks the gap left when the global-path widening was reverted; it starts
        # passing, and fails as an unexpected success, once root-qualified macros are recognised as assertions.
        source = self.write("standard.rs", "#[test]\nfn t() {\n    ::std::assert_eq!(0, 1);\n}\n")
        self.assertEqual(self.lint_rows(source.name), [])

    def test_rust_empty_raw_strings_in_assertions_are_readable(self):
        # why: A raw string's empty content is a zero-width leaf in valid Rust.
        # catches: Rejecting the reparsed assertion arguments, or the whole file in the pin parser.
        source = self.write("raw_empty.rs", '''
            #[test]
            fn t() {
                assert_eq!(render(), r#""#);
                assert!(render() == r"");
                assert_eq!(render(), br"");
                assert_eq!(render(), br#""#);
                assert_eq!(render(), cr"");
                assert_eq!(render(), cr#""#);
                assert_eq!(get_items(), vec![r""]);
                prop_assert_eq!(foo(x), r#""#);
                for x in vec![r""] { assert!(valid(x)); }
                assert_eq!(x, x);
            }
        ''')
        self.assertEqual(self.lint_rows(source.name), [(12, "self-compare")])
        result = subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from tq_rules.pinned_mutants import parse_error, syntax_tree

path = Path(sys.argv[1])
source = path.read_text()
print(repr(parse_error(source, path, syntax_tree(source, path))))
""", str(source)], cwd=ROOT, check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "''")

    def test_rust_empty_generics_and_eof_doc_comments_are_valid(self):
        # why: Empty type lists and a doc comment that ends the file leave zero-width leaves in valid Rust, and a
        # lifetime, raw identifier or `#[unsafe(...)]` spells a keyword as a name.
        # catches: Reporting every zero-width leaf as a parse error instead of only a missing name.
        generics = self.write("generics.rs", '''
            fn f<>() {}
            struct S<>;
            impl<> S {}
            #[test]
            fn t() {
                f::<>();
                let v = Vec::<>::new();
                assert_eq!(Vec::<>::new().len(), 0);
                let w: Vec<> = Vec::new();
                assert!(S::<> {}.ok() && f::<>() == ());
                assert_eq!(v, v);
            }
            trait T<> {}
            enum E<> {}
            fn g<>() where {}
            fn h<T>() -> &'static str where T:, [(); 4]:, { let r#let = ""; r#let }
            fn i() where (): Into<()> {}
            #[unsafe(no_mangle)]
            pub extern "C" fn exported() {}
        ''')
        outer = self.repo / "outer.rs"
        outer.write_text("#[test]\nfn t() { assert!(ready()); }\n///")
        inner = self.repo / "inner.rs"
        inner.write_text("//!")
        self.assertEqual(self.lint_rows(generics.name, outer.name, inner.name), [(11, "self-compare")])

    def test_common_rules_and_suppression(self):
        # WHY: an empty iterator and an independently demonstrated recorder differ.
        # catches: treating an unknown iterator as nonempty or sharing controls by verb alone
        python = self.write("test_cases.py", '''
            @mark.parametrize("seed", (1, 2))
            def test_no_assertion(seed):
                consume(seed)

            def test_may_skip():
                for x in fetch():
                    assert valid(x)

            def test_known_nonempty():
                for x in range(2, -1, -1):
                    assert valid(x)

            def test_constant():
                assert ready() or True
                assert ready() or True  # tq: allow const-truth tests the exception parser

            def test_uncontrolled():
                errors = []
                accept(errors.append)
                unrelated = []
                report(unrelated.append)
                assert unrelated
                assert not errors

            def test_controlled():
                errors = []
                accept(errors.append)
                positive = []
                accept(positive.append)
                assert positive
                assert not errors
        ''')
        rust = self.write("checks.rs", '''
            #[rstest]
            #[case(1)]
            fn no_assertion(#[case] seed: i32) {
                consume(seed);
            }

            #[test]
            fn may_skip() {
                for x in fetch() {
                    assert!(valid(x));
                }
            }

            #[test]
            fn known_nonempty() {
                for x in [1, 2].into_iter().map(transform) {
                    assert!(valid(x));
                }
            }

            #[test]
            fn constant() {
                assert!(ready() || true);
                assert!(ready() || true); // tq: allow const-truth tests the exception parser
            }
        ''')
        self.assertEqual(self.lint_rows(python.name), [
            (2, "no-assert"), (5, "guarded-assert"), (14, "const-truth"), (23, "absence-no-control"),
        ])
        self.assertEqual(self.lint_rows(rust.name), [
            (3, "no-assert"), (8, "guarded-assert"), (23, "const-truth"),
        ])

    def test_inherited_checks_and_loop_exits(self):
        # WHY: a base-class helper verifies the result, but break can bypass a loop check.
        # catches: ignoring inherited checks or proving execution from a nonempty input alone
        python = self.write("test_inherited.py", """
            class Case:
                def verify(self, received):
                    self.assertEqual(received, 42)

            class Test(Case):
                def test_reads(self):
                    self.verify(read())
        """)
        rust = self.write("checks.rs", """
            #[test]
            fn skip_after_break() {
                for item in [1] {
                    if skip(item) { break; }
                    assert!(valid(item));
                }
            }
        """)
        self.assertEqual(self.lint_rows(python.name), [])
        self.assertEqual(self.lint_rows(rust.name), [(2, "guarded-assert")])

    def test_fixture_loading_is_not_an_outcome_check(self):
        # WHY: an unreadable fixture can abort setup without checking the outcome.
        # catches: counting a loader's fallback panic as evidence for its callers
        path = self.write("checks.rs", """
            fn fixture() -> String {
                std::fs::read_to_string("input").unwrap_or_else(|_| panic!("missing input"))
            }

            #[test]
            fn output_is_only_printed() {
                println!("{}", layout_of(fixture()));
            }

            #[test]
            fn all_reported_rows_are_valid() {
                for row in parse(fixture()) {
                    assert!(valid(row));
                }
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(6, "no-assert"), (11, "guarded-assert")])

    def test_since_inventories_the_deletion_side(self):
        # WHY: deleting the only check leaves the function line outside the new hunk.
        # catches: selecting only tests that intersect new lines
        self.git("init", "-q")
        filename = "checks.rs"
        self.write(filename, """
            mod scoped {
                #[test]
                fn former_check() {
                    let state = prepare();
                    assert!(state.is_valid());
                }
                #[test]
                fn other() { prepare(); }
            }
        """)
        self.commit("Fixture with a check")
        self.write(filename, """
            mod scoped {
                #[test]
                fn former_check() {
                    let state = prepare();
                }
                #[test]
                fn other() { prepare(); }
            }
        """)
        self.assertEqual(self.lint_rows("--since", "HEAD"), [(3, "no-assert")])

    def test_python_fixture_cardinality(self):
        # why: agentpace and mstack iterate imported tables and destructured fixture rows.
        # catches: dropping cardinality at an import alias, tuple target or literal default
        self.write("fixtures.py", """
            AXES = ('left', 'right')
            GAPS = ()
        """)
        path = self.write("test_axes.py", """
            import fixtures as cases

            class TestAxes:
                ladder = (('left', (1, 2)), ('right', (3, 4)))

                def test_ladder(self):
                    for axis in cases.AXES:
                        for label, expected in self.ladder:
                            for value, want in zip(expected, (5, 6), strict=True):
                                assert measure(axis, label, value) == want

                def test_unknown(self):
                    for axis in cases.GAPS:
                        assert measure(axis)
        """)
        self.assertEqual(self.lint_rows(path.name), [(12, "guarded-assert")])

    def test_rust_fixture_cardinality(self):
        # why: fixed lengths drive the pairwise hashes in diff-core and Polara menu checks.
        # catches: losing literal return, associated constants or destructured field sizes
        self.write("Cargo.toml", '[package]\nname = "fixture"\nversion = "0.1.0"\n')
        self.write("src/lib.rs", "pub mod tables;")
        self.write("src/tables.rs", """
            pub struct Menu;
            impl Menu { pub const ITEMS: [i32; 2] = [3, 4]; }
            pub fn samples() -> Vec<(&'static str, [i32; 2])> {
                vec![("title", [1, 2]), ("pause", [3, 4])]
            }
        """)
        path = self.write("tests/layout.rs", """
            use fixture::tables::{Menu, samples};
            #[test]
            fn layout() {
                for cursor in 0..Menu::ITEMS.len() {
                    for (name, ranks) in samples() {
                        for rank in ranks {
                            assert_eq!(read(name, rank), cursor);
                        }
                    }
                }
            }

            #[test]
            fn no_pair() {
                let values = vec![9];
                for i in 0..values.len() {
                    for j in i + 1..values.len() { assert_ne!(values[i], values[j]); }
                }
            }
        """)
        self.assertEqual(self.lint_rows("tests/layout.rs"), [(14, "guarded-assert")])

    def test_projected_proptest_fixture(self):
        # why: diff-core maps a generated nonempty input vector to IR before iterating.
        # catches: losing cardinality through a reference or map/collect, or assuming every strategy is nonempty
        path = self.write("graph.rs", """
            proptest! {
                #[test]
                fn positive(files in prop::collection::vec(parse_strategy(), 1..5)) {
                    let ir: Vec<_> = files.iter().map(IrFile::from).collect();
                    for file in &ir { prop_assert!(graph.has(file)); }
                }

                #[test]
                fn maybe_empty(files in prop::collection::vec(parse_strategy(), 0..5)) {
                    let ir: Vec<_> = files.iter().map(IrFile::from).collect();
                    for file in &ir { prop_assert!(graph.has(file)); }
                }
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(9, "guarded-assert")])

    def test_artifact_absence_and_filtered_inventory(self):
        # why: a direct inventory checks a filesystem effect, a filter can silently skip its inputs.
        # catches: flagging artifact globs, or exempting a filtered sweep with no witnessed input
        python = self.write("test_output.py", """
            def test_failed_build(root):
                assert build(root) == 2
                assert list(root.glob('*.apk')) == []

            def test_sweep(root):
                errors = [f for f in root.iterdir() if has_error(f)]
                assert errors == []
        """)
        rust = self.write("output.rs", """
            #[test]
            fn artifact() {
                assert!(build().is_err());
                let remaining: Vec<_> = std::fs::read_dir(out()).unwrap().collect();
                assert!(remaining.is_empty());
            }

            #[test]
            fn sweep() {
                let errors: Vec<_> = std::fs::read_dir(out()).unwrap().filter_map(bad).collect();
                assert!(errors.is_empty());
            }
        """)
        self.assertEqual(self.lint_rows(python.name), [(7, "absence-no-control")])
        self.assertEqual(self.lint_rows(rust.name), [(11, "absence-no-control")])

    def test_checked_projection_and_detector_identity(self):
        # why: paneweft pins an input through its name projection, and qex checks a detector's output.
        # catches: ignoring projected positive controls or accepting a different detector
        path = self.write("checks.rs", """
            fn sessions(input: Input) -> Vec<Session> { find(input) }
            fn unrelated(input: Input) -> Vec<Session> { find(input) }
            #[test]
            fn sessions_with_rows() {
                let cases = fixtures();
                let names: Vec<_> = cases.iter().map(|case| case.name).collect();
                for required in ["first", "second"] { assert!(names.contains(&required)); }
                let mut failures = Vec::new();
                for case in cases {
                    if actual(case) != expected(case) { failures.push(case); }
                }
                assert!(failures.is_empty());
                let rows = sessions(populated());
                let names: Vec<_> = rows.iter().map(|row| row.name).collect();
                assert_eq!(names, ["claude"]);
                assert!(sessions(bare()).is_empty());
                assert!(unrelated(bare()).is_empty());
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(17, "absence-no-control")])

    def test_inline_mutations_preserve_snapshots(self):
        # why: Polara compares before and after a mutable call inside an assertion.
        # catches: comparing an updated operand to its snapshot as if it were an alias
        path = self.write("cursor.rs", """
            #[test]
            fn compare_after_action() {
                let mut cursor = Choice::Next;
                let before = cursor;
                assert_eq!(update(&mut cursor), None);
                assert_eq!(cursor, before);
            }

            #[test]
            fn compare_alias() {
                let cursor = read();
                let before = cursor;
                assert_eq!(cursor, before);
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(13, "self-compare")])

    def test_fixed_range_reaches_checked_branches(self):
        # why: Polara checks specific authored simulation frames inside a fixed range.
        # catches: classifying all match arms as optional or treating an out-of-range arm as reachable
        path = self.write("clock.rs", """
            #[test]
            fn boundary() {
                for tick in 1..=81 {
                    match tick {
                        80 => assert_eq!(clock(tick), 11),
                        81 => assert_eq!(clock(tick), 12),
                        _ => {},
                    }
                }
            }

            #[test]
            fn unreachable_boundary() {
                for tick in 1..81 {
                    if tick >= 81 { assert_eq!(clock(tick), 12); }
                }
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(13, "guarded-assert")])

    def test_retry_loop_and_opt_in_exit(self):
        # why: qex fails if all retries miss, and live integration tests require explicit opt-in.
        # catches: masking a normal early return or ignoring a final failure after checked success
        path = self.write("runtime.rs", """
            #[test]
            fn retry() {
                for _ in 0..100 {
                    if clock_changed() { continue; }
                    assert_eq!(state(), 7);
                    return;
                }
                panic!("the boundary never ran");
            }

            #[test]
            fn opt_in() {
                if std::env::var("RUN_LIVE").is_err() {
                    eprintln!("skipping live test");
                    return;
                }
                assert_eq!(connect(), 7);
            }

            #[test]
            fn guard_in_production_result() {
                if state() == 0 { return; }
                assert_eq!(state(), 7);
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(21, "guarded-assert")])

    def test_join_set_drains_spawned_work(self):
        # why: the diff-core concurrent fixture spawns ten tasks before checking every join.
        # catches: ignoring the spawned tasks or assuming an emptied JoinSet still contains work
        path = self.write("join.rs", """
            #[tokio::test]
            async fn join_work() {
                let mut set = tokio::task::JoinSet::new();
                for _ in 0..10 { set.spawn(async { answer().await }); }
                while let Some(result) = set.join_next().await {
                    assert_eq!(result.unwrap(), 42);
                }
            }

            #[tokio::test]
            async fn empty_after_shutdown() {
                let mut set = tokio::task::JoinSet::new();
                for _ in 0..10 { set.spawn(async { answer().await }); }
                set.shutdown().await;
                while let Some(result) = set.join_next().await {
                    assert_eq!(result.unwrap(), 42);
                }
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(11, "guarded-assert")])

    def test_python_explicit_script_table(self):
        # why: the mstack ledger tests load their fixture axes from an extensionless script.
        # catches: ignoring static script imports or treating an arbitrary runtime value as a table
        self.write("review-ledger", """
            AXES = ("first", "last")
            UNKNOWN = source()
        """)
        self.write("tests/test_ledger.py", """
            import importlib.machinery
            import importlib.util
            from pathlib import Path

            SCRIPT = Path(__file__).resolve().parents[1] / "review-ledger"
            loader = importlib.machinery.SourceFileLoader("review_ledger", str(SCRIPT))
            spec = importlib.util.spec_from_loader("review_ledger", loader)
            ledger = importlib.util.module_from_spec(spec)
            loader.exec_module(ledger)

            def test_axes():
                for axis in ledger.AXES:
                    if axis == "last":
                        continue
                    assert expected(axis)

            def test_unknown():
                for axis in ledger.UNKNOWN:
                    assert expected(axis)
        """)
        self.assertEqual(self.lint_rows("tests/test_ledger.py"), [(17, "guarded-assert")])

    def test_detector_controls_in_helpers_and_literal_vectors(self):
        # why: Polara checks the same drawing detector in a helper, and Vigil compares the waiter vector.
        # catches: ignoring a called positive helper or requiring literal vector elements to be constants
        path = self.write("control.rs", """
            fn underlines(sim: &Sim) -> Vec<Line> { collect(sim) }
            fn waiters(lock: &Lock) -> Vec<Pid> { inspect(lock) }
            fn assert_focus(sim: &Sim) {
                let lines = underlines(sim);
                assert_eq!(lines.len(), 1);
            }

            #[test]
            fn layouts() {
                assert_focus(&menu());
                assert!(underlines(&dialog()).is_empty());
            }

            #[test]
            fn waiting() {
                assert!(waiters(&idle()).is_empty());
                assert_eq!(waiters(&busy()), vec![process::id()]);
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [])

    def test_closure_rows_are_read_by_serialization(self):
        # why: the Polara diagnostic writes closure-recorded frames via a JSON macro.
        # catches: reporting the recorded output as unread when the serializer consumes it
        path = self.write("visuals.rs", """
            #[test]
            #[ignore = "writes diagnostic display lists"]
            fn diagnostic() {
                let mut rows = Vec::new();
                let mut save = |frame| { rows.push(render(frame)); };
                save(42);
                write(serde_json::to_vec(&serde_json::json!({"rows":rows})).unwrap());
            }

            #[test]
            fn never_read() {
                let mut rows = Vec::new();
                let mut save = |frame| { rows.push(render(frame)); };
                save(42);
                assert!(ready());
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(13, "absence-no-control")])

    def test_dictionary_subscript_in_strict_zip(self):
        # why: agentpace compares quantiles with a known nonempty row via strict zip.
        # catches: losing cardinality through a keyed fixture lookup, or treating ordinary zip as strict
        path = self.write("test_quantiles.py", """
            EXPECTED = {"front": (4, 5), "back": (1, 2, 3)}

            def test_strict_rows():
                for name in EXPECTED.keys():
                    for value, desired in zip(fetch(name), EXPECTED[name], strict=True):
                        assert desired == value

            def test_truncated_rows():
                for name in EXPECTED.keys():
                    for value, desired in zip(fetch(name), EXPECTED[name]):
                        assert desired == value
        """)
        self.assertEqual(self.lint_rows(path.name), [(8, "guarded-assert")])

    def test_rust_sliced_and_concatenated_fixture_rows(self):
        # why: the remaining Polara cases iterate borrowed slices and concatenated arrays.
        # catches: losing a literal row across slicing or concat, or assuming a parameter is a fixture
        path = self.write("palettes.rs", """
            fn palette(face: Color) -> [Color; 1] { [face] }
            fn unknown(entries: Vec<Color>) -> Vec<Color> { entries }
            #[test]
            fn faces() {
                let panels = [palette(read_panel()), palette(read_plate())].concat();
                let cases = [(1, &panels[..]), (2, &[Color::Light][..])];
                for (role, faces) in cases {
                    for face in faces { assert!(readable(role, face)); }
                }
            }

            #[test]
            fn unknown_faces() {
                for face in unknown(read_faces()) { assert!(readable(1, face)); }
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(13, "guarded-assert")])

    def test_rust_command_probe_and_diagnostic(self):
        # why: qex probes host-tool availability and Polara explicitly marks the ignored diagnostic.
        # catches: treating a tool availability probe or diagnostic configuration rejection as a test guard
        path = self.write("checks.rs", """
            #[test]
            fn needs_tool() {
                if Command::new("helper").arg("--version").output().is_err() {
                    return;
                }
                assert!(observable());
            }

            #[test]
            #[ignore = "research diagnostic"]
            fn diagnostic() {
                match std::env::var("LEVEL").as_deref() {
                    Ok("high") => render_high(),
                    Ok("low") => render_low(),
                    _ => panic!("Choose a level"),
                }
            }

            #[test]
            fn production_probe() {
                if Command::new("helper").arg("--process").output().is_err() {
                    return;
                }
                assert!(observable());
            }
        """)
        self.assertEqual(self.lint_rows(path.name), [(20, "guarded-assert")])

    def test_same_test_pins_the_derived_expected_projection(self):
        # WHY: entrypoint pins emptiness after parity, and workq pins the restored text before comparing.
        # catches: overlooking a neighboring pin, or treating an unrelated field as the pin
        rust = self.write("entry.rs", """
            #[cfg(test)]
            mod tests {
                #[test]
                fn empty_inputs() {
                    let ep = detect_entrypoints(&[]);
                    let ei = detect_entrypoints_ir(&[]);
                    assert_eq!(ep.len(), ei.len());
                    assert!(ep.is_empty());
                }
            }
        """)
        python = self.write("test_restore.py", """
            from workq.restore import decode, inspect

            def test_restore():
                result = inspect("fixture")
                restored = decode("fixture")
                assert result["changes"] == "workq done 1"
                assert restored["changes"] == result["changes"]

            def test_unpinned():
                result = inspect("fixture")
                restored = decode("fixture")
                assert result["count"] == 1
                assert restored["changes"] == result["changes"]
        """)
        self.assertEqual(self.lint_rows(rust.name), [])
        self.assertEqual(self.lint_rows(python.name), [(13, "self-derived-expected")])
