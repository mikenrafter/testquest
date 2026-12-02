"""Removed-absence on Rust and TypeScript reads the syntax tree (ast-grep), not masked text (slice 02).

removed-absence reads source twice: it blanks Rust test items to decide whether removed text survives in
product code (`without_rust_tests`), and it reads each test's assertions to decide whether all of them only
check an absence (`rust_assertions`, `js_assertions`). Both used a hand-written masker. Each case here is a
quote or comment form where that masker and a tree disagree (owner Q-32, 2026-12-02).
"""
import json
import subprocess
import sys
import unittest

from test_tq import ROOT
from test_tq_source_reading_ast_grep import ENGINES, HAS_AST_GREP, TS_ENGINES, WITHOUT_AST_GREP, SourceReadingCase


class RemovedAbsenceCase(SourceReadingCase):
    def change(self, base, after):
        """Commit `base`, then apply `after` (a None value deletes) and commit it as the change under test."""
        self.git("init", "-q")
        for name, text in base.items():
            self.write(name, text)
        self.commit("Ship the banner")
        for name, text in after.items():
            self.write(name, text)
        self.commit("Replace the banner")

    def removed_rows(self, engine):
        result = self.lint_since(engine)
        self.assertTrue(result.stdout.strip(), result.stderr)
        findings = json.loads(result.stdout)["findings"]
        self.assertEqual([row for row in findings if row["rule"] == "parse-error"], [], result.stdout)
        return [(row["path"], row["line"]) for row in findings if row["rule"] == "removed-absence"]

    def lint_since(self, engine="legacy", without_ast_grep=False):
        prefix = ["-c", WITHOUT_AST_GREP] if without_ast_grep else []
        return subprocess.run([sys.executable, "-I", *prefix, str(ROOT / "tq"), "lint", "--since", "HEAD^", "--json",
                               "--engine", engine], cwd=self.repo, capture_output=True, text=True, timeout=60)

    def assert_removed(self, expected, engines=ENGINES):
        for engine in engines:
            with self.subTest(engine=engine):
                self.assertEqual(self.removed_rows(engine), expected)


BANNER = {"src/lib.rs": """
    pub fn render() -> &'static str { "retired-banner" }
    pub fn footer() -> &'static str { "old-footer" }
"""}


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class RustRemovedAbsenceTreeTests(RemovedAbsenceCase):
    def test_raw_byte_string_before_cfg_test_does_not_hide_the_test_module(self):
        # WHY: removed text that survives only in test code is removed. br#"a"{"# is a raw byte string; a masker
        #      that misses the `b` prefix opens ordinary strings at its inner quotes and loses #[cfg(test)], so
        #      the test's own literal counts as product evidence and the removal goes unseen.
        # catches: raw strings recognised only as `r#"`, not `br#"`; test items found by text, not by tree.
        self.change(BANNER, {"src/lib.rs": """
            pub const MARKER: &[u8] = br#"a"{"#;

            pub fn render() -> &'static str { "active-banner" }
            pub fn footer() -> &'static str { "new-footer" }

            #[cfg(test)]
            mod tests {
                use super::*;

                #[test]
                fn banner_is_gone() {
                    assert!(!render().contains("retired-banner"));
                }
            }
        """})
        self.assert_removed([("src/lib.rs", 11)])

    def test_cfg_test_inside_a_nested_block_comment_does_not_blank_product_code(self):
        # WHY: text still in product code is not removed. A `#[cfg(test)]` inside a nested block comment is
        #      not an attribute; a masker that ends the comment at its first */ blanks the next product fn.
        #      footer_is_gone (line 7) is the positive control: "old-footer" really was removed.
        # catches: nested block comments ended at the first */, so live product text reads as removed.
        self.change(BANNER, {
            "src/lib.rs": """
                /* kept for reference /* nested */ #[cfg(test)] */
                pub fn legacy() -> &'static str { "retired-banner" }

                pub fn render() -> &'static str { "active-banner" }
                pub fn footer() -> &'static str { "new-footer" }
            """,
            "tests/banner.rs": """
                #[test]
                fn banner_is_gone() {
                    assert!(!render().contains("retired-banner"));
                }

                #[test]
                fn footer_is_gone() {
                    assert!(!footer().contains("old-footer"));
                }
            """,
        })
        self.assert_removed([("tests/banner.rs", 7)])

    def test_assertion_inside_a_nested_block_comment_is_not_a_check(self):
        # WHY: a commented-out positive check does not make the test check behaviour; the only live check is
        #      an absence of removed text.
        # catches: a nested comment ended at its first */, so the commented assert! counts as a positive check.
        self.change(BANNER, {
            "src/lib.rs": """
                pub fn render() -> &'static str { "active-banner" }
                pub fn footer() -> &'static str { "new-footer" }
            """,
            "tests/banner.rs": """
                #[test]
                fn banner_is_gone() {
                    /* old check /* kept */ assert!(render().contains("active-banner")); */
                    assert!(!render().contains("retired-banner"));
                }

                #[test]
                fn banner_renders() {
                    assert!(render().contains("active-banner"));
                }
            """,
        })
        self.assert_removed([("tests/banner.rs", 2)])

    def test_length_zero_check_split_over_lines_is_an_absence(self):
        # WHY: rustfmt splits long comparisons; `x.len() == 0` over four lines is still an absence check.
        # catches: whitespace-sensitive matching of `.len()==0` (spaces stripped, newlines kept).
        self.change({"src/lib.rs": """
            pub fn panels(name: &str) -> Vec<&'static str> {
                if name == "retired-banner" { vec!["banner"] } else { vec![] }
            }
        """}, {
            "src/lib.rs": """
                pub fn panels(name: &str) -> Vec<&'static str> {
                    if name == "active-banner" { vec!["banner"] } else { vec![] }
                }
            """,
            "tests/panels.rs": """
                #[test]
                fn banner_panels_are_gone() {
                    assert!(
                        panels("retired-banner")
                            .len()
                            == 0
                    );
                }
            """,
        })
        self.assert_removed([("tests/panels.rs", 2)])


