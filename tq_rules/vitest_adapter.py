"""Attribute a Vitest run to the registration that owns a fault note."""

import json
from pathlib import Path
import tempfile

from . import catches
from .test_runner import classify_output


def position(source, offset):
    """Convert an ast-grep character offset to Vitest's one-based line and UTF-16 column."""
    start = source.rfind("\n", 0, offset) + 1
    return source.count("\n", 0, offset) + 1, len(source[start:offset].encode("utf-16-le")) // 2 + 1


def verdict(report, result, path, start, end):
    """Count only executed cases in the noted file whose reported position lies in the registration span."""
    passed = 0
    failures = []
    for suite in report["testResults"]:
        if not isinstance(suite, dict):
            return "error", "Cannot verify Vitest report: expected a test suite object."
        if suite.get("message"):
            # A failed import or suite hook is not an assertion from the named test.
            return "error", suite["message"]
        for case in suite["assertionResults"]:
            status = case["status"]
            if status in ("skipped", "pending", "todo"):
                continue
            location = case.get("location")
            if not isinstance(location, dict) or "line" not in location or "column" not in location:
                return "error", "Vitest report has no test location."
            point = location["line"], location["column"]
            if any(type(value) is not int or value < 1 for value in point):
                return "error", "Vitest did not report a valid test location."
            if Path(suite["name"]) != path or not start <= point < end:
                return "error", ("Vitest reported a position outside the noted registration: "
                                 f"{suite['name']}:{point[0]}:{point[1]}.")
            if status == "passed":
                passed += 1
            elif status == "failed" and case["failureMessages"]:
                failures.extend(case["failureMessages"])
            else:
                return "error", f"Cannot verify Vitest result: {status}."
    if passed and not failures and result.returncode == 0 and report["success"] is True:
        return "pass", ""
    if failures:
        detail = "\n".join(failures)
        if (result.returncode == 1 and report["success"] is False
                and classify_output("javascript", result).outcome == "assertion"):
            return "assertion", detail
        return "error", detail
    return "error", "Vitest did not report a successful run of the named test."


def run(directory, path, selector, span, environment):
    file = directory.resolve() / path
    source = file.read_text(encoding="utf-8")
    start, end = (position(source, offset) for offset in span)
    with tempfile.TemporaryDirectory(prefix="tq-vitest-") as temp:
        output = Path(temp) / "report.json"
        command = ["node_modules/.bin/vitest", "run", str(file), "-t", selector,
                   "--reporter=default", "--reporter=json", "--includeTaskLocation", f"--outputFile={output}"]
        result, error = catches.invoke(command, directory, environment)
        if result is None:
            return "error", error
        try:
            report = json.loads(output.read_text(encoding="utf-8"))
            return verdict(report, result, file, start, end)
        except (OSError, ValueError, KeyError, TypeError) as error:
            return "error", f"Cannot verify Vitest report: {error}. {result.stderr.strip()}".strip()
