"""Rust needs tq's patched grammar. Without it, or with the wrong one, every entry point must fail closed."""
import importlib.util
import json
import os
import subprocess
import sys
import unittest

from test_tq import ROOT, TqCase

HAS_AST_GREP = importlib.util.find_spec("ast_grep_py") is not None
# The nixpkgs tree-sitter-rust without tq's closure patch. The Nix check phase sets it.
UNPATCHED = os.environ.get("TQ_TEST_UNPATCHED_RUST_GRAMMAR")
SELF_COMPARE = "#[test]\nfn t() {\n    assert_eq!(x, x);\n}\n"
UNREADABLE = "#[test]\nfn t() {\n    assert_eq!(count(&[1, 2]) 2, 2);\n}\n"
NOTED = "#[test]\nfn t() {\n    // catches: wrong result [patch: n.patch]\n    assert_eq!(f(), 1);\n}\n"
PATCH = "--- a/n.rs\n+++ b/n.rs\n@@ -4 +4 @@\n-    assert_eq!(f(), 1);\n+    assert_eq!(f(), 2);\n"


def grammar_env(value):
    env = {key: item for key, item in os.environ.items() if key != "TQ_RUST_GRAMMAR"}
    if value is not None:
        env["TQ_RUST_GRAMMAR"] = value
    return env


