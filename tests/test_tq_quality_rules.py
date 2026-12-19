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
                self.save(lang, old + [("explained", self.notes(lang), self.body(lang)), ("unexplained", "", self.body(lang))])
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
                self.save(lang, cases + [("missing", self.notes(lang, catches=False), self.body(lang)), ("named", self.notes(lang), self.body(lang))])
                self.phase("red")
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
                cases += [("case_13", self.notes(lang), self.body(lang)), ("case_14", self.notes(lang, "budget: distinct history risk"), self.body(lang))]
                self.save(lang, cases)
                self.phase("red")
                rows = self.rows("launch-budget")
                self.assertEqual(len(rows), 1)
                self.assertIn("case_13", (self.repo / self.path(lang)).read_text().splitlines()[rows[0]["line"] - 1])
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

    def weakened(self, before, after):
        for lang in ("py", "dart"):
            for phase in ("green", "review-fix", "bug-fix"):
                with self.subTest(lang=lang, phase=phase):
                    self.save(lang, [("weakened", self.notes(lang), before[lang]), ("tightened", self.notes(lang), after[lang])])
                    self.phase("red")
                    self.base = self.git("rev-parse", "HEAD").strip()
                    self.save(lang, [("weakened", self.notes(lang), after[lang]), ("tightened", self.notes(lang), before[lang]), ("new_weak", self.notes(lang), after[lang])])
                    commit = self.phase(phase)
                    rows = self.rows("loosened-assertion")
                    self.assertEqual(len(rows), 1)
                    evidence = json.dumps(rows[0])
                    self.assertIn(commit, evidence)
                    self.assertIn("weakened", evidence)
                    for line in before[lang].splitlines():
                        self.assertIn(line, evidence)
                    self.assertIn(after[lang].splitlines()[-1], evidence)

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

    def test_literal_replaced_by_wildcard_or_type(self):
        # why: a matcher can discard the entire literal oracle without removing an assertion.
        # catches: examining operators while ignoring expected matcher changes
        for dart in ("expect(actual(), anything);", "expect(actual(), isA<int>());"):
            self.weakened({"py": "assert actual() == 37", "dart": "expect(actual(), 37);"}, {"py": "assert actual() == ANY", "dart": dart})

    def test_widened_tolerance(self):
        # why: tolerance widening changes accepted error while tightening must stay quiet.
        # catches: ignoring numeric tolerance changes or flagging tighter tolerances
        self.weakened({"py": "assert actual() == pytest.approx(37, abs=0.01)", "dart": "expect(actual(), closeTo(37, 0.01));"},
                      {"py": "assert actual() == pytest.approx(37, abs=0.5)", "dart": "expect(actual(), closeTo(37, 0.5));"})

    def test_skip_and_xfail_additions(self):
        # why: disabling execution weakens unchanged assertion bodies in either language.
        # catches: examining only assertion lines and missing skip or xfail markers
        for marker in ("skip", "xfail"):
            with self.subTest(marker=marker):
                cases = [("disabled", self.notes("py"), self.body("py"))]
                self.write("test_quality.py", "import pytest\n" + self.source("py", cases))
                dart = self.source("dart", [("disabled", self.notes("dart"), self.body("dart"))])
                self.write(self.path("dart"), dart)
                self.phase("red")
                self.base = self.git("rev-parse", "HEAD").strip()
                self.write("test_quality.py", "import pytest\n@pytest.mark." + marker + "(reason='later')\n" + self.source("py", cases))
                self.write(self.path("dart"), dart.replace("  });", "  }, skip: true);"))
                self.phase("review-fix")
                self.assertEqual({r["path"] for r in self.rows("loosened-assertion")}, {self.path("py"), self.path("dart")})

    def test_registry_suppression_and_custom_budget(self):
        # why: rules must be discoverable, suppressible, and honor the configured quota.
        # catches: opt-in-only rules or ignoring suppressions and custom launch cap
        registry = self.tq("rules")
        for rule in sorted(QUALITY):
            self.assertIn(rule, registry)
        self.save("py", [("allowed", "# tq: allow missing-why fixture deliberately has no rationale\n", self.body("py")),
                         ("violation", "", self.body("py"))])
        self.phase("red")
        result = self.lint()
        self.assertEqual(len([r for r in result["findings"] if r["rule"] == "missing-why"]), 1)
        self.assertEqual(len([r for r in result["suppressed"] if r["rule"] == "missing-why"]), 1)
        self.assertEqual(len(self.rows("launch-budget", "--launch-budget", "1")), 1)

    def test_unsupported_language_skip_with_python_positive_control(self):
        # why: unsupported rules must disclose skips rather than imply a successful check.
        # catches: silently reporting unsupported languages as passing
        self.save("py", [("violation", "", self.body("py"))])
        self.write("quality.test.ts", "import {test, expect} from 'vitest';\ntest('state', () => { expect(actual()).toBe(37); });\n")
        self.phase("red")
        result = self.lint()
        self.assertEqual(len([r for r in result["findings"] if r["rule"] == "missing-why"]), 1)
        skips = json.dumps(result.get("skipped", []))
        for rule in sorted(QUALITY):
            self.assertIn(rule, skips)
        self.assertIn("reason", skips)
