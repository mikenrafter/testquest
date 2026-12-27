"""Verify one Gradle test using fresh JUnit XML and a written assertion site."""
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

from . import catches


ASSERTIONS = {"java.lang.AssertionError", "org.junit.ComparisonFailure",
              "org.opentest4j.AssertionFailedError", "org.junit.internal.ArrayComparisonFailure",
              "io.kotest.assertions.AssertionFailedError"}
FRAMEWORKS = ("org.junit.", "org.junit.jupiter.", "org.opentest4j.", "kotlin.test.", "io.kotest.")


import shlex

def task_name(value):
    parts = value.removeprefix(":").split(":")
    return not value.startswith("-") and all(
        part and all(char.isalnum() or char in "_-" for char in part) for part in parts)


def source_frames(detail):
    for text in detail.splitlines():
        text = text.strip()
        if not text.startswith("at ") or not text.endswith(")"):
            continue
        function, opening, location = text[3:-1].partition("(")
        owner, dot, method = function.rpartition(".")
        filename, colon, number = location.rpartition(":")
        if opening and dot and colon and number.isdecimal():
            yield owner, method, filename, int(number)


def command(path, task=None):
    """Select the Android unit-test task by default; non-Android projects can override it."""
    module = path.parts[:path.parts.index("src")] if "src" in path.parts else ()
    task = task or os.environ.get("TQ_GRADLE_TASK") or ":" + ":".join((*module, "testDebugUnitTest"))
    return f"./gradlew {task} --no-daemon --max-workers=2 --tests {{test}}"


def compilation_task(argv, path, selector, *, explicit=None):
    return None


def compile_source_set(argv, directory, path, selector, environment, *, explicit=None):
    return "error", "Compilation gate is not available"

def assertion_sites(directory, path, selector):
    from .ast_grep import line
    from .ast_grep_jvm import File, MODULE_MARKERS, parse_syntax
    from .ast_grep_jvm_controls import analyze
    from .ast_grep_languages import JVM_LANGUAGES
    from .source import project_root

    source = (directory / path).read_text(encoding="utf-8")
    syntax = parse_syntax(source, JVM_LANGUAGES[path.suffix])
    file = File(syntax, (directory / path).resolve(),
                project_root((directory / path).resolve(), directory, MODULE_MARKERS))
    bodies = [body for test, body, _, _ in file.inventory() if test.identifier == selector]
    if len(bodies) != 1:
        return set()
    flow, _ = analyze(file, bodies[0])
    return {line(check.node) for check in flow.checks.values()}