TS_BANNER = {"src/banner.ts": """
    export const BANNER = "retired-banner";
    export const FOOTER = "old-footer";
"""}
TS_AFTER = """
    export const BANNER = "active-banner";
    export const FOOTER = "new-footer";
"""


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class TypeScriptRemovedAbsenceTreeTests(RemovedAbsenceCase):
    def test_backtick_string_inside_template_interpolation_does_not_hide_checks(self):
        # WHY: `${xs.join("`")}` is one template literal; a masker that ends it at the inner backtick masks the
        #      rest of the file, so the absence check on line 5 is never read.
        # catches: template literals masked without tracking ${...} nesting.
        self.change(TS_BANNER, {"src/banner.ts": TS_AFTER, "src/banner.test.ts": """
            import { names, render } from "./banner";

            test("banner is gone", () => {
              const label = `${names().join("`")}`;
              expect(render(label)).not.toContain("retired-banner");
            });

            test("banner renders", () => {
              expect(render("x")).toContain("active-banner");
            });
        """})
        self.assert_removed([("src/banner.test.ts", 3)], engines=TS_ENGINES)

    def test_quote_inside_a_regex_literal_does_not_hide_checks(self):
        # WHY: /"/g is a regex literal; a masker that reads its quote as a string opener masks the following
        #      expect up to the next quote.
        # catches: regex literals not recognised, so their quotes open strings.
        self.change(TS_BANNER, {"src/banner.ts": TS_AFTER, "src/banner.test.ts": """
            import { render } from "./banner";

            test("footer is gone", () => {
              const quoted = /"/g;
              expect(render().replace(quoted, "")).not.toContain("old-footer");
            });

            test("footer renders", () => {
              expect(render()).toContain("new-footer");
            });
        """})
        self.assert_removed([("src/banner.test.ts", 3)], engines=TS_ENGINES)


class MissingAstGrepRemovedAbsenceTests(RemovedAbsenceCase):
    def test_rust_removed_absence_without_ast_grep_fails_loudly(self):
        # WHY: as for source-reading (red brief case 2): a Rust test the rule could not read must not pass
        #      silently once removed-absence reads Rust with ast-grep only. Assumption beyond the slice 02 brief.
        # catches: removed-absence skipping Rust tests (exit 0, or the row simply missing) when ast-grep-py is
        #          absent, or a regex fallback.
        self.change(BANNER, {
            "src/lib.rs": """
                pub fn render() -> &'static str { "active-banner" }
                pub fn footer() -> &'static str { "new-footer" }
            """,
            "tests/banner.rs": """
                #[test]
                fn banner_is_gone() {
                    assert!(!render().contains("retired-banner"));
                }
            """,
        })
        result = self.lint_since(without_ast_grep=True)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)["findings"] if result.stdout.strip() else []
        said = [row["message"] for row in rows if row["rule"] == "removed-absence"]
        said += [line for line in result.stderr.splitlines() if "removed-absence" in line]
        self.assertTrue(any("ast-grep" in line.lower() or "ast_grep" in line for line in said),
                        result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
