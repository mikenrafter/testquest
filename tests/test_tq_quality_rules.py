"""Scratch-history contracts for the three test-quality rules."""
import json
from test_tq import TqCase

QUALITY = {"missing-why", "missing-catches", "launch-budget"}


class QualityRuleTests(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.write("README", "fixture")
        self.commit("Base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def phase(self, phase):
        self.commit("Fixture\n\nTest-Phase: " + phase)
        return self.git("rev-parse", "HEAD").strip()

    def lint(self, *args):
        result = json.loads(self.tq("lint", "--since", self.base, "--json", *args, code=(0, 1)))
        self.assertEqual([r for r in result["findings"] if r["rule"] == "parse-error"], [])
        return result

    def rows(self, rule, *args):
        return [r for r in self.lint(*args)["findings"] if r["rule"] == rule]

    def path(self, lang):
        return {"py": "test_quality.py", "dart": "test/quality_test.dart", "rs": "src/lib.rs",
                "ts": "tests/quality.test.ts"}[lang]

    def body(self, lang):
        return {"py": "assert actual() == 37", "dart": "expect(actual(), 37);", "rs": "assert_eq!(actual(), 37);",
                "ts": "expect(actual()).toBe(37);"}[lang]

    def opening(self, lang, name):
        return {"py": f"def test_{name}():", "dart": f"test('{name}', () {{", "ts": f"test('{name}', () => {{"}[lang]

    def notes(self, lang, why="contract", catches=True):
        prefix = "#" if lang == "py" else "//"
        return f"{prefix} why: {why}\n" + (f"{prefix} catches: stale state\n" if catches else "")

    def source(self, lang, cases):
        if lang == "rs":
            return "\n\n".join(f"#[test]\nfn test_{name}() {{\n" + "\n".join("    " + s for s in (notes + body).splitlines()) + "\n}" for name, notes, body in cases) + "\n"
        if lang == "py":
            return "\n\n".join(f"def test_{name}():\n" + "\n".join("    " + s for s in (notes + body).splitlines())
                                 for name, notes, body in cases) + "\n"
        header, footer = (("import { expect, test } from 'vitest';\n", "") if lang == "ts" else
                          ("import 'package:test/test.dart';\nvoid main() {\n", "}\n"))
        return header + "\n".join(
            f"  {self.opening(lang, name)}\n" + "\n".join("    " + s for s in (notes + body).splitlines()) + "\n  });"
            for name, notes, body in cases) + "\n" + footer

    def save(self, lang, cases):
        self.write(self.path(lang), self.source(lang, cases))

    def test_missing_why_ownership_and_old_tests(self):
        # why: new-test lint must neither flag old tests nor borrow neighboring rationale.
        # catches: scanning old tests or borrowing the preceding test's why
        for lang in ("py", "dart", "ts"):
            with self.subTest(lang=lang):
                old = [("old", "", self.body(lang))]
                self.save(lang, old)
                self.phase("green")
                self.base = self.git("rev-parse", "HEAD").strip()
                self.save(lang, [("old", "", self.body(lang).replace("37", "41"))] + [("explained", self.notes(lang), self.body(lang)), ("unexplained", self.notes(lang).replace("why:", "somewhy:"), self.body(lang))])
                self.phase("green")
                rows = self.rows("missing-why")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["path"], self.path(lang))
                self.assertIn("unexplained", (self.repo / self.path(lang)).read_text().splitlines()[rows[0]["line"] - 1])

    def test_missing_catches_birth_phase(self):
        # why: green births edited in red stay exempt while red births require fault names.
        # catches: using last edit phase instead of birth phase
        for lang in ("py", "dart", "ts"):
            with self.subTest(lang=lang):
                cases = [("green_birth", self.notes(lang, catches=False), self.body(lang))]
                self.save(lang, cases)
                self.phase("green")
                cases[0] = ("green_birth", self.notes(lang, catches=False), self.body(lang).replace("37", "41"))
                self.save(lang, cases + [("missing", self.notes(lang, catches=False), self.body(lang)), ("repaired", self.notes(lang, catches=False), self.body(lang)), ("named", self.notes(lang), self.body(lang))])
                self.phase("red")
                current = (self.repo / self.path(lang)).read_text()
                prefix = "#" if lang == "py" else "//"
                current = current.replace(self.body(lang), self.body(lang).replace("37", "41"))
                marker = self.opening(lang, "repaired")
                current = current.replace(marker, marker + "\n    " + prefix + " catches: lost updates")
                self.write(self.path(lang), current)
                self.phase("green")
                rows = self.rows("missing-catches")
                self.assertEqual(len(rows), 1)
                self.assertIn("missing", (self.repo / self.path(lang)).read_text().splitlines()[rows[0]["line"] - 1])
                self.base = self.git("rev-parse", "HEAD").strip()

    def test_budget_default_boundary_and_reason(self):
        # why: twelve red births are allowed; only overflow with budget rationale is exempt.
        # catches: resetting counts per commit or accepting any overflow why
        for lang in ("py", "dart", "rs", "ts"):
            with self.subTest(lang=lang):
                cases = [(f"case_{n:02}", self.notes(lang), self.body(lang)) for n in range(1, 13)]
                self.save(lang, cases)
                self.phase("red")
                self.assertEqual(self.rows("launch-budget"), [])
                cases += [("case_13", self.notes(lang, "BUDGET: distinct history risk"), self.body(lang)),
                          ("case_14", self.notes(lang, "budgetary concerns"), self.body(lang)),
                          ("case_15", self.notes(lang, "contract"), self.body(lang))]
                source = self.source(lang, cases)
                if lang == "py":
                    source = source.replace("def test_case_15():\n    # why: contract", 'def test_case_15():\n    """why: contract\n    budget: must not leak from a second line\n    """')
                else:
                    opening = self.opening("ts" if lang == "ts" else "dart", "case_15")
                    source = source.replace(opening + "\n    // why: contract", opening + "\n    /* why: contract\n       budget: must not leak from a second line */")
                self.write(self.path(lang), source)
                self.phase("red")
                rows = self.rows("launch-budget")
                self.assertEqual(len(rows), 2)
                lines = (self.repo / self.path(lang)).read_text().splitlines()
                self.assertEqual([lines[r["line"] - 1].strip() for r in rows],
                                 [lines[i].strip() for i in range(len(lines)) if "case_14" in lines[i] or "case_15" in lines[i]])
                self.base = self.git("rev-parse", "HEAD").strip()

    def test_budget_counts_parametrized_once_and_excludes_green(self):
        # why: quota counts test definitions rather than invocations or green births.
        # catches: counts parametrized cases separately or counts non-red births
        self.write("test_green.py", self.source("py", [(f"green_{n}", self.notes("py"), self.body("py")) for n in range(20)]))
        self.phase("green")
        cases = [(f"red_{n}", self.notes("py"), self.body("py")) for n in range(12)]
        self.write("test_quality.py", "import pytest\n@pytest.mark.parametrize('value', range(30))\n" + self.source("py", cases).replace("def test_red_0():", "def test_red_0(value):"))
        self.phase("red")
        self.assertEqual(self.rows("launch-budget"), [])
        self.write("test_extra.py", self.source("py", [("extra", self.notes("py"), self.body("py"))]))
        self.phase("red")
        self.assertEqual([r["path"] for r in self.rows("launch-budget")], ["test_extra.py"])

    def test_budget_excludes_no_crash_and_source_reading(self):
        # why: existing classifiers define which tests consume the launch quota.
        # catches: counting no-crash or source-reading tests toward twelve
        self.write("product.py", "VALUE = 37\n")
        self.write("test_excluded.py", "from pathlib import Path\n" + self.source("py", [
            ("no_crash", self.notes("py"), "run_product()"),
            ("source", self.notes("py"), "assert 'VALUE' in Path('product.py').read_text()")]))
        cases = [(f"red_{n:02}", self.notes("py"), self.body("py")) for n in range(12)]
        self.save("py", cases)
        self.phase("red")
        self.assertTrue({"no-crash", "source-reading"} <= {r["rule"] for r in self.lint()["findings"]})
        self.assertEqual(self.rows("launch-budget"), [])
        self.save("py", cases + [("red_13", self.notes("py"), self.body("py"))])
        self.phase("red")
        self.assertEqual(len(self.rows("launch-budget")), 1)

    def wrap_unittest(self):
        path = self.repo / self.path("py")
        text = path.read_text().replace("():", "(self):")
        path.write_text("import unittest\nclass Sample(unittest.TestCase):\n" +
                        "\n".join("    " + line for line in text.splitlines()) + "\n")

    def test_registry_suppression_and_custom_budget(self):
        # why: rules must be discoverable, suppressible, and honor the configured quota.
        # catches: opt-in-only rules or ignoring suppressions and custom launch cap
        registry = self.tq("rules")
        for rule in sorted(QUALITY):
            self.assertIn(rule, registry)
        self.write(self.path("py"), "# tq: allow missing-why fixture deliberately has no rationale\n" +
                   self.source("py", [("allowed", "", self.body("py")), ("violation", "", self.body("py"))]))
        self.phase("red")
        result = self.lint()
        self.assertEqual(len([r for r in result["findings"] if r["rule"] == "missing-why"]), 1)
        self.assertEqual(len([r for r in result["suppressed"] if r["rule"] == "missing-why"]), 1)
        self.assertEqual(len(self.rows("launch-budget", "--launch-budget", "1")), 1)

    def test_unsupported_language_skip_with_python_positive_control(self):
        # why: unsupported rules must disclose skips rather than imply a successful check.
        # catches: silently reporting unsupported languages as passing
        self.save("py", [("violation", "", self.body("py"))])
        self.phase("red")
        python_only = self.lint()
        self.assertEqual([r for r in python_only.get("skipped", []) if r["rule"] in QUALITY], [])
        self.assertEqual(len([r for r in python_only["findings"] if r["rule"] == "missing-why"]), 1)
        self.write("quality_test.c", "#include <assert.h>\nvoid test_state(void) { assert(actual() == 37); }\n")
        self.phase("red")
        result = self.lint()
        self.assertEqual(len([r for r in result["findings"] if r["rule"] == "missing-why"]), 1)
        skips = [r for r in result.get("skipped", []) if r["rule"] in QUALITY]
        self.assertEqual(len(skips), 3)
        self.assertEqual({r["rule"] for r in skips}, QUALITY)
        for row in skips:
            self.assertEqual(set(row), {"rule", "path", "reason"})
            self.assertEqual(row["path"], "quality_test.c")
            self.assertTrue(row["reason"].strip())

    def test_legacy_red_edits_are_not_births(self):
        # why: exceeds launch budget because ratcheting legacy edits has separate history semantics.
        # catches: treating the first in-range red touch as a birth (W2)
        for lang in ("py", "dart", "ts"):
            with self.subTest(lang=lang):
                cases = [(f"legacy_{n:02}", self.notes(lang, catches=False), self.body(lang)) for n in range(14)]
                self.save(lang, cases)
                self.phase("green")
                self.base = self.git("rev-parse", "HEAD").strip()
                changed = [(name, note, body.replace("37", "41")) for name, note, body in cases]
                self.save(lang, changed + [("empty", self.notes(lang, catches=False) + ("# catches:\n" if lang == "py" else "// catches:\n"), self.body(lang)),
                                           *[(f"fresh_{n:02}", self.notes(lang), self.body(lang)) for n in range(11)],
                                           ("overflow", self.notes(lang), self.body(lang))])
                self.phase("red")
                result = self.lint()
                lines = (self.repo / self.path(lang)).read_text().splitlines()
                catches = [r for r in result["findings"] if r["rule"] == "missing-catches"]
                budget = [r for r in result["findings"] if r["rule"] == "launch-budget"]
                self.assertEqual(len(catches), 1)
                self.assertIn("empty", lines[catches[0]["line"] - 1])
                self.assertEqual(len(budget), 1)
                self.assertIn("overflow", lines[budget[0]["line"] - 1])
                self.base = self.git("rev-parse", "HEAD").strip()

    def test_why_placement_table(self):
        # why: exceeds launch budget to distinguish supported rationale ownership placements.
        # catches: searching only initial body comments for why (W4)
        variants = [
            ("py", "# why: declaration contract\ndef test_explained():\n    assert actual() == 37\n"),
            ("py", "import pytest\n# why: parameter contract\n@pytest.mark.parametrize('x', [1, 2])\ndef test_explained(x):\n    assert actual(x) == 37\n"),
            ("py", 'def test_explained():\n    """why: docstring contract."""\n    assert actual() == 37\n'),
            ("dart", "// why: declaration contract\ntest('explained', () {\n    expect(actual(), 37);\n});\n"),
            ("dart", "/// why: declaration contract\ntest('explained', () {\n    expect(actual(), 37);\n});\n"),
            ("dart", "/* why: declaration contract */\ntest('explained', () {\n    expect(actual(), 37);\n});\n")]
        for number, (lang, explained) in enumerate(variants):
            with self.subTest(source=explained):
                # A fresh name and body per variant: an unchanged test, or an exact-body rename of one,
                # from an earlier variant is not a birth.
                body = self.body(lang).replace("37", str(40 + number))
                violation = self.source(lang, [(f"unexplained_{number}", "", body)])
                if lang == "dart":
                    explained = "\n".join("  " + line for line in explained.splitlines())
                    source = violation.replace("void main() {\n", "void main() {\n" + explained + "\n")
                else:
                    source = explained + "\n" + violation
                self.write(self.path(lang), source)
                self.phase("red")
                rows = self.rows("missing-why")
                self.assertEqual(len(rows), 1)
                self.assertIn("unexplained", (self.repo / self.path(lang)).read_text().splitlines()[rows[0]["line"] - 1])
                self.base = self.git("rev-parse", "HEAD").strip()


    def test_inconclusive_text_and_exit_status(self):
        # why: exceeds budget to make unjudged history visible at the CLI gate (S2).
        # catches: text hides skipped records or reports them with exit zero
        self.save("py", [("pending", self.notes("py"), self.body("py"))])
        self.wrap_unittest()
        self.assertEqual(self.tq("lint", "--since", self.base, code=(3,)),
                         "inconclusive: missing-catches test_quality.py: not committed\n"
                         "inconclusive: launch-budget test_quality.py: not committed\n")
        self.phase("red")
        self.assertEqual(self.tq("lint", "--since", self.base), "")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("quality_test.c", "#include <assert.h>\nvoid test_state(void) { assert(actual() == 37); }\n")
        self.phase("red")
        self.assertEqual(self.tq("lint", "--since", self.base),
                         "inconclusive: 1 test file: unsupported language\n")

    def test_catches_comment_docstring_and_mid_sentence_agree(self):
        # why: exceeds budget to enforce the same fault ownership for lint and replay.
        # catches: mid-sentence catches satisfies lint or docstring faults never reach replay
        self.write("test_faults.py", '''
            def test_comment():
                # why: exact revision
                # catches: stale revision
                assert actual() == 37

            def test_docstring():
                """why: exact count
                catches: dropped item
                """
                assert actual() == 42

            def test_sentence():
                # why: this catches: nothing yet
                assert actual() == 43

            def test_doc_sentence():
                """why: this catches: nothing yet"""
                assert actual() == 44
        ''')
        self.phase("red")
        rows = self.rows("missing-catches")
        lines = (self.repo / "test_faults.py").read_text().splitlines()
        self.assertEqual([lines[r["line"] - 1].strip() for r in rows],
                         ["def test_sentence():", "def test_doc_sentence():"])
        replays = json.loads(self.tq("catches", "--repo", self.repo, "--json"))
        self.assertEqual([(r["test"], r["description"], r["status"]) for r in replays],
                         [("test_faults.test_comment", "stale revision", "unreplayable"),
                          ("test_faults.test_docstring", "dropped item", "unreplayable")])

    def test_budget_ledger_owns_overflow_and_suppression(self):
        # why: budget overflow must retain its test identity in persisted lint evidence (S6).
        # catches: accessing removed quality snapshots or dropping suppressed row owners
        cases = [(f"value_{n}", self.notes("py"), f"assert read({n}) == {n + 40}")
                 for n in range(1, 14)]
        self.save("py", cases)
        self.phase("red")
        ledger = self.scratch / "budget.jsonl"
        for suppressed in (False, True):
            with self.subTest(suppressed=suppressed):
                if suppressed:
                    path = self.repo / self.path("py")
                    path.write_text(path.read_text().replace("def test_value_13():",
                        "# tq: allow launch-budget extra independent risk\ndef test_value_13():"))
                    self.phase("review-fix")
                result = json.loads(self.tq("log", "--ledger", ledger, "--global-ledger", "none",
                    "lint", "--since", self.base, "--json", code=(0,) if suppressed else (1,)))
                bucket = "suppressed" if suppressed else "findings"
                self.assertEqual([row["rule"] for row in result[bucket]], ["launch-budget"])
                events = [json.loads(line) for line in ledger.read_text().splitlines()]
                self.assertEqual((events[-1]["test"], events[-1]["offset"]),
                                 ("test_quality.py::test_value_13", 0))

    def test_restored_base_test_does_not_hide_new_birth(self):
        # why: past the launch budget because restoring a deleted base test crashed the whole scan and hid new findings (S7).
        # catches: dereferencing an absent old version for a restored legacy identity
        original = "def test_total():\n    assert total() == 37\n"
        self.write("test_total.py", original)
        self.phase("green")
        self.base = self.git("rev-parse", "HEAD").strip()
        (self.repo / "test_total.py").unlink()
        self.phase("green")
        self.assertEqual(self.lint()["findings"], [])
        self.write("test_total.py", original + "\ndef test_new():\n    assert count() == 42\n")
        self.phase("red")
        self.assertEqual([(r["line"], r["rule"]) for r in self.lint()["findings"]],
                         [(4, "missing-catches"), (4, "missing-why")])

    def test_python_rename_then_reused_name_keeps_legacy_history_verdict(self):
        # why: JVM identity tracking must not change established Python birth verdicts.
        # catches: charging notes to a reused name after a legacy Python test is renamed
        def source(name, value):
            return (f"def {name}():\n    assert f({value}) == {value}\n"
                    f"    assert g({value}) == 1\n")
        padding = "".join(f"# ctx {i}\n" for i in range(15))
        self.write("test_a.py", source("test_x", 37) + padding)
        self.phase("green")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.write("test_a.py", source("test_y", 37) + padding)
        self.phase("red")
        self.write("test_a.py", source("test_y", 37) + "\n\n" + source("test_x", 99) + padding)
        self.phase("red")
        self.assertEqual(self.lint()["findings"], [])

    def test_dart_group_notes_only_cover_ancestors(self):
        # why: past the launch budget because a closed sibling group's notes covered the next group's tests and hid all three rules (S8).
        # catches: brace counts borrow notes from closed siblings or loops lose ancestor notes
        self.write(self.path("dart"), """import 'package:test/test.dart';
void main() {
  // why: budget permits independent draft histories
  // catches: stale drafts
  group('drafts', () {
    for (final revision in [37, 38]) {
      test('revision', () { expect(draft(revision), 37); });
    }
  });
  group('published', () {
    for (final revision in [41, 42]) {
      test('revision', () { expect(published(revision), 42); });
    }
  });
}
""")
        self.phase("red")
        result = self.lint("--launch-budget", "1")
        self.assertEqual([(r["line"], r["rule"]) for r in result["findings"]],
                         [(12, "launch-budget"), (12, "missing-catches"), (12, "missing-why")])
        result = self.lint("--launch-budget", "2")
        self.assertEqual([(r["line"], r["rule"]) for r in result["findings"]],
                         [(12, "missing-catches"), (12, "missing-why")])

    def test_dart_block_comment_is_keyed_by_its_first_line(self):
        # why: past the launch budget because a block that closes above a test must not lend that test a note opened above an earlier one (argue-5).
        # catches: keying a block comment by its closing line credits the commented-out test's why to the next test
        self.write(self.path("dart"), """import 'package:test/test.dart';
void main() {
  /* why: first reason
  test('first', () { expect(draft(), 37); });
  */
  test('second', () { expect(published(), 42); });
}
""")
        self.phase("red")
        result = self.lint()
        self.assertEqual([(r["line"], r["rule"]) for r in result["findings"]],
                         [(6, "missing-catches"), (6, "missing-why")])

    def test_quality_history_leaves_parse_errors_to_lint(self):
        # why: exceeds budget because birth history must preserve the slice parser diagnostic.
        # catches: birth inventory reparses Rust and aborts before the selected Python rule runs
        self.write("lib.rs", "#[test]\nfn broken() { assert_eq!(count(&[1, 2]) 2, 2); }\n")
        self.write("test_selected.py", "def test_selected():\n    assert actual() == 37\n")
        self.phase("red")
        result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
        self.assertEqual([(row["path"], row["line"], row["rule"]) for row in result["findings"]],
                         [("lib.rs", 2, "parse-error"), ("test_selected.py", 1, "missing-catches"),
                          ("test_selected.py", 1, "missing-why")])

    def test_multiline_dart_fault_description(self):
        # why: exceeds budget because replay descriptions must be readable across block-comment layouts.
        # catches: preserving indentation and newlines in a multiline catches description
        for note in ("// catches: save drops the revision", "/* catches: save drops\n       the revision */"):
            with self.subTest(note=note):
                self.save("dart", [("revision", "// why: revision survives save\n" + note + "\n", self.body("dart")),
                                   ("unexplained", "// why: independent count\n", "expect(count(), 42);")])
                self.phase("red")
                rows = self.rows("missing-catches")
                self.assertEqual(len(rows), 1)
                self.assertIn("unexplained", (self.repo / self.path("dart")).read_text().splitlines()[rows[0]["line"] - 1])
                replays = json.loads(self.tq("catches", "--repo", self.repo, "--json"))
                self.assertEqual([(r["description"], r["status"]) for r in replays],
                                 [("save drops the revision", "unreplayable")])

    def test_rust_birth_notes_and_budget_exemptions(self):
        # why: Rust must count behavioral red births without charging no-panic, source or green tests.
        # catches: skipping Rust history or charging exempt tests against the launch budget
        self.save("rs", [("green", self.notes("rs", catches=False), self.body("rs"))])
        self.phase("green")
        green = [("green", self.notes("rs", catches=False), self.body("rs").replace("37", "41"))]
        red = [(f"red_{n:02}", self.notes("rs"), self.body("rs")) for n in range(12)]
        exempt = [("no_panic", self.notes("rs"), "run_product();"),
                  ("source", self.notes("rs"), 'assert!(std::fs::read_to_string("src/product.rs").unwrap().contains("VALUE"));')]
        self.write("src/product.rs", "const VALUE: u32 = 37;\n")
        self.save("rs", green + exempt + red)
        self.phase("red")
        result = self.lint()
        self.assertTrue({"no-crash", "source-reading"} <= {r["rule"] for r in result["findings"]})
        self.assertEqual([r for r in result["findings"] if r["rule"] in QUALITY], [])
        self.assertEqual([r for r in result.get("skipped", []) if r["rule"] in QUALITY], [])
        self.save("rs", green + exempt + red + [("overflow", "", self.body("rs"))])
        self.phase("red")
        self.assertEqual(sorted(r["rule"] for r in self.lint()["findings"] if r["rule"] in QUALITY),
                         ["launch-budget", "missing-catches", "missing-why"])