@unittest.skipUnless(HAS_AST_GREP, "ast-grep-py is optional")
class RustGrammarFailsClosed(TqCase):
    def changed_repo(self, name, source):
        self.git("init", "-q")
        self.write("init.txt", "hi\n")
        self.commit("init")
        return self.write(name, source)

    def refused_catches(self, env=None):
        result = subprocess.run([sys.executable, "-I", str(ROOT / "tq"), "catches", "--json",
                                 "--cmd", "true {test}"],
                                cwd=self.repo, env=env, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 3, result.stdout)
        rows = json.loads(result.stdout)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "inconclusive")
        return "{path}:{line}: {detail}".format(**rows[0])

    def since_rows(self, engine, env=None):
        result = self.tq("lint", "--engine", engine, "--since", "HEAD", "--json", code=(0, 1), env=env)
        return [(row["path"], row["line"], row["rule"], row["message"]) for row in json.loads(result)["findings"]]

    def test_lint_since_reports_a_missing_or_broken_grammar(self):
        # why: --since kept only the ast-grep-py dependency error, so a missing grammar linted nothing and passed.
        # catches: Clearing the grammar's parse-error under --since and exiting 0 with no findings.
        self.changed_repo("bad.rs", SELF_COMPARE)
        for value in (None, str(self.scratch / "no-such-parser.so")):
            for engine in ("ast-grep", "legacy"):
                with self.subTest(grammar=value, engine=engine):
                    rows = self.since_rows(engine, grammar_env(value))
                    self.assertEqual([row[:3] for row in rows], [("bad.rs", 1, "parse-error")])
                    self.assertIn("TQ_RUST_GRAMMAR" if value is None else "no-such-parser.so", rows[0][3])

    def test_log_lint_since_refuses_a_missing_grammar_without_writing_entries(self):
        # why: tq log lint records what lint found; with no grammar it found nothing and recorded a clean run.
        # catches: Writing an empty ledger run when no Rust file was read.
        self.changed_repo("bad.rs", SELF_COMPARE)
        ledger = self.repo / "lint.jsonl"
        output = self.tq("log", "lint", "--since", "HEAD", "--ledger", ledger, code=(2,), env=grammar_env(None))
        self.assertFalse(ledger.exists(), output)

    def test_catches_refuses_a_missing_grammar(self):
        # why: catches skipped every Rust note when the grammar was missing and reported no replays.
        # catches: Treating an unreadable Rust file as a file with no notes.
        self.git("init", "-q")
        self.write("n.rs", NOTED)
        self.write("n.patch", PATCH)
        self.commit("note")
        self.assertIn("n.rs:1: Cannot parse: Rust requires TQ_RUST_GRAMMAR", self.refused_catches(grammar_env(None)))

    def test_lint_since_reports_an_unreadable_assertion(self):
        # why: An assertion tq cannot read gates plain lint; --since dropped the same parse-error.
        # catches: Clearing every scan error under --since except the ast-grep-py one.
        self.changed_repo("s2.rs", UNREADABLE)
        for engine in ("ast-grep", "legacy"):
            with self.subTest(engine=engine):
                rows = self.since_rows(engine)
                self.assertEqual([row[:3] for row in rows], [("s2.rs", 3, "parse-error")])
        ledger = self.repo / "lint.jsonl"
        self.tq("log", "lint", "--since", "HEAD", "--ledger", ledger, code=(2,))
        self.assertFalse(ledger.exists())

    def test_catches_refuses_an_unreadable_noted_file(self):
        # why: A note in a file tq cannot read is never replayed.
        # catches: Skipping the file and reporting the remaining replays as complete.
        self.git("init", "-q")
        self.write("n.rs", NOTED.replace("assert_eq!(f(), 1);", "assert_eq!(f(), 1);\n    assert_eq!(f() 1, 1);"))
        self.write("n.patch", PATCH)
        self.commit("note")
        self.assertIn("n.rs:5: Cannot parse: cannot read the assertion's arguments", self.refused_catches())

    def test_lint_since_keeps_errors_in_unchanged_files_out_of_scope(self):
        # why: --since reports on changed files only; a broken file nobody touched is not this change's finding.
        # catches: Failing every --since run in a repository that keeps a deliberately invalid fixture.
        self.git("init", "-q")
        self.write("fixture.rs", "fn broken( {\n")
        self.commit("fixture")
        self.write("bad.rs", SELF_COMPARE.replace("fn t() {", "fn t() { // why: isolate changed-file selection"))
        self.assertEqual([row[:3] for row in self.since_rows("ast-grep")], [("bad.rs", 3, "self-compare")])

    def test_catches_reports_an_unrelated_unreadable_rust_file_as_advisory(self):
        # why: A compile-fail fixture holds no note, so it cannot hide a replay; a noted file still refuses.
        # catches: Refusing every replay because an unrelated committed fixture fails to parse.
        self.git("init", "-q")
        self.write("n.rs", NOTED)
        self.write("n.patch", PATCH)
        self.write("fixtures/bad.rs", "fn broken( {\n")
        self.commit("note and fixture")
        result = subprocess.run([sys.executable, "-I", str(ROOT / "tq"), "catches", "--json", "--cmd", "true {test}"],
                                cwd=self.repo, capture_output=True, text=True, timeout=45)
        self.assertTrue(result.stdout, result.stderr)
        self.assertEqual([row["path"] for row in json.loads(result.stdout)], ["n.rs"])
        self.assertIn("advisory: fixtures/bad.rs:1: Cannot parse", result.stderr)

    @unittest.skipUnless(os.environ.get("TQ_RUST_GRAMMAR"), "TQ_RUST_GRAMMAR is unset")
    def test_a_grammar_with_renamed_node_kinds_is_a_loud_parse_error(self):
        # why: tq reads closures by node kind; a grammar that parses cleanly under other names reads nothing.
        # catches: Checking only that the smoke parse has no syntax error, not the tree it builds.
        library = open(os.environ["TQ_RUST_GRAMMAR"], "rb").read()
        self.assertEqual(library.count(b"closure_expression\0"), 1)
        renamed = self.scratch / "renamed-parser.so"
        renamed.write_bytes(library.replace(b"closure_expression\0", b"closure_invocation\0"))
        path = self.write("ok.rs", "#[test]\nfn t() {\n    assert!(ready());\n}\n")
        result = self.tq("lint", "--engine", "ast-grep", "--json", path.name, code=(1,), env=grammar_env(str(renamed)))
        rows = json.loads(result)["findings"]
        self.assertEqual([(row["line"], row["rule"]) for row in rows], [(1, "parse-error")])
        self.assertIn("wrong Rust grammar", rows[0]["message"])

    @unittest.skipUnless(UNPATCHED, "TQ_TEST_UNPATCHED_RUST_GRAMMAR is unset")
    def test_an_unpatched_grammar_is_a_loud_parse_error(self):
        # why: The stock grammar misreads `|a,| a, |b,| ...` as an or-pattern with no syntax error.
        # catches: Registering whatever library TQ_RUST_GRAMMAR names without checking it is tq's.
        path = self.write("ok.rs", "#[test]\nfn t() {\n    assert!(ready());\n}\n")
        result = self.tq("lint", "--engine", "ast-grep", "--json", path.name, code=(1,), env=grammar_env(UNPATCHED))
        rows = json.loads(result)["findings"]
        self.assertEqual([(row["line"], row["rule"]) for row in rows], [(1, "parse-error")])
        self.assertIn("wrong Rust grammar", rows[0]["message"])


if __name__ == "__main__":
    unittest.main()
