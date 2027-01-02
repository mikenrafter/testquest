"""Verify one Gradle test using fresh JUnit XML and source frames."""
import fcntl
import hashlib
import os
import re
from pathlib import Path
import shutil
import subprocess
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


def selected_frame(frame, path, selector):
    owner, function, filename, _ = frame
    class_name, method = selector.rsplit(".", 1)
    prefix = class_name + "$" + method + "$"
    direct = owner == class_name and function == method
    continuation = (function == "invokeSuspend" and owner.startswith(prefix)
                    and all(part.isdecimal() for part in owner[len(prefix):].split("$")))
    return filename == path.name and (direct or continuation)


def changed_frame(directory, candidate, frame):
    """Resolve JVM SourceFile + owner to one Kotlin path, never a basename alone."""
    from .kotlin_mutants import source_file

    owner, _, filename, number = frame
    source = directory / candidate["path"]
    if source.suffix != ".kt" or filename != source.name or number != candidate["line"]:
        return False
    package, _, klass = owner.rpartition(".")
    try:
        matches = [p for p in directory.rglob(source.name)
                   if p.is_file() and source_file(directory, p, directory).package == package]
    except (OSError, ValueError):
        return False
    if matches != [source]:
        return False
    # Kotlin emits a file facade for top-level functions and $ suffixes for
    # nested classes, lambdas and coroutine continuations.
    target = candidate["target"].removeprefix(package + ".")
    enclosing = target.rpartition(".")[0].replace(".", "$")
    facade = re.search(r'(?m)^\s*@file:\s*(?:kotlin\.jvm\.)?JvmName\s*\(\s*"([^"]+)"\s*\)',
                       source.read_text(encoding="utf-8"))
    expected = enclosing or (facade[1] if facade else source.stem[:1].upper() + source.stem[1:] + "Kt")
    return klass == expected or klass.startswith(expected + "$")


def exception_stacks(detail):
    """Expand Java's shared tails against the parent, never a preceding sibling."""
    frames, parent = [], []
    levels = [(-1, frames)]
    for line in detail.splitlines():
        text = line.strip()
        if text.startswith('"'):
            break
        if text.startswith(("Caused by:", "Suppressed:")):
            yield frames
            depth = len(line) - len(line.lstrip())
            suppressed = text.startswith("Suppressed:")
            while levels[-1][0] > depth or (suppressed and levels[-1][0] == depth):
                levels.pop()
            parent = levels[-1][1]
            frames = []
            if suppressed:
                levels.append((depth, frames))
            else:
                levels[-1] = levels[-1][0], frames
        elif text.startswith("at "):
            frames.append(next(source_frames(text), None))  # Native frames also count in N.
        elif shared := re.fullmatch(r"\.\.\. (\d+) more", text):
            count = int(shared[1])
            if 0 < count <= len(parent):
                frames.extend(parent[-count:])
    yield frames


def crash_result(directory, path, selector, candidate, kind, detail):
    timeout = "timeout" in kind.lower() or "timedout" in kind.lower()
    reason = "timeout" if timeout else kind
    # A TimeoutException's own stack is not a sample of the stalled thread.
    # Only inspect thread stacks included in this exact timeout failure.
    if timeout:
        stacks = re.split(r'(?m)^\s*"[^"\n]+"\s+#\d+[^\n]*\n', detail)[1:]
    else:
        stacks = [detail]
    for frames in (chain for stack in stacks for chain in exception_stacks(stack)):
        matched = False
        for frame in filter(None, frames):
            if selected_frame(frame, path, selector):
                if matched:
                    return "caught-crash", detail
                break
            matched = matched or changed_frame(directory, candidate, frame)
    location = f"{candidate['path']}:{candidate['line']}"
    return "error", f"{reason}, no frame on the changed line in the named test ({location}). {detail}"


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


def run(argv, directory, path, selector, environment, *, compiled=False, report=None, candidate=None,
        clean_trace=None, **options):
    """Run one test. Trace a second run only when a fault crashed without the changed line on its stack."""
    report = {} if report is None else report
    outcome, reason = run_once(argv, directory, path, selector, environment, compiled=compiled, report=report,
                               candidate=candidate, **options)
    kind, _ = report.pop("unattributed_crash", (None, None))
    if not kind or Path(candidate["path"]).suffix != ".kt":
        return outcome, reason
    return trace_crash(argv, directory, path, selector, environment, candidate, report, kind, reason,
                       clean_trace, compiled=compiled, **options)


