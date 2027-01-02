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
            yield owner.rpartition("/")[2], method, filename, int(number)


def command(path, task=None):
    """Select the Android unit-test task by default; non-Android projects can override it."""
    module = path.parts[:path.parts.index("src")] if "src" in path.parts else ()
    task = task or os.environ.get("TQ_GRADLE_TASK") or ":" + ":".join((*module, "testDebugUnitTest"))
    return f"./gradlew {task} --no-daemon --max-workers=2 --tests {{test}}"


def replay_command(path, template=None):
    """Keep JVM replay on Gradle when another language supplies the command template."""
    if any(Path(part).name in {"gradle", "gradlew", "gradlew.bat"}
           for part in shlex.split(template or "")):
        return template
    return command(path)

def project_exists(directory, path):
    directory, path = Path(directory), Path(path)
    module = directory.joinpath(*path.parts[:path.parts.index("src")])
    markers = ("gradlew", "gradlew.bat", "settings.gradle", "settings.gradle.kts",
               "build.gradle", "build.gradle.kts")
    return any((root / marker).is_file() for root in (directory, module) for marker in markers)

def compilation_task(argv, path, selector, *, explicit=None):
    path = Path(path)
    if (not argv or Path(argv[0]).name not in {"gradle", "gradlew", "gradlew.bat"}
            or argv.count("--tests") != 1 or argv.index("--tests") + 1 >= len(argv)
            or argv[argv.index("--tests") + 1] != selector):
        raise ValueError("Compilation requires a direct Gradle command with one exact --tests selector")
    if any(char in selector for char in "*?[]") or "." not in selector:
        raise ValueError("Compilation requires an exact fully qualified test selector")
    tasks = [part for part in argv[1:] if task_name(part) and part != selector]
    if len(tasks) != 1:
        raise ValueError("Compilation requires exactly one selected Gradle test task")
    parts = tasks[0].strip(":").split(":")
    if ("src" not in path.parts or path.is_absolute() or ".." in path.parts
            or tuple(parts[:-1]) != path.parts[:path.parts.index("src")]):
        raise ValueError("Compilation task cannot be bound to the selected test source module")
    source_set = path.parts[path.parts.index("src") + 1]
    task = parts[-1]
    if source_set.startswith("test") and source_set != "test":
        variant = task.removeprefix("test").removesuffix("UnitTest")
        if task != "test" + variant + "UnitTest" or source_set[4:] != variant:
            raise ValueError("Compilation task variant disagrees with the test source set")
    elif source_set != "test":
        raise ValueError("Only JVM unit-test source sets are supported")
    if explicit is not None:
        target = explicit.strip(":").split(":")
        if not task_name(explicit) or tuple(target[:-1]) != tuple(parts[:-1]):
            raise ValueError("Explicit compile task must name one task in the selected module")
        return ":" + ":".join(target)
    if task == "test":
        compile_name = "testClasses"
    elif task.startswith("test") and task.endswith("UnitTest") and task[4:-8]:
        compile_name = "compile" + task[4:-8] + "UnitTestSources"
    else:
        raise ValueError("Custom Gradle test tasks require an explicit --compile-task mapping")
    return ":" + ":".join((*parts[:-1], compile_name))


def compiler_diagnostic(line):
    kotlin = line.startswith("e: ")
    diagnostic = line[3:].removeprefix("[ksp] ") if kotlin else line
    source, colon, location = diagnostic.removeprefix("file://").partition(":")
    number, separator, message = location.partition(":")
    if not (colon and separator and number.isdecimal()) or source.endswith(".gradle.kts"):
        return False
    return ((kotlin and source.endswith((".kt", ".kts", ".java")))
            or (source.endswith(".java") and message.lstrip().startswith("error:")))


def compile_command(argv, selector, task):
    """The exact Gradle invocation, also the key for sharing compile results."""
    arguments = []
    skip = False
    for part in argv[1:]:
        if skip:
            skip = False
            continue
        if part == "--tests":
            skip = True
        elif task_name(part) and part != selector:
            arguments.append(task)
        elif part not in {"--rerun-tasks", "--rerun", "--no-build-cache"}:
            arguments.append(part)
    return (argv[0], *arguments, "--no-build-cache")


