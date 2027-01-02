"""Expand a single-test command and classify evidence from the runner's output."""

from dataclasses import asdict, dataclass
from pathlib import Path
import re
import shlex
import shutil
import sys

from . import catches, repo
from .ast_grep_languages import C_LANGUAGES, ECMASCRIPT_LANGUAGES, JVM_LANGUAGES
from .ecmascript_titles import full_title, vitest_pattern


DEFAULT = shlex.join([sys.executable, "-m", "unittest", "{test}"])
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ASSERTION = r"(?:[\w.]*Assertion(?:Error|FailedError)|ComparisonFailure|ERR_ASSERTION)"
RUNNERS = {
    "unittest": (
        r"^ERROR:|^FAILED \([^\n]*\berrors=|^Ran 0 tests?\b",
        r"^FAIL:\s|^FAILED \(failures=[1-9]\d*\)",
        r"^OK[ \t]*$",
    ),
    "pytest": (
        r"^_+.*(?:ERROR collecting|ERROR at (?:setup|teardown))|\b[1-9]\d* errors?\b|^ERROR ",
        rf"^E\s+{ASSERTION}\b|^FAILED .+ - {ASSERTION}\b",
        r"\b[1-9]\d* passed\b",
    ),
    "rust-libtest": (
        r"^error(?:\[E\d+\])?: (?!test failed)|^error: could not compile",
        r"^assertion (?:failed:|.+ failed(?::|$))",
        r"^test result: ok\. [1-9]\d* passed\b",
    ),
    "javascript": (
        r"^(?:Test suite failed to run|Error: Cannot find (?:module|package))"
        r"|\b(?:ERR_MODULE_NOT_FOUND|MODULE_NOT_FOUND|error TS\d{4})\b|^\s*SyntaxError:",
        rf"\b{ASSERTION}\b|^\s*expect\(.+\)\..+",
        r"^(?:#|ℹ) pass [1-9]\d*\b|^\s*Tests:\s+[1-9]\d* passed|^\s*Tests\s+[1-9]\d* passed"
        r"|^\s*Tests:\s+.*\b[1-9]\d* passed\b",
    ),
    "dart-test": (
        r"Failed to load|(?:Compilation|Compiler) failed|^.*:\d+:\d+: Error:",
        r"^\s*Expected:.*\n\s*Actual:",
        r"\+[1-9]\d*:\s+All tests passed!",
    ),
    "junit": (
        r"(?i:compilation (?:error|failure)|initializationError|No tests found|"
        r"ClassNotFoundException|NoClassDefFoundError)|Tests run:.*\bErrors: [1-9]",
        rf"\b{ASSERTION}\b",
        r"Tests run: [1-9]\d*, Failures: 0, Errors: 0|\[\s*[1-9]\d* tests successful\s*\]"
        r"|^OK \([1-9]\d* tests?\)$|\b[1-9]\d* tests? completed\b",
    ),
}


@dataclass(frozen=True)
class Run:
    classifier: str
    outcome: str
    detail: str

    def row(self, test):
        return dict(test=test, **asdict(self))


