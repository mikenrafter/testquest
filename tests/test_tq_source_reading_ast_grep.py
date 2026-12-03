"""Source-reading on Rust and TypeScript reads the syntax tree (ast-grep), not masked text.

Every case here is one where a regex over masked text and a tree disagree: strings and comments that look
like reads, reads split across lines and macro arguments, and the quote characters (`'a`, `'{'`, JSX
apostrophes) that throw a hand-written masker off. Each runs through the CLI under both engines, because
the rule must read structurally whichever engine finds the tests (owner, 2026-12-02).
"""
import importlib.util
import json
import subprocess
import sys
import unittest

from test_tq import ROOT, TqCase

ENGINES = ("legacy", "ast-grep")
TS_ENGINES = ("ast-grep",)  # the legacy engine finds no TypeScript tests at all
HAS_AST_GREP = importlib.util.find_spec("ast_grep_py") is not None

# Runs tq with ast_grep_py unimportable even where it is installed: `None` in sys.modules makes
# `import ast_grep_py` raise ModuleNotFoundError(name="ast_grep_py"), as a missing package would.
WITHOUT_AST_GREP = (
    "import runpy, sys; sys.modules['ast_grep_py'] = None; tq = sys.argv[1]; sys.argv = sys.argv[1:]; "
    "runpy.run_path(tq, run_name='__main__')"
)