def compile_source_set(argv, directory, path, selector, environment, *, explicit=None):
    try:
        task = compilation_task(argv, path, selector, explicit=explicit)
        timeout = int(environment.get("TQ_GRADLE_TIMEOUT", "600"))
        if timeout <= 0:
            raise ValueError("TQ_GRADLE_TIMEOUT must be positive")
        result, error = catches.invoke(list(compile_command(argv, selector, task)),
                                       Path(directory), environment, timeout=timeout)
        if result is None:
            return "error", error
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            diagnostic = any(compiler_diagnostic(line)
                             for line in (result.stderr + "\n" + result.stdout).splitlines())
            return ("rejected" if result.returncode == 1 and diagnostic else "error"), detail
        return "pass", ""
    except (OSError, ValueError) as error:
        return "error", str(error)

def matches_case(directory, path, selector, name):
    method = selector.rsplit(".", 1)[1]
    if name in {method, method + "()"}:
        return True
    if path.suffix != ".kt" or not name.startswith(method + "(") or not name.endswith(")"):
        return False
    # JUnit Jupiter prints injected parameter types, e.g. name(File) for @TempDir.
    # Bind the complete signature to a unique source test. Never strip arbitrary suffixes.
    from .ast_grep import children
    from .ast_grep_jvm import File, parse_syntax

    source = directory / path
    file = File(parse_syntax(source.read_text(encoding="utf-8"), "kotlin"), source,
                directory.joinpath(*path.parts[:path.parts.index("src")]))
    bodies = [body for test, body, ignored, _ in file.inventory() if test.identifier == selector and not ignored]
    if len(bodies) != 1:
        return False
    fn = next((node for node in bodies[0].ancestors() if node.kind() == "function_declaration"), None)
    if fn is None:
        return False
    params = next(node for node in children(fn) if node.kind() == "function_value_parameters")
    types = [children(node)[-1].text() for node in children(params) if node.kind() == "parameter"]
    return bool(types) and name == method + "(" + ", ".join(types) + ")"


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


def failed_compilation(result, module):
    """A source diagnostic alone could have been printed by an unrelated task."""
    if result.returncode != 1:
        return False
    lines = (result.stderr + "\n" + result.stdout).splitlines()
    failed = [line.removeprefix("Execution failed for task '").removesuffix("'.")
              for line in lines if line.startswith("Execution failed for task '") and line.endswith("'.")]
    return (len(failed) == 1 and failed[0].rpartition(":")[0] == module
            and failed[0].rpartition(":")[2].startswith(("compile", "ksp", "kapt"))
            and any(compiler_diagnostic(line) for line in lines))


