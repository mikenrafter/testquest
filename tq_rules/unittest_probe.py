"""Run one exact unittest in a fresh interpreter and report its attributed outcome."""
import ast
import json
from pathlib import Path
import sys
import unittest


class Probe(unittest.TestResult):
    def __init__(self, selector, path):
        super().__init__()
        self.selector, self.path = selector, path
        self.test_code = None
        self.started = []
        self.passed = []
        self.assertions = []

    def startTest(self, test):
        super().startTest(test)
        name = self.selector.rsplit(".", 1)[-1]
        code = getattr(getattr(test, name, None), "__code__", None)
        if (test.id() == self.selector and code is not None
                and code.co_qualname == f"{type(test).__qualname__}.{name}"
                and Path(code.co_filename).resolve() == self.path):
            self.test_code = code
            self.started.append(test.id())
        else:
            self.test_code = None
            self.started.append(None)

    def addSuccess(self, test):
        self.passed.append(test.id())

    def addFailure(self, test, err):
        self.inspect_failure(err)
        super().addFailure(test, err)

    def addSubTest(self, test, subtest, err):
        if err:
            self.inspect_failure(err)
        super().addSubTest(test, subtest, err)

    def inspect_failure(self, err):
        tb = err[2]
        # Only unittest internals may follow the selected frame. A helper can
        # have the same method name and source file as the selected test.
        site = None
        while tb:
            if not tb.tb_frame.f_globals.get("__unittest"):
                site = tb
            tb = tb.tb_next
        if (issubclass(err[0], AssertionError) and site is not None
                and site.tb_frame.f_code is self.test_code):
            for node in ast.walk(ast.parse(self.path.read_bytes())):
                if isinstance(node, ast.Assert) or (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert")):
                    if node.lineno <= site.tb_lineno <= node.end_lineno:
                        self.assertions.append(site.tb_lineno)
                        return

    def verdict(self):
        if (self.started != [self.selector] or self.testsRun != 1 or self.skipped or self.errors
                or self.expectedFailures or self.unexpectedSuccesses):
            return "error", "Missing, skipped, extra or errored unittest. " + str(self.errors[-1:] or self.skipped)
        if self.failures and len(self.assertions) == len(self.failures):
            return "assertion", f"{self.path.name} assertions at {self.assertions}"
        if self.passed == [self.selector] and not self.failures:
            return "pass", ""
        return "error", "Unattributed unittest failure or incomplete result."


if __name__ == "__main__":
    selector, path = sys.argv[1:]
    sys.path.insert(0, str(Path.cwd()))
    result = Probe(selector, Path(path).resolve())
    unittest.defaultTestLoader.loadTestsFromName(selector).run(result)
    print(json.dumps([selector, *result.verdict()]))
