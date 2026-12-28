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
        rule, suffix, *locations = header.split()
        body = body.strip("\n")
        source = body + "\n" if "\n" in body else WRAPPERS[suffix].format(body)
        name = NAMES.get(suffix, "{}" + suffix).format(f"case{number}")
        expected = [] if rule == "clean" else [(int(line), rule) for line in locations[0].split(",")]
        yield name, suffix, expected, source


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
        found = {name: [(row["line"], row["rule"]) for row in rows
                        if Path(row["path"]).name == name and row["rule"] in FORM_RULES]
                 for name in wanted}
        self.assertEqual(found, wanted, "\n".join(
            f"{name}: {(self.repo / name).read_text()}" for name in wanted if found[name] != wanted[name]))

    def test_python_forms(self):
        # why: each documented Python form is reported, and its nearest legitimate neighbour is not.
        # catches: missing a clock check in a conjunction, or treating an unused skip alias as applied.
        self.check_through_cli({".py"}, "--engine", "legacy")
        if HAS_AST:
            self.check_through_cli({".py"}, "--engine", "ast-grep")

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
        from tq_rules.code_tokens import calls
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
                forms = Forms(path)
                tests = [test]
                if suffix == ".dart":
                    entries = list(calls(forms.items))
                    tests = [Test("case", "case", forms.items[call.first].line,
                                  forms.items[call.first].line, forms.items[call.end].line,
                                  span_columns=(forms.items[call.first].column, forms.items[call.end].column),
                                  registration_sites=tuple((forms.items[entry.first].line,
                                                            forms.items[entry.first].column)
                                                           for entry in entries if entry == call or
                                                           entry.name == "group" and entry.first < call.first
                                                           and call.end < entry.end))
                             for call in entries if call.name in {"test", "testWidgets"}]
                self.assertEqual(sorted(forms.hits(tests)), rules)
                checked += 1
        self.assertGreater(checked, 100)

    def test_type_only_assert_warns_without_failing(self):
        # why: keeping this rule advisory lets a type contract warn without failing the run.
        # catches: restoring the rule at error level or counting advisory rows in the CLI exit.
        self.write("test_type.py", """
            def test_type():
                # why: the loader returns a typed record.
                # catches: the loader drops its record entirely.
                assert isinstance(load(), dict)
        """)
        engines = ["legacy", "ast-grep"] if HAS_AST else ["legacy"]
        reports = {}
        for engine in engines:
            output = self.tq("lint", "--engine", engine, "test_type.py")
            report = json.loads(self.tq("lint", "--json", "--engine", engine, "test_type.py"))
            reports[engine] = ("type-only-assert advisory:" in output,
                               [(row["rule"], row["level"]) for row in report["findings"]])
        self.assertEqual(reports, {engine: (True, [("type-only-assert", "advisory")]) for engine in engines})

    def test_python_scan_indexes_tokens_once(self):
        # why: doubling independent tests must not double the number of whole-file scans.
        # catches: filtering all tokens per test or asking ast for a source prefix per assertion.
        from unittest.mock import patch
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from tq_rules.assertion_forms import AssertionForms as Forms
        from tq_rules.source import Test

        class CountingTokens(list):
            visits = 0

            def __iter__(self):
                self.visits += 1
                return super().__iter__()

        for size in (100, 200):
            source = "".join(f"def test_row_{i:04d}():\n    assert read({i}) == {i}\n\n"
                             for i in range(size))
            forms = Forms(self.write("test_rows.py", source))
            forms.items = CountingTokens(forms.items)
            tests = [Test(str(i), str(i), line, line, line + 1)
                     for i, line in enumerate(range(1, size * 3, 3))]
            with patch("ast.get_source_segment", side_effect=AssertionError("full source scan")):
                self.assertEqual(list(forms.hits(tests)), [])
            self.assertLessEqual(forms.items.visits, 2)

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


    @unittest.skipUnless(HAS_DART, "needs ast-grep-py and TQ_DART_GRAMMAR")
    def test_dart_skip_belongs_to_registration(self):
        # why: a skip is attached to the declaration even if its title or body is a reference.
        # catches: requiring literal titles, selecting an intervening neighbour, or trusting client.test.
        self.git("init", "-q")
        source = """import 'package:test/test.dart';
void main() {
  const title = 'case';
  void checkPort() { expect(load(), 4); }
  test('old', () { expect(load(), 4); }, skip: true);
  test(title, () { expect(load(), 4); }, skip: true);
  test('case', checkPort,
       skip: true);
  group(title, () { test('case', () { expect(load(), 4); }); }, skip: true);
  client.test(title, checkPort, skip: true);
  client.test(skip: true);
}
"""
        self.write("load_test.dart", source.replace("skip: true", "skip: false").replace(
            "skip: false", "skip: true", 1))
        self.commit("base")
        self.write("load_test.dart", source)
        for args, lines in (((), [5, 6, 8, 9]), (("--since", "HEAD"), [6, 8, 9])):
            report = json.loads(self.tq("lint", "--json", "--engine", "ast-grep", *args, "load_test.dart"))
            self.assertEqual([(row["line"], row["rule"]) for row in report["findings"]],
                             [(line, "skip-no-reason") for line in lines])

        self.commit("with skips")
        self.write("load_test.dart", source.replace("test('old'", "test('renamed'"))
        report = json.loads(self.tq("lint", "--json", "--engine", "ast-grep", "--since", "HEAD",
                                    "load_test.dart"))
        self.assertEqual([(row["line"], row["rule"]) for row in report["findings"]], [(5, "skip-no-reason")])

    @unittest.skipUnless(HAS_AST, "needs ast-grep-py")
    def test_jvm_body_spans_preserve_positive_controls_and_assertion_checks(self):
        # why: declaration annotations must not replace the body span used by other checks.
        # catches: losing a positive control or counting a Java method name as an assertion.
        self.write("CaseTest.kt", "import kotlin.test.*\nclass CaseTest {\n"
                   "    private fun openSession() = Session()\n    @Test\n"
                   "    // why: Positive control. The default session is valid.\n"
                   "    fun valid() { openSession().close() }\n    @Test\n"
                   "    fun invalid() { assertFailsWith<IllegalArgumentException> { openSession() } }\n}\n")
        self.write("ChecksTest.java", JUNIT + "class ChecksTest {\n"
                   "  @Test void checkPort() { assertNotNull(load()); }\n"
                   "  @Test void port() { assertNotNull(load()); }\n}\n")
        for engine in ("legacy", "ast-grep"):
            with self.subTest(engine=engine, language="kotlin"):
                rows = json.loads(self.tq("lint", "--engine", engine, "--json", "CaseTest.kt"))["findings"]
                self.assertEqual([(row["line"], row["rule"]) for row in rows], [(4, "no-crash")])
            with self.subTest(engine=engine, language="java"):
                rows = json.loads(self.tq("lint", "--engine", engine, "--json", "ChecksTest.java"))["findings"]
                self.assertEqual([(row["line"], row["rule"]) for row in rows],
                                 [(4, "type-only-assert"), (5, "type-only-assert")])

    @unittest.skipUnless(HAS_AST, "needs ast-grep-py")
    def test_jvm_notes_above_the_annotation_block_stay_owned(self):
        # why: a method's evidence belongs above its whole annotation block.
        # catches: starting at @Test and losing notes above @Deprecated or @Suppress.
        reports = {}
        for suffix, header, extra, declaration in (
                ("java", JUNIT, "@Deprecated", "void run() { assertEquals(4, load()); }"),
                ("kt", "import kotlin.test.*;\n", '@Suppress("unused")',
                 "fun run() { assertEquals(4, load()); }")):
            self.repo = self.scratch / suffix
            self.repo.mkdir()
            self.git("init", "-q")
            name = "CaseTest." + suffix
            prefix = header + "class CaseTest {\n"
            self.write(name, prefix + "}\n")
            self.commit("base")
            base = self.git("rev-parse", "HEAD").strip()
            self.write(name, prefix + "// why: the stored revision survives a reload\n"
                       "// catches: a stale revision is returned\n" + extra + "\n@Test\n" + declaration + "\n}\n")
            self.commit("Add test\n\nTest-Phase: red")
            for engine in ("legacy", "ast-grep"):
                report = json.loads(self.tq("lint", "--json", "--engine", engine, "--since", base, name,
                                            code=(0, 1)))
                reports[suffix, engine] = report["findings"]
        self.assertEqual(reports, {(suffix, engine): [] for suffix in ("java", "kt")
                                  for engine in ("legacy", "ast-grep")})

    @unittest.skipUnless(HAS_AST, "needs ast-grep-py")
    def test_since_selects_individual_jvm_annotation_blocks(self):
        # why: a method's skip annotation belongs to that method regardless of annotation order.
        # catches: dropping a changed @Disabled/@Ignore before @Test or beside a separate declaration line.
        for suffix, header, ignored, declaration in (
                ("java", JUNIT, "Disabled", "void run() { assertEquals(4, load()); }"),
                ("kt", "import kotlin.test.*;\n", "Ignore", "fun run() { assertEquals(4, load()); }")):
            for index, (before, after) in enumerate((
                    ("@Test " + declaration, "@{skip}\n@Test " + declaration),
                    ("@Test\n" + declaration, "@Test\n@{skip}\n" + declaration),
                    ("@Test\n" + declaration, "@{skip}\n@Test\n" + declaration))):
                with self.subTest(language=suffix, order=index):
                    self.repo = self.scratch / f"{suffix}-{index}"
                    self.repo.mkdir()
                    self.git("init", "-q")
                    name = "CaseTest." + suffix
                    prefix = header + "class CaseTest {\n"
                    neighbour = "@" + ignored + "\n@Test " + declaration.replace("run()", "old()") + "\n"
                    self.write(name, prefix + before + "\n" + neighbour + "}\n")
                    self.commit("base")
                    base = self.git("rev-parse", "HEAD").strip()
                    source = prefix + after.replace("{skip}", ignored) + "\n" + neighbour + "}\n"
                    self.write(name, source)
                    skip_line = next(line for line, text in enumerate(source.splitlines(), 1)
                                     if text == "@" + ignored)
                    report = json.loads(self.tq("lint", "--json", "--engine", "ast-grep",
                                                "--since", base, name))
                    self.assertEqual([(row["line"], row["rule"]) for row in report["findings"]],
                                     [(skip_line, "skip-no-reason")])

if __name__ == "__main__":
    unittest.main()
