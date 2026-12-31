"""Rationale, fault and budget checks on TypeScript and JavaScript tests, read from Git history."""
import importlib.util
import json
import unittest

from test_tq import FIXTURES, ROOT, TqCase

QUALITY = {"missing-why", "missing-catches", "launch-budget"}


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class TypeScriptQualityHistory(TqCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.write("README", "fixture")
        self.commit("Base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def quality(self, *args):
        """Return the quality findings as (path, line text, rule), and the skipped rows."""
        result = json.loads(self.tq("lint", "--since", self.base, "--json", *args, code=(0, 1)))
        rows = [(row["path"], (self.repo / row["path"]).read_text().splitlines()[row["line"] - 1].strip(), row["rule"])
                for row in result["findings"] if row["rule"] in QUALITY | {"parse-error"}]
        return rows, result.get("skipped", [])

    def test_default_engine_reports_history_and_parse_errors_only(self):
        # why: opting into history should not turn on the full JavaScript lint suite.
        # catches: emitting no-assert by default, dropping parse errors, or discarding an allowed missing-why
        self.write("cart.test.ts", """
            test('total', () => calculate());
            // tq: allow missing-why The fixture exercises missing notes
            test('tax', () => tax());
        """)
        self.write("bad.test.js", "").write_bytes(b"\xff")
        self.commit("Add cart tests\n\nTest-Phase: red")

        def findings(*args):
            report = json.loads(self.tq("lint", "--since", self.base, "--json", *args, code=(1,)))
            return [(row["path"], row["line"], row["rule"]) for row in report["findings"]]

        history = [("bad.test.js", 1, "parse-error"), ("cart.test.ts", 1, "missing-catches"),
                   ("cart.test.ts", 1, "missing-why"), ("cart.test.ts", 3, "missing-catches")]
        self.assertEqual(findings(), history)
        self.assertEqual(findings("--engine", "ast-grep"),
                         sorted(history + [("cart.test.ts", line, "no-assert") for line in (1, 3)]))

    def test_each_note_belongs_to_the_test_it_describes(self):
        # why: a note credited to a neighbour hides an unexplained test, and a missed one blocks a good test.
        # catches: measuring "above" from the callback body, so notes over a test.each table are lost
        # catches: a JSDoc block whose closing line ends the search for notes
        # catches: borrowing notes from the previous body, a trailing comment, a string or across a blank line
        self.write("tests/cart.test.ts", """
            import { describe, expect, it, test } from 'vitest';
            import { label, total } from '../src/cart';

            // why: the amount due scales with the count
            // catches: the count is ignored
            test('noted by lines', () => { expect(total(7, 3)).toBe(21); });

            /**
             * why: the amount due scales with the price
             * catches: the price is ignored
             */
            it('noted by JSDoc', () => { expect(total(5, 3)).toBe(15); });

            // why: the rule holds for more than one price
            // catches: a constant result
            test.each([
              [7, 2, 14],
              [5, 4, 20],
            ])('noted table %i by %i', (price, count, due) => {
              expect(total(price, count)).toBe(due);
            });

            test('noted inside', () => {
              // why: nothing bought costs nothing
              // catches: a minimum charge
              expect(total(9, 0)).toBe(0);
            }); // why: a trailing note is about this line
            test('bare below a trailing note', () => { expect(total(2, 8)).toBe(16); });
            test('bare with a quoted note', () => { expect(label('// why: text')).toBe('why: text'); });
            test.each([[8, 2, 16]])('bare table %i by %i', (price, count, due) => { expect(total(price, count)).toBe(due); });

            // why: this explains nothing below the blank line
            // catches: a note that floats free

            test('bare below a blank line', () => { expect(total(4, 4)).toBe(16); });

            describe('in a group', () => {
              // why: large orders keep whole cents
              // catches: rounding
              test('noted in a group', () => { expect(total(11, 9)).toBe(99); });

              test('bare in a group', () => { expect(total(6, 6)).toBe(36); });
            });
        """)
        self.commit("Add cart tests\n\nTest-Phase: red")
        rows, skipped = self.quality()
        self.assertEqual(skipped, [])
        titles = ("bare below a trailing note", "bare with a quoted note", "bare table", "bare below a blank line",
                  "bare in a group")
        flagged = [(next((title for title in titles if title in text), text), rule) for _, text, rule in rows]
        self.assertEqual(flagged, [(title, rule) for title in titles for rule in ("missing-catches", "missing-why")])

    def test_group_notes_cover_only_the_tests_inside_that_group(self):
        # why: Dart groups already work this way, and a describe block is the same construct.
        # catches: ignoring notes on a describe block, or lending them to the next block
        self.write("draft.test.ts", """
            import { describe, expect, test } from 'vitest';
            // why: budget permits independent draft histories
            // catches: stale drafts
            describe('drafts', () => {
              describe('saved', () => {
                test('revision', () => { expect(draft()).toBe(37); });
              });
            });
            describe('published', () => {
              test('revision', () => { expect(published()).toBe(42); });
            });
        """)
        self.commit("Add revisions\n\nTest-Phase: red")
        rows, skipped = self.quality("--launch-budget", "1")
        self.assertEqual(skipped, [])
        line = "test('revision', () => { expect(published()).toBe(42); });"
        self.assertEqual(rows, [("draft.test.ts", line, rule)
                                for rule in ("launch-budget", "missing-catches", "missing-why")])

    def test_every_suffix_and_runner_is_checked(self):
        # why: a suffix that tq does not read leaves its tests unjudged, and .mts and .cts were never listed.
        # catches: supporting .ts alone, reading .tsx without JSX, or requiring a vitest import
        check = "expect(total(7, 3)).toBe(21);"
        vitest = "import { expect, test } from 'vitest';\n"
        files = {
            "ts": (vitest, check),
            "tsx": (vitest, "expect(render(<Cart count={3} />)).toBe('21');"),
            "mts": (vitest, "expect(total(7, 3) as number).toBe(21);"),
            "cts": ("import test = require('node:test');\nimport assert = require('node:assert');\n",
                    "assert.equal(total(7, 3), 21);"),
            "js": ("", check),
            "mjs": ("import test from 'node:test';\nimport assert from 'node:assert';\n", "assert.equal(total(7, 3), 21);"),
            "cjs": ("const test = require('node:test');\nconst assert = require('node:assert');\n",
                    "assert.equal(total(7, 3), 21);"),
        }
        for suffix, (header, body) in files.items():
            self.write(f"cart.test.{suffix}", f"{header}// why: scales with the count\n// catches: count ignored\n"
                                              f"test('noted', () => {{ {body} }});\ntest('bare', () => {{ {body} }});\n")
        self.commit("Add cart tests\n\nTest-Phase: red")
        rows, skipped = self.quality("--launch-budget", "50")
        for suffix, (_, body) in files.items():
            with self.subTest(suffix=suffix):
                path = f"cart.test.{suffix}"
                self.assertEqual([row for row in skipped if row["path"] == path], [])
                self.assertEqual([row for row in rows if row[0] == path],
                                 [(path, f"test('bare', () => {{ {body} }});", rule)
                                  for rule in ("missing-catches", "missing-why")])

    def test_noted_vitest_files_are_judged_by_both_engines(self):
        # why: these files are copies from a project where tq answered "unsupported language" for all its tests.
        # catches: checks that run under one engine only, or lose notes in ordinary formatted files
        for name in ("graph-model", "label-placer", "links", "shades"):
            self.copy(FIXTURES / "ts" / "history" / f"{name}.test.ts.txt", f"tests/unit/{name}.test.ts")
        self.commit("Add view tests\n\nTest-Phase: red")
        for engine in ("legacy", "ast-grep"):
            with self.subTest(engine=engine):
                # Of seven tests, the first is within a budget of one, and two give a budget reason.
                rows, skipped = self.quality("--launch-budget", "1", "--engine", engine)
                self.assertEqual(skipped, [])
                self.assertEqual([(path, text.split("'")[1], rule) for path, text, rule in rows], [
                    ("tests/unit/graph-model.test.ts",
                     "after any run of vault edits the model equals a fresh one and surviving notes keep their ids",
                     "launch-budget"),
                    ("tests/unit/label-placer.test.ts",
                     "panning never changes the labels, and a label already shown beats a more important newcomer",
                     "launch-budget"),
                    ("tests/unit/links.test.ts", "folding and merging move links without losing any", "launch-budget"),
                    ("tests/unit/shades.test.ts",
                     "shades spread with zoom, stay in range and use the whole range for whatever is on screen",
                     "launch-budget"),
                ])


@unittest.skipUnless((ROOT / "README.md").is_file(), "The packaged check does not include README.md")
class LanguageDocumentation(unittest.TestCase):
    def test_readme_names_the_supported_languages_and_replay_runners(self):
        # why: readers choose tq by this list, which must change with the languages that the checks read.
        # catches: adding TypeScript to the checks but not to the language list or the command table
        lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
        languages = [line.partition("History quality checks cover ")[2] for line in lines
                     if "History quality checks cover " in line]
        self.assertEqual(languages, ["Python, Rust, Dart, Kotlin, Java, TypeScript and JavaScript."])
        self.assertEqual([line for line in lines if line.startswith("| `tq catches ")], [
            "| `tq catches [--repo PATH] [--worktree] [--cmd CMD]` | Apply each `# catches:` or `// catches:` fault patch "
            "to a temporary copy of `HEAD` (`--worktree`: working tree) and run its test. TypeScript and JavaScript tests "
            "run with the project's vitest unless `--cmd` names another runner |"])


if __name__ == "__main__":
    unittest.main()
