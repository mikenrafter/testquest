"""The assertion-form rules, driven by a table of one bad form and its nearest clean neighbour."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest

from test_tq import FIXTURES, ROOT, TqCase


HAS_AST = importlib.util.find_spec("ast_grep_py") is not None
HAS_DART = HAS_AST and bool(os.environ.get("TQ_DART_GRAMMAR"))
FORM_RULES = {"type-only-assert", "real-time", "skip-no-reason"}
JUNIT = "import org.junit.jupiter.api.*;\nimport static org.junit.jupiter.api.Assertions.*;\n"
WRAPPERS = {
    ".py": "def test_case():\n    {}\n",
    ".rs": "#[test]\nfn case() {{ {} }}\n",
    ".ts": "test('case', () => {{ {} }});\n",
    ".dart": "import 'package:test/test.dart';\nvoid main() {{ test('case', () async {{ {} }}); }}\n",
    ".java": JUNIT + "class Cases {{ @Test void run() {{ {} }} }}\n",
    ".kt": "import kotlin.test.*\nclass Cases {{ @Test fun run() {{ {} }} }}\n",
    ".c": "#include <assert.h>\nvoid test_case() {{ {} }}\n",
}
NAMES = {".py": "test_{}.py", ".ts": "{}.test.ts", ".dart": "{}_test.dart", ".c": "{}_test.c"}


def form_cases():
    text = (FIXTURES / "assertion_forms" / "forms.txt").read_text()
    for number, block in enumerate(text.split("\n== ")[1:]):
        header, _, body = block.partition("\n")
        rule, suffix = header.split()
        body = body.strip("\n")
        source = body + "\n" if "\n" in body else WRAPPERS[suffix].format(body)
        name = NAMES.get(suffix, "{}" + suffix).format(f"case{number}")
        yield name, suffix, set() if rule == "clean" else {rule}, source


class AssertionForms(TqCase):
    def check_through_cli(self, suffixes, *args):
        wanted = {}
        for name, suffix, rules, source in form_cases():
            if suffix in suffixes:
                self.write(name, source)
                wanted[name] = rules
        report = json.loads(self.tq("lint", "--json", *args, ".", code=(0, 1)))
        rows = report["findings"]
        self.assertEqual([row for row in rows if row["rule"] == "parse-error"], [])
        self.assertEqual({row["level"] for row in rows if row["rule"] in FORM_RULES}, {"advisory"})
        found = {name: {row["rule"] for row in rows if Path(row["path"]).name == name} & FORM_RULES
                 for name in wanted}
        self.assertEqual(found, wanted, "\n".join(
            f"{name}: {(self.repo / name).read_text()}" for name in wanted if found[name] != wanted[name]))

    def test_python_forms(self):
        # why: each documented Python form is reported, and its nearest legitimate neighbour is not.
        # catches: classifying a conjunction by its first call, or reading any `.skip` as a test skip.
        self.check_through_cli({".py"})

    @unittest.skipUnless(HAS_DART, "needs ast-grep-py and TQ_DART_GRAMMAR")
    def test_parsed_language_forms(self):
        # why: the rules depend on the test spans each real reader finds, not on spans a test makes up.
        # catches: dropping attributes or `testWidgets` that sit outside the span of a test body.
        self.check_through_cli(set(WRAPPERS) - {".py"}, "--engine", "ast-grep")

    def test_token_forms(self):
        # why: every form is checked on a plain Python install, which has no ast-grep to find the tests.
        # catches: a Kotlin, Rust or Dart iterator named `it` counted as a skipped test.
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from tq_rules.assertion_forms import AssertionForms as Forms
        from tq_rules.source import Test

        checked = 0
        for name, suffix, rules, source in form_cases():
            if suffix == ".py":
                continue
            with self.subTest(name=name, source=source):
                path = self.write(name, source)
                bodies = [line for line, text in enumerate(source.splitlines(), 1)
                          if any(word in text for word in ("case", "void run", "fun run"))]
                line = bodies[-1]
                test = Test("case", "case", line, line - 1 if suffix == ".rs" else line, line)
                self.assertEqual({rule for _, rule in Forms(path).hits([test])}, rules)
                checked += 1
        self.assertGreater(checked, 100)

    def test_unfinished_source(self):
        # why: an editor or agent can save a file mid-edit, and lint must still report the rest of the run.
        # catches: reading past the last token after `#[ignore` or `@Disabled(`.
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from tq_rules.assertion_forms import skips
        from tq_rules.code_tokens import tokens

        for suffix, source, wanted in (
                (".rs", "#[ignore", []), (".rs", "#[ignore]", [1]),
                (".java", "@Disabled(", [1]), (".java", "@", []),
                (".dart", "\n@Skip(", []), (".dart", "\n@Skip()", [2])):
            with self.subTest(source=source):
                self.assertEqual(list(skips(tokens(source, suffix), suffix)), wanted)

    def test_locations(self):
        # why: an allow comment binds to a line, so each finding must sit where a reader would put one.
        # catches: reporting a decorated skip on the `def` line, or one test's sleep on its neighbour.
        self.write("test_lines.py", """
            import pytest

            def test_type():
                assert load() is not None

            @pytest.mark.skip
            def test_skipped():
                assert load() == 4

            def test_sleep():
                time.sleep(1)
                assert load() == 4
            """)
        rows = json.loads(self.tq("lint", "--json", "test_lines.py"))["findings"]
        self.assertEqual([(row["line"], row["rule"]) for row in rows],
                         [(3, "type-only-assert"), (6, "skip-no-reason"), (10, "real-time")])

    @unittest.skipUnless(HAS_DART, "needs ast-grep-py and TQ_DART_GRAMMAR")
    def test_since_selects_a_skip_after_the_callback(self):
        # why: `skip:` follows the test body, so a diff that only adds it touches no line of that body.
        # catches: losing the new skip under --since, or reporting the untouched one beside it.
        head = "import 'package:test/test.dart';\nvoid main() {\n"
        old = "  test('old', () {\n    expect(load(), 4);\n  }, skip: true);\n"
        self.git("init", "-q")
        self.write("load_test.dart", head + old + "  test('new', () {\n    expect(load(), 5);\n  });\n}\n")
        self.commit("base")
        base = self.git("rev-parse", "HEAD").strip()
        self.write("load_test.dart", head + old + "  test('new', () {\n    expect(load(), 5);\n  },\n    skip: true);\n}\n")
        rows = json.loads(self.tq("lint", "--json", "--since", base, "--engine", "ast-grep",
                                  "load_test.dart"))["findings"]
        self.assertEqual([(row["line"], row["rule"]) for row in rows], [(9, "skip-no-reason")])


if __name__ == "__main__":
    unittest.main()