class SourceReadingCase(TqCase):
    def run_lint(self, path, engine="legacy", without_ast_grep=False):
        prefix = ["-c", WITHOUT_AST_GREP] if without_ast_grep else []
        return subprocess.run([sys.executable, "-I", *prefix, str(ROOT / "tq"), "lint", str(path), "--json",
                               "--engine", engine], cwd=self.repo, capture_output=True, text=True, timeout=60)

    def flagged(self, path, engine):
        """Lines of source-reading rows, after checking nothing else went wrong in the run."""
        result = self.run_lint(path, engine)
        self.assertTrue(result.stdout.strip(), result.stderr)
        findings = json.loads(result.stdout)["findings"]
        self.assertEqual([row for row in findings if row["rule"] == "parse-error"], [], result.stdout)
        lines = [row["line"] for row in findings if row["rule"] == "source-reading"]
        self.assertEqual(result.returncode, 1 if any(row["level"] == "error" for row in findings) else 0,
                         result.stderr)
        return lines

    def assert_flagged(self, path, expected, engines=ENGINES):
        for engine in engines:
            with self.subTest(engine=engine):
                self.assertEqual(self.flagged(path, engine), expected)


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class RustSourceReadingTreeTests(SourceReadingCase):
    def test_tokio_file_create_then_read_of_the_same_path_is_the_tests_own_file(self):
        # WHY: stepback prediction (red brief, case 3): a file the test creates is its own output, whichever
        #      async runtime spells the create. Line 14 is the positive control in the same file.
        # catches: File::create matched only without a module prefix, or only for std::fs.
        path = self.write("src/lib.rs", """
            #[cfg(test)]
            mod tests {
                use tokio::io::AsyncWriteExt;

                #[tokio::test]
                async fn writes_page() {
                    let mut file = tokio::fs::File::create("out.html").await.unwrap();
                    file.write_all(render().as_bytes()).await.unwrap();
                    let page = tokio::fs::read_to_string("out.html").await.unwrap();
                    assert!(page.contains("<h1>"));
                }

                #[tokio::test]
                async fn reads_renderer() {
                    let code = tokio::fs::read_to_string("src/render.rs").await.unwrap();
                    assert!(code.contains("<h1>"));
                }
            }
        """)
        self.assert_flagged(path, [14])

    def test_product_function_embedding_a_template_is_behaviour(self):
        # WHY: a product fn (or a cfg(test) build of one) that include_str!s a template feeds product code;
        #      a test asserting on render() output tests behaviour. Line 23 is the direct read control.
        # catches: every include_str! in the file counted as a test read, or cfg(test) items outside
        #          `mod tests` treated as test helpers when no test reads through them.
        path = self.write("src/render.rs", """
            fn template() -> &'static str {
                include_str!("page.html")
            }

            #[cfg(test)]
            fn debug_template() -> &'static str {
                include_str!("debug.html")
            }

            pub fn render(debug: bool) -> String {
                let page = if debug { debug_template() } else { template() };
                page.replace("{title}", "Home")
            }

            #[cfg(test)]
            mod tests {
                #[test]
                fn renders_title() {
                    assert!(super::render(false).contains("<h1>Home</h1>"));
                }

                #[test]
                fn reads_template() {
                    assert!(include_str!("page.html").contains("{title}"));
                }
            }
        """)
        self.assert_flagged(path, [23])

    def test_read_text_inside_raw_strings_and_comments_is_not_a_read(self):
        # WHY: only a call in code reads a file. Raw strings with `#` guards, doc comments and nested block
        #      comments are where a masker gets the end wrong. Line 23 is the positive control.
        # catches: a raw string ended at its first `"`, a nested block comment ended at its first `*/`,
        #          doc comment text scanned as code.
        path = self.write("src/lib.rs", """
            #[cfg(test)]
            mod tests {
                #[test]
                fn formats_raw_snippet() {
                    let snippet = r#"assert!(include_str!("render.rs").contains("x"));"#;
                    assert_eq!(format(snippet), "ok");
                }

                /// Unlike `assert!(std::fs::read_to_string("src/render.rs").unwrap().contains("x"))`,
                /// this checks behaviour.
                #[test]
                fn documented() {
                    assert_eq!(format("a"), "ok");
                }

                #[test]
                fn nested_comment() {
                    /* outer /* inner */ assert!(include_str!("render.rs").contains("x")); */
                    assert_eq!(format("b"), "ok");
                }

                #[test]
                fn reads_renderer() {
                    assert!(include_str!("render.rs").contains("x"));
                }
            }
        """)
        self.assert_flagged(path, [23])

    def test_read_split_over_lines_and_inside_macro_arguments_is_a_read(self):
        # WHY: rustfmt wraps long reads; a read stays a read inside format!/vec! arguments.
        # catches: a read recognised only when the call and its path share a line, or taint lost when the
        #          read sits inside another macro's token tree. Line 21 is the negative control.
        path = self.write("src/lib.rs", """
            #[cfg(test)]
            mod tests {
                #[test]
                fn wrapped_read() {
                    assert!(
                        std::fs::read_to_string(
                            "src/a.rs",
                        )
                        .unwrap()
                        .contains("x")
                    );
                }

                #[test]
                fn read_in_macro_argument() {
                    let text = format!("{}\\n", std::fs::read_to_string("src/a.rs").unwrap());
                    assert!(text.contains("fn render"));
                }

                #[test]
                fn formats_output() {
                    let text = format!("{}\\n", super::render());
                    assert!(text.contains("<h1>"));
                }
            }
        """)
        self.assert_flagged(path, [4, 15])

    def test_lifetimes_and_char_literals_before_tests_do_not_shift_test_spans(self):
        # WHY: `'a` and `'{'` are the classic traps for a quote-matching masker: read as a char literal or
        #      as a brace, they swallow or misplace the test that follows. Line 17 is the read; 22 is clean.
        # catches: a `'` taken as a string opener, a `'{'` counted as a block opener, either of which hides
        #          the read in line 17 or moves the row onto the clean test.
        path = self.write("src/view.rs", """
            pub struct View<'a> {
                text: &'a str,
            }

            pub fn opener() -> char {
                '{'
            }

            fn label<'b>(view: &View<'b>) -> &'b str {
                view.text
            }

            #[cfg(test)]
            mod tests {
                use super::*;
                #[test]
                fn reads_source() {
                    assert!(include_str!("render.rs").contains("View<'a>"));
                }

                #[test]
                fn opener_is_brace() {
                    assert_eq!(opener(), '{');
                    assert_eq!(label(&View { text: "}" }), "}");
                }
            }
        """)
        self.assert_flagged(path, [17])


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class TypeScriptSourceReadingTreeTests(SourceReadingCase):
    def test_read_text_in_template_literals_and_comments_is_not_a_read(self):
        # WHY: only a call in code reads a file; template literal text with interpolations and comments are
        #      where text scanning goes wrong. Line 15 is the positive control.
        # catches: template literal text after `${...}` scanned as code, a `//` inside a template taken as
        #          a comment that hides the next read, block comment text scanned as code.
        path = self.write("src/format.test.ts", """
            import { readFileSync } from "fs";
            import { format } from "./format";

            test("formats a template", () => {
              const code = `${"// "} readFileSync("src/a.ts", "utf8")`;
              expect(format(code)).toBe("ok");
            });

            test("formats a comment", () => {
              // expect(readFileSync("src/a.ts", "utf8")).toContain("x");
              /* expect(readFileSync("src/a.ts", "utf8")).toContain("x"); */
              expect(format("a")).toBe("ok");
            });

            test("reads the source", () => {
              expect(readFileSync("src/a.ts", "utf8")).toContain("format");
            });
        """)
        self.assert_flagged(path, [15], engines=TS_ENGINES)

    def test_awaited_fs_promises_read_is_a_read(self):
        # WHY: fs.promises.readFile is the async spelling of the same read.
        # catches: only readFileSync recognised, or taint lost through `await`. Line 8 is the negative control.
        path = self.write("src/format.test.ts", """
            import * as fs from "fs";

            test("reads the source", async () => {
              const text = await fs.promises.readFile("src/a.ts", "utf8");
              expect(text).toContain("export function format");
            });

            test("reads its own output", async () => {
              await fs.promises.writeFile("out.txt", "x");
              const text = await fs.promises.readFile("out.txt", "utf8");
              expect(text).toBe("x");
            });
        """)
        self.assert_flagged(path, [3], engines=TS_ENGINES)

    def test_tsx_test_file_with_jsx_text_parses_and_flags_only_the_read(self):
        # WHY: TSX needs the TSX grammar; JSX text like `Don't` holds a bare apostrophe that a masker reads
        #      as a string opener and that a TypeScript (non-TSX) parse rejects.
        # catches: .tsx parsed as plain TypeScript, a JSX apostrophe swallowing the next test's read.
        #          Line 9 is the read; line 4 is clean.
        path = self.write("src/Button.test.tsx", """
            import { readFileSync } from "fs";
            import { render } from "./render";

            it("renders the label", () => {
              const view = render(<p title="a > b">Don't read me</p>);
              expect(view.text).toBe("Don't read me");
            });

            it("reads the source", () => {
              expect(readFileSync("src/Button.tsx", "utf8")).toContain("<button");
            });
        """)
        self.assert_flagged(path, [9], engines=TS_ENGINES)