def run(argv, directory, path, selector, environment):
    """A build, crash, skipped/missing test or ambiguous report is never an assertion kill."""
    directory = Path(directory).resolve()
    path = Path(path)
    try:
        if argv.count("--tests") != 1 or argv[argv.index("--tests") + 1] != selector:
            return "error", "Gradle requires exactly one --tests selector matching the named test."
        if any(c in selector for c in "*?[]") or "." not in selector:
            return "error", "Gradle requires an exact fully qualified class.method selector."
        tasks = [part for part in argv[1:] if task_name(part) and part != selector]
        if len(tasks) != 1:
            return "error", "Gradle requires exactly one test task."
        parts = tasks[0].strip(":").split(":")
        if ("src" not in path.parts or path.is_absolute() or ".." in path.parts
                or tuple(parts[:-1]) != path.parts[:path.parts.index("src")]):
            return "error", "Gradle task cannot be bound to the selected test source module."
        reports = directory.joinpath(*parts[:-1], "build", "test-results", parts[-1])
        if not reports.resolve().is_relative_to(directory):
            return "error", "Gradle test results leave the replay directory."
        class_name, method = selector.rsplit(".", 1)
        lock_path = directory / ".tq-gradle.lock"
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if reports.exists():
                shutil.rmtree(reports)
            timeout = int(environment.get("TQ_GRADLE_TIMEOUT", "600"))
            if timeout <= 0:
                return "error", "TQ_GRADLE_TIMEOUT must be positive."
            result, error = catches.invoke([*argv, "--rerun-tasks", "--no-build-cache"],
                                           directory, environment, timeout=timeout)
            if result is None:
                return "error", error
            cases = []
            for report in sorted(reports.glob("TEST-*.xml")):
                if report.is_symlink():
                    return "error", "Gradle report is a symlink."
                root = ET.parse(report).getroot()
                cases.extend(root.iter("testcase"))
            selected = [case for case in cases if case.get("classname") == class_name
                        and case.get("name") in {method, method + "()"}]
            if len(cases) != 1 or len(selected) != 1:
                return "error", "Gradle did not report exactly the one named test (inconclusive)."
            case = selected[0]
            failures = case.findall("failure")
            if case.find("skipped") is not None or case.find("error") is not None:
                return "error", "Gradle named test was skipped or errored."
            if result.returncode == 0 and not failures:
                return "pass", ""
            if result.returncode != 1 or len(failures) != 1:
                return "error", f"Gradle exit {result.returncode} disagrees with the named test result."
            failure = failures[0]
            detail = "".join(failure.itertext()).strip()
            if failure.get("type") not in ASSERTIONS:
                return "error", f"Gradle named test failed without an assertion: {failure.get('type')}. {detail}"
            frames = [frame for frame in source_frames(detail) if not frame[0].startswith(FRAMEWORKS)]
            if not frames:
                return "error", "Gradle assertion has no attributable source frame."
            owner, function, filename, number = frames[0]
            direct = owner == class_name and function == method
            continuation = (function == "invokeSuspend" and owner.startswith(class_name + "$" + method + "$")
                            and all(part.isdecimal() for part in owner[len(class_name + "$" + method + "$"):].split("$")))
            if (not (direct or continuation) or filename != path.name
                    or int(number) not in assertion_sites(directory, path, selector)):
                return "error", "Gradle failure is not at a written assertion in the selected test. " + detail
            return "assertion", detail
    except (OSError, ValueError, ET.ParseError, IndexError) as error:
        return "error", f"Gradle evidence is inconclusive: {error}"


def replay_pins(base, files, tests, template, environment, *, inventory=False, unreadable=()):
    """Apply JVM pins in disposable snapshots and always restore their original bytes."""
    from . import pinned_mutants
    from .test_runner import Runner

    rows = []
    seen = set()
    for path in sorted(files):
        for pin in pinned_mutants.parse_inline(path, (base / path).read_text(encoding="utf-8")):
            if pin.id in seen:
                raise ValueError(f"Duplicate mutant {pin.id}")
            seen.add(pin.id)
            original = (base / pin.file).read_bytes()
            for name in pin.tests:
                matches = [(test_path, test) for test_path, test in tests if name in
                           {test.identifier, test.qualified, test.name, f"{test_path}::{test.qualified}"}]
                status, detail = "error", f"Unknown or ambiguous JVM test: {name}"
                if not matches and unreadable:
                    status = "inconclusive"
                    detail = f"Cannot resolve {name} while JVM test files are unreadable."
                    for error in unreadable:
                        rows.append(dict(path=error["path"], line=error["line"], test=name,
                                         description=pin.flip, status="inconclusive",
                                         detail=error["message"]))
                if len(matches) == 1:
                    test_path, test = matches[0]
                    gradle_template = template if any(Path(part).name in {"gradle", "gradlew", "gradlew.bat"}
                                                       for part in shlex.split(template or "")) else None
                    runner = Runner(gradle_template or command(test_path))
                    clean = runner.run(base, test_path, test.identifier)
                    if clean.outcome != "pass":
                        detail = "Baseline did not pass. " + clean.detail
                    else:
                        try:
                            applied = pinned_mutants.apply(base, pin)
                            if applied.outcome is not None:
                                detail = applied.detail
                            else:
                                result = runner.run(base, test_path, test.identifier)
                                status = {"assertion": "red", "pass": "green", "error": "error"}[result.outcome]
                                detail = result.detail
                        finally:
                            (base / pin.file).write_bytes(original)
                row = dict(path=str(path), line=pin.start + 1, test=name, pin=pin.id,
                           description=pin.flip, status=status, detail=detail)
                if not inventory:
                    row["mutant"] = pin.id
                elif status in {"red", "green"}:
                    row["mutant"] = hashlib.sha256("\n".join(
                        (str(pin.file), *pin.block, *pin.swap)).encode()).hexdigest()
                    row["test"] = f"{test_path}::{test.qualified}"
                    row["body_hash"] = test.body_hash
                rows.append(row)
    return rows
