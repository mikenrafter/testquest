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
        self.started = []
        self.passed = []
        self.assertions = []

    def startTest(self, test):
        super().startTest(test)
        method = getattr(test, self.selector.split(".")[-1], None)
        origin = getattr(method, "__code__", None)
        self.started.append(test.id() if origin and Path(origin.co_filename).resolve() == self.path else None)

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
        while tb.tb_next and tb.tb_frame.f_globals.get("__unittest"):
            tb = tb.tb_next
        while tb.tb_next and not tb.tb_next.tb_frame.f_globals.get("__unittest"):
            tb = tb.tb_next
        code = tb.tb_frame.f_code
        if (issubclass(err[0], AssertionError) and code.co_name == self.selector.split(".")[-1]
                and Path(code.co_filename).resolve() == self.path):
            for node in ast.walk(ast.parse(self.path.read_bytes())):
                if isinstance(node, ast.Assert) or (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert")):
                    if node.lineno <= tb.tb_lineno <= node.end_lineno:
                        self.assertions.append(tb.tb_lineno)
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