class MissingAstGrepTests(SourceReadingCase):
    """Rust source-reading needs ast-grep-py; without it the check must fail loudly, never pass.

    TypeScript has no case here: the legacy engine finds no TS tests, and `--engine ast-grep` already
    refuses to start without the package.
    """

    def assert_reports_check_could_not_run(self, path):
        result = self.run_lint(path, without_ast_grep=True)
        output = (result.stdout + result.stderr).lower()
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("source-reading", output)
        self.assertTrue("ast-grep" in output or "ast_grep" in output, output)

    def test_rust_file_without_ast_grep_fails_loudly(self):
        # WHY: a clean exit for a Rust file the rule could not read is a silent pass (red brief, case 2).
        # catches: falling back to the regex reader, or skipping the file and exiting 0.
        path = self.write("src/lib.rs", """
            #[cfg(test)]
            mod tests {
                #[test]
                fn adds() {
                    assert_eq!(super::add(2, 3), 5);
                }
            }
        """)
        self.assert_reports_check_could_not_run(path)

    def test_python_files_keep_working_without_ast_grep(self):
        # WHY: Python stays on `ast` (red brief); the missing package must not take Python down with it.
        # catches: a blanket failure for every language when ast-grep-py is missing.
        reads = self.write("test_render.py", """
            from pathlib import Path

            def test_source_spelling():
                assert "dashboard" in Path("render.py").read_text()
        """)
        clean = self.write("test_add.py", """
            from add import add

            def test_adds():
                assert add(2, 3) == 5
        """)
        result = self.run_lint(reads, without_ast_grep=True)
        rows = [(row["rule"], row["line"]) for row in json.loads(result.stdout)["findings"]]
        self.assertEqual((rows, result.returncode), ([("source-reading", 3)], 1), result.stderr)
        result = self.run_lint(clean, without_ast_grep=True)
        self.assertEqual((json.loads(result.stdout)["findings"], result.returncode), ([], 0), result.stderr)


if __name__ == "__main__":
    unittest.main()
