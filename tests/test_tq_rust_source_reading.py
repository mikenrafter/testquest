import ast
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

    def test_rust_source_reading_is_advisory_and_allowable(self):
        # WHY: Rust detection is regex-based, so its findings inform without blocking until a measured run earns gating.
        # catches: a Rust source-reading row at error level, an exit code of 1 from an advisory row, an allow that does not suppress it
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
        self.assertEqual(rows, [("lib.rs", 4, "advisory")])
        self.assertEqual(code, 0)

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

    def test_filesystem_call_table_covers_every_read_and_write_form(self):
        # WHY: one table builds the read and write patterns, so a prefix cannot be added to only one.
        # catches: S12 accepting tokio:: for reads but not for writes
        from tq_rules.source_reading import FILESYSTEM_CALLS, TextReads

        def call(entry, prefix, path):
            if entry.name.endswith("!"):
                return f'{prefix}{entry.name}("{path}")'
            return f'{prefix}{entry.name}("{path}", "x")' if entry.direction == "write" else f'{prefix}{entry.name}("{path}")'

        reads = [(entry, prefix) for entry in FILESYSTEM_CALLS if entry.direction == "read" for prefix in entry.prefixes]
        writes = [(entry, prefix) for entry in FILESYSTEM_CALLS if entry.direction == "write" for prefix in entry.prefixes]
        self.assertTrue(reads and writes)
        for entry, prefix in reads:
            with self.subTest(read=prefix + entry.name):
                text = f'let text = {call(entry, prefix, "renderer.rs")};\nassert!(text.contains("x"));'
                self.assertTrue(TextReads(text, True).asserts_on_source())
        for (wentry, wprefix) in writes:
            for (rentry, rprefix) in reads:
                with self.subTest(write=wprefix + wentry.name, read=rprefix + rentry.name):
                    text = (f'{call(wentry, wprefix, "out.html")};\n'
                            f'let text = {call(rentry, rprefix, "out.html")};\nassert!(text.contains("x"));')
                    if wentry.name == "File::create":
                        text = text.replace('"out.html", "x")', '"out.html")')
                    self.assertFalse(TextReads(text, True).asserts_on_source())

    def test_rust_masking_survives_every_snippet_and_truncation(self):
        # WHY: a crash in the Rust scanners stops the whole lint run, so none may fail on odd or cut-off input.
        # catches: S11 a return of different length, any exception from mask, without_rust_tests, helpers or TextReads
        from tq_rules.removed_absence import mask, without_rust_tests
        from tq_rules.source_reading import TextReads, rust_source_helpers

        snippets = rust_snippets()
        self.assertGreater(len(snippets), 20)
        for snippet in snippets:
            step = max(1, len(snippet) // 150)
            for end in [*range(0, len(snippet), step), len(snippet)]:
                text = snippet[:end]
                with self.subTest(snippet=snippet[:40], end=end):
                    self.assertEqual(len(mask(text, True)[0]), len(text))
                    self.assertEqual(len(without_rust_tests(text)), len(text))
                    for whole in (False, True):
                        rust_source_helpers(text, whole)
                    TextReads(text, True).asserts_on_source()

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
        self.assertEqual(rows, [("src/tests.rs", 8, "advisory")])
        self.assertEqual(code, 0)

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
                         [("integration.rs", 6, "advisory")])
        self.assertEqual(self.rows("tests/integration.rs")[0], [("tests/integration.rs", 6, "advisory")])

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
