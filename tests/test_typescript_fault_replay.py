"""Replay the faults that TypeScript test notes name, in a copy of the repository.

Most tests use a stand-in for vitest, because the packaged check has no Node. To run the same cases on real
vitest, set TQ_TEST_VITEST_PACKAGES to one or more `node_modules` directories, separated by `:`.
"""
import difflib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import unittest

from test_tq import FIXTURES, TqCase

CART = """
export const total = (price: number, count: number): number => price * count;
export const withTax = (net: number): number => net + 3;
"""
REFUND = "export const refund = (paid: number, kept: number): number => paid - kept;\n"
CART_TESTS = """
import { describe, expect, test } from 'vitest';
import { total, withTax } from '../src/cart';

describe('cart', () => {
  // why: the amount due scales with the count
  // catches: count added to the price [patch: faults/sum.patch]
  // catches: tax dropped, which this test cannot see [patch: faults/tax.patch]
  test('total', () => { expect(total(7, 3)).toBe(21); });

  // why: tax is a fixed charge
  // catches: tax dropped [patch: faults/tax.patch]
  test('total with tax', () => { expect(withTax(20)).toBe(23); });
});
"""
REFUND_TESTS = """
import { describe, expect, test } from 'vitest';
import { refund } from '../src/refund';

describe('cart', () => {
  // why: a refund keeps the fee
  // catches: fee refunded too [patch: faults/fee.patch]
  // catches: count added to the price, which only the other file sees [patch: faults/sum.patch]
  test('total', () => { expect(refund(21, 5)).toBe(16); });
});
"""
IMPORTS = """import { describe, expect, test } from 'vitest';
import { total, withTax } from '../src/cart';
"""
FAULTS = {
    "sum": ("src/cart.ts", "price * count", "price + count"),
    "tax": ("src/cart.ts", "net + 3", "net"),
    "fee": ("src/refund.ts", "paid - kept", "paid"),
    "unparsable": ("src/cart.ts", "=> price * count;", "=> ;"),
}
CART_CASES = {
    "tests/cart.test.ts": [(["cart", "total"], "src/cart.ts", "price * count", "test('total'"),
                           (["cart", "total with tax"], "src/cart.ts", "net + 3", "test('total with tax'")],
    "tests/refund.test.ts": [(["cart", "total"], "src/refund.ts", "paid - kept", "test('total'")],
}


