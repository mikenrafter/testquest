"""Replay the faults that TypeScript test notes name, in a copy of the repository.

Most tests use a stand-in for vitest, because the packaged check has no Node. To run the same cases on real
vitest, set TQ_TEST_VITEST_PACKAGES to one or more `node_modules` directories, separated by `:`.
"""
import difflib
import importlib.util
import json
import os
from pathlib import Path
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
FAULTS = {
    "sum": ("src/cart.ts", "price * count", "price + count"),
    "tax": ("src/cart.ts", "net + 3", "net"),
    "fee": ("src/refund.ts", "paid - kept", "paid"),
    "unparsable": ("src/cart.ts", "=> price * count;", "=> ;"),
}
CART_CASES = {
    "tests/cart.test.ts": [(["cart", "total"], "src/cart.ts", "price * count"),
                           (["cart", "total with tax"], "src/cart.ts", "net + 3")],
    "tests/refund.test.ts": [(["cart", "total"], "src/refund.ts", "paid - kept")],
}


class ReplayCase(TqCase):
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
        rows = json.loads(self.tq("catches", "--repo", self.repo, "--json", *args, code=(code,)))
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
        cases = {"tests/cart.test.ts": [(names, *product) for names in (
            ["total (3 for 2)"], ["cart", "total of 7 by 3"], ["cart", "total of 5 by 2"], ["cart", "price 7"])]}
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
            self.install({"tests/cart.test.ts": [(["renamed when it runs"], "src/cart.ts", "price * count")]})
            self.assertEqual(self.replay(code=2), [("tests/cart.test.ts", "count added to the price", "error")])
        with self.subTest(run="fault does not parse"):
            self.install(CART_CASES)
            self.write("tests/cart.test.ts", source.replace("faults/sum.patch", "faults/unparsable.patch"))
            self.assertEqual(self.replay("--worktree", code=2),
                             [("tests/cart.test.ts", "count added to the price", "error")])
            self.write("tests/cart.test.ts", source)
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

        before = contents()
        self.replay(code=1)
        runs = self.runs()
        # Three notes, each run on the clean copy and on the faulty one, and each run wrote a cache somewhere.
        self.assertEqual(len(runs), 6)
        self.assertEqual([run["cwd"] for run in runs if Path(run["cwd"]).is_relative_to(self.repo.resolve())], [])
        self.assertEqual(contents(), before)

    def test_a_given_command_replaces_vitest_and_receives_the_full_title(self):
        # why: Jest and node:test projects name their runner, and docs/slices.md promises them the full test title.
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
needed = "net + 3" if sys.argv[-1].endswith("tax") else "price * count"
if needed in Path("src/cart.ts").read_text():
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
                         ["['cart total']"] * 4 + ["['cart total with tax']"] * 2)
        self.assertEqual(self.runs(), [])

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


if __name__ == "__main__":
    unittest.main()
