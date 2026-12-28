"""Regression tests for the review before installing tq."""
import json
import os
import subprocess
import sys
import unittest

import test_tq as contract


class InstallReview(contract.TqCase):
    def test_advisory_python_failures_preserve_other_files(self):
        # why: optional assertion scans must retain gating findings from every scannable file.
        # catches: unparsing deep attributes/functions, or aborting on ast-grep/Python parse disagreement.
        sources = (
            ("if False:\n    x = obj" + ".field" * 350
             + "\ndef test_x():\n    assert True\n", [(4, "const-truth")]),
            ("def test_x():\n    value = " + " + ".join(["1"] * 350)
             + "\n    assert True\n", [(3, "const-truth")]),
            ("def test_x():\n    a = 01\n    assert a == 1\n", [(2, "parse-error")]),
        )
        self.write("b_control.py", "def test_control():\n    assert True\n")
        engines = ["legacy"]
        if contract.importlib.util.find_spec("ast_grep_py"):
            engines.append("ast-grep")
        for engine in engines:
            for source, wanted in sources:
                with self.subTest(engine=engine, source=source[:50]):
                    self.write("a_probe.py", source)
                    report = json.loads(self.tq("lint", "--engine", engine, "--json", ".", code=(1,)))
                    self.assertEqual([(row["path"], row["line"], row["rule"])
                                      for row in report["findings"]],
                                     [("a_probe.py", line, rule) for line, rule in wanted]
                                     + [("b_control.py", 2, "const-truth")])

    @unittest.skipUnless(contract.importlib.util.find_spec("ast_grep_py"), "needs ast-grep-py")
    def test_since_excludes_unselected_advisory_parse_errors(self):
        # why: a clean Git selection must pass even when the two Python parsers disagree elsewhere.
        # catches: attaching unselected parse errors or losing errors and sibling findings on full scans.
        self.git("init", "-q")
        self.write("test_control.py", "def test_control():\n    assert read() == 4\n")
        self.commit("base")
        self.write(".git/info/exclude", "test_stale.py\n")
        self.write("test_stale.py", "def test_x():\n    a = 01\n    assert a == 1\n")

        def rows(*args, code):
            report = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", *args, code=(code,)))
            return [(row["path"], row["line"], row["rule"]) for row in report["findings"]]

        self.assertEqual(rows("--since", "HEAD", code=0), [])
        self.write("test_control.py", "def test_control():\n    assert True\n")
        sibling = ("test_control.py", 2, "const-truth")
        self.assertEqual(rows("--since", "HEAD", code=1), [sibling])
        both = [sibling, ("test_stale.py", 2, "parse-error")]
        self.assertEqual(rows(".", code=1), both)
        self.write(".git/info/exclude", "")
        self.assertEqual(rows("--since", "HEAD", code=1),
                         [sibling, ("test_stale.py", 1, "missing-why"), ("test_stale.py", 2, "parse-error")])

    @unittest.skipUnless(contract.importlib.util.find_spec("ast_grep_py"), "needs ast-grep-py")
    @unittest.skipIf(sys.version_info >= (3, 14), "host parser supports Python 3.14 syntax")
    def test_newer_python_syntax_skips_only_the_advisory_scan(self):
        # why: a newer grammar can inventory a test that the optional host parser cannot read.
        # catches: rejecting valid 3.14 syntax or turning a skipped advisory into a fatal log lint error.
        self.git("init", "-q")
        self.write("README", "base")
        self.commit("base")
        sources = (
            'def test_template():  # why: rendering keeps its template value\n    value = t"<article>{load()}</article>"\n    assert value is not None\n',
            'def test_except():  # why: both errors keep the same recovery\n    try:\n        load()\n    except OSError, ValueError:\n'
            '        assert isinstance(load(), str)\n',
            '# café\ndef test_template():  # why: rendering keeps its template value\n'
            '    value = t"<article>{load()}</article>"\n    assert value is not None\n',
        )
        for source in sources:
            with self.subTest(source=source):
                self.write("test_new.py", source)
                for args in (("lint", "--engine", "ast-grep", "test_new.py"),
                             ("log", "--ledger", str(self.scratch / "ledger.jsonl"), "lint", "--engine",
                              "ast-grep", "--since", "HEAD")):
                    report = json.loads(self.tq(*args, "--json"))
                    errors = [row for row in report["findings"] if row["rule"] == "parse-error"]
                    self.assertEqual(len(errors), 1)
                    self.assertEqual(errors[0]["level"], "advisory")

    @unittest.skipUnless(contract.importlib.util.find_spec("ast_grep_py"), "needs ast-grep-py")
    def test_valid_zero_literals_and_strings_are_not_syntax_errors(self):
        # why: zero-only decimals, base-prefixed numbers and text remain valid Python.
        # catches: matching source text without checking the primary parser's integer nodes.
        self.write("test_zero.py", 'def test_zero():\n    values = (00, 0_0, 0x01, "01")\n'
                   '    assert len(values) == 4\n')
        rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", "test_zero.py"))["findings"]
        self.assertFalse(any(row["rule"] == "parse-error" for row in rows))
        self.write("test_zero.py", 'def test_zero():\n    value = t"{load()}"\n'
                   '    invalid = 01\n    assert value is not None\n')
        rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", "test_zero.py", code=(1,)))["findings"]
        self.assertEqual([(row["line"], row["level"]) for row in rows if row["rule"] == "parse-error"],
                         [(3, "error")])

    @unittest.skipUnless(contract.importlib.util.find_spec("ast_grep_py"), "needs ast-grep-py")
    def test_invalid_integer_literals_gate_with_newer_syntax(self):
        # why: optional scans must not turn invalid integers into passing results.
        # catches: old suffixes, dangling underscores, and invalid interpolation expressions.
        for value in ("0777L", "01l", "0_1L", "1_", 't"mode={0777L}"'):
            with self.subTest(value=value):
                self.write("test_mode.py", f"def test_mode():\n    mode = {value}\n    assert get_mode() == mode\n")
                rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", "test_mode.py", code=(1,)))["findings"]
                errors = [row for row in rows if row["rule"] == "parse-error" and row["level"] == "error"]
                self.assertTrue(errors)
                if value.startswith("t"):
                    self.assertIn("leading zeros", errors[0]["message"])
        for newer in ('value = t"{load()}"', 'try:\n        load()\n    except OSError, ValueError:\n        pass'):
            self.write("test_mode.py", "def test_mode():\n    " + newer + "\n    bad = 1_\n    assert get_mode() == bad\n")
            rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", "test_mode.py", code=(1,)))["findings"]
            self.assertTrue(any(row["rule"] == "parse-error" and row["level"] == "error" for row in rows))
        self.write("test_mode.py", "def test_mode():\n    mode = 01j\n    assert get_mode() == mode\n")
        self.tq("lint", "--engine", "ast-grep", "test_mode.py")

    @unittest.skipUnless(contract.importlib.util.find_spec("ast_grep_py"), "needs ast-grep-py")
    def test_python_314_grammar_and_source_encodings(self):
        # why: actual Python syntax and encoding determine whether a file gates.
        # catches: header rewriting, string concatenation, and decoding source twice.
        valid = ('except* OSError, ValueError:', 'except\tOSError, ValueError:',
                 'except (OSError), ValueError:', 'except OSError, errors["x:y"]:',
                 'except OSError, error(t"{x}"):')
        for header in valid:
            with self.subTest(header=header):
                self.write("test_mode.py", "def test_mode():\n    try:\n        load()\n    " + header + "\n        assert isinstance(load(), str)\n")
                report = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", "test_mode.py"))
                self.assertFalse(any(row["level"] == "error" for row in report["findings"]))
        self.write("test_mode.py", "def test_mode():\n    try:\n        load()\n    except OSError, *others:\n        assert isinstance(load(), str)\n")
        self.tq("lint", "--engine", "ast-grep", "test_mode.py", code=(1,))
        for value, code in (('t"{load()}" " suffix"', 1), ('"prefix" t"{load()}"', 1),
                            ('f"{load()}" t"{load()}"', 1), ('t"a" t"{load()}"', 0), ('t"{01j}"', 0)):
            with self.subTest(value=value):
                self.write("test_mode.py", "def test_mode():\n    mode = " + value + "\n    assert mode is not None\n")
                self.tq("lint", "--engine", "ast-grep", "test_mode.py", code=(code,))
        source = 'def test_mode():\n    mode = t"{load()}"\n    assert mode is not None\n'
        for data in (b"\xef\xbb\xbf# caf\xc3\xa9\n" + source.encode(),
                     b"# coding: latin-1\n# caf\xe9\n" + source.encode()):
            (self.repo / "test_mode.py").write_bytes(data)
            self.tq("lint", "--engine", "ast-grep", "test_mode.py")

    @unittest.skipUnless(contract.importlib.util.find_spec("ast_grep_py"), "needs ast-grep-py")
    @unittest.skipIf(sys.version_info >= (3, 14), "host parser supports Python 3.14 syntax")
    def test_missing_python_314_falls_back_to_gating(self):
        # why: an unavailable syntax checker cannot silently accept unreadable source.
        # catches: losing the gating error or emitting multiple unavailable notices.
        self.write("test_new.py", 'def test_new():\n    value = t"{load()}"\n    assert value is not None\n')
        env = dict(os.environ, TQ_PYTHON314="/nonexistent/python3.14")
        rows = json.loads(self.tq("lint", "--engine", "ast-grep", "--json", "test_new.py", env=env, code=(1,)))["findings"]
        self.assertEqual(sum("newer-syntax check unavailable" in row["message"] for row in rows), 1)
        self.assertTrue(any(row["rule"] == "parse-error" and row["level"] == "error" for row in rows))

    def test_deep_sources_are_advisory_and_scan_continues(self):
        # WHY: exceeding a parser's stack limit should preserve lint results from subsequent files.
        # catches: aborting the scan or treating valid deep source as a syntax error.
        self.write("a_deep.py", "VALUE = " + " + ".join(["1"] * 20_000) + "\n")
        self.write("b_deep.rs", "#[test]\nfn deep() { assert!(" + "(" * 1_200
                   + "flag()" + ")" * 1_200 + "); }\n")
        self.write("c_bad.py", "def test_bad():\n    assert True\n")
        rows = json.loads(self.tq("lint", "a_deep.py", "b_deep.rs", "--json"))["findings"]
        self.assertEqual([(row["path"], row["rule"], row["level"]) for row in rows], [
            ("a_deep.py", "too-deep", "advisory"),
            ("b_deep.rs", "too-deep", "advisory"),
        ])
        rows = json.loads(self.tq("lint", ".", "--json", code=(1,)))["findings"]
        self.assertEqual([(row["path"], row["rule"]) for row in rows], [
            ("a_deep.py", "too-deep"), ("b_deep.rs", "too-deep"), ("c_bad.py", "const-truth"),
        ])

    def test_long_module_expression_keeps_test_findings(self):
        # WHY: a parseable expression outside a test should not exhaust the scope walk.
        # catches: containing recursion errors without fixing the recursive module scope walk.
        self.write("test_chain.py", "VALUE = " + " + ".join(["'part'"] * 1_500)
                   + "\n\ndef test_bad():\n    assert True\n")
        rows = json.loads(self.tq("lint", ".", "--json", code=(1,)))["findings"]
        self.assertEqual([(row["line"], row["rule"]) for row in rows], [(4, "const-truth")])

    def test_deep_python_import_adds_no_diagnostic(self):
        # WHY: an unreadable imported module leaves an imported iterable unproven.
        # catches: crashing, reporting a skip for a dependency, or assuming it has data.
        self.write("pyproject.toml", "")
        self.write("pkg/gen.py", "CASES = [1]\nVALUE = " + " + ".join(["1"] * 20_000) + "\n")
        self.write("tests/test_cases.py", """
            from pkg.gen import CASES

            def test_cases():
                for case in CASES:
                    assert render(case) == "1"
            """)
        rows = json.loads(self.tq("lint", "tests/test_cases.py", "--json", code=(1,)))["findings"]
        self.assertEqual([(row["path"], row["line"], row["rule"]) for row in rows], [
            ("tests/test_cases.py", 3, "guarded-assert"),
        ])

    def test_deep_python_import_leaves_wrapper_comparison_unresolved(self):
        # WHY: advisory rules also read imported source, and must still leave the test scannable.
        # catches: containing only the guard refinement reader's parse failures.
        self.write("core.py", "def analyze(rows):\n    return Result(rows)\n")
        self.write("adapter.py", "from core import analyze as underlying\n"
                   "def analyze(rows):\n    return underlying(list(rows))\n"
                   "VALUE = " + " + ".join(["1"] * 20_000) + "\n")
        self.write("test_cases.py", """
            import adapter
            import core

            def test_pair():
                rows = [5, 9]
                assert core.analyze(rows).count == adapter.analyze(rows).count
            """)
        self.assertEqual(json.loads(self.tq("lint", "test_cases.py", "--json"))["findings"], [])

    def test_deep_rust_import_adds_no_diagnostic(self):
        # WHY: a crate's deep imported module should only leave its iterable unproven.
        # catches: reporting a skip for the test instead of silently skipping its dependency.
        self.write("Cargo.toml", '[package]\nname = "probe"\n')
        self.write("src/lib.rs", "mod values;\n")
        self.write("src/values.rs", "pub const CASES: [u8; 1] = [7];\n"
                   + "mod nested {" * 1_200 + "}" * 1_200)
        self.write("src/checks.rs", """
            use crate::values::CASES;
            #[test]
            fn test_cases() { for value in CASES { assert!(valid(value)); } }
            """)
        rows = json.loads(self.tq("lint", "src/checks.rs", "--json", code=(1,)))["findings"]
        self.assertEqual([(row["path"], row["line"], row["rule"]) for row in rows], [
            ("src/checks.rs", 3, "guarded-assert"),
        ])

    def test_nested_assertions_can_check_the_outcome(self):
        # WHY: a setup assertion followed by a mutation can still have an outcome check.
        # catches: looking at direct assertions only or crediting tests with just a precondition.
        self.check_lint("""
            def test_with():
                cache = {}
                assert not cache
                fill(cache)
                with open("expected") as stream:
                    assert cache["key"] == stream.read()

            def test_for():
                cache = {}
                assert not cache
                fill(cache)
                for key in ("left", "right"):
                    assert cache[key] == key.upper()

            def test_finally():
                cache = {}
                assert not cache
                fill(cache)
                try:
                    close(cache)
                finally:
                    assert cache["key"] == "value"

            def test_unchecked():
                cache = {}
                assert not cache
                fill(cache)
            """, "no-assert", ("def test_unchecked",))

    def test_unchecked_mock_requires_a_truthiness_assertion(self):
        # WHY: a dummy collaborator can accompany assertions that independently pin the result.
        # catches: flagging compared results, or missing direct and negated truthiness assertions.
        self.check_lint("""
            from unittest.mock import AsyncMock, MagicMock, Mock

            def test_result():
                logger = Mock()
                assert parse("1", logger) == 1

            def test_attribute():
                clock = MagicMock()
                scheduled = schedule(clock, "job")
                assert scheduled.name == "job"

            def test_comparison_under_not():
                sink = AsyncMock()
                assert not (render(sink, "x") != "<x>")

            def test_call_outside_assert():
                sink = Mock()
                render(sink, "x")
                assert output() == "<x>"

            def test_positive_truthiness():
                sink = Mock()
                assert render(sink, "x")  # unchecked positive

            def test_negative_truthiness():
                sink = Mock()
                assert not render(sink, "x")  # unchecked negative
            """, "absence-no-control", ("# unchecked positive", "# unchecked negative"))

    def test_python_loops_over_nonempty_text_and_literal_adapters(self):
        # WHY: these built-ins cannot erase the first item of a non-empty literal.
        # catches: overlooking literal types, empty input, or rebound built-ins.
        self.check_lint("""
            def test_text():
                for value in "abc":
                    assert accepts(value)

            def test_bytes():
                for value in b"xyz":
                    assert accepts(value)

            def test_reversed():
                for value in reversed([1, 2]):
                    assert accepts(value)

            def test_list():
                for value in list((1, 2)):
                    assert accepts(value)

            def test_tuple():
                for value in tuple([1, 2]):
                    assert accepts(value)

            def test_set():
                for value in set([1, 2]):
                    assert accepts(value)

            def test_empty_text():
                for value in "":
                    assert accepts(value)

            def test_empty_bytes():
                for value in b"":
                    assert accepts(value)

            def test_empty_adapter():
                for value in reversed([]):
                    assert accepts(value)

            def test_rebound_adapter():
                reversed = select
                for value in reversed([1, 2]):
                    assert accepts(value)
            """, "guarded-assert", ("def test_empty_text", "def test_empty_bytes",
                                    "def test_empty_adapter", "def test_rebound_adapter"))

    def test_rust_loops_over_nonempty_bytes_and_positive_steps(self):
        # WHY: a positive step can skip later items but preserves the first, and bytes are iterable.
        # catches: treating every step as positive or treating empty byte strings as non-empty.
        self.check_lint(r'''
            #[test]
            fn bytes() { for value in b"abc" { assert!(valid(value)); } }

            #[test]
            fn raw_bytes() { for value in br#"abc"# { assert!(valid(value)); } }

            #[test]
            fn escaped_bytes() { for value in b"\x00" { assert!(valid(value)); } }

            #[test]
            fn steps() { for value in (0..10).step_by(2) { assert!(valid(value)); } }

            #[test]
            fn empty_bytes() { for value in b"" { assert!(valid(value)); } }

            #[test]
            fn empty_raw_bytes() { for value in br#""# { assert!(valid(value)); } }

            #[test]
            fn continued_empty_bytes() {
                for value in b"\
                    " { assert!(valid(value)); }
            }

            #[test]
            fn zero_step() { for value in (0..10).step_by(0) { assert!(valid(value)); } }

            #[test]
            fn empty_range() { for value in (0..0).step_by(2) { assert!(valid(value)); } }
            ''', "guarded-assert", ("fn empty_bytes", "fn empty_raw_bytes", "fn continued_empty_bytes",
                                    "fn zero_step", "fn empty_range"), "checks.rs")

    def test_lint_parses_one_import_once_across_guarded_tests(self):
        # WHY: linting additional tests against the same module must not reparse that module.
        # catches: keeping the cache on an inspector or a single test file.
        self.write("pyproject.toml", "")
        self.write("pkg/core.py", "CASES = [1, 2]\n")
        for name in ("test_first.py", "test_second.py"):
            self.write(name, """
                from pkg.core import CASES

                def test_first():
                    for case in CASES:
                        assert render(case) == "1"

                def test_second():
                    for case in CASES:
                        assert render(case) == "2"
                """)
        result = subprocess.run(
            [sys.executable, "-I", "-c", """
import ast
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from tq_rules import lint

with patch.object(ast, "parse", wraps=ast.parse) as parse:
    result = lint.find(["test_first.py", "test_second.py"])
    reads = sum(Path(call.kwargs.get("filename", "")).name == "core.py"
                for call in parse.call_args_list)
print(json.dumps([reads, result.findings]))
""", str(contract.ROOT)], cwd=self.repo, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [1, []])

    def test_rust_guard_refinement_tolerates_non_string_cargo_names(self):
        # WHY: malformed crate metadata should not abort scanning an otherwise readable test.
        # catches: calling str.replace on a TOML integer in either name field.
        self.write("tests/checks.rs", """
            #[test]
            fn cases() { for value in get_cases() { assert!(valid(value)); } }
            """)
        for manifest in ('[package]\nname = 7\n', '[package]\nname = "sample"\n[lib]\nname = 7\n'):
            with self.subTest(manifest=manifest):
                self.write("Cargo.toml", manifest)
                rows = json.loads(self.tq("lint", "tests/checks.rs", "--json", code=(1,)))["findings"]
                self.assertEqual([(row["line"], row["rule"]) for row in rows], [(2, "guarded-assert")])