def trace_crash(argv, directory, path, selector, environment, candidate, report, kind, reason,
                clean_trace, **options):
    """Diagnose an off-line crash on the edited source, never on the captured XML."""
    from . import handoffs

    outcome = "error"
    try:
        trace = handoffs.instrument(argv, environment, candidate)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return outcome, f"Handoff tracing unavailable ({error}). {reason}"
    traced = {}
    second, detail = run_once(trace.argv, directory, path, selector, environment, report=traced,
                              candidate=candidate, **options)
    traced_kind, detail = traced.get("unattributed_crash", (None, detail))
    if traced_kind != kind:
        return outcome, f"Traced run did not repeat the crash ({traced_kind or second}: {detail[:500]}). {reason}"
    root = Path(directory).resolve()

    def is_test(frame):
        return selected_frame(frame, Path(path), selector)

    def is_edit(frame):
        return changed_frame(root, candidate, frame)

    def was_edit(frame):
        last = candidate["line"] + candidate["before"].count("\n")
        return candidate["line"] <= frame[3] <= last and changed_frame(root, dict(candidate, line=frame[3]), frame)

    joined = handoffs.join(detail, trace.token, exception_stacks(detail), is_test, is_edit, source_frames)
    cause = trace.cause()
    if not joined and clean_trace:
        try:
            clean = clean_trace()
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            cause += f"; clean trace unavailable ({error})"
        else:
            crashes = [frames for frames in exception_stacks(detail)
                       if any(is_test(frame) for frame in frames if frame)]
            faulty = handoffs.Events(trace.lines(), source_frames, handoffs.moved_by(candidate))
            joined, reason_against = handoffs.missing(faulty, clean, crashes, handoffs.marked_waits(detail, trace.token),
                                                      is_edit, was_edit)
            cause += f"; {reason_against}"
    if joined:
        # A lead for a person, never a verdict. Only derived_replay can promote it, when asked to.
        report["handoff"] = joined
        return outcome, f"trace: {handoffs.DIAGNOSES[joined['rule']]} ({joined['rule']}, not credited). {reason}"
    return outcome, f"Handoff trace: {cause}. {reason}"


def trace_clean(argv, directory, path, selector, environment):
    """Trace the compiled clean copy. Raise ValueError unless the test passes under the agent too."""
    from . import handoffs

    trace = handoffs.instrument(argv, environment)
    outcome, detail = run_once(trace.argv, directory, path, selector, environment, compiled=True, baseline=True)
    if outcome != "pass":
        raise ValueError(f"the test ended with {outcome}: {detail[:300]}")
    return handoffs.Events(trace.lines(), source_frames)


def run_once(argv, directory, path, selector, environment, *, compiled=False, baseline=False, report=None,
             compile_task=None, controls=(), candidate=None, captured=None):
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
                    if candidate and "timed out" in error:
                        return "error", "timeout, no frame on the changed line. " + error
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
                if candidate is None or failures or len(errors) != 1 or errors[0].get("type") in ASSERTIONS:
                    return "error", "Gradle named test was skipped or errored."
                failures = errors
            if result.returncode == 0 and not failures:
                return "pass", ""
            if result.returncode != 1 or len(failures) != 1:
                return "error", f"Gradle exit {result.returncode} disagrees with the named test result."
            failure = failures[0]
            detail = "".join(failure.itertext()).strip()
            kind = failure.get("type", "")
            if kind not in ASSERTIONS:
                if candidate and kind and "Assertion" not in kind:
                    outcome, reason = crash_result(directory, path, selector, candidate, kind, detail)
                    if outcome == "error" and report is not None:
                        report["unattributed_crash"] = kind, detail
                    return outcome, reason
                return "error", f"Gradle named test failed without an assertion: {failure.get('type')}. {detail}"
            frames = [frame for frame in source_frames(detail) if not frame[0].startswith(FRAMEWORKS)]
            if not frames:
                return "error", "Gradle assertion has no attributable source frame."
            if (not selected_frame(frames[0], path, selector)
                    or frames[0][3] not in assertion_sites(directory, path, selector)):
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