def run(argv, directory, path, selector, environment, *, compiled=False, baseline=False, report=None,
        compile_task=None, controls=(), captured=None):
    """A build, crash, skipped/missing test or ambiguous report is never an assertion kill."""
    if report is not None:
        report.update(fresh_xml=False, exactly_one=False)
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
            if captured is None and reports.exists():
                shutil.rmtree(reports)
            timeout = int(environment.get("TQ_GRADLE_TIMEOUT", "600"))
            if timeout <= 0:
                return "error", "TQ_GRADLE_TIMEOUT must be positive."
            rerun = "--rerun" if compiled else "--rerun-tasks"
            if controls:
                index = argv.index("--tests")
                filters = [arg for test in controls for arg in ("--tests", test)]
                argv = [*argv[:index], *filters, *argv[index + 2:]]
            if compile_task:
                # Keep --tests and --rerun attached to the test, never the compile gate.
                index = argv.index(tasks[0])
                argv = [*argv[:index], compile_task, *argv[index:]]
            if captured is None:
                result, error = catches.invoke([*argv, rerun, "--no-build-cache"],
                                               directory, environment, timeout=timeout)
                if result is None:
                    return "error", error
            else:
                # A batch already ran this selector in a dedicated Test task.
                # Verify its own fresh reports against the root suite's status.
                from types import SimpleNamespace
                reports, failed = captured
                result = SimpleNamespace(returncode=int(failed))
            cases = []
            for report_path in sorted(reports.glob("TEST-*.xml")):
                if report_path.is_symlink():
                    return "error", "Gradle report is a symlink."
                root = ET.parse(report_path).getroot()
                if report is not None:
                    report["fresh_xml"] = True
                cases.extend(root.iter("testcase"))
            if controls:
                # Only an entirely clean, exact batch can stand in for individual runs.
                # Any failure, omission, skip, duplicate or extra case gets retried alone.
                actual = [(case.get("classname"), case.get("name", "").removesuffix("()"))
                          for case in cases if not any(case.find(tag) is not None
                                                       for tag in ("skipped", "error", "failure"))]
                expected = {tuple(test.rsplit(".", 1)) for test in controls}
                if result.returncode == 0 and len(cases) == len(expected) and set(actual) == expected:
                    return "pass", ""
                return "error", "Gradle controls require individual verification."
            if compile_task and not cases and result.returncode:
                module = compile_task.rpartition(":")[0]
                outcome = "compile-rejected" if failed_compilation(result, module) else "compile-error"
                return outcome, (result.stderr or result.stdout).strip()
            selected = [case for case in cases if case.get("classname") == class_name
                        and matches_case(directory, path, selector, case.get("name", ""))]
            if len(cases) != 1 or len(selected) != 1:
                return "error", "Gradle did not report exactly the one named test (inconclusive)."
            if report is not None:
                report["exactly_one"] = True
            case = selected[0]
            failures = case.findall("failure")
            if case.find("skipped") is not None:
                return "error", "Gradle named test was skipped or errored."
            errors = case.findall("error")
            if baseline and result.returncode == 1 and (failures or errors):
                return "failure", "\n".join("".join(entry.itertext()).strip() for entry in [*failures, *errors])
            if errors:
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


def pin_tests(base, files, tests):
    from . import pinned_mutants

    seen = set()
    for path in sorted(files):
        for pin in pinned_mutants.parse_inline(path, (base / path).read_text(encoding="utf-8")):
            if pin.id in seen:
                raise ValueError(f"Duplicate mutant {pin.id}")
            seen.add(pin.id)
            for name in pin.tests:
                matches = [(test_path, test) for test_path, test in tests if name in
                           {test.identifier, test.qualified, test.name, f"{test_path}::{test.qualified}"}]
                yield pin, name, matches


def pin_rows(base, entry, template, inventory, unreadable, toggles=None):
    """Apply one JVM pin in a disposable snapshot and restore its original bytes."""
    from . import pinned_mutants
    from .test_runner import Runner

    pin, name, matches = entry
    path = pin.file
    original = (base / path).read_bytes()
    status, detail = "error", f"Unknown or ambiguous JVM test: {name}"
    if not matches and unreadable:
        status = "inconclusive"
        detail = f"Cannot resolve {name} while JVM test files are unreadable."
        for error in unreadable:
            yield dict(path=error["path"], line=error["line"], test=name,
                       description=pin.flip, status="inconclusive",
                       detail=error["message"])
    key = (pin.id, name)
    switched = None
    if len(matches) == 1:
        test_path, test = matches[0]
        if toggles:
            switched = toggles.replay(key, test.identifier)
    if switched:
        status, detail = switched
    elif len(matches) == 1:
        runner = Runner(replay_command(test_path, template))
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
    if toggles and len(matches) == 1:
        toggles.annotate(row, key, test.identifier)
    if not inventory:
        row["mutant"] = pin.id
    elif status in {"red", "green"}:
        row["mutant"] = hashlib.sha256("\n".join(
            (str(pin.file), *pin.block, *pin.swap)).encode()).hexdigest()
        row["test"] = f"{test_path}::{test.qualified}"
        row["body_hash"] = test.body_hash
    yield row


def replay_pins(base, files, tests, template, environment, *, inventory=False, unreadable=()):
    return [row for entry in pin_tests(base, files, tests)
            for row in pin_rows(base, entry, template, inventory, unreadable)]
