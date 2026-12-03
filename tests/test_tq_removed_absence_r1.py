import importlib.util
import json
import unittest

from test_tq import TqCase


class ReviewRound1Tests(TqCase):
    def rows(self, *args, rule):
        output = self.tq("lint", *args, "--json", code=(0, 1))
        return [(row["path"], row["line"]) for row in json.loads(output)["findings"] if row["rule"] == rule]

    def since_rows(self, rule="removed-absence"):
        return self.rows("--since", "HEAD^", rule=rule)

    def banner_change(self, test_name, *config):
        self.git("init", "-q")
        for key, value in config:
            self.git("config", key, value)
        self.write("renderer.py", 'BANNER = "retired-banner"\n')
        self.write(test_name, 'def test_banner():\n    assert "retired-banner" in render()\n')
        self.commit("Ship the banner")
        self.write("renderer.py", 'BANNER = "active-banner"\n')
        self.write(test_name, 'def test_banner():\n    assert "retired-banner" not in render()\n')
        self.commit("Remove the banner")

    def test_lint_since_selects_modified_tests_under_diff_prefix_settings(self):
        # WHY: a user's Git diff settings must not change which tests a change selects.
        # catches: S1 reading hunks only from `+++ b/` headers
        for config in ((("diff.mnemonicPrefix", "true"),), (("diff.noprefix", "true"),), (("core.quotePath", "true"),)):
            with self.subTest(config=config):
                self.repo = self.scratch / f"prefix-{config[0][0]}"
                self.repo.mkdir()
                self.banner_change("test_renderer.py", *config)
                self.assertEqual(self.since_rows(), [("test_renderer.py", 1)])

    def test_lint_since_selects_modified_tests_in_paths_with_spaces_and_unicode(self):
        # WHY: Git appends a tab to a spaced path's header and quotes non-ASCII names.
        # catches: S1 comparing headers that carry a trailing tab or quotes
        for name in ("test panel.py", "test_café.py"):
            with self.subTest(name=name):
                self.repo = self.scratch / f"path-{len(name)}"
                self.repo.mkdir()
                self.banner_change(name)
                self.assertEqual(self.since_rows(), [(name, 1)])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_exempts_unresolved_and_self_written_reads_in_rust_and_typescript(self):
        # WHY: only a literal path to product source is a product read; a file the test writes is its own.
        # catches: S2 taking the last Rust literal as the path, S2 ignoring writes in TypeScript and Rust
        self.write("lib.rs", """
            #[cfg(test)]
            mod tests {
                use std::fs;
                use std::path::Path;

                #[test]
                fn reads_tempdir_output() {
                    let dir = tempdir().unwrap();
                    let text = fs::read_to_string(dir.path().join("renderer.rs")).unwrap();
                    assert!(text.contains("dashboard"));
                }

                #[test]
                fn reads_fixture_via_join() {
                    let text = fs::read_to_string(Path::new("tests/fixtures").join("sample.rs")).unwrap();
                    assert!(text.contains("sample"));
                }

                #[test]
                fn writes_and_reads_own_file() {
                    fs::write("generated.rs", "pub fn x() {}").unwrap();
                    assert!(fs::read_to_string("generated.rs").unwrap().contains("pub fn x"));
                }

                #[test]
                fn reads_joined_product_path() {
                    let text = fs::read_to_string(Path::new("src").join("renderer.rs")).unwrap();
                    assert!(text.contains("dashboard"));
                }
            }
        """)
        self.write("gen.test.ts", """
            import {expect, test} from "vitest";
            import * as fs from "node:fs";

            test("writes and reads its own file", () => {
                fs.writeFileSync("generated.ts", "export const x = 1;");
                expect(fs.readFileSync("generated.ts", "utf8")).toContain("export");
            });
        """)
        self.assertEqual(self.rows("lib.rs", rule="source-reading"), [("lib.rs", 26)])
        self.assertEqual(self.rows("gen.test.ts", "--engine", "ast-grep", rule="source-reading"), [])

    def test_lint_since_counts_cargo_integration_test_literals_as_test_code(self):
        # WHY: Cargo compiles tests/*.rs only for tests, and #[test] items are test code without a cfg.
        # catches: S3 letting a test's own literal count as surviving product evidence
        self.git("init", "-q")
        self.write("src/lib.rs", 'pub fn render() -> &\'static str { "retired-banner" }\n')
        self.commit("Ship the banner")
        self.write("src/lib.rs", 'pub fn render() -> &\'static str { "active-banner" }\n')
        self.write("tests/banner.rs", """
            #[test]
            fn removes_banner() {
                assert!(!render().contains("retired-banner"));
            }
        """)
        self.commit("Replace the banner and add an integration test")
        self.assertEqual(self.since_rows(), [("tests/banner.rs", 2)])

    def test_lint_since_blanks_bare_test_functions_beside_product_code(self):
        # WHY: a #[test] function outside a cfg(test) module is still test code.
        # catches: S3 treating only cfg(test) items as test code
        self.git("init", "-q")
        self.write("lib.rs", 'pub fn render() -> &\'static str { "retired-banner" }\n')
        self.commit("Ship the banner")
        self.write("lib.rs", """
            pub fn render() -> &'static str { "active-banner" }

            #[test]
            fn removes_banner() {
                assert!(!render().contains("retired-banner"));
            }
        """)
        self.commit("Replace the banner")
        self.assertEqual(self.since_rows(), [("lib.rs", 4)])

    def test_lint_does_not_treat_other_modules_read_as_a_filesystem_read(self):
        # WHY: only std::fs::read reads a file; a product function named read does not.
        # catches: S6 matching any `module::read(` call
        self.write("lib.rs", """
            #[cfg(test)]
            mod tests {
                #[test]
                fn parses_via_product_read() {
                    assert_eq!(parser::read("renderer.rs"), 42);
                }

                #[test]
                fn reads_source_with_fs_read() {
                    assert_eq!(std::fs::read("renderer.rs").unwrap().len(), 42);
                }
            }
        """)
        self.assertEqual(self.rows("lib.rs", rule="source-reading"), [("lib.rs", 9)])

    def test_lint_since_ends_rust_test_items_at_the_right_brace_despite_char_literals(self):
        # WHY: a brace inside a char literal is not a block boundary.
        # catches: S7 ending a test item at '}' and swallowing product code after '{'
        self.git("init", "-q")
        self.write("lib.rs", 'pub fn render() -> &\'static str { "retired-banner" }\n')
        self.commit("Ship the banner")
        self.write("lib.rs", """
            pub fn render() -> &'static str { "active-banner" }
            #[cfg(test)]
            mod tests {
                const CLOSE: char = '}';
                const OPEN: char = '{';
                const QUOTE: char = '\\'';
                #[test]
                fn removes_banner() {
                    assert!(!render().contains("retired-banner"));
                }
            }
            pub fn footer() -> &'static str { "retired-banner" }
        """)
        self.commit("Replace the banner but keep the footer")
        self.assertEqual(self.since_rows(), [])
        self.write("lib.rs", """
            pub fn render() -> &'static str { "active-banner" }
            #[cfg(test)]
            mod tests {
                const CLOSE: char = '}';
                #[test]
                fn removes_banner() {
                    assert!(!render().contains("retired-banner"));
                }
            }
        """)
        self.commit("Drop the footer")
        self.assertEqual(self.rows("--since", "HEAD~2", rule="removed-absence"), [("lib.rs", 6)])

    def test_lint_since_treats_nested_inner_cfg_test_as_local(self):
        # WHY: an inner #![cfg(test)] inside a module covers that module only.
        # catches: S7 blanking all product code for a nested inner attribute
        self.git("init", "-q")
        self.write("lib.rs", 'pub fn render() -> &\'static str { "surviving-banner" }\n')
        self.commit("Ship the banner")
        self.write("lib.rs", """
            pub fn render() -> &'static str { "surviving-banner" }
            mod tests {
                #![cfg(test)]
                #[test]
                fn checks_banner() {
                    assert!(!render().contains("surviving-banner"));
                }
            }
        """)
        self.commit("Add a test module")
        self.assertEqual(self.since_rows(), [])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_follows_typescript_bindings_across_lines(self):
        # WHY: formatters wrap a read after `=` or before `.call`.
        # catches: S8 ending a binding at the first newline
        self.write("renderer.test.ts", """
            import {expect, test} from "vitest";
            import * as fs from "node:fs";

            test("assignment wraps after the equals sign", () => {
                const source =
                    fs.readFileSync("renderer.ts", "utf8");
                expect(source).toContain("dashboard");
            });

            test("chain wraps before the call", () => {
                const source = fs
                    .readFileSync("renderer.ts", "utf8");
                expect(source).toContain("dashboard");
            });

            test("separate statements stay separate", () => {
                const unrelated = 1
                const source = fs.readFileSync("renderer.ts", "utf8")
                expect(unrelated).toBe(1);
            });
        """)
        self.assertEqual(self.rows("renderer.test.ts", "--engine", "ast-grep", rule="source-reading"),
                         [("renderer.test.ts", 4), ("renderer.test.ts", 10)])

    def test_lint_ignores_product_functions_that_embed_files_as_helpers(self):
        # WHY: only a test's own helper moves a source read out of sight; product code embedding a template is behaviour.
        # catches: S10 treating every function in a Rust file as a source-returning test helper
        self.write("src/schema.sql", "CREATE TABLE notes (id INTEGER);\n")
        self.write("src/db.rs", """
            pub fn schema() -> &'static str {
                include_str!("schema.sql")
            }

            #[cfg(test)]
            mod tests {
                use super::*;

                fn implementation() -> String {
                    std::fs::read_to_string("db.rs").unwrap()
                }

                #[test]
                fn migrations_apply() {
                    assert!(migrate(schema()).is_ok());
                }

                #[test]
                fn checks_helper_source() {
                    assert!(implementation().contains("schema"));
                }
            }
        """)
        self.assertEqual(self.rows("src/db.rs", rule="source-reading"), [("src/db.rs", 19)])

    def test_lint_reads_async_filesystem_calls_in_rust(self):
        # WHY: tokio and async-std read files like std::fs does.
        # catches: nit from review round 2, an S6 lookbehind that skipped `tokio::fs::read_to_string`
        self.write("lib.rs", """
            #[cfg(test)]
            mod tests {
                #[tokio::test]
                async fn reads_source_async() {
                    let text = tokio::fs::read_to_string("src/lib.rs").await.unwrap();
                    assert!(text.contains("render"));
                }

                #[tokio::test]
                async fn reads_through_another_module() {
                    assert_eq!(parser::read("src/lib.rs").await, 42);
                }
            }
        """)
        self.assertEqual(self.rows("lib.rs", rule="source-reading"), [("lib.rs", 4)])

    def test_lint_compares_written_python_paths_by_normalized_spelling(self):
        # WHY: `./gen.py` and `gen.py` name one file.
        # catches: a written-path set compared by exact spelling
        self.write("test_gen.py", """
            def test_writes_and_reads_back():
                with open("./gen.py", "w") as handle:
                    handle.write("greeting = 'hello'")
                assert "hello" in Path("gen.py").read_text()
        """)
        self.assertEqual(self.rows("test_gen.py", rule="source-reading"), [])

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_lint_compares_written_typescript_paths_by_normalized_spelling(self):
        # WHY: `./gen.ts` and `gen.ts` name one file.
        # catches: a written-path set compared by exact spelling
        self.write("gen.test.ts", """
            import {expect, test} from "vitest";
            import * as fs from "node:fs";

            test("writes and reads back", () => {
                fs.writeFileSync("./gen.ts", "export const x = 1;");
                expect(fs.readFileSync("gen.ts", "utf8")).toContain("export");
            });
        """)
        self.assertEqual(self.rows("gen.test.ts", "--engine", "ast-grep", rule="source-reading"), [])


if __name__ == "__main__":
    unittest.main()