class Runner:
    def __init__(self, command):
        self.template = shlex.split(command)
        if not any("{test}" in part for part in self.template):
            raise ValueError("--cmd requires a {test} placeholder to run one named test")
        self.is_pytest = any(Path(part).name in {"pytest", "py.test"} for part in self.template)

    def classifier(self, path):
        suffix = path.suffix
        if suffix in C_LANGUAGES:
            raise ValueError("C fault replay is supported by tq catches, not the single-test slice runner")
        if suffix in ECMASCRIPT_LANGUAGES:
            return "javascript"
        if suffix in JVM_LANGUAGES:
            return "junit"
        return {".py": "pytest" if self.is_pytest else "unittest",
                ".rs": "rust-libtest", ".dart": "dart-test"}[suffix]

    def selector(self, path, test):
        if path.suffix == ".py" and self.is_pytest:
            return f"{path}::{test.qualified}"
        if path.suffix in ECMASCRIPT_LANGUAGES:
            title = full_title(test.title_parts) if test.title_parts else None
            return test.qualified.replace("::", " ") if title is None else title
        return test.identifier

    def run(self, directory, path, selector, *, compiled=False, baseline=False, report=None,
            compile_task=None, candidate=None, clean_trace=None):
        classifier = self.classifier(path)
        if path.suffix in ECMASCRIPT_LANGUAGES:
            # Substitute each placeholder once, even when a title contains the text "{file}".
            command = [selector.join(piece.replace("{file}", str(path)) for piece in part.split("{test}"))
                       for part in self.template]
        else:
            command = [part.replace("{test}", selector) for part in self.template]
        environment = runner_environment(directory)
        explicit_cargo = command[:2] == ["env", "TQ_RUST_CARGO_JSON=1"]
        if classifier == "rust-libtest" and (explicit_cargo or environment.get("TQ_RUST_CARGO_JSON") == "1"):
            from . import rust_cargo_adapter

            cargo_command = command[2:] if explicit_cargo else command
            outcome, detail = rust_cargo_adapter.run(
                self, cargo_command, directory, path, selector, environment)
            return Run(classifier, outcome, detail)
        if classifier == "junit" and any(Path(part).name in {"gradle", "gradlew", "gradlew.bat"} for part in command):
            from . import gradle_adapter

            outcome, detail = gradle_adapter.run(command, directory, path, selector, environment,
                                                compiled=compiled, baseline=baseline, report=report,
                                                compile_task=compile_task, candidate=candidate,
                                                clean_trace=clean_trace)
            return Run(classifier, outcome, detail)
        result, error = catches.invoke(command, directory, environment)
        if result is None:
            return Run(classifier, "error", error)
        return classify_output(classifier, result)


def classify_output(classifier, result):
    output = ANSI.sub("", result.stdout + "\n" + result.stderr).replace("\r", "\n")
    detail = output.strip()
    invalid, assertion, passed = RUNNERS[classifier]
    if (result.returncode == 0 and not re.search(invalid, output, re.MULTILINE)
            and re.search(passed, output, re.MULTILINE)):
        return Run(classifier, "pass", "")
    if (result.returncode in {1, 101} and not re.search(invalid, output, re.MULTILINE)
            and re.search(assertion, output, re.MULTILINE)):
        return Run(classifier, "assertion", detail)
    return Run(classifier, "error", f"Exit {result.returncode}. {detail}".strip())


def runner_environment(directory):
    environment = repo.git_environment()
    environment["GIT_CEILING_DIRECTORIES"] = str(directory.parent)
    environment["NO_COLOR"] = "1"
    return environment


def copy_node_modules(repository, directory):
    """Keep the project's binary links local and give each run its own writable caches."""
    packages = repository / "node_modules"
    if not packages.is_dir():
        return

    copied = directory / "node_modules"
    shutil.copytree(packages, copied, symlinks=True, ignore=shutil.ignore_patterns(".vite", ".vite-temp", ".cache"))
    root = directory.resolve()
    for link in copied.rglob("*"):
        if link.is_symlink() and not link.resolve().is_relative_to(root):
            raise ValueError(f"Package link leaves the replay copy: {link.relative_to(directory)}")


def run_ecmascript(directory, *, runner, path, test, repository=None):
    from .ast_grep_ts_registrations import refusal

    try:
        # Fault copies contain the tracked snapshot only. Slice worktrees have an index and may have build output.
        paths = (repo.tracked(directory) if repository is None else
                 (file.relative_to(directory) for file in directory.rglob("*") if file.is_symlink() or file.is_file()))
        scoped = runner is not None and any("{file}" in part for part in runner.template)
        if reason := refusal(directory, path, test, paths, scoped=scoped, default=runner is None):
            # Only fault replay needs to distinguish refusal from a failed baseline. Slices log errors.
            return Run("javascript", "error" if repository is None else "refused", reason)
        if repository is not None:
            copy_node_modules(repository, directory)
        selector = vitest_pattern(test.title_parts)
        if runner is None:
            from . import vitest_adapter

            outcome, detail = vitest_adapter.run(directory, path, selector, test.registration_span,
                                                  runner_environment(directory))
            return Run("javascript", outcome, detail)
    except (ValueError, OSError, RecursionError) as error:
        return Run("javascript", "error", str(error))
    return runner.run(directory, path, selector)
