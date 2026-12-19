"""Scratch-history contracts for the four test-quality rules."""
import json
from test_tq import TqCase

QUALITY = {"missing-why", "missing-catches", "launch-budget", "loosened-assertion"}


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
        return "test_quality.py" if lang == "py" else "test/quality_test.dart"

    def body(self, lang):
        return "assert actual() == 37" if lang == "py" else "expect(actual(), 37);"

    def notes(self, lang, why="contract", catches=True):
        prefix = "#" if lang == "py" else "//"
        return f"{prefix} why: {why}\n" + (f"{prefix} catches: stale state\n" if catches else "")

    def source(self, lang, cases):
        if lang == "py":
            return "\n\n".join(f"def test_{name}():\n" + "\n".join("    " + s for s in (notes + body).splitlines())
                                 for name, notes, body in cases) + "\n"
        return "import 'package:test/test.dart';\nvoid main() {\n" + "\n".join(
            f"  test('{name}', () {{\n" + "\n".join("    " + s for s in (notes + body).splitlines()) + "\n  });"
            for name, notes, body in cases) + "\n}\n"

    def save(self, lang, cases):
        self.write(self.path(lang), self.source(lang, cases))

    def test_missing_why_ownership_and_old_tests(self):
        # why: new-test lint must neither flag old tests nor borrow neighboring rationale.
        # catches: scanning old tests or borrowing the preceding test's why
        for lang in ("py", "dart"):
            with self.subTest(lang=lang):
                old = [("old", "", self.body(lang))]
                self.save(lang, old)
                self.phase("green")
                self.base = self.git("rev-parse", "HEAD").strip()
                self.save(lang, [("old", "", self.body(lang).replace("37", "41"))] + [("explained", self.notes(lang), self.body(lang)), ("unexplained", "", self.body(lang))])
                self.phase("green")
                rows = self.rows("missing-why")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["path"], self.path(lang))
                self.assertIn("unexplained", (self.repo / self.path(lang)).read_text().splitlines()[rows[0]["line"] - 1])

    def test_missing_catches_birth_phase(self):
        # why: green births edited in red stay exempt while red births require fault names.
        # catches: using last edit phase instead of birth phase
        for lang in ("py", "dart"):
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
                marker = "def test_repaired():" if lang == "py" else "test('repaired', () {"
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
        for lang in ("py", "dart"):
            with self.subTest(lang=lang):
                cases = [(f"case_{n:02}", self.notes(lang), self.body(lang)) for n in range(1, 13)]
                self.save(lang, cases)
                self.phase("red")
                self.assertEqual(self.rows("launch-budget"), [])
                cases += [("case_13", self.notes(lang, "BUDGET: distinct history risk"), self.body(lang)),
                          ("case_14", self.notes(lang), self.body(lang)),
                          ("case_15", self.notes(lang), self.body(lang))]
                self.save(lang, cases)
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

    def weakened(self, before, after, unittest_style=False):
        for lang in ("py", "dart"):
            for phase in ("green", "review-fix", "bug-fix", "hardening"):
                with self.subTest(lang=lang, phase=phase):
                    self.save(lang, [("weakened", self.notes(lang), before[lang]), ("tightened", self.notes(lang), after[lang])])
                    if unittest_style and lang == "py":
                        self.wrap_unittest()
                    self.phase("red")
                    self.base = self.git("rev-parse", "HEAD").strip()
                    self.save(lang, [("weakened", self.notes(lang), after[lang]), ("tightened", self.notes(lang), before[lang]), ("new_weak", self.notes(lang), after[lang])])
                    if unittest_style and lang == "py":
                        self.wrap_unittest()
                    commit = self.phase(phase)
                    rows = self.rows("loosened-assertion")
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["commit"], commit)
                    self.assertIn("weakened", rows[0]["test"])
                    self.assertEqual([line.strip() for line in rows[0]["before"]], before[lang].splitlines())
                    self.assertEqual([line.strip() for line in rows[0]["after"]], after[lang].splitlines())

    def wrap_unittest(self):
        path = self.repo / self.path("py")
        text = path.read_text().replace("():", "(self):")
        path.write_text("import unittest\nclass Sample(unittest.TestCase):\n" +
                        "\n".join("    " + line for line in text.splitlines()) + "\n")

    def test_removed_assertion(self):
        # why: removing one assertion weakens a test even if another survives.
        # catches: checking only whether any assertion remains
        self.weakened({"py": "assert actual() == 37\nassert ready()", "dart": "expect(actual(), 37);\nexpect(ready(), isTrue);"},
                      {"py": "assert ready()", "dart": "expect(ready(), isTrue);"})

    def test_equality_replaced_by_containment_range_or_approx(self):
        # why: equivalent-looking checks may admit previously rejected outputs.
        # catches: treating all assertion replacements as equally strong
        for py, dart in [("assert 37 in actual()", "expect(actual(), contains(37));"),
                         ("assert 30 < actual() < 40", "expect(actual(), inInclusiveRange(30, 40));"),
                         ("assert actual() == pytest.approx(37)", "expect(actual(), closeTo(37, 1));"),
                         ("assert actual() is not None", "expect(actual(), isNotNull);")]:
            self.weakened({"py": "assert actual() == 37", "dart": "expect(actual(), 37);"}, {"py": py, "dart": dart})

        for py in ("self.assertIn(37, actual())", "self.assertIsNotNone(actual())",
                   "self.assertAlmostEqual(actual(), 37, delta=0.5)"):
            with self.subTest(unittest_form=py):
                self.weakened({"py": "self.assertEqual(actual(), 37)", "dart": "expect(actual(), equals(37));"},
                              {"py": py, "dart": "expect(actual(), isNotNull);"}, unittest_style=True)

    def test_literal_replaced_by_wildcard_or_type(self):
        # why: a matcher can discard the entire literal oracle without removing an assertion.
        # catches: examining operators while ignoring expected matcher changes
        for dart in ("expect(actual(), anything);", "expect(actual(), isA<int>());"):
            self.weakened({"py": "assert actual() == 37", "dart": "expect(actual(), 37);"}, {"py": "assert actual() == ANY", "dart": dart})

    def test_widened_tolerance(self):
        # why: tolerance widening changes accepted error while tightening must stay quiet.
        # catches: ignoring numeric tolerance changes or flagging tighter tolerances
        for old, new in [("abs=0.01", "abs=0.5"), ("rel=5", "rel=10"),
                         ("1e-3", "1e-2"), ("abs=0.001", "rel=0.1")]:
            with self.subTest(tolerance=(old, new)):
                self.weakened({"py": f"assert actual() == pytest.approx(37, {old})", "dart": "expect(actual(), closeTo(37, 5));"},
                              {"py": f"assert actual() == pytest.approx(37, {new})", "dart": "expect(actual(), closeTo(37, 10));"})
        for old, new in [("delta=1e-3", "delta=1e-2"), ("places=5", "places=2")]:
            with self.subTest(unittest_tolerance=(old, new)):
                self.weakened({"py": f"self.assertAlmostEqual(actual(), 37, {old})", "dart": "expect(actual(), closeTo(37, 5));"},
                              {"py": f"self.assertAlmostEqual(actual(), 37, {new})", "dart": "expect(actual(), closeTo(37, 10));"}, unittest_style=True)

    def test_skip_and_xfail_additions(self):
        # why: disabling execution weakens unchanged assertion bodies in either language.
        # catches: examining only assertion lines and missing skip or xfail markers
        for decorator, body, dart_skip in [
                ("@pytest.mark.skip(reason='later')", "", "true"),
                ("@pytest.mark.xfail(reason='later')", "", "'flaky'"),
                ("@pytest.mark.skipif(True, reason='later')", "", "'flaky'"),
                ("@unittest.skip('later')", "", "'flaky'"),
                ("@unittest.skipIf(True, 'later')", "", "'flaky'"),
                ("", "self.skipTest('later')\n", "'flaky'")]:
            with self.subTest(skip=(decorator, body)):
                self.save("py", [("disabled", self.notes("py"), self.body("py"))])
                self.wrap_unittest()
                original = (self.repo / self.path("py")).read_text()
                dart = self.source("dart", [("disabled", self.notes("dart"), self.body("dart"))])
                self.write(self.path("dart"), dart)
                self.phase("red")
                self.base = self.git("rev-parse", "HEAD").strip()
                changed = original.replace("    def test_disabled", "    " + decorator + "\n    def test_disabled") if decorator else original
                changed = changed.replace("        assert", "        " + body.replace("\n", "\n        ") + "assert")
                self.write(self.path("py"), changed)
                self.write(self.path("dart"), dart.replace("  });", "  }, skip: " + dart_skip + ");"))
                self.phase("review-fix")
                rows = self.rows("loosened-assertion")
                self.assertEqual(len(rows), 2)
                self.assertEqual(sorted(r["path"] for r in rows), sorted([self.path("py"), self.path("dart")]))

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
        self.write("quality.test.ts", "import {test, expect} from 'vitest';\ntest('state', () => { expect(actual()).toBe(37); });\n")
        self.phase("red")
        result = self.lint()
        self.assertEqual(len([r for r in result["findings"] if r["rule"] == "missing-why"]), 1)
        skips = [r for r in result.get("skipped", []) if r["rule"] in QUALITY]
        self.assertEqual(len(skips), 4)
        self.assertEqual({r["rule"] for r in skips}, QUALITY)
        for row in skips:
            self.assertEqual(set(row), {"rule", "path", "reason"})
            self.assertEqual(row["path"], "quality.test.ts")
            self.assertTrue(row["reason"].strip())

    def test_red_birth_loosening_keeps_causal_commit(self):
        # why: exceeds launch budget to pin the central red-to-green history attribution risk.
        # catches: comparing base with HEAD instead of each commit's parent (W1)
        for lang in ("py", "dart"):
            with self.subTest(lang=lang):
                self.save(lang, [("born", self.notes(lang), self.body(lang))])
                self.phase("red")
                after = "assert 37 in actual()" if lang == "py" else "expect(actual(), contains(37));"
                self.save(lang, [("born", self.notes(lang), after)])
                causal = self.phase("green")
                self.write("README", "unrelated change " + lang)
                self.phase("green")
                rows = self.rows("loosened-assertion")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["commit"], causal)
                self.assertEqual([s.strip() for s in rows[0]["before"]], [self.body(lang)])
                self.assertEqual([s.strip() for s in rows[0]["after"]], [after])
                self.assertIn("born", rows[0]["test"])
                self.base = self.git("rev-parse", "HEAD").strip()

    def test_legacy_red_edits_are_not_births(self):
        # why: exceeds launch budget because ratcheting legacy edits has separate history semantics.
        # catches: treating the first in-range red touch as a birth (W2)
        for lang in ("py", "dart"):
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
            ("dart", "// why: declaration contract\ntest('explained', () {\n    expect(actual(), 37);\n});\n")]
        for number, (lang, explained) in enumerate(variants):
            with self.subTest(source=explained):
                # A fresh name and body per variant: an unchanged test, or an exact-body rename of one,
                # from an earlier variant is not a birth.
                body = self.body(lang).replace("37", str(40 + number))
                violation = self.source(lang, [(f"unexplained_{number}", "", body)])
                self.write(self.path(lang), explained + "\n" + violation)
                self.phase("red")
                rows = self.rows("missing-why")
                self.assertEqual(len(rows), 1)
                self.assertIn("unexplained", (self.repo / self.path(lang)).read_text().splitlines()[rows[0]["line"] - 1])
                self.base = self.git("rev-parse", "HEAD").strip()

    def test_added_assertions_and_phase_exemptions(self):
        # why: exceeds launch budget because quiet strengthening needs a real loosening control.
        # catches: flagging added weak assertions or every commit phase as loosening (W6 W9)
        for lang in ("py", "dart"):
            for phase in ("red", "white-box", "re-derivation", None):
                with self.subTest(lang=lang, phase=phase):
                    strong = self.body(lang)
                    weak = "assert actual() is not None" if lang == "py" else "expect(actual(), isNotNull);"
                    self.save(lang, [("added", self.notes(lang), strong), ("exempt", self.notes(lang), strong), ("control", self.notes(lang), strong)])
                    self.phase("red")
                    self.base = self.git("rev-parse", "HEAD").strip()
                    self.save(lang, [("added", self.notes(lang), strong + "\n" + weak), ("exempt", self.notes(lang), weak), ("control", self.notes(lang), strong)])
                    if phase is None:
                        self.commit("Untrailered fixture")
                    else:
                        self.phase(phase)
                    self.save(lang, [("added", self.notes(lang), strong + "\n" + weak), ("exempt", self.notes(lang), weak), ("control", self.notes(lang), weak)])
                    causal = self.phase("green")
                    rows = self.rows("loosened-assertion")
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["commit"], causal)
                    self.assertIn("control", rows[0]["test"])


    def test_unknown_assertion_changes_do_not_hide_removals(self):
        # why: exceeds budget to distinguish unchanged unknowns from possible replacements (S1).
        # catches: any unknown assertion masks a removed recognized oracle
        for before, after, findings, skips in [
            ("self.assertTrue(result.ok)\nself.assertEqual(result.total, 37)", "self.assertTrue(result.ok)", 1, 0),
            ("self.assertEqual(result.total, 37)", "self.assertTrue(result.total == 37)", 0, 1),
            ("self.assertTrue(result.ok)\nself.assertEqual(result.total, 37)", "self.assertEqual(result.total, 37)", 0, 1),
            ("self.assertTrue(result.ok)\nself.assertEqual(result.total, 37)", "self.assertTrue(result.ok)\nself.assertEqual(result.total, 37)\nself.assertEqual(result.count, 2)", 0, 0),
            ("self.assertEqual(result.total, 37)", "self.assertEqual(result.count, 2)", 1, 0),
            ("self.assertTrue(result.ok)\nself.assertTrue(result.ok)\nself.assertEqual(result.total, 37)", "self.assertTrue(result.ok)\nself.assertEqual(result.total, 37)", 0, 1),
        ]:
            with self.subTest(before=before, after=after):
                self.save("py", [("unknown", self.notes("py"), before)])
                self.wrap_unittest()
                self.phase("red")
                self.base = self.git("rev-parse", "HEAD").strip()
                self.save("py", [("unknown", self.notes("py"), after)])
                self.wrap_unittest()
                self.phase("green")
                result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(0, 1, 3)))
                self.assertEqual(len([r for r in result["findings"] if r["rule"] == "loosened-assertion"]), findings)
                self.assertEqual(len([r for r in result.get("skipped", []) if r["reason"] == "unrecognized assertion"]), skips)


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
        self.write("quality.test.ts", "import {test, expect} from 'vitest';\ntest('state', () => { expect(actual()).toBe(37); });\n")
        self.phase("red")
        self.assertEqual(self.tq("lint", "--since", self.base),
                         "inconclusive: 1 test file: unsupported language\n")
        self.save("py", [("pending", self.notes("py"), "self.assertTrue(actual() == 37)")])
        self.wrap_unittest()
        self.phase("green")
        self.assertEqual(self.tq("lint", "--since", self.base, code=(3,)),
                         "inconclusive: loosened-assertion test_quality.py: unrecognized assertion\n"
                         "inconclusive: 1 test file: unsupported language\n")


    def test_structural_subjects_and_truthiness(self):
        # why: exceeds budget to cover subject shapes hidden by call-only fixtures (S3).
        # catches: membership chooses its element or truthiness cannot strengthen to equality
        for subject in ("result", "result.items", "result['items']", "items()"):
            for weak in (f"assert 3 in {subject}", f"assert {subject}"):
                with self.subTest(subject=subject, weak=weak):
                    exact = f"assert {subject} == [3]"
                    self.save("py", [("weakened", self.notes("py"), exact),
                                     ("strengthened", self.notes("py"), weak)])
                    self.phase("red")
                    self.base = self.git("rev-parse", "HEAD").strip()
                    self.save("py", [("weakened", self.notes("py"), weak),
                                     ("strengthened", self.notes("py"), exact)])
                    causal = self.phase("green")
                    result = json.loads(self.tq("lint", "--since", self.base, "--json", code=(1,)))
                    rows = [r for r in result["findings"] if r["rule"] == "loosened-assertion"]
                    self.assertEqual([(r["test"], r["commit"]) for r in rows], [("test_weakened", causal)])
                    self.assertEqual(result.get("skipped", []), [])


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
