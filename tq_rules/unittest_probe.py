"""Run one exact unittest in a fresh interpreter and report its attributed outcome."""
import ast
import json
from pathlib import Path
import sys
import traceback
import unittest


class Probe(unittest.TestResult):
    def __init__(self, selector, path, changed):
        super().__init__()
        self.selector, self.path = selector, path
        self.changed = changed
        self.crash = None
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

    def addError(self, test, err):
        if self.changed and not issubclass(err[0], AssertionError):
            self.crash = self.inspect_crash(err)
        super().addError(test, err)

    def inspect_crash(self, err):
        if issubclass(err[0], TimeoutError):
            return "error", "timeout, no frame on the changed line"
        trace = "".join(traceback.format_exception(*err))
        exc, tb = err[1:]
        if not any(frame.f_code is self.test_code for frame, _ in traceback.walk_tb(tb)):
            exc = None  # A setup or cleanup crash, whatever caused it.
        seen = set()
        while exc is not None and id(exc) not in seen:
            seen.add(id(exc))
            if not isinstance(exc, (AssertionError, TimeoutError)):
                frames = list(traceback.walk_tb(tb))
                # A helper may catch the exception, so a cause need not reach the test. If it does,
                # only what the test called counts.
                start = next((i for i, (frame, _) in enumerate(frames) if frame.f_code is self.test_code), 0)
                for frame, number in frames[start:]:
                    if (Path(frame.f_code.co_filename).resolve(), number) == self.changed:
                        return "caught-crash", trace
            exc = exc.__cause__ if exc.__cause__ is not None else exc.__context__
            tb = exc.__traceback__ if exc is not None else None
        return "error", f"{err[0].__name__}, no frame on the changed line in the named test. {trace}"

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
        if (self.started != [self.selector] or self.testsRun != 1 or self.skipped
                or self.expectedFailures or self.unexpectedSuccesses):
            return "error", "Missing, skipped, extra or errored unittest. " + str(self.errors[-1:] or self.skipped)
        if self.errors:
            if len(self.errors) == 1 and self.crash and not self.failures and not self.passed:
                return self.crash
            return "error", "Errored unittest. " + str(self.errors[-1:])
        if self.failures and len(self.assertions) == len(self.failures):
            return "assertion", f"{self.path.name} assertions at {self.assertions}"
        if self.passed == [self.selector] and not self.failures:
            return "pass", ""
        return "error", "Unattributed unittest failure or incomplete result."


class PytestProbe:
    """Read pytest's structured reports before terminal formatting drops frames."""

    def __init__(self, result, nodeid):
        self.result, self.nodeid = result, nodeid
        self.reports = []
        self.error = None

    def pytest_runtest_makereport(self, item, call):
        if call.when == "call" and item.nodeid == self.nodeid and call.excinfo:
            code = getattr(item.obj, "__code__", None)
            if code and Path(code.co_filename).resolve() == self.result.path:
                self.result.test_code = code
                exc = call.excinfo.value
                self.error = (type(exc), exc, exc.__traceback__)

    def pytest_runtest_logreport(self, report):
        self.reports.append((report.nodeid, report.when, report.outcome))

    def run(self):
        import pytest
        status = pytest.main([self.nodeid], plugins=[self])
        expected = [(self.nodeid, phase, "passed") for phase in ("setup", "call", "teardown")]
        if status == 0 and self.reports == expected:
            return "pass", ""
        expected[1] = (self.nodeid, "call", "failed")
        if status != 1 or self.reports != expected or not self.error:
            return "error", "Missing, skipped, extra or errored pytest result. " + str(self.reports)
        if issubclass(self.error[0], AssertionError):
            self.result.inspect_failure(self.error)
            if self.result.assertions:
                return "assertion", f"{self.result.path.name} assertions at {self.result.assertions}"
        elif self.result.changed:
            return self.result.inspect_crash(self.error)
        return "error", "".join(traceback.format_exception(*self.error))


if __name__ == "__main__":
    classifier, selector, path, *edit = sys.argv[1:]
    sys.path.insert(0, str(Path.cwd()))
    changed = (Path(edit[0]).resolve(), int(edit[1])) if edit else None
    result = Probe(selector, Path(path).resolve(), changed)
    if classifier == "pytest":
        verdict = PytestProbe(result, "::".join([path, *selector.split(".")[-2:]])).run()
    else:
        unittest.defaultTestLoader.loadTestsFromName(selector).run(result)
        verdict = result.verdict()
    print(json.dumps([selector, *verdict]))
