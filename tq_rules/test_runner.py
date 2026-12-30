"""Expand a single-test command and classify evidence from the runner's output."""

from dataclasses import asdict, dataclass
from pathlib import Path
import re
import shlex
import shutil
import sys

from . import catches, repo
from .ast_grep_languages import C_LANGUAGES, ECMASCRIPT_LANGUAGES, JVM_LANGUAGES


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
            if test.title_parts:
                return " ".join(title for title, _ in test.title_parts)
            return test.qualified.replace("::", " ")
        return test.identifier

    def run(self, directory, path, selector, *, compiled=False, baseline=False, report=None):
        classifier = self.classifier(path)
        command = [part.replace("{test}", selector) for part in self.template]
        environment = repo.git_environment()
        environment["GIT_CEILING_DIRECTORIES"] = str(directory.parent)
        environment["NO_COLOR"] = "1"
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
                                                compiled=compiled, baseline=baseline, report=report)
            return Run(classifier, outcome, detail)
        result, error = catches.invoke(command, directory, environment)
        if result is None:
            return Run(classifier, "error", error)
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


def vitest_pattern(test):
    """Match the entire title in both Vitest 3 (space) and 5 ( > )."""
    parts = []
    for title, each in test.title_parts:
        if not each:
            parts.append(re.escape(title))
            continue
        chunks = re.split(r"(%[%sdifjoO#$]|\$\w+(?:\.\w+)*)", title)
        for index, chunk in enumerate(chunks):
            if index % 2 == 0:
                chunks[index] = re.escape(chunk)
            elif chunk == "%%":
                chunks[index] = "%"
            elif chunk in {"%i", "%#", "%$"}:
                chunks[index] = r"-?\d+"
            else:
                chunks[index] = ".*?"
        parts.append("".join(chunks))
    return "^" + r"(?: > | )".join(parts) + "$"


def copy_node_modules(repository, directory):
    """Keep the project's binary links local and give each run its own writable caches."""
    packages = repository / "node_modules"
    if not packages.is_dir():
        return

    copied = directory / "node_modules"
    shutil.copytree(packages, copied, symlinks=True, ignore=shutil.ignore_patterns(".vite", ".vite-temp", ".cache"))
    for link in copied.rglob("*"):
        if link.is_symlink() and not link.resolve().is_relative_to(directory):
            raise ValueError(f"Package link leaves the replay copy: {link.relative_to(directory)}")


def run_ecmascript(directory, *, repository, command, path, test):
    try:
        if command is None:
            # Vitest treats file filters as substrings. Anchor the path at this copy's root.
            runner = Runner(shlex.join(["node_modules/.bin/vitest", "run", str(directory / path), "-t", "{test}"]))
            selector = vitest_pattern(test)
        else:
            runner = Runner(command)
            selector = runner.selector(path, test)
        copy_node_modules(repository, directory)
    except (ValueError, OSError) as error:
        return Run("javascript", "error", str(error))
    return runner.run(directory, path, selector)