class ReplayCase(TqCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.log = self.scratch / "runs.jsonl"
        self.git("init", "-q")
        self.write(".gitignore", "node_modules/\n")
        self.write("package.json", '{"type": "module"}\n')
        self.sources = {"src/cart.ts": self.write("src/cart.ts", CART), "src/refund.ts": self.write("src/refund.ts", REFUND)}
        for name, (path, before, after) in FAULTS.items():
            old = self.sources[path].read_text()
            self.assertEqual(old.count(before), 1)
            self.write(f"faults/{name}.patch", "").write_text("".join(difflib.unified_diff(
                old.splitlines(True), old.replace(before, after).splitlines(True), f"a/{path}", f"b/{path}")))

    def install(self, cases, separator=" > "):
        """Put the stand-in where npm puts vitest. Git ignores that directory, as in a real project."""
        directory = self.repo / "node_modules" / ".bin"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "vitest-cases.json").write_text(
            json.dumps({"files": cases, "separator": separator, "log": str(self.log)}))
        program = directory / "vitest"
        program.write_text(f"#!{sys.executable}\n" + (FIXTURES / "ts" / "vitest_stand_in.py").read_text())
        program.chmod(0o755)

    def replay(self, *args, code):
        codes = code if isinstance(code, tuple) else (code,)
        rows = json.loads(self.tq("catches", "--repo", self.repo, "--json", *args, code=codes))
        return [(row["path"], row["description"], row["status"]) for row in rows]

    def runs(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


class SelectionCases:
    """Cases that must hold for every vitest in `runners`."""

    def test_only_the_named_test_in_its_own_file_decides_the_verdict(self):
        # why: a verdict taken from another test reports a fault as caught that the noted test cannot see.
        # catches: passing the bare title to -t, which also runs "total with tax"
        # catches: leaving out the file, which also runs the test of the same name in the other file
        self.write("tests/cart.test.ts", CART_TESTS)
        self.write("tests/refund.test.ts", REFUND_TESTS)
        self.commit("Add cart and refund tests")
        runners = list(self.runners())
        self.assertNotEqual(runners, [])
        for label, install in runners:
            with self.subTest(vitest=label):
                install(CART_CASES)
                self.assertEqual(self.replay(code=1), [
                    ("tests/cart.test.ts", "count added to the price", "red"),
                    ("tests/cart.test.ts", "tax dropped, which this test cannot see", "green"),
                    ("tests/cart.test.ts", "tax dropped", "red"),
                    ("tests/refund.test.ts", "fee refunded too", "red"),
                    ("tests/refund.test.ts", "count added to the price, which only the other file sees", "green"),
                ])

    def test_titles_that_are_not_plain_text_still_select_their_test(self):
        # why: vitest skips everything and exits 0 when -t matches nothing, so a missed title looks like a pass.
        # catches: an unescaped title, or the placeholders of a test.each title sent as they are written
        self.write("tests/cart.test.ts", """
            import { describe, expect, test } from 'vitest';
            import { total } from '../src/cart';

            // why: titles hold characters that mean something in a pattern
            // catches: parentheses [patch: faults/sum.patch]
            test('total (3 for 2)', () => { expect(total(7, 3)).toBe(21); });

            describe('cart', () => {
              // why: vitest fills in the row values
              // catches: printf placeholders [patch: faults/sum.patch]
              test.each([
                [7, 3, 21],
                [5, 2, 10],
              ])('total of %i by %i', (price, count, due) => { expect(total(price, count)).toBe(due); });

              // why: vitest fills in the row fields
              // catches: field placeholders [patch: faults/sum.patch]
              test.each([{ price: 7, due: 21 }])('price $price', ({ price, due }) => { expect(total(price, 3)).toBe(due); });
            });
        """)
        self.commit("Add titled tests")
        product = ("src/cart.ts", "price * count")
        cases = {"tests/cart.test.ts": [
            (["total (3 for 2)"], *product, "test('total"),
            (["cart", "total of 7 by 3"], *product, "test.each([\n"),
            (["cart", "total of 5 by 2"], *product, "test.each([\n"),
            (["cart", "price 7"], *product, "test.each([{"),
        ]}
        runners = list(self.runners())
        self.assertNotEqual(runners, [])
        for label, install in runners:
            with self.subTest(vitest=label):
                install(cases)
                self.assertEqual(self.replay(code=0), [
                    ("tests/cart.test.ts", "parentheses", "red"),
                    ("tests/cart.test.ts", "printf placeholders", "red"),
                    ("tests/cart.test.ts", "field placeholders", "red"),
                ])

    def assert_verdicts(self, sources, cases, status):
        """Commit one test file for each source. Every note must get `status` on every vitest."""
        for name, body in sources.items():
            self.write(f"tests/{name}.test.ts", IMPORTS + body)
        self.commit("Add test files")
        noted = sorted(re.findall(r"// catches: (\w+)", "".join(sources.values())))
        runners = list(self.runners())
        self.assertNotEqual(runners, [])
        for label, install in runners:
            with self.subTest(vitest=label):
                install({f"tests/{name}.test.ts": entries for name, entries in cases.items()})
                result = self.replay(code=(0, 1, 2))
                self.assertEqual(sorted((description, verdict) for _, description, verdict in result),
                                 [(name, status) for name in noted])

    def test_tagged_tables_have_no_reliable_location_for_default_replay(self):
        # why: Vitest 5 can report a tagged table inside the next test, or outside its own registration.
        # catches: crediting that table's failure to the next test, or dropping the scoped command escape
        above = """const due = () => { return 21; };
test.each`
  kind
  ${'with tax'}
`('total $kind', () => { expect(withTax(20)).toBe(23); });
// why: the count scales the total
// catches: neighbour [patch: faults/tax.patch]
test.each([['net']])('total %s', () => {
  expect(total(7, 3)).toBe(due());
});
"""
        cases = {}
        for method in ("each", "for"):
            path = f"tests/{method}.test.ts"
            self.write(path, IMPORTS + above.replace("test.each`", f"test.{method}`"))
            cases[path] = [
                (["total with tax"], "src/cart.ts", "net + 3", f"test.{method}`"),
                (["total net"], "src/cart.ts", "price * count", "test.each(["),
            ]
        self.write("tests/noted.test.ts", IMPORTS + """
// why: tax is a fixed charge
// catches: tagged [patch: faults/tax.patch]
test.each`
  count
  ${3}
`('tax is added $count', () => { expect(withTax(20)).toBe(23); });
// why: the count scales the total
// catches: unrelated [patch: faults/sum.patch]
test('total', () => { expect(total(7, 3)).toBe(21); });
""")
        cases["tests/noted.test.ts"] = [
            (["tax is added 3"], "src/cart.ts", "net + 3", "test.each`"),
            (["total"], "src/cart.ts", "price * count", "test('total'"),
        ]
        self.commit("Exercise overlapping and unrelated table titles")
        runners = list(self.runners())
        self.assertNotEqual(runners, [])
        for label, install in runners:
            with self.subTest(vitest=label):
                install(cases)
                rows = json.loads(self.tq("catches", "--repo", self.repo, "--json", code=(0, 1, 2)))
                self.assertEqual([(row["description"], row["status"]) for row in rows], [
                    ("neighbour", "error"), ("neighbour", "error"), ("tagged", "error"), ("unrelated", "red"),
                ])
                for row in rows:
                    if row["status"] == "error":
                        self.assertIn("tagged", row["detail"])
                        self.assertIn("--cmd", row["detail"])
                        self.assertIn("{file}", row["detail"])
                scoped = self.replay("--cmd", "node_modules/.bin/vitest run {file} -t {test}", code=2)
                self.assertEqual([status for _, _, status in scoped], ["error", "error", "red", "red"])

    def test_a_table_that_may_run_another_declaration_gets_no_verdict(self):
        # why: the noted rows pass with this fault. Only the other declaration fails, so "red" credits the wrong test.
        # catches: a verdict from a wildcard that also matches the name of another test, group, table or loop
        # catches: comparing the declarations tq lists, which leaves out loops and test.for
        note = "// why: the due amount ignores tax\n// catches: %s [patch: faults/tax.patch]\n"
        passes = "() => { expect(total(7, 3)).toBe(21); }"
        fails = "() => { expect(withTax(20)).toBe(23); }"
        table = f"test.each(['net'])('total %s', {passes});\n"
        sources = {
            "test": note % "test" + table + f"test('total with tax', {fails});",
            "nested": note % "nested" + table + f"describe('total with', () => {{ test('tax', {fails}); }});",
            "group": f"describe.each(['net'])('total %s', () => {{\n{note % 'group'}test('is due', {passes});\n}});\n"
                     f"describe('total with tax', () => {{ test('is due', {fails}); }});",
            "table": note % "table" + f"test.each(['net'])('total %s due', {passes});\n"
                     f"test.each(['total with'])('%s tax due', {fails});",
            "skipped": note % "skipped" + f"test.each(['net'])('total %s', {passes});\n"
                       f"test.skip('total skipped', {passes});\ntest('total with tax', {fails});",
            "loop": note % "loop" + table + f"for (const kind of ['total with']) test(`${{kind}} tax`, {fails});",
            "variable": note % "variable" + table + f"const title = 'total with tax';\ntest(title, {fails});",
            "for": note % "for" + table + f"test.for(['total with'])('%s tax', {fails});",
            "alias": note % "alias" + table + f"const title = 'total with tax', check = test;\ncheck(title, {fails});",
            "choice": note % "choice" + table + "const maybe = process.env.NEVER ? test.skip : test;\n"
                      f"maybe('total with tax', {fails});",
            "helper": f"function register() {{ test('is due', {fails}); }}\n"
                      f"describe.each(['net'])('total %s', () => {{\n{note % 'helper'}test('is due', {passes});\n}});\n"
                      "describe('total with tax', register);",
            "separator": f"describe('cart', () => {{\n{note % 'separator'}test('total', {passes});\n}});\n"
                         f"test('cart > total', {fails});",
            "twin": note % "twin" + f"test('total', {passes});\ntest('total', {fails});",
        }
        noted, other = ("src/cart.ts", "price * count"), ("src/cart.ts", "net + 3")
        names = {name: (["total net"], ["total with tax"]) for name in sources}
        names["nested"] = ["total net"], ["total with", "tax"]
        names["group"] = names["helper"] = ["total net", "is due"], ["total with tax", "is due"]
        names["table"] = ["total net due"], ["total with tax due"]
        names["twin"] = ["total"], ["total"]
        names["separator"] = ["cart", "total"], ["cart > total"]
        cases = {name: [(own, *noted, passes), (foreign, *other, fails)] for name, (own, foreign) in names.items()}
        self.assert_verdicts(sources, cases, "error")

    def test_a_table_beside_names_it_cannot_match_keeps_its_verdict(self):
        # why: refusing every table with a neighbour would hide faults that the noted rows do catch.
        # catches: comparing titles without their groups, or reading %i as any text
        # catches: refusing a table because of a call inside a test, or losing the group around a loop
        note = "// why: the due amount scales\n// catches: %s [patch: faults/sum.patch]\n"
        due = "() => { expect(total(7, 3)).toBe(21); }"
        plain = "() => { expect(1 + 1).toBe(2); }"
        sources = {
            "groups": f"describe('net', () => {{\n{note % 'groups'}test.each(['due'])('total %s', {due});\n}});\n"
                      f"describe('gross', () => {{ test.each(['due'])('total %s', {plain}); }});",
            "number": note % "number" + f"test.each([3])('total of %i', {due});\ntest('total of three', {plain});",
            "longer": note % "longer" + f"test.each(['due'])('%s total', {due});\ntest('due total with tax', {plain});",
            "inner": "const step = (name: string, body: () => void) => body();\n" + note % "inner"
                     + f"test.each(['due'])('total %s', {due});\n"
                     f"test('total', () => {{ step('of both', {plain}); }});",
            "iterated": f"describe('net', () => {{\n{note % 'iterated'}test.each(['due'])('total %s', {due});\n}});\n"
                        f"describe('gross', () => {{ ['due'].forEach(() => {{ test('net total due', {plain}); }}); }});",
            "loop": note % "loop" + f"test.each(['due'])('total %s', {due});\n"
                    f"for (const kind of ['a']) test(`sum of ${{kind}}`, {plain});",
        }
        noted, other = ("src/cart.ts", "price * count", due), ("src/cart.ts", "", plain)
        cases = {
            "groups": [(["net", "total due"], *noted), (["gross", "total due"], *other)],
            "number": [(["total of 3"], *noted), (["total of three"], *other)],
            "longer": [(["due total"], *noted), (["due total with tax"], *other)],
            "inner": [(["total due"], *noted), (["total"], *other)],
            "iterated": [(["net", "total due"], *noted), (["gross", "net total due"], *other)],
            "loop": [(["total due"], *noted), (["sum of a"], *other)],
        }
        self.assert_verdicts(sources, cases, "red")

    def test_a_title_written_with_escapes_selects_the_name_it_evaluates_to(self):
        # why: vitest compares the evaluated title. The source spelling of these titles matches no test.
        # catches: a title sent as spelled, or decoded by Python's rules, which differ for \\/, \\a, \\N and \\u{...}
        titles = {
            "quote": (r"'doesn\'t ignore the count'", "doesn't ignore the count"),
            "double": (r'"the \"due\" amount"', 'the "due" amount'),
            "backtick": (r"`the \`due\` amount`", "the `due` amount"),
            "backslash": (r"'cart\\new'", "cart\\new"),
            "control": (r"'a\tb\nc\vd'", "a\tb\nc\vd"),
            "identity": (r"'a\/b \a \N \d'", "a/b a N d"),
            "hex": (r"'\x41\u0042\u{43}\u{0000044}'", "ABCD"),
            "pair": (r"'\uD83D\uDED2 and \u{1F6D2}'", "\U0001F6D2 and \U0001F6D2"),
            "continued": ("'one \\\ntitle'", "one title"),
            "lines": ("`two\nlines`", "two\nlines"),
            "dollar": (r"`costs \${price}`", "costs ${price}"),
        }
        due = "() => { expect(total(7, 3)).toBe(21); }"
        note = "// why: the due amount scales\n// catches: %s [patch: faults/sum.patch]\n"
        sources = {"titles": "\n".join(note % name + f"test({source}, {due});" for name, (source, _) in titles.items())
                   + "\n" + note % "table" + rf"test.each([3])('it\'s \x25i', {due});"}
        product = ("src/cart.ts", "price * count")
        cases = {"titles": [([name], *product, f"test({source}") for source, name in titles.values()]
                 + [(["it's 3"], *product, "test.each")]}
        self.assert_verdicts(sources, cases, "red")

    def test_a_title_known_only_at_run_time_gets_no_verdict(self):
        # why: the source spelling of a substitution can be the real name of a different test.
        # catches: reading ${kind} as text, which selects the escaped title below it and reports its failure
        # catches: a NUL or half a surrogate pair, which no command line can carry, stopping the whole command
        note = "// why: the due amount ignores tax\n// catches: %s [patch: faults/tax.patch]\n"
        passes = "() => { expect(total(7, 3)).toBe(21); }"
        sources = {
            "substitution": "const kind = 'net';\n" + note % "substitution" + f"test(`total ${{kind}}`, {passes});\n"
                            r"test(`total \${kind}`, () => { expect(withTax(20)).toBe(23); });",
            "group": "const kind = 'net';\ndescribe(`cart ${kind}`, () => {\n" + note % "group"
                     + f"test('total', {passes});\n}});",
            "nul": note % "nul" + rf"test('a\0b', {passes});",
            "surrogate": note % "surrogate" + rf"test('a\uD83Db', {passes});",
        }
        product = ("src/cart.ts", "price * count", passes)
        cases = {
            "substitution": [(["total net"], *product), (["total ${kind}"], "src/cart.ts", "net + 3", "withTax(20)")],
            "group": [(["cart net", "total"], *product)],
            "nul": [(["a\0b"], *product)],
            "surrogate": [(["a\ud83db"], *product)],
        }
        self.assert_verdicts(sources, cases, "error")


@unittest.skipUnless(importlib.util.find_spec("ast_grep_py"), "ast-grep-py is optional")
class TypeScriptFaultReplay(SelectionCases, ReplayCase):
    def runners(self):
        yield "names joined as in version 5", lambda cases: self.install(cases, " > ")
        yield "names joined as in version 3", lambda cases: self.install(cases, " ")

    def test_a_run_without_a_failed_assertion_is_no_verdict(self):
        # why: a fault counts as caught only if the noted test ran and an assertion failed.
        # catches: exit 0 with every test skipped read as "not caught"
        # catches: exit 1 from source that does not parse read as "caught"
        # catches: a missing vitest reported as either
        source = CART_TESTS.replace("  // catches: tax dropped, which this test cannot see [patch: faults/tax.patch]\n", "")
        source = source.replace("  // catches: tax dropped [patch: faults/tax.patch]\n", "")
        self.write("tests/cart.test.ts", source)
        self.commit("Add cart tests")
        self.install(CART_CASES)
        self.assertEqual(self.replay(code=0), [("tests/cart.test.ts", "count added to the price", "red")])

        with self.subTest(run="no test matches"):
            self.install({"tests/cart.test.ts": [(["renamed when it runs"], "src/cart.ts", "price * count", "test(")]})
            self.assertEqual(self.replay(code=2), [("tests/cart.test.ts", "count added to the price", "error")])
        with self.subTest(run="fault does not parse"):
            self.install(CART_CASES)
            self.write("tests/cart.test.ts", source.replace("faults/sum.patch", "faults/unparsable.patch"))
            self.assertEqual(self.replay("--worktree", code=2),
                             [("tests/cart.test.ts", "count added to the price", "error")])
            self.write("tests/cart.test.ts", source)
        with self.subTest(run="missing report"):
            program = self.repo / "node_modules" / ".bin" / "vitest"
            program.write_text(f"#!{sys.executable}\nprint('Tests  1 passed')\n")
            self.assertEqual(self.replay(code=2), [("tests/cart.test.ts", "count added to the price", "error")])
        with self.subTest(run="malformed report"):
            program = self.repo / "node_modules" / ".bin" / "vitest"
            program.write_text(f"#!{sys.executable}\n" + """
from pathlib import Path
import sys
report = next(arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--outputFile="))
Path(report).write_text('{"testResults": [null]}')
""")
            rows = json.loads(self.tq("catches", "--repo", self.repo, "--json", code=(2,)))
            self.assertEqual([row["status"] for row in rows], ["error"])
            self.assertIn("Cannot verify Vitest report", rows[0]["detail"])
        with self.subTest(run="vitest is not installed"):
            shutil.rmtree(self.repo / "node_modules")
            self.assertEqual(self.replay(code=2), [("tests/cart.test.ts", "count added to the price", "error")])

    def test_replay_leaves_the_checkout_and_its_packages_unchanged(self):
        # why: the README promises that a checkout is never changed, and vitest writes caches into node_modules.
        # catches: running in the checkout, or linking the whole node_modules directory into the copy
        self.write("tests/cart.test.ts", CART_TESTS)
        self.commit("Add cart tests")
        self.install(CART_CASES)

        def contents():
            return {str(path.relative_to(self.repo)): path.read_bytes() for path in self.repo.rglob("*")
                    if path.is_file() and ".git" not in path.relative_to(self.repo).parts}

        (self.repo / "node_modules" / "package-link").symlink_to(".bin/vitest")
        temp = self.scratch / "tmp-link"
        temp.symlink_to(self.scratch, target_is_directory=True)
        before = contents()
        self.tq("catches", "--repo", self.repo, code=(1,), env=dict(os.environ, TMPDIR=str(temp)))
        runs = self.runs()
        # Three notes, each run on the clean copy and on the faulty one, and each run wrote a cache somewhere.
        self.assertEqual(len(runs), 6)
        self.assertEqual([run["cwd"] for run in runs if Path(run["cwd"]).is_relative_to(self.repo.resolve())], [])
        self.assertEqual(contents(), before)

    def test_a_given_command_can_only_credit_a_unique_match(self):
        # why: a project-wide name filter can run an unrelated test in a directory lint skips.
        # catches: scanning just the files with notes, ignoring links, or overlooking a broken test file
        path = "tests/cart.test.ts"
        self.write(path, CART_TESTS)
        self.commit("Add cart tests")
        self.install(CART_CASES, " ")
        command = "node_modules/.bin/vitest run -t {test}"
        scoped = command + " {file}"
        expected = [(path, "count added to the price", "red"),
                    (path, "tax dropped, which this test cannot see", "green"),
                    (path, "tax dropped", "red")]
        self.assertEqual(self.replay("--cmd", command, code=1), expected)
        refused = [(path, description, "error") for _, description, _ in expected]
        self.assertEqual(self.replay("--cmd", "node_modules/.bin/vitest run {file}", code=2), refused)
        twin = "test('cart total', () => {});"
        self.write("link-source.txt", twin)
        (self.repo / "linked.test.js").symlink_to("link-source.txt")
        self.commit("Link a second registration")
        ambiguous = [(path, expected[0][1], "error"), (path, expected[1][1], "error"), expected[2]]
        self.assertEqual(self.replay("--cmd", command, code=2), ambiguous)
        self.assertEqual(self.replay("--cmd", scoped, code=1), expected)
        (self.repo / "linked.test.js").unlink()
        for folder in ("dist", "build", "coverage", "target"):
            with self.subTest(folder=folder):
                other = self.write(f"{folder}/copy.test.ts", twin)
                self.git("add", "-f", str(other))
                self.assertEqual(self.replay("--worktree", "--cmd", command, code=2), ambiguous)
                other.unlink()
        broken = self.write("dist/bad.js", "test('missing body', () => ;")
        self.git("add", "-f", str(broken))
        self.assertEqual(self.replay("--worktree", "--cmd", command, code=2), refused)
        broken.write_bytes(b"\xff")
        self.assertEqual(self.replay("--worktree", "--cmd", scoped, code=1), expected)

    def test_a_file_filter_that_also_selects_a_longer_path_gets_no_credit(self):
        # why: vitest treats even an absolute path as a substring.
        # catches: a failing .tsx sibling counted against a passing .ts test
        path = "tests/cart.test.ts"
        self.write(path, CART_TESTS)
        self.write(path + "x", "test('cart total', () => {});")
        self.commit("Add overlapping test paths")
        self.install({**CART_CASES, path + "x": [(["cart", "total"], "src/cart.ts", "net + 3", "test(")]}, " ")
        self.assertEqual(self.replay(code=2), [
            (path, "count added to the price", "error"),
            (path, "tax dropped, which this test cannot see", "error"),
            (path, "tax dropped", "red"),
        ])

    def test_a_given_command_replaces_vitest_and_receives_the_full_pattern(self):
        # why: a runner that searches by pattern can count a longer title's failure against its prefix.
        # catches: running vitest anyway, or sending the inner title without its describe names
        self.write("tests/cart.test.ts", CART_TESTS)
        self.commit("Add cart tests")
        self.install(CART_CASES)
        received = self.scratch / "received.txt"
        runner = self.scratch / "runner.py"
        # The output is what `node --test` prints, so a verdict from its text or its exit code agrees.
        runner.write_text(f"""
from pathlib import Path
import sys
with open({str(received)!r}, "a") as log:
    log.write(repr(sys.argv[1:]) + "\\n")
import re
titles = {{"cart total": "price * count", "cart total with tax": "net + 3"}}
matches = [needed for title, needed in titles.items() if re.search(sys.argv[-1], title)]
if matches and all(needed in Path("src/cart.ts").read_text() for needed in matches):
    print("\\u2139 tests 1\\n\\u2139 pass 1\\n\\u2139 fail 0")
else:
    print("AssertionError [ERR_ASSERTION]: 10 !== 21\\n\\u2139 tests 1\\n\\u2139 pass 0\\n\\u2139 fail 1")
    sys.exit(1)
""", encoding="utf-8")
        self.assertEqual(self.replay("--cmd", f"{sys.executable} {runner} {{test}}", code=1), [
            ("tests/cart.test.ts", "count added to the price", "red"),
            ("tests/cart.test.ts", "tax dropped, which this test cannot see", "green"),
            ("tests/cart.test.ts", "tax dropped", "red"),
        ])
        self.assertEqual(received.read_text().splitlines(),
                         ["['^cart(?: > | )total$']"] * 4 + ["['^cart(?: > | )total with tax$']"] * 2)
        self.assertEqual(self.runs(), [])

    def test_a_given_command_receives_the_evaluated_title_and_no_ambiguous_one(self):
        # why: a named runner selects by the same titles, so it can credit the wrong test in the same way.
        # catches: decoding titles, or refusing ambiguous ones, only for vitest
        due = "() => { expect(total(7, 3)).toBe(21); }"
        note = "// why: the due amount scales\n// catches: %s [patch: faults/sum.patch]\n"
        self.write("tests/cart.test.ts", IMPORTS + note % "escaped" + rf"test('doesn\'t \u{{41}}dd (x.y|z)', {due});" + "\n"
                   + note % "twin" + f"test('total', {due});\ntest('total', {due});\n"
                   + note % "joined" + f"test('total tax', {due});\ntest.each(['tax'])('total %' + 's', {due});\n"
                   + "test('parent', async (t) => {\n" + note % "subtest"
                   + f"await t.test('part', {due});\nawait t.test('part', {due});\n}});")
        self.commit("Add cart tests")
        received = self.scratch / "received.txt"
        runner = self.scratch / "runner.py"
        runner.write_text(f"""
from pathlib import Path
import sys
with open({str(received)!r}, "a") as log:
    log.write(repr(sys.argv[1:]) + "\\n")
if "price * count" in Path("src/cart.ts").read_text():
    print("# pass 1")
else:
    print("AssertionError [ERR_ASSERTION]: 10 !== 21")
    sys.exit(1)
""", encoding="utf-8")
        self.assertEqual(self.replay("--cmd", f"{sys.executable} {runner} {{test}}", code=2), [
            ("tests/cart.test.ts", "escaped", "red"),
            ("tests/cart.test.ts", "twin", "error"),
            ("tests/cart.test.ts", "joined", "error"),
            ("tests/cart.test.ts", "subtest", "error"),
        ])
        self.assertEqual(received.read_text().splitlines(), [repr([r"^doesn't Add \(x\.y\|z\)$"])] * 2)

    def test_python_and_typescript_notes_each_use_their_own_default_runner(self):
        # why: one repository can hold both, and Python replay must keep its unittest default.
        # catches: choosing one default command for the whole run
        self.write("tests/refund.test.ts", REFUND_TESTS.replace(
            "  // catches: count added to the price, which only the other file sees [patch: faults/sum.patch]\n", ""))
        self.write("price.py", "def due(price, count):\n    return price * count\n")
        self.write("faults/python.patch", """
            --- a/price.py
            +++ b/price.py
            @@ -1,2 +1,2 @@
             def due(price, count):
            -    return price * count
            +    return price + count
        """)
        self.write("test_price.py", """
            import unittest
            from price import due

            class PriceTest(unittest.TestCase):
                def test_due(self):
                    # why: the amount due scales with the count
                    # catches: count added in Python [patch: faults/python.patch]
                    self.assertEqual(due(7, 3), 21)
        """)
        self.commit("Add tests in two languages")
        self.install(CART_CASES)
        self.assertEqual(self.replay(code=0), [
            ("test_price.py", "count added in Python", "red"),
            ("tests/refund.test.ts", "fee refunded too", "red"),
        ])


PACKAGES = [Path(entry) for entry in os.environ.get("TQ_TEST_VITEST_PACKAGES", "").split(os.pathsep) if entry]


@unittest.skipUnless(PACKAGES and importlib.util.find_spec("ast_grep_py"),
                     "Set TQ_TEST_VITEST_PACKAGES to node_modules directories that hold vitest")
class InstalledVitestReplay(SelectionCases, ReplayCase):
    """Hold the stand-in to account: the same sources and verdicts on real vitest."""

    def runners(self):
        for packages in PACKAGES:
            def install(cases, packages=packages):
                shutil.rmtree(self.repo / "node_modules", ignore_errors=True)
                shutil.copytree(packages, self.repo / "node_modules", symlinks=True)
            yield str(packages), install

    def test_runtime_errors_with_assertion_words_get_no_credit(self):
        # why: the reporter prints the full title, logs and source alongside the error.
        # catches: giving a TypeError credit for an assertion word outside its diagnostic
        sources = {}
        for name, suite, title, extra in (
            ("title", "cart", "propagates AssertionError", ""),
            ("suite", "AssertionError", "total", ""),
            ("log", "cart", "total", "console.log('AssertionError');"),
            ("source", "cart", "total", "// AssertionError"),
        ):
            sources[name] = f"""
describe('{suite}', () => {{
  // why: the net amount must be available before checking the total
  // catches: {name} [patch: faults/tax.patch]
  test('{title}', () => {{
    {extra}
    if (withTax(20) !== 23) throw new TypeError('tax missing');
    expect(total(7, 3)).toBe(21);
  }});
}});
"""
        self.assert_verdicts(sources, {}, "error")

    def test_every_failure_must_come_from_an_assertion(self):
        # why: one registration can fail in several table rows.
        # catches: letting a failed assertion hide a runtime error in another row
        self.assert_verdicts({"tax": """
// why: tax must apply to each item
// catches: mixed [patch: faults/tax.patch]
test.each([1, 2])('item %i', (item) => {
  if (item === 2 && withTax(20) !== 23) throw new TypeError('tax missing');
  expect(withTax(20)).toBe(23);
});
// why: a runtime error can have the same message as a failed promise matcher
// catches: imitation [patch: faults/tax.patch]
test('tax is available', () => {
  if (withTax(20) !== 23) throw new Error('promise resolved "1" instead of rejecting');
  expect(total(7, 3)).toBe(21);
});
"""}, {}, "error")

    def test_a_thrown_string_is_not_an_assertion(self):
        # why: Vitest reports a thrown string verbatim and without a stack, so its text proves nothing.
        # catches: giving a thrown 'AssertionError: ...' string the credit of a failed assertion
        self.assert_verdicts({"tax": """
// why: tax must apply before the total
// catches: thrown [patch: faults/tax.patch]
test('tax is available', () => {
  if (withTax(20) !== 23) throw 'AssertionError: tax missing';
  expect(total(7, 3)).toBe(21);
});
"""}, {}, "error")

    def test_node_assert_and_promise_mismatches_are_assertion_failures(self):
        # why: Vitest's JSON stacks omit the matcher hint and vary in how they name assertions.
        # catches: treating a failed node assertion or a promise mismatch as a runner error
        self.assert_verdicts({"tax": """
import assert from 'node:assert';
import strict from 'node:assert/strict';
// why: tax is a fixed charge
// catches: amount [patch: faults/tax.patch]
test('tax is added', () => { assert.strictEqual(withTax(20), 23); });
// why: strict equality must also include the tax
// catches: strict [patch: faults/tax.patch]
test('total with tax', () => { strict.equal(withTax(20), 23); });
// why: a taxable purchase must fail the exemption check
// catches: exemption [patch: faults/tax.patch]
test('no exemption', async () => {
  await expect(withTax(20) === 23 ? Promise.reject(new Error('tax')) : Promise.resolve(1)).rejects.toThrow();
});
// why: a correctly taxed purchase must go through
// catches: purchase [patch: faults/tax.patch]
test('purchase succeeds', async () => {
  await expect(withTax(20) === 23 ? Promise.resolve(1) : Promise.reject(new Error('tax'))).resolves.toBe(1);
});
"""}, {}, "red")

    def test_only_rows_from_the_noted_registration_can_decide_the_verdict(self):
        # why: the faulty product can change which cases run, even on the same line as the noted table.
        # catches: checking just the baseline, accepting any column on that line, or refusing every dynamic neighbour
        self.write("tests/cart.test.ts", IMPORTS + """
const extra = withTax(20) === 23 ? 'other' : 'total 4';
const check = () => { expect(withTax(20)).toBe(23); };
// why: the count scales the total
// catches: tax [patch: faults/tax.patch]
// catches: price [patch: faults/sum.patch]
// catches: broken [patch: faults/unparsable.patch]
test.each([3])('total %i', n => expect(total(7, n)).toBe(21)); test(extra, check);
""")
        self.commit("Change a neighbouring title under the fault")
        runners = list(self.runners())
        self.assertNotEqual(runners, [])
        for label, install in runners:
            with self.subTest(vitest=label):
                install({})
                self.assertEqual(self.replay(code=2), [
                    ("tests/cart.test.ts", "tax", "error"),
                    ("tests/cart.test.ts", "price", "red"),
                    ("tests/cart.test.ts", "broken", "error"),
                ])

    def test_a_partial_mock_and_a_longer_title_leave_the_named_test_in_charge(self):
        # why: Vitest accepts importOriginal with a type argument even when the syntax tree has an error.
        # catches: rejecting a recovered tree, or sending a substring that credits the other test's failure
        path = "tests/cart.test.ts"
        self.write(path, IMPORTS + """
import { vi } from 'vitest';
vi.mock('../src/refund', async (importOriginal) => {
  const real = await importOriginal<typeof import('../src/refund')>();
  return { ...real };
});
// why: the amount due scales with the count
// catches: price [patch: faults/sum.patch]
// catches: tax [patch: faults/tax.patch]
test('total', () => { expect(total(7, 3)).toBe(21); });
test('total with tax', () => { expect(withTax(20)).toBe(23); });
""")
        self.write("types.ts", "export type Plan = import('./src/cart').Plan['methods'];")
        self.commit("Add a partial mock and an unrelated import type")
        runners = list(self.runners())
        self.assertNotEqual(runners, [])
        for label, install in runners:
            with self.subTest(vitest=label):
                install({})
                expected = [(path, "price", "red"), (path, "tax", "green")]
                self.assertEqual(self.replay(code=1), expected)
                self.assertEqual(self.replay("--cmd", "node_modules/.bin/vitest run {file} -t {test}", code=1), expected)
                rows = json.loads(self.tq("catches", "--repo", self.repo, "--json", "--cmd",
                                          "node_modules/.bin/vitest run -t {test}", code=(2,)))
                self.assertEqual([(row["status"], row["detail"]) for row in rows], [
                    ("error", "Cannot verify test titles in types.ts. Add {file} to --cmd to limit the search.")
                ] * 2)


if __name__ == "__main__":
    unittest.main()
