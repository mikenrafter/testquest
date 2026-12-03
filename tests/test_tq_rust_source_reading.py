import ast
import importlib.util
import json
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from test_tq import ROOT, TqCase

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def rust_snippets():
    """Every Rust-looking string in the suite's tests and fixtures."""
    found = []
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str) and "fn " in node.value
                    and any(marker in node.value for marker in ("#[", "mod ", "assert!", "assert_eq!", "let "))):
                found.append(textwrap.dedent(node.value))
    found.extend(path.read_text(encoding="utf-8") for path in sorted((ROOT / "tests").rglob("*.rs")))
    return found


class RustSourceReadingTests(TqCase):
    def rows(self, *args, cwd=None, rule="source-reading"):
        result = subprocess.run([sys.executable, "-I", str(ROOT / "tq"), "lint", *map(str, args), "--json"],
                                cwd=cwd or self.repo, capture_output=True, text=True, timeout=45)
        self.assertTrue(result.stdout.strip(), result.stderr)
        return [(row["path"], row["line"], row["level"]) for row in json.loads(result.stdout)["findings"]
                if row["rule"] == rule], result.returncode

    def test_rust_source_reading_gates_and_is_allowable(self):
        # WHY: owner Q-31 (2026-12-02): Rust source-reading blocks like every other language.
        # catches: a Rust source-reading row at advisory level, an exit code of 0 from a gating row, an allow that does not suppress it
        self.write("lib.rs", """
            #[cfg(test)]
            mod tests {
                #[test]
                fn reads_source() {
                    assert!(include_str!("renderer.rs").contains("dashboard"));
                }

                #[test]
                fn parity() {  // tq: allow source-reading intentional parity check
                    assert!(include_str!("renderer.rs").contains("dashboard"));
                }
            }
        """)
        rows, code = self.rows("lib.rs")
        self.assertEqual(rows, [("lib.rs", 4, "error")])
        self.assertEqual(code, 1)

    def test_python_and_typescript_source_reading_stay_gating(self):
        # WHY: the narrowing applies to Rust only.
        # catches: lowering the level of every source-reading row
        self.write("test_renderer.py", """
            from pathlib import Path

            def test_source_spelling():
                assert "dashboard" in Path("renderer.py").read_text()
        """)
        rows, code = self.rows("test_renderer.py")
        self.assertEqual((rows, code), ([("test_renderer.py", 3, "error")], 1))

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_every_read_and_write_form_is_recognised(self):
        # WHY: a prefix accepted for reads must be accepted for writes too, so a test's own output file never
        #      counts as product source. Rewritten from a check on the regex table (FILESYSTEM_CALLS/TextReads),
        #      which the ast-grep port removes; the forms below are that table's, spelled out.
        # catches: S12 accepting tokio:: for reads but not for writes; a read form dropped in the port
        fs_prefixes = ("fs::", "std::fs::", "tokio::fs::", "async_std::fs::")
        reads = ["include_str!", "include_bytes!", "read_to_string",
                 *(prefix + "read_to_string" for prefix in fs_prefixes), *(prefix + "read" for prefix in fs_prefixes)]
        writes = [*(f'{prefix}write("out.html", "x")' for prefix in fs_prefixes),
                  'File::create("out.html")', *(f'{prefix}File::create("out.html")' for prefix in fs_prefixes)]
        lines, expected, number = ["#[cfg(test)]", "mod tests {"], [], 0
        for read in reads:
            number += 1
            lines += ["    #[test]", f"    fn reads_{number}() {{"]
            expected.append(len(lines))
            lines += [f'        let text = {read}("renderer.rs");', '        assert!(text.contains("x"));', "    }"]
        for write in writes:
            for read in reads:
                number += 1
                lines += ["    #[test]", f"    fn writes_then_reads_{number}() {{", f"        {write};",
                          f'        let text = {read}("out.html");', '        assert!(text.contains("x"));', "    }"]
        self.write("lib.rs", "\n".join([*lines, "}", ""]))
        rows, code = self.rows("lib.rs")
        self.assertEqual(rows, [("lib.rs", line, "error") for line in expected])
        self.assertEqual(code, 1)

    @unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
    def test_rust_source_reading_survives_every_snippet_and_truncation(self):
        # WHY: a crash in the Rust reader stops the whole lint run, so none may fail on odd or cut-off input.
        #      Rewritten to go through lint.find: mask, without_rust_tests, TextReads and rust_source_helpers
        #      were regex internals the ast-grep port removes.
        # catches: S11 any exception from source-reading on a Rust file, whichever engine finds the tests
        from tq_rules import lint
        from tq_rules.ast_grep_lint import parse

        snippets = rust_snippets()
        self.assertGreater(len(snippets), 20)
        path = self.repo / "src" / "lib.rs"
        path.parent.mkdir(parents=True, exist_ok=True)
        for snippet in snippets:
            step = max(1, len(snippet) // 40)
            for end in [*range(0, len(snippet), step), len(snippet)]:
                path.write_text(snippet[:end], encoding="utf-8")
                for parser in (None, parse):
                    with self.subTest(snippet=snippet[:40], end=end, engine="legacy" if parser is None else "ast-grep"):
                        lint.find([path], parser=parser)

    def test_lint_follows_helper_in_module_file_that_opens_with_inner_cfg_test(self):
        # WHY: a split-out test module commonly starts with `#![cfg(test)]` and is not a test path by name.
        # catches: S11 an IndexError for every Rust file with a top-level inner cfg(test)
        self.write("src/tests.rs", """
            #![cfg(test)]

            fn implementation() -> String {
                std::fs::read_to_string("src/render.rs").unwrap()
            }

            #[test]
            fn checks_helper_source() {
                assert!(implementation().contains("dashboard"));
            }
        """)
        rows, code = self.rows("src/tests.rs")
        self.assertEqual(rows, [("src/tests.rs", 8, "error")])
        self.assertEqual(code, 1)

    def test_async_writes_then_reads_of_own_file_are_not_source_reads(self):
        # WHY: a file the test writes itself is its own, however the write is spelled.
        # catches: S12 tokio write not matched while the tokio read is
        self.write("lib.rs", """
            #[cfg(test)]
            mod tests {
                #[tokio::test]
                async fn writes_page_async() {
                    tokio::fs::write("out.html", render()).await.unwrap();
                    let page = tokio::fs::read_to_string("out.html").await.unwrap();
                    assert!(page.contains("<h1>"));
                }
            }
        """)
        self.assertEqual(self.rows("lib.rs")[0], [])

    def test_test_paths_are_judged_from_the_repository_root(self):
        # WHY: where tq is run from must not change which files count as test files.
        # catches: a path made relative to the working directory instead of the repository
        self.git("init", "-q")
        self.write("tests/integration.rs", """
            fn implementation() -> String {
                std::fs::read_to_string("src/render.rs").unwrap()
            }

            #[test]
            fn checks_helper_source() {
                assert!(implementation().contains("dashboard"));
            }
        """)
        self.assertEqual(self.rows("integration.rs", cwd=self.repo / "tests")[0],
                         [("integration.rs", 6, "error")])
        self.assertEqual(self.rows("tests/integration.rs")[0], [("tests/integration.rs", 6, "error")])

        outer = self.scratch / "outer" / "tests"
        project = outer / "proj"
        (project / "src").mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=project, check=True)
        (project / "src" / "db.rs").write_text(textwrap.dedent("""
            pub fn schema() -> &'static str {
                include_str!("schema.sql")
            }

            #[cfg(test)]
            mod tests {
                #[test]
                fn migrations_apply() {
                    assert!(migrate(schema()).is_ok());
                }
            }
        """).lstrip("\n"))
        self.assertEqual(self.rows("proj/src/db.rs", cwd=outer)[0], [])


if __name__ == "__main__":
    unittest.main()
