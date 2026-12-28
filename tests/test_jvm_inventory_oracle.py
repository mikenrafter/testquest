"""Reference oracle for how tq inventories Kotlin and Java tests.

Every expectation here comes from README.md, docs/rules.md and docs/ledger.md.
The oracle drives the public command line only (`tq lint`, `tq catches`,
`tq log record`) and compares what it prints with a small model, written in
this file, of what those documents say must be reported. It imports nothing
from tq_rules and shares no fixture with the other tests.

It generates seeded temporary git repositories and checks four properties.

1. Every test declaration that a commit with `Test-Phase: red` adds or rewrites
   is either reported (the findings the rules owe it, or its `catches:` note in
   `tq catches --json`), or the run reports a gating inconclusive for its
   file. `tq lint --since` never exits 0 with nothing said about it.
2. A file with no test declaration never gates: helpers, abstract bases,
   build scripts and production code.
3. Python, Dart and Rust histories keep the exit code and pre-existing findings
   of revision 67dba6e. The three new assertion-form advisories are checked by
   their own fixtures and excluded from this frozen-baseline comparison.
4. A Compose `assert*` call on a node interaction is a check. The same method
   name on another receiver is not.

A second round added six generated classes, each with its own test method.

5. Kotest registrations whose title is computed (a loop variable, a call
   result, a local `val`, a property), with and without `.config(...)`, and
   test annotations used under another name (typealias, renamed import, a
   composed annotation of a composed annotation): property 1 holds for them.
6. An empty test body, whatever its title says about not throwing, gets a
   verdict. tq never answers with a traceback or with output that is not JSON.
7. An unreadable file in a test source set gates, however its path is spelled
   and wherever the checkout sits. An unreadable file in a production source
   set is advisory, and `tq catches` names it only when it carries a note.
8. Helper code around an ordinary JUnit or kotlin.test test never makes the
   file inconclusive, and the test's own finding is still reported.
9. An assertion reached through a helper, a chain or a scope function is a
   check.
10. Reusing the name of a renamed Python, Dart or Rust test gives the same
    result as revision 67dba6e.

Environment:
  TQ_ORACLE_SEED    integer seed, default 20261226. Printed on every run.
  TQ_ORACLE_JOBS    tq processes run at once, default min(4, CPUs).
  TQ_ORACLE_BASE    a checkout of 67dba6e. Without it the oracle clones this
                    repository; without git history property 3 is skipped
                    with a printed reason.
  TQ_ORACLE_BASE_COMMAND
                    the command that runs the tq script of 67dba6e, in place
                    of this interpreter with -I. Revision 67dba6e pins another
                    parser and Dart grammar, so under this revision's
                    toolchain it cannot read Dart and those histories are
                    skipped with a printed reason. Point this at a wrapper
                    that sets the environment of 67dba6e's own dev shell and
                    then runs its Python.
  TQ_ORACLE_REPORT  also write the full report to this file.

A failure prints the seed, the smallest history that still fails (commits and
file contents), what the model expects and what tq printed.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass, field, replace
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[1]
TQ = CHECKOUT / "tq"
COMPARISON_REVISION = "67dba6e"
NEW_ADVISORIES = frozenset({"type-only-assert", "real-time", "skip-no-reason"})
SEED = int(os.environ.get("TQ_ORACLE_SEED", "20261226"))
JOBS = int(os.environ.get("TQ_ORACLE_JOBS", "0")) or min(4, os.cpu_count() or 2)
JVM_SUFFIXES = (".kt", ".kts", ".java")
NOTE_RULES = frozenset({"missing-why", "missing-catches"})

# Questions the documents leave open. The oracle generates no case that needs
# an answer to one of them.
AMBIGUITIES = (
    "docs/rules.md `no-assert` counts any helper whose name starts with assert, check or"
    " expect as a check, without saying whether that covers a method call on a receiver in"
    " Kotlin or Java. The Compose property needs `badge.assertIsDisplayed()` on a plain"
    " class not to count, so the two statements overlap. Only receivers built from a class"
    " declared in the same file are generated here.",
    "`include(factory())` where the factory was already in the base revision and only the"
    " include line is new: no test declaration is written in the change, yet new tests run."
    " Not generated.",
    "`class A : Base({ test(\"x\") { } })` where `Base` is declared nowhere in the repository"
    " and is not imported from a test framework: a test or production code? Not generated;"
    " every base class used here is declared in the repository.",
    "A file that only declares a composed annotation (`@Test annotation class Slow`) with no"
    " use of it: does it hold a test declaration? Not asserted either way.",
    "A production file tq cannot read: README now says it is advisory under `src/main` or"
    " another main source set when it has no test imports. Still open: an unreadable"
    " production file that imports a test framework, and one outside every `src/<set>`"
    " directory (`app/src`, `code/`). Neither is generated.",
    "README does not say which directories are test source sets. The oracle reads the"
    " innermost `src/<set>` below the repository root: `main` or a camel-case name ending in"
    " `Main` is production; `test`, a camel-case name starting with `test` or ending in `Test`"
    " is a test set. Not generated: sets that are neither (`src/testFixtures`,"
    " `src/benchmark`), a lower-case set whose name only ends in main (`src/domain` as the"
    " innermost set), and a module directory named like a set of the other kind"
    " (`src/main/.../src/test`, `src/test/.../src/main`).",
    "`title() { }` in a String, Free or Word spec: as Kotlin this passes the lambda to"
    " `title`, so it registers a test only when `title` does. tq cannot tell, and the brief"
    " says the shape is inventoried or gates. It is generated with a function that returns a"
    " String and with a helper that takes the body.",
    "An empty test whose title says it does not throw: `no-assert` (gating) or `no-crash`"
    " (advisory)? docs/rules.md describes both. The oracle accepts either and requires only"
    " that there is a verdict. With an ordinary title it requires `no-assert`.",
    "`tq catches` on an unreadable test file that has no `catches:` note: the documents say"
    " nothing (review r4 calls the silent drop a nit). Not asserted.",
    "An unreadable production file that carries a `catches:` note: README says a file"
    " `needed for a note` gives a named inconclusive row and that production files unrelated"
    " to a replay are omitted. The brief reads the note as needed, and so does the oracle.",
    "`tq lint --since` on an unreadable production file: README promises an advisory finding"
    " without saying whether the history run prints it. The oracle requires the advisory row"
    " when the file is linted by path and only the absence of a gate under `--since`.",
    "Helper calls named like a spec member (`probe.should { }`, `probe.it(\"x\") { }`,"
    " `whenever(x).then { }`) inside a test body that has no other check: a check or not?"
    " Such calls are generated inside a body only beside a real assertion.",
    "Assertions reached indirectly, where the documents leave the answer open and nothing is"
    " generated: a same-file method that calls a JUnit assertion but is not named"
    " assert*, check* or expect* (README lists indirect calls as a limit); a non-Compose"
    " receiver that comes back from a helper or sits behind `let` (`badge().assertIsDisplayed()`):"
    " is that receiver known?; an empty same-file method named assert* that is not a Compose"
    " assertion name (`Reply(200).assertOk()`), where the prefix rule says check and the"
    " Compose rule is silent.",
    "Java has no way to rename an annotation on import. The Java cases of the renamed"
    " annotation class are composed annotations: one composed of another, and one declared"
    " in Kotlin. A typealias for Kotest's AnnotationSpec `@Test` is not generated.",
    "README names JUnit 4, JUnit 5, kotlin.test and Kotest as what the scanner checks. TestNG is"
    " not in that list, and a plain TestNG method gates as not inventoried. The classes that"
    " forbid a gate (helper code, assertions through helpers) therefore hold no TestNG file;"
    " whether TestNG should be inventoried is not asserted.",
    "The brief names Python for the reused test name. Dart and Rust histories of the same"
    " shape are compared with 67dba6e as well; no expectation is modelled for them.",
    "Tracked JVM files under a real build output directory (`build/`, `app/build/generated/`)"
    " changed by a red commit. Only package directories named build, target, dist or"
    " coverage below a source root are generated.",
    "A legacy test whose file was unreadable at the base revision: the documents do not say"
    " whether it owes notes once the file becomes readable. Not asserted either way.",
    "Whether a noted, clean test with a dynamic title must appear in `tq catches --json`."
    " README says the command lists those notes and that dynamic names can stay"
    " inconclusive for replay; the oracle reads that as listed (possibly unreplayable).",
    "README lists only missing-why, missing-catches and launch-budget for Kotlin and Java"
    " under `--since`, while docs/rules.md says `tq lint` checks Kotlin and Java by default."
    " The rewrite histories expect `no-assert` on a test whose only check was removed.",
)


# --------------------------------------------------------------------------
# Processes and repositories
# --------------------------------------------------------------------------


def child_environment(home: Path) -> dict:
    env = dict(os.environ)
    for name in ("TQ_LEDGER", "TQ_GLOBAL_LEDGER", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / "config"),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="oracle",
        GIT_AUTHOR_EMAIL="oracle@localhost",
        GIT_COMMITTER_NAME="oracle",
        GIT_COMMITTER_EMAIL="oracle@localhost",
    )
    return env


def git(repo: Path, env: dict, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {done.stderr.strip()}")
    return done.stdout


LAUNCHERS: dict = {}  # tq script -> the command that runs it, when not this interpreter


def run_tq(script: Path, repo: Path, env: dict, *args: str) -> tuple[int, str, str]:
    done = subprocess.run(
        [*LAUNCHERS.get(str(script), (sys.executable, "-I")), str(script), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    return done.returncode, done.stdout, done.stderr


@dataclass
class Commit:
    subject: str
    trailer: str | None
    tree: dict  # path -> text, the whole tree after this commit


def materialise(root: Path, commits: list, env: dict) -> list:
    root.mkdir(parents=True)
    git(root, env, "-c", "init.defaultBranch=main", "init", "-q")
    previous: dict = {}
    revisions = []
    for index, commit in enumerate(commits):
        for path in previous.keys() - commit.tree.keys():
            (root / path).unlink()
        for path, text in commit.tree.items():
            if previous.get(path) != text:
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        stamp = f"@{1767225600 + index * 60} +0000"
        dated = dict(env, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        git(root, dated, "add", "-A")
        message = ["-m", commit.subject]
        if commit.trailer:
            message += ["-m", f"Test-Phase: {commit.trailer}"]
        git(root, dated, "commit", "-q", "--allow-empty", *message)
        revisions.append(git(root, env, "rev-parse", "HEAD").strip())
        previous = commit.tree
    return revisions


@dataclass
class Observation:
    code: int
    findings: list = field(default_factory=list)
    suppressed: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    readable: bool = True
    raw: str = ""
    stderr: str = ""

    def crashed(self) -> bool:
        return not self.readable or "Traceback (most recent call last)" in self.stderr

    def summary(self) -> str:
        if not self.readable:
            return f"exit {self.code}, output was not the documented JSON: {self.raw[:400]!r}"
        if self.crashed():
            return f"exit {self.code}, a traceback on stderr: {self.stderr.strip()[-400:]!r}"
        rows = [f"{row.get('path')}:{row.get('line')} {row.get('rule')}" for row in self.findings]
        skips = [
            f"{row.get('rule')} {row.get('path')}: {row.get('reason')}" for row in self.skipped
        ]
        return f"exit {self.code}, findings {rows or 'none'}, skipped {skips or 'none'}"


def relative(path, repo: Path) -> str:
    text = str(path)
    if text.startswith(str(repo) + os.sep):
        text = text[len(str(repo)) + 1 :]
    while text.startswith("./"):
        text = text[2:]
    return text


def observe_lint(script: Path, repo: Path, env: dict, *args: str) -> Observation:
    code, out, err = run_tq(script, repo, env, "lint", *args, "--json")
    try:
        data = json.loads(out)
    except ValueError:
        return Observation(code, readable=False, raw=(out + err).strip())
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        return Observation(code, readable=False, raw=out.strip())
    rows = []
    for name in ("findings", "suppressed", "skipped"):
        part = [dict(row) for row in data.get(name, []) if isinstance(row, dict)]
        for row in part:
            if "path" in row:
                row["path"] = relative(row["path"], repo)
        rows.append(part)
    return Observation(code, rows[0], rows[1], rows[2], stderr=err)


def observe_from(script: Path, cwd: Path, repo: Path, env: dict, *args: str) -> Observation:
    """`tq lint` run from any directory, with every reported path made relative to the repository."""
    done = subprocess.run(
        [sys.executable, "-I", str(script), "lint", *args, "--json"],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=600,
    )  # fmt: skip
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return Observation(done.returncode, readable=False, raw=(done.stdout + done.stderr).strip())
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        return Observation(done.returncode, readable=False, raw=done.stdout.strip())
    roots = {str(repo), os.path.realpath(repo)}
    rows = []
    for name in ("findings", "suppressed", "skipped"):
        part = [dict(row) for row in data.get(name, []) if isinstance(row, dict)]
        for row in part:
            if "path" not in row:
                continue
            text = str(row["path"])
            if not os.path.isabs(text):
                text = os.path.normpath(os.path.join(cwd, text))
            for root in roots:
                if text.startswith(root + os.sep):
                    text = text[len(root) + 1 :]
                    break
            row["path"] = text
        rows.append(part)
    return Observation(done.returncode, rows[0], rows[1], rows[2], stderr=done.stderr)


def tq_json(script: Path, repo: Path, env: dict, *args: str) -> tuple:
    """Exit code, parsed standard output (None when it is not JSON) and standard error."""
    code, out, err = run_tq(script, repo, env, *args)
    try:
        return code, json.loads(out), err
    except ValueError:
        return code, None, (out + err).strip()


# --------------------------------------------------------------------------
# Tagged source text: every line carries the declarations it belongs to
# --------------------------------------------------------------------------


def plain(*texts: str) -> list:
    return [(line, frozenset()) for text in texts for line in text.split("\n")]


def tagged(lines: list, *tags: str) -> list:
    extra = frozenset(tags)
    return [(text, marks | extra) for text, marks in lines]


def shift(lines: list, levels: int = 1) -> list:
    pad = "    " * levels
    return [((pad + text) if text else text, marks) for text, marks in lines]


def render(lines: list) -> str:
    return "\n".join(text for text, _ in lines) + "\n"


def regions(path: str, lines: list, key: str) -> list:
    found: dict = {}
    for number, (_, marks) in enumerate(lines, start=1):
        for mark in marks:
            if mark == key or mark.startswith(key + "."):
                low, high = found.get(mark, (number, number))
                found[mark] = (min(low, number), max(high, number))
    return [(path, low, high) for _, (low, high) in sorted(found.items())]


WORDS = (
    "ledger", "plan", "route", "quota", "badge", "batch", "queue", "digest",
    "window", "cursor", "tally", "parcel", "roster", "voucher",
)  # fmt: skip


class Names:
    """Identifiers that are unique inside one generated repository."""

    def __init__(self, key: str):
        self._rng = random.Random(key)
        self._count = 0
        self._base = self._rng.randrange(3, 30)

    def suffix(self) -> str:
        self._count += 1
        letters = "abcdefghjkmnpqrstuvwxyz"
        return f"{self._rng.choice(letters)}{self._rng.choice(letters)}{self._count}"

    def word(self) -> str:
        return self._rng.choice(WORDS)

    def camel(self, verb: str = "keeps") -> str:
        return f"{verb}{self.word().capitalize()}{self.suffix().capitalize()}"

    def pascal(self) -> str:
        return f"{self.word().capitalize()}{self.suffix().capitalize()}"

    def phrase(self) -> str:
        return f"keeps {self.word()} {self.suffix()}"

    def number(self) -> int:
        self._count += 1
        return self._base + 7 * self._count

    def pick(self, options):
        return self._rng.choice(options)


def expected_value(n: int) -> int:
    return 2 * n + 1


# --------------------------------------------------------------------------
# What a generated repository holds
# --------------------------------------------------------------------------


@dataclass
class Declaration:
    label: str
    spans: list  # (path, first line, last line): a finding here names this declaration
    gate_paths: set  # an inconclusive on one of these files covers it
    required: frozenset
    token: str | None = None


@dataclass
class Unit:
    files: dict  # path -> tagged lines
    primary: str
    keys: list  # (key, label, token)

    def texts(self) -> dict:
        return {path: render(lines) for path, lines in self.files.items()}

    def declarations(self, required: frozenset, noted: bool) -> list:
        result = []
        for key, label, token in self.keys:
            spans = []
            for path, lines in self.files.items():
                spans += regions(path, lines, key)
            result.append(
                Declaration(label, spans, set(self.files), required, token if noted else None)
            )
        return result


@dataclass
class Case:
    name: str
    description: str
    commits: list
    declarations: list = field(default_factory=list)
    quiet: list = field(default_factory=list)
    kind: str = "report"  # report | inventory | quiet | check | no-check | empty | path | noise
    spec: object = None
    commands: str = "tq lint --since <commit 0> --json"
    extra: dict = field(default_factory=dict)
    outcome: str = ""  # how the first declaration was settled: reported | gated | listed


@dataclass
class Failure:
    kind: str
    case: Case
    subject: str
    expected: str
    actual: str


LAYOUTS = (
    ("src/test/kotlin", "src/main/kotlin"),
    ("app/src/test/kotlin", "app/src/main/kotlin"),
    ("core/src/test/java", "core/src/main/java"),
    ("app/src/androidTest/kotlin", "app/src/main/kotlin"),
    ("shared/src/commonTest/kotlin", "shared/src/commonMain/kotlin"),
    ("service/src/integrationTest/kotlin", "service/src/main/kotlin"),
    ("app/test", "app/src"),
    ("test", "src"),
    ("tests/kotlin", "main/kotlin"),
    ("checks/unit", "code"),
)
PRODUCT_ROOT = dict(LAYOUTS)
STANDARD_LAYOUTS = tuple(tests for tests, _ in LAYOUTS[:6])
CUSTOM_LAYOUTS = tuple(tests for tests, _ in LAYOUTS[6:])
OUTPUT_NAMED_PACKAGES = (
    "com/acme/build", "com/acme/target", "com/acme/dist", "com/acme/coverage",
    "build/plan", "org/target/core", "com/acme/dist/web", "coverage",
)  # fmt: skip
OTHER_ODD_PACKAGES = ("com/acme/out", "com/acme/bin", "com/acme/generated")
DEFAULT_LAYOUT = "src/test/kotlin"
DEFAULT_PACKAGE = "ex"

UNREADABLE_HISTORIES = ("add unreadable, then fix", "move from unreadable, add", "fix in place, add")
HISTORIES = (
    "add",
    "add, then product edit",
    "add, then test edit",
    "add, then move",
    "add unreadable, then fix",
    "move from unreadable, add",
    "fix in place, add",
    "move and rewrite",
    "rewrite",
)


@dataclass(frozen=True)
class DeclSpec:
    family: str  # kotest | annotated
    # Kotest registrations
    style: str = ""
    construct: str = "ctor"
    wrappers: tuple = ()
    title: str = "literal"
    supply: str = "inline"
    container_inside: bool = False
    optional_container: bool = False
    capitalised: bool = False
    # Annotated methods
    framework: str = ""
    language: str = "kt"
    reference: str = "import"
    shape: str = "plain"
    extra_first: bool = True
    # Shared
    imports: str = "named"
    companion: str = "none"  # none | sibling | other-class
    companion_first: bool = False
    layout: str = DEFAULT_LAYOUT
    package: str = DEFAULT_PACKAGE
    history: str = "add"
    noted: bool = False
    note_place: str = "body"  # body | above | kdoc
    unreadable: str = "soft-keyword"  # soft-keyword | broken
    salt: int = 0
    # Computed Kotest titles (String, Free and Word specs)
    config: str = ""  # "" | invocations | enabled | timeout
    computed_container: bool = False

    def describe(self) -> str:
        if self.family == "kotest":
            form = [f"Kotest {self.style}", f"body: {self.construct}"]
            if self.wrappers:
                form.append("inside " + " inside ".join(self.wrappers))
            form += [f"title: {self.title}", f"callback: {self.supply}"]
            if self.config:
                form.append(f".config({CONFIGS[self.config]})")
            if self.computed_container:
                form.append("the computed value names the container")
        else:
            form = [
                f"{self.framework} ({self.language})",
                f"annotation: {self.reference}",
                f"shape: {self.shape}",
            ]
        if self.companion == "none":
            form.append("alone")
        elif self.companion == "unnoted sibling":
            form.append("beside a test without notes (sibling)")
        else:
            form.append(f"beside a noted test ({self.companion})")
        form.append(f"{self.layout}/{self.package}")
        form.append(f"history: {self.history}")
        if self.history in UNREADABLE_HISTORIES:
            form.append(f"unreadable: {self.unreadable}")
        if self.noted:
            form.append(f"noted ({self.note_place})")
        options = [
            text
            for chosen, text in (
                (self.imports == "wildcard", "wildcard Kotest import"),
                (self.container_inside, "container inside the wrapper"),
                (self.optional_container, "optional container"),
                (self.capitalised, "Given/When/Then"),
                (self.companion_first, "noted test first"),
                (not self.extra_first, "other annotation last"),
            )
            if chosen
        ]
        if options:
            form.append("options: " + ", ".join(options))
        return "; ".join(form)

    def canonical(self) -> "DeclSpec":
        """The same case with every field that cannot matter reset, so equal cases compare equal."""
        changes: dict = {}
        if self.history not in UNREADABLE_HISTORIES:
            changes["unreadable"] = "soft-keyword"
        if not self.noted:
            changes["note_place"] = "body"
        if self.companion not in ("sibling", "unnoted sibling"):
            changes["companion_first"] = False
        if self.family != "kotest" or self.title not in COMPUTED_TITLES:
            changes.update(config="", computed_container=False)
        if self.family == "kotest":
            style = KOTEST[self.style]
            changes.update(framework="", language="kt", reference="import", shape="plain", extra_first=True)
            if self.style != "BehaviorSpec":
                changes["capitalised"] = False
            if not style["optional"]:
                changes["optional_container"] = False
            wrapped = bool(self.wrappers) and self.wrappers != ("withData",)
            wrapped = wrapped or self.title in LOOPED_TITLES or self.title in LOCAL_TITLES
            contained = style["containers"] or (self.optional_container and style["optional"])
            if not (wrapped and contained) or self.computed_container:
                changes["container_inside"] = False
        else:
            changes.update(
                style="", construct="ctor", wrappers=(), title="literal", supply="inline", imports="named",
                container_inside=False, optional_container=False, capitalised=False,
            )  # fmt: skip
            if self.shape != "stacked annotations":
                changes["extra_first"] = True
        return replace(self, **changes)


@dataclass(frozen=True)
class Variant:
    revision: int = 0
    call_only: bool = False
    with_declaration: bool = True
    unreadable: bool = False
    legacy: bool = False
    moved: bool = False


# --------------------------------------------------------------------------
# Kotest registrations
# --------------------------------------------------------------------------

KOTEST = {
    "FunSpec": {"factory": "funSpec", "leaf": "test", "containers": (), "optional": "context"},
    "StringSpec": {"factory": "stringSpec", "leaf": None, "containers": (), "optional": None},
    "ShouldSpec": {"factory": "shouldSpec", "leaf": "should", "containers": (), "optional": "context"},
    "DescribeSpec": {"factory": "describeSpec", "leaf": "it", "containers": ("describe",), "optional": None},
    "BehaviorSpec": {"factory": "behaviorSpec", "leaf": "then", "containers": ("given", "`when`"), "optional": None},
    "FreeSpec": {"factory": "freeSpec", "leaf": None, "containers": ("infix:-",), "optional": None},
    "WordSpec": {"factory": "wordSpec", "leaf": None, "containers": ("infix:should",), "optional": None},
    "FeatureSpec": {"factory": "featureSpec", "leaf": "scenario", "containers": ("feature",), "optional": None},
    "ExpectSpec": {"factory": "expectSpec", "leaf": "expect", "containers": (), "optional": "context"},
    # A style class imported from io.kotest that this oracle does not name in advance.
    "CustomSpec": {"factory": None, "leaf": "customCase", "containers": (), "optional": None},
}  # fmt: skip
CORE_STYLES = ("FunSpec", "StringSpec", "BehaviorSpec", "DescribeSpec", "ShouldSpec", "CustomSpec")
CONSTRUCTS = (
    "ctor", "init", "body value", "extension function", "extension function, other file",
    "extension function, no caller", "object expression", "factory value, included",
    "factory function, included", "factory function, other file", "factory value, no include",
    "repository base class", "repository base class, other file",
)  # fmt: skip
WRAPPERS = (
    "forEach", "repeat", "map", "onEach", "for loop", "run", "with", "if",
    "local function", "withData",
)  # fmt: skip
BINDING_WRAPPERS = {"forEach", "repeat", "map", "onEach", "for loop", "local function"}
TITLES = ("literal", "template", "constant", "concatenation")
SUPPLIES = ("inline", "parenthesised lambda", "function reference", "named argument")
# Titles that are computed: the callee of the trailing lambda is a value, not a string literal.
COMPUTED_TITLES = (
    "loop variable", "implicit it", "for variable", "element property",
    "call result", "call result, parenthesised", "call result, explicit invoke",
    "call result, helper takes the body",
    "local val", "local val from a call", "property", "object property",
)  # fmt: skip
LOOPED_TITLES = frozenset({"loop variable", "implicit it", "for variable", "element property"})
LOCAL_TITLES = frozenset({"local val", "local val from a call"})
IDENTIFIER_TITLES = frozenset({"loop variable", "for variable", "local val", "local val from a call", "property"})
CONFIGS = {
    "invocations": "invocations = 2",
    "enabled": "enabled = true",
    "timeout": "timeout = 500.milliseconds",
}
COMPUTED_STYLES = ("StringSpec", "FreeSpec", "WordSpec")


def kotest_style(spec: DeclSpec, names: Names) -> dict:
    style = dict(KOTEST[spec.style])
    style["class"] = spec.style
    if spec.style == "CustomSpec":
        style["class"], style["leaf"] = names.pick(
            (("CaseSpec", "customCase"), ("ScenarioSpec", "scenarioCase"), ("ProbeSpec", "probe"))
        )
    if spec.style == "BehaviorSpec" and spec.capitalised:
        style["leaf"], style["containers"] = "Then", ("Given", "When")
    return style


def kotest_container(lines: list, containers: tuple, names: Names) -> list:
    for name in reversed(containers):
        phrase = f"{names.word()} {names.suffix()}"
        if name == "infix:-":
            head = f'"{phrase}" - {{'
        elif name == "infix:should":
            head = f'"{phrase}" should {{'
        else:
            head = f'{name}("{phrase}") {{'
        lines = plain(head) + shift(lines) + plain("}")
    return lines


def kotest_leaf(style: dict, title: str, simple_title: bool, supply: str, inner: list, above: list, target: str) -> list:
    leaf = style["leaf"]
    if leaf is None:
        subject = title if simple_title else f"({title})"
        if supply == "inline":
            return above + plain(f"{subject} {{") + shift(inner) + plain("}")
        if supply == "parenthesised lambda":
            return above + plain(f"{subject}({{") + shift(inner) + plain("})")
        if supply == "function reference":
            return above + plain(f"{subject}(::{target})")
        return above + plain(f"{subject}.invoke(test = {target})")
    if supply == "inline":
        return above + plain(f"{leaf}({title}) {{") + shift(inner) + plain("}")
    if supply == "parenthesised lambda":
        return above + plain(f"{leaf}({title}, {{") + shift(inner) + plain("})")
    if supply == "function reference":
        return above + plain(f"{leaf}({title}, ::{target})")
    return above + plain(f"{leaf}({title}, test = {target})")


def kotest_wrap(kind: str, inner: list, variable: str, a: int, b: int, helper: str) -> list:
    heads = {
        "forEach": f"listOf({a}, {b}).forEach {{ {variable} ->",
        "repeat": f"repeat(2) {{ {variable} ->",
        "map": f"listOf({a}, {b}).map {{ {variable} ->",
        "onEach": f"listOf({a}, {b}).onEach {{ {variable} ->",
        "for loop": f"for ({variable} in listOf({a}, {b})) {{",
        "run": "run {",
        "with": "with(Subject) {",
        "if": "if (Subject.enabled) {",
        "local function": f"fun {helper}({variable}: Int) {{",
    }
    lines = plain(heads[kind]) + shift(inner) + plain("}")
    if kind == "local function":
        lines += plain(f"{helper}({a})", f"{helper}({b})")
    return lines


def kotest_body(n: int, variant: Variant) -> list:
    if variant.call_only:
        return plain(f"Subject.value({n})")
    if variant.revision >= 2:
        return plain(
            f"val observed = Subject.value({n + 10})",
            f"observed shouldBe {expected_value(n + 10)}",
        )
    n += variant.revision
    return plain(f"Subject.value({n}) shouldBe {expected_value(n)}")


def junit4_class(name: str, methods: list, notes: dict | None = None) -> list:
    lines = plain(f"class {name} {{")
    for index, (method, n) in enumerate(methods):
        if index:
            lines += plain("")
        if notes:
            lines += shift(plain(notes["why"], notes["catches"]))
        lines += shift(
            plain(
                "@Test",
                f"fun {method}() {{",
                f"    assertEquals({expected_value(n)}, Subject.value({n}))",
                "}",
            )
        )
    return lines + plain("}")


def funspec_class(name: str, tests: list, notes: dict | None = None) -> list:
    lines = plain(f"class {name} : FunSpec({{")
    for title, n in tests:
        inner = plain(f"Subject.value({n}) shouldBe {expected_value(n)}")
        if notes:
            inner = plain(notes["why"], notes["catches"]) + inner
        lines += shift(plain(f'test("{title}") {{') + shift(inner) + plain("}"))
    return lines + plain("})")


def unreadable_kotlin(kind: str, name: str) -> list:
    if kind == "broken":
        return plain(f"private fun {name}( {{", "}")
    return plain(f"private fun {name}() {{", "    val e = failure<Exception> { open() }", "}")


def kotlin_file(package: str, imports: set, sections: list) -> list:
    lines = plain(f"package {package.replace('/', '.')}", "")
    if imports:
        lines += plain(*sorted(imports)) + plain("")
    for index, section in enumerate(section for section in sections if section):
        if index:
            lines += plain("")
        lines += section
    return lines


def note_lines(names: Names) -> dict:
    token = f"{names.word()} drift {names.suffix()}"
    return {
        "why": f"// why: the {names.word()} must stay consistent for callers",
        "catches": f"// catches: {token}",
        "token": token,
    }


def computed_title(spec: DeclSpec, phrase: str) -> dict:
    """Where a computed title comes from: declarations, the statements before the call and the callee."""
    names = Names(f"{SEED}:{spec.salt}:computed")
    tag = names.suffix().capitalize()
    variable = names.pick(("label", "entry", "heading", "caseName"))
    out = {"subject": variable, "simple": True, "imports": set(), "top": [], "prelude": [], "loop": "", "files": {}}
    items = f'"{phrase} a", "{phrase} b"'
    kind = spec.title
    if kind == "loop variable":
        loop = names.pick(("forEach", "map", "onEach", "forEachIndexed"))
        binding = f"index, {variable}" if loop == "forEachIndexed" else variable
        out["loop"] = f"listOf({items}).{loop} {{ {binding} ->"
    elif kind == "implicit it":
        out["subject"] = "it"
        out["loop"] = f"listOf({items}).forEach {{"
    elif kind == "for variable":
        out["loop"] = f"for ({variable} in listOf({items})) {{"
    elif kind == "element property":
        row = "Row" + tag
        out["top"].append(plain(f"private data class {row}(val name: String)"))
        out["subject"] = f"{variable}.name"
        out["loop"] = f'listOf({row}("{phrase} a"), {row}("{phrase} b")).forEach {{ {variable} ->'
    elif kind.startswith("call result"):
        function = "title" + tag
        if kind == "call result, helper takes the body":
            out["imports"].add("import io.kotest.core.test.TestScope")
            helper = plain(
                f"private fun {spec.style}.{function}(test: suspend TestScope.() -> Unit) {{",
                f'    "{phrase}"(test)',
                "}",
            )
            out["top"].append(tagged(helper, "d0.target"))
        elif names.pick(("same file", "same file", "other file")) == "other file":
            path = f"{spec.layout}/{spec.package}/Titles{tag}.kt"
            out["files"][path] = kotlin_file(spec.package, set(), [plain(f'fun {function}(): String = "{phrase}"')])
        else:
            out["top"].append(plain(f'private fun {function}(): String = "{phrase}"'))
        out["subject"] = f"{function}()"
        if kind == "call result, parenthesised":
            out["simple"] = False
        if kind == "call result, explicit invoke":
            out["subject"] = f"{function}().invoke"
    elif kind == "local val":
        out["prelude"] = plain(f'val {variable} = "{phrase}"')
    elif kind == "local val from a call":
        function = "make" + tag
        out["top"].append(plain(f'private fun {function}(): String = "{phrase}"'))
        out["prelude"] = plain(f"val {variable} = {function}()")
    elif kind == "property":
        out["subject"] = variable + tag
        out["top"].append(plain(f'private val {variable}{tag} = "{phrase}"'))
    elif kind == "object property":
        holder = "Titles" + tag
        out["top"].append(plain(f"private object {holder} {{", f'    val first = "{phrase}"', "}"))
        out["subject"] = f"{holder}.first"
    else:
        raise ValueError(kind)
    return out


def render_kotest(spec: DeclSpec, variant: Variant) -> Unit:
    names = Names(f"{SEED}:{spec.salt}")
    style = kotest_style(spec, names)
    spec_class = style["class"]
    class_name = names.pascal()
    stem = class_name + names.pick(("Test", "Spec", "Tests"))
    title_phrase = names.phrase()
    constant = "TITLE_" + names.suffix().upper()
    helper, shared, body_value = names.camel("register"), names.camel("shared"), names.camel("body")
    target, base_class = names.camel("check"), names.pascal() + "Base"
    legacy_class, companion_class, probe = names.pascal(), names.pascal(), names.camel("probe")
    n, companion_n, legacy_a, legacy_b = (names.number() for _ in range(4))
    loop_a, loop_b = names.number(), names.number()
    notes, companion_notes = note_lines(names), note_lines(names)
    companion_title, companion_method = names.phrase(), names.camel()
    legacy_methods = [(names.camel(), legacy_a), (names.camel(), legacy_b)]
    shared_stem = names.pascal() + "Cases"
    container_names = Names(f"{SEED}:{spec.salt}:containers")

    package = spec.package
    directory = f"{spec.layout}/{package}" + ("/moved" if variant.moved else "")
    apart = spec.construct in (
        "extension function, other file", "extension function, no caller",
        "factory function, other file", "factory value, no include",
    )  # fmt: skip
    primary_stem = (shared_stem if apart else stem) + ("Moved" if variant.moved else "")
    imports = {"import io.kotest.matchers.shouldBe"}
    style_import = (
        "import io.kotest.core.spec.style.*"
        if spec.imports == "wildcard"
        else f"import io.kotest.core.spec.style.{spec_class}"
    )
    factory_import = (
        "import io.kotest.core.spec.style.*"
        if spec.imports == "wildcard"
        else f"import io.kotest.core.spec.style.{style['factory']}"
    )
    preamble: list = []
    trailer: list = []
    other_files: dict = {}

    if not variant.with_declaration:
        imports = {"import org.junit.Assert.assertEquals", "import org.junit.Test"}
        sections = [junit4_class(legacy_class + "Test", legacy_methods)]
        if variant.unreadable:
            sections.append(unreadable_kotlin(spec.unreadable, probe))
        path = f"{directory}/{primary_stem}.kt"
        return Unit({path: kotlin_file(package, imports, sections)}, path, [])

    # The registration under test.
    wrappers = list(spec.wrappers)
    data_driven = bool(wrappers) and wrappers[0] == "withData"
    if data_driven:
        wrappers = wrappers[1:]
    variables = ["v", "w", "u"]
    bound = [name for name in wrappers if name in BINDING_WRAPPERS]
    innermost = "v" if (data_driven or bound) else None
    noted = spec.noted
    place = spec.note_place
    if spec.supply in ("function reference", "named argument"):
        place = "above"
    above = plain(notes["why"], notes["catches"]) if noted and place == "above" else []
    inside = plain(notes["why"], notes["catches"]) if noted and place == "body" else []
    body = kotest_body(n, variant)
    computed = None

    if spec.title == "literal":
        title, simple = f'"{title_phrase}"', True
    elif spec.title == "template":
        title = f'"{title_phrase} ${innermost}"' if innermost else f'"{title_phrase} ${{Subject.TAG}}"'
        simple = True
    elif spec.title == "constant":
        title, simple = constant, True
        preamble.append(plain(f'private const val {constant} = "{title_phrase}"'))
    elif spec.title == "concatenation":
        title, simple = f'"{title_phrase} " + Subject.TAG', False
    else:
        computed = computed_title(spec, title_phrase)
        title, simple = computed["subject"], computed["simple"]
        imports |= computed["imports"]
        preamble += computed["top"]
    callee = title if simple else f"({title})"
    if computed and spec.computed_container:
        # The computed value names the container; the test inside it has a literal title.
        title, simple = f'"{title_phrase}"', True
    if spec.config:
        imports |= {"import kotlin.time.Duration.Companion.milliseconds"} if spec.config == "timeout" else set()
        title, simple = f"{title if simple else f'({title})'}.config({CONFIGS[spec.config]})", True

    if data_driven:
        imports.add("import io.kotest.datatest.withData")
        leaf = above + plain(f"withData({loop_a}, {loop_b}) {{ v ->") + shift(inside + body) + plain("}")
    else:
        leaf = kotest_leaf(style, title, simple, spec.supply, inside + body, above, target)
    if spec.supply == "function reference" and not data_driven:
        imports.add("import io.kotest.core.test.TestScope")
        trailer.append(
            tagged(
                plain(f"private suspend fun {target}(scope: TestScope) {{") + shift(body) + plain("}"),
                "d0.target",
            )
        )
    if spec.supply == "named argument" and not data_driven:
        imports.add("import io.kotest.core.test.TestScope")
        preamble.append(
            tagged(
                plain(f"private val {target}: suspend TestScope.() -> Unit = {{") + shift(body) + plain("}"),
                "d0.target",
            )
        )

    containers = style["containers"]
    if spec.optional_container and style["optional"]:
        containers = (style["optional"],) + tuple(containers)
    registration = leaf
    if computed and spec.computed_container:
        infix = containers[-1].split(":", 1)[1]
        registration = plain(f"{callee} {infix} {{") + shift(registration) + plain("}")
        containers = containers[:-1]
    if spec.container_inside:
        registration = kotest_container(registration, containers, container_names)
    if computed:
        registration = computed["prelude"] + registration
        if computed["loop"]:
            registration = plain(computed["loop"]) + shift(registration) + plain("}")
        other_files.update(computed["files"])
    used = 0
    for kind in wrappers:
        variable = variables[min(used, 2)] if kind in BINDING_WRAPPERS else ""
        if kind in BINDING_WRAPPERS:
            used += 1
        registration = kotest_wrap(kind, registration, variable or "v", loop_a, loop_b, helper)
    if not spec.container_inside:
        registration = kotest_container(registration, containers, container_names)
    registration = tagged(registration, "d0")

    sibling: list = []
    if spec.companion in ("sibling", "unnoted sibling"):
        inner = plain(
            companion_notes["why"],
            companion_notes["catches"],
            f"Subject.value({companion_n}) shouldBe {expected_value(companion_n)}",
        )
        if spec.companion == "unnoted sibling":
            inner = inner[2:]
        sibling = kotest_container(
            kotest_leaf(style, f'"{companion_title}"', True, "inline", inner, [], ""),
            style["containers"],
            container_names,
        )
    spec_body = (sibling + registration) if spec.companion_first else (registration + sibling)

    construct = spec.construct
    main_section: list
    primary_path = f"{directory}/{primary_stem}.kt"
    if construct == "ctor":
        imports.add(style_import)
        main_section = plain(f"class {class_name} : {spec_class}({{") + shift(spec_body) + plain("})")
    elif construct == "init":
        imports.add(style_import)
        main_section = (
            plain(f"class {class_name} : {spec_class}() {{", "    init {")
            + shift(spec_body, 2)
            + plain("    }", "}")
        )
    elif construct == "body value":
        imports.add(style_import)
        main_section = (
            plain(f"val {body_value}: {spec_class}.() -> Unit = {{")
            + shift(spec_body)
            + plain("}", "")
            + tagged(plain(f"class {class_name} : {spec_class}({body_value})"), "d0.use")
        )
    elif construct.startswith("extension function"):
        imports.add(style_import)
        definition = plain(f"fun {spec_class}.{helper}Cases() {{") + shift(spec_body) + plain("}")
        caller = (
            plain(f"class {class_name} : {spec_class}({{")
            + tagged(plain(f"    {helper}Cases()"), "d0.use")
            + plain("})")
        )
        if construct == "extension function":
            main_section = definition + plain("") + caller
        else:
            main_section = definition
            if construct == "extension function, other file":
                other_files[f"{spec.layout}/{package}/{stem}.kt"] = kotlin_file(
                    package, {style_import}, [caller]
                )
    elif construct == "object expression":
        imports.add(style_import)
        main_section = (
            plain(f"val {shared}Spec = object : {spec_class}({{") + shift(spec_body) + plain("}) {}")
        )
    elif construct.startswith("factory"):
        imports.add(factory_import)
        if construct.startswith("factory value"):
            definition = plain(f"val {shared} = {style['factory']} {{") + shift(spec_body) + plain("}")
            reference = shared
        else:
            definition = plain(f"fun {shared}() = {style['factory']} {{") + shift(spec_body) + plain("}")
            reference = f"{shared}()"
        includer = (
            plain(f"class {class_name} : {spec_class}({{")
            + tagged(plain(f"    include({reference})"), "d0.use")
            + plain("})")
        )
        if construct in ("factory value, included", "factory function, included"):
            imports.add(style_import)
            main_section = definition + plain("") + includer
        else:
            main_section = definition
            if construct == "factory function, other file":
                other_files[f"{spec.layout}/{package}/{stem}.kt"] = kotlin_file(
                    package, {style_import}, [includer]
                )
    else:
        base = plain(f"abstract class {base_class}(body: {spec_class}.() -> Unit) : {spec_class}(body)")
        user = plain(f"class {class_name} : {base_class}({{") + shift(spec_body) + plain("})")
        if construct == "repository base class":
            imports.add(style_import)
            main_section = base + plain("") + user
        else:
            main_section = user
            other_files[f"{spec.layout}/{package}/{base_class}.kt"] = kotlin_file(
                package, {style_import}, [base]
            )

    sections = list(preamble)
    if variant.legacy:
        imports |= {"import org.junit.Assert.assertEquals", "import org.junit.Test"}
        sections.append(junit4_class(legacy_class + "Test", legacy_methods))
    if variant.unreadable:
        sections.append(unreadable_kotlin(spec.unreadable, probe))
    sections.append(main_section)
    sections += trailer
    if spec.companion == "other-class":
        imports |= {"import org.junit.Assert.assertEquals", "import org.junit.Test"}
        sections.append(
            junit4_class(companion_class + "Test", [(companion_method, companion_n)], companion_notes)
        )
    files = {primary_path: kotlin_file(package, imports, sections)}
    files.update(other_files)
    label = "the withData registration" if data_driven else f"the registration titled {title}"
    if computed and spec.computed_container:
        label = f"the registration titled {title} inside the container named by {callee}"
    elif computed:
        label = f"the registration whose title is the value {title}"
    return Unit(files, primary_path, [("d0", label, notes["token"])])


# --------------------------------------------------------------------------
# Annotated methods (JUnit 4, JUnit 5, kotlin.test, TestNG, Compose)
# --------------------------------------------------------------------------

FRAMEWORKS = {
    "JUnit 4": {
        "package": "org.junit", "name": "Test", "check": "org.junit.Assert.assertEquals",
        "languages": ("kt", "java"), "references": ("import", "wildcard", "qualified", "alias"),
        "arguments": ("(timeout = 500)", "(timeout = 500)"), "public": True,
    },
    "JUnit 5": {
        "package": "org.junit.jupiter.api", "name": "Test",
        "check": "org.junit.jupiter.api.Assertions.assertEquals", "languages": ("kt", "java"),
        "references": ("import", "wildcard", "qualified", "alias", "composed", "composed, other file"),
    },
    "JUnit 5 parameterized": {
        "package": "org.junit.jupiter.params", "name": "ParameterizedTest",
        "check": "org.junit.jupiter.api.Assertions.assertEquals", "languages": ("kt", "java"),
        "references": ("import", "wildcard", "qualified", "alias", "composed"),
    },
    "JUnit 5 repeated": {
        "package": "org.junit.jupiter.api", "name": "RepeatedTest",
        "check": "org.junit.jupiter.api.Assertions.assertEquals", "languages": ("kt", "java"),
        "references": ("import", "wildcard", "qualified"), "fixed": "(3)",
    },
    "JUnit 5 factory": {
        "package": "org.junit.jupiter.api", "name": "TestFactory",
        "check": "org.junit.jupiter.api.Assertions.assertEquals", "languages": ("kt", "java"),
        "references": ("import", "wildcard", "qualified"),
    },
    "kotlin.test": {
        "package": "kotlin.test", "name": "Test", "check": "kotlin.test.assertEquals",
        "languages": ("kt",),
        "references": ("import", "wildcard", "qualified", "alias", "composed", "composed, other file"),
    },
    "TestNG": {
        "package": "org.testng.annotations", "name": "Test", "check": "org.testng.Assert.assertEquals",
        "languages": ("kt", "java"),
        "references": ("import", "wildcard", "qualified", "alias", "class level"),
        "arguments": ('(groups = ["fast"])', '(groups = {"fast"})'), "public": True, "actual_first": True,
    },
    "Kotest AnnotationSpec": {
        "package": "", "name": "Test", "check": "", "languages": ("kt",), "references": ("import",),
    },
    "Compose rule": {
        "package": "org.junit", "name": "Test", "check": "", "languages": ("kt",),
        "references": ("import", "wildcard", "qualified"),
    },
    "Compose scope": {
        "package": "org.junit", "name": "Test", "check": "", "languages": ("kt",),
        "references": ("import", "wildcard", "qualified"),
    },
}  # fmt: skip
SHAPES = (
    "plain", "backtick name", "annotation arguments", "annotation on the fun line",
    "stacked annotations", "expression body", "nested class", "abstract class",
)  # fmt: skip

# A test annotation used under another name. Kotlin can rename with a typealias or an import
# alias; Java can only compose, so its cases are composed annotations.
TYPEALIAS_FRAMEWORKS = (
    "JUnit 4", "JUnit 5", "JUnit 5 parameterized", "JUnit 5 repeated", "JUnit 5 factory",
    "kotlin.test", "TestNG", "Compose rule", "Compose scope",
)  # fmt: skip
COMPOSING_FRAMEWORKS = ("JUnit 5", "JUnit 5 parameterized")
RENAMED_REFERENCES = {
    "typealias": {"frameworks": TYPEALIAS_FRAMEWORKS, "languages": ("kt",)},
    "typealias of an import": {"frameworks": TYPEALIAS_FRAMEWORKS, "languages": ("kt",)},
    "typealias, other file": {"frameworks": TYPEALIAS_FRAMEWORKS, "languages": ("kt",)},
    "typealias chain": {"frameworks": TYPEALIAS_FRAMEWORKS, "languages": ("kt",)},
    "typealias of an alias import": {"frameworks": TYPEALIAS_FRAMEWORKS, "languages": ("kt",)},
    "typealias, class level": {"frameworks": ("TestNG",), "languages": ("kt",)},
    "composed, imported under another name": {
        "frameworks": COMPOSING_FRAMEWORKS + ("kotlin.test",), "languages": ("kt",),
    },
    "composed, typealiased": {"frameworks": COMPOSING_FRAMEWORKS + ("kotlin.test",), "languages": ("kt",)},
    "composed of composed": {"frameworks": COMPOSING_FRAMEWORKS, "languages": ("kt", "java")},
    "composed, Java definition": {"frameworks": COMPOSING_FRAMEWORKS, "languages": ("kt",)},
    "composed, Kotlin definition": {"frameworks": COMPOSING_FRAMEWORKS, "languages": ("java",)},
}  # fmt: skip
CLASS_LEVEL_REFERENCES = ("class level", "typealias, class level")
JAVA_ANNOTATION_IMPORTS = {
    "import java.lang.annotation.ElementType;",
    "import java.lang.annotation.Retention;",
    "import java.lang.annotation.RetentionPolicy;",
    "import java.lang.annotation.Target;",
}


def kotlin_composed(name: str, meta: str, composable: bool = False) -> list:
    targets = "AnnotationTarget.FUNCTION" + (", AnnotationTarget.ANNOTATION_CLASS" if composable else "")
    return plain(
        f"@Target({targets})", "@Retention(AnnotationRetention.RUNTIME)", f"@{meta}", f"annotation class {name}"
    )


def java_composed(name: str, meta: str, public: bool, composable: bool = False) -> list:
    targets = "{ElementType.METHOD, ElementType.ANNOTATION_TYPE}" if composable else "ElementType.METHOD"
    return plain(
        f"@Target({targets})", "@Retention(RetentionPolicy.RUNTIME)", f"@{meta}",
        f"{'public ' if public else ''}@interface {name} {{", "}",
    )  # fmt: skip


def renamed_annotation(spec: DeclSpec, framework: dict, composed: str, count: int) -> dict:
    """The declarations behind a renamed test annotation and the name a test method uses."""
    names = Names(f"{SEED}:{spec.salt}:renamed")
    package, name = framework["package"], framework["name"]
    dotted = spec.package.replace("/", ".")
    alias = names.pick(("Fast", "Quick", "Probe", "Nightly")) + names.suffix().capitalize()
    middle = names.pick(("Base", "Unit", "Jvm")) + names.suffix().capitalize()
    visibility = names.pick(("", "private ", "internal "))
    marks = [f"d{index}.definition" for index in range(count)]
    kotlin_layout = spec.layout.replace("/java", "/kotlin")
    java_layout = spec.layout.replace("/kotlin", "/java")
    out = {"annotation": f"@{alias}", "class_annotation": "", "imports": set(), "sections": [], "files": {}}

    def alias_line(new: str, old: str, prefix: str = visibility) -> list:
        return tagged(plain(f"{prefix}typealias {new} = {old}"), *marks)

    kind = spec.reference
    if kind == "typealias":
        out["sections"] = [alias_line(alias, f"{package}.{name}")]
    elif kind == "typealias, class level":
        out["sections"] = [alias_line(alias, f"{package}.{name}")]
        out["annotation"], out["class_annotation"] = "", f"@{alias}"
    elif kind == "typealias of an import":
        out["imports"] = {f"import {package}.{name}"}
        out["sections"] = [alias_line(alias, name)]
    elif kind == "typealias, other file":
        out["files"][f"{spec.layout}/{spec.package}/{alias}Alias.kt"] = kotlin_file(
            spec.package, set(), [alias_line(alias, f"{package}.{name}", "")]
        )
    elif kind == "typealias chain":
        out["sections"] = [alias_line(middle, f"{package}.{name}") + alias_line(alias, middle)]
    elif kind == "typealias of an alias import":
        out["imports"] = {f"import {package}.{name} as {middle}"}
        out["sections"] = [alias_line(alias, middle)]
    elif kind == "composed, imported under another name":
        out["files"][f"{spec.layout}/{spec.package}/{composed}.kt"] = kotlin_file(
            spec.package, {f"import {package}.{name}"}, [tagged(kotlin_composed(composed, name), *marks)]
        )
        out["imports"] = {f"import {dotted}.{composed} as {alias}"}
    elif kind == "composed, typealiased":
        out["imports"] = {f"import {package}.{name}"}
        out["sections"] = [tagged(kotlin_composed(composed, name), *marks), alias_line(alias, composed)]
    elif kind == "composed of composed" and spec.language == "kt":
        out["imports"] = {f"import {package}.{name}"}
        out["sections"] = [
            tagged(kotlin_composed(composed, name, composable=True), *marks),
            tagged(kotlin_composed(alias, composed), *marks),
        ]
    elif kind == "composed of composed":
        out["imports"] = JAVA_ANNOTATION_IMPORTS | {f"import {package}.{name};"}
        out["sections"] = [
            tagged(java_composed(composed, name, False, composable=True), *marks),
            tagged(java_composed(alias, composed, False), *marks),
        ]
    elif kind == "composed, Java definition":
        out["annotation"] = f"@{composed}"
        out["files"][f"{java_layout}/{spec.package}/{composed}.java"] = java_file(
            spec.package, JAVA_ANNOTATION_IMPORTS | {f"import {package}.{name};"},
            [tagged(java_composed(composed, name, True), *marks)],
        )  # fmt: skip
    elif kind == "composed, Kotlin definition":
        out["annotation"] = f"@{composed}"
        out["files"][f"{kotlin_layout}/{spec.package}/{composed}.kt"] = kotlin_file(
            spec.package, {f"import {package}.{name}"}, [tagged(kotlin_composed(composed, name), *marks)]
        )
    else:
        raise ValueError(kind)
    return out


def annotated_valid(spec: DeclSpec) -> bool:
    framework = FRAMEWORKS[spec.framework]
    if spec.language not in framework["languages"]:
        return False
    if spec.reference not in framework["references"]:
        renamed = RENAMED_REFERENCES.get(spec.reference)
        if not renamed or spec.framework not in renamed["frameworks"] or spec.language not in renamed["languages"]:
            return False
    if spec.companion == "unnoted sibling":
        return False
    if spec.reference == "alias" and spec.language != "kt":
        return False
    shape = spec.shape
    compose = spec.framework.startswith("Compose")
    if shape in ("backtick name", "expression body") and spec.language != "kt":
        return False
    if shape == "annotation arguments" and "arguments" not in framework:
        return False
    if shape == "expression body" and (compose or spec.framework == "JUnit 5 factory"):
        return False
    if shape in ("nested class", "abstract class") and (compose or spec.framework == "Kotest AnnotationSpec"):
        return False
    if spec.reference in CLASS_LEVEL_REFERENCES and shape not in ("plain", "backtick name"):
        return False
    if spec.reference.startswith("composed") and shape == "annotation arguments":
        return False
    if spec.companion == "sibling" and spec.reference.startswith("composed"):
        return False
    if spec.history == "rewrite" and spec.framework == "JUnit 5 factory":
        return False
    if spec.noted and spec.framework == "JUnit 5 factory" and spec.note_place == "body":
        return False
    if spec.noted and spec.reference in CLASS_LEVEL_REFERENCES and spec.note_place != "body":
        return False
    return True


def kotest_valid(spec: DeclSpec) -> bool:
    style = KOTEST[spec.style]
    if spec.construct.startswith("factory") and not style["factory"]:
        return False
    if "withData" in spec.wrappers:
        if spec.wrappers[0] != "withData" or spec.title != "literal" or spec.supply != "inline":
            return False
        if spec.wrappers.count("withData") > 1:
            return False
    if spec.history == "rewrite" and spec.supply in ("function reference", "named argument"):
        return False
    if spec.title not in COMPUTED_TITLES:
        return not (spec.config or spec.computed_container)
    if style["leaf"] is not None or "withData" in spec.wrappers:
        return False
    if spec.computed_container and not style["containers"]:
        return False
    plain_callee = spec.title in IDENTIFIER_TITLES and not spec.config and not spec.computed_container
    if spec.supply != "inline" and not plain_callee:
        return False
    if spec.title == "call result, explicit invoke" and (spec.config or spec.computed_container):
        return False
    if spec.title == "call result, helper takes the body":
        if spec.config or spec.computed_container or spec.style == "WordSpec":
            return False
        if spec.construct not in ("ctor", "init"):
            return False
    return True


def valid(spec) -> bool:
    if not isinstance(spec, DeclSpec):
        return spec.valid()
    if spec.noted and spec.history != "add":
        return False
    if spec.language == "java" and spec.unreadable != "broken" and spec.history in UNREADABLE_HISTORIES:
        return False
    if spec.family == "kotest":
        return kotest_valid(spec)
    return annotated_valid(spec)


def annotation_reference(spec: DeclSpec, framework: dict, alias: str, composed: str) -> tuple:
    """The annotation text on the method and the imports it needs."""
    package, name = framework["package"], framework["name"]
    terminator = ";" if spec.language == "java" else ""
    if spec.framework == "Kotest AnnotationSpec":
        return "@Test", set()
    if spec.reference == "import":
        return f"@{name}", {f"import {package}.{name}{terminator}"}
    if spec.reference == "wildcard":
        return f"@{name}", {f"import {package}.*{terminator}"}
    if spec.reference == "qualified":
        return f"@{package}.{name}", set()
    if spec.reference == "alias":
        return f"@{alias}", {f"import {package}.{name} as {alias}"}
    if spec.reference.startswith("composed"):
        return f"@{composed}", set()
    return "", {f"import {package}.{name}{terminator}"}


def kotlin_method(spec: DeclSpec, framework: dict, annotation: str, name: str, title: str, n: int,
                  variant: Variant, notes: dict | None, place: str, rule: str) -> tuple:
    """Lines of one Kotlin test method and the imports its body needs."""
    imports: set = set()
    shape = spec.shape
    annotations: list = []
    extra = None
    if shape == "stacked annotations":
        if spec.framework.startswith("JUnit 5"):
            extra = f'@DisplayName("{title}")'
            imports.add("import org.junit.jupiter.api.DisplayName")
        else:
            extra = '@Suppress("unused")'
    arguments = framework.get("fixed", "")
    if shape == "annotation arguments":
        arguments = framework["arguments"][0]
    marker = annotation + arguments if annotation else ""
    parameters = ""
    if spec.framework == "JUnit 5 parameterized":
        annotations.append("@ValueSource(ints = [1, 2])")
        imports.add("import org.junit.jupiter.params.provider.ValueSource")
        parameters = "sample: Int"
    if spec.framework == "Compose scope":
        annotations.append("@OptIn(ExperimentalTestApi::class)")
        imports |= {
            "import androidx.compose.ui.test.ExperimentalTestApi",
            "import androidx.compose.ui.test.runComposeUiTest",
        }
    if marker:
        annotations.append(marker)
    if extra:
        annotations = [extra] + annotations if spec.extra_first else annotations + [extra]

    check = framework["check"]
    value = n + (variant.revision if variant.revision < 2 else 10)
    if spec.framework == "Compose rule":
        body = [f"{rule}.setContent {{ PlanScreen() }}"]
        if not variant.call_only:
            body.append(f'{rule}.onNodeWithText("Save {value}").assertIsDisplayed()')
            imports |= {
                "import androidx.compose.ui.test.assertIsDisplayed",
                "import androidx.compose.ui.test.onNodeWithText",
            }
    elif spec.framework == "Compose scope":
        body = ["setContent { PlanScreen() }"]
        if not variant.call_only:
            body.append(f'onNodeWithText("Save {value}").assertIsDisplayed()')
            imports |= {
                "import androidx.compose.ui.test.assertIsDisplayed",
                "import androidx.compose.ui.test.onNodeWithText",
            }
    elif spec.framework == "Kotest AnnotationSpec":
        imports.add("import io.kotest.matchers.shouldBe")
        body = [f"Subject.value({value})" + ("" if variant.call_only else f" shouldBe {expected_value(value)}")]
    else:
        if variant.call_only:
            body = [f"Subject.value({value})"]
        else:
            if not (spec.reference == "wildcard" and spec.framework == "kotlin.test"):
                imports.add(f"import {check}")
            if framework.get("actual_first"):
                call = f"assertEquals(Subject.value({value}), {expected_value(value)})"
            else:
                call = f"assertEquals({expected_value(value)}, Subject.value({value}))"
            body = (
                [f"val observed = Subject.value({value})", call.replace(f"Subject.value({value})", "observed")]
                if variant.revision >= 2
                else [call]
            )

    lines: list = []
    if notes and place == "above":
        lines += [notes["why"], notes["catches"]]
    if notes and place == "kdoc":
        lines += ["/**", " * " + notes["why"][3:], " * " + notes["catches"][3:], " */"]
    inside = [notes["why"], notes["catches"]] if notes and place == "body" else []
    fun_name = f"`{title}`" if shape == "backtick name" else name
    if spec.framework == "JUnit 5 factory":
        imports.add("import org.junit.jupiter.api.DynamicTest.dynamicTest")
        lines += annotations
        lines += [f"fun {fun_name}() = listOf(", f'    dynamicTest("{title}") {{']
        lines += ["        " + text for text in body]
        lines += ["    },", ")"]
        return plain(*lines), imports
    opener = " {"
    if spec.framework == "Compose scope":
        opener = " = runComposeUiTest {"
    elif shape == "expression body":
        opener = " = runTest {"
        imports.add("import kotlinx.coroutines.test.runTest")
    declaration = f"fun {fun_name}({parameters}){opener}"
    if shape == "annotation on the fun line" and annotations:
        lines += annotations[:-1] + [f"{annotations[-1]} {declaration}"]
    else:
        lines += annotations + [declaration]
    lines += ["    " + text for text in inside + body] + ["}"]
    return plain(*lines), imports


def render_annotated_kotlin(spec: DeclSpec, variant: Variant) -> Unit:
    names = Names(f"{SEED}:{spec.salt}")
    framework = FRAMEWORKS[spec.framework]
    class_name = names.pascal()
    stem = class_name + names.pick(("Test", "Tests", "Checks"))
    alias, composed = names.pick(("Case", "Check", "Spec")), "Slow" + names.suffix().capitalize()
    rule = names.pick(("rule", "composeTestRule", "compose"))
    method_names = [names.camel(), names.camel()]
    titles = [names.phrase(), names.phrase()]
    numbers = [names.number(), names.number()]
    companion_name, companion_title, companion_n = names.camel(), names.phrase(), names.number()
    legacy_class, companion_class, probe = names.pascal(), names.pascal(), names.camel("probe")
    legacy_tests = [(names.phrase(), names.number()), (names.phrase(), names.number())]
    all_notes = [note_lines(names), note_lines(names)]
    companion_notes = note_lines(names)

    package = spec.package
    directory = f"{spec.layout}/{package}" + ("/moved" if variant.moved else "")
    path = f"{directory}/{stem}{'Moved' if variant.moved else ''}.kt"
    if not variant.with_declaration:
        imports = {"import io.kotest.core.spec.style.FunSpec", "import io.kotest.matchers.shouldBe"}
        sections = [funspec_class(legacy_class + "Spec", legacy_tests)]
        if variant.unreadable:
            sections.append(unreadable_kotlin(spec.unreadable, probe))
        return Unit({path: kotlin_file(package, imports, sections)}, path, [])

    annotation, imports = annotation_reference(spec, framework, alias, composed)
    class_level = spec.reference in CLASS_LEVEL_REFERENCES
    count = 2 if class_level else 1
    renamed = None
    if spec.reference in RENAMED_REFERENCES:
        renamed = renamed_annotation(spec, framework, composed, count)
        annotation, imports = renamed["annotation"], set(renamed["imports"])
    methods: list = []
    keys = []
    for index in range(count):
        notes = all_notes[index] if spec.noted else None
        lines, needed = kotlin_method(
            spec, framework, annotation, method_names[index], titles[index], numbers[index],
            variant, notes, spec.note_place, rule,
        )  # fmt: skip
        imports |= needed
        methods.append(tagged(lines, f"d{index}"))
        shown = f"`{titles[index]}`" if spec.shape == "backtick name" else method_names[index]
        keys.append((f"d{index}", f"the test method {shown}", all_notes[index]["token"]))

    sibling: list = []
    if spec.companion == "sibling":
        plain_spec = replace(spec, shape="plain")
        sibling, needed = kotlin_method(
            plain_spec, framework, annotation, companion_name, companion_title, companion_n,
            Variant(), companion_notes, "body" if class_level else "above", rule,
        )  # fmt: skip
        imports |= needed

    members: list = []
    if spec.framework == "Compose rule":
        imports |= {"import androidx.compose.ui.test.junit4.createComposeRule", "import org.junit.Rule"}
        members.append(plain("@get:Rule", f"val {rule} = createComposeRule()"))
    ordered = ([sibling] if sibling and spec.companion_first else []) + methods
    ordered += [sibling] if sibling and not spec.companion_first else []
    members += ordered
    if class_level:
        members.append(plain(f"private fun {names.camel('offset')}(): Int = 3"))
    inner: list = []
    for index, member in enumerate(members):
        if index:
            inner += plain("")
        inner += member

    use_tags = [f"d{index}.use" for index in range(count)] if class_level else []
    header: list = []
    if class_level:
        header += tagged(plain(renamed["class_annotation"] if renamed else "@Test"), *use_tags)
    parent = " : AnnotationSpec()" if spec.framework == "Kotest AnnotationSpec" else ""
    if spec.framework == "Kotest AnnotationSpec":
        imports.add("import io.kotest.core.spec.style.AnnotationSpec")
    keyword = "abstract class" if spec.shape == "abstract class" else "class"
    if spec.shape == "nested class":
        nested_head = "class Inner {"
        if spec.framework.startswith("JUnit 5"):
            nested_head = "@Nested\ninner class Inner {"
            imports.add("import org.junit.jupiter.api.Nested")
        inner = plain(nested_head) + shift(inner) + plain("}")
    class_lines = header + tagged(plain(f"{keyword} {class_name}{parent} {{"), *use_tags)
    class_lines += shift(inner) + plain("}")

    sections: list = []
    other_files: dict = {}
    if renamed:
        sections += renamed["sections"]
        other_files.update(renamed["files"])
    elif spec.reference.startswith("composed"):
        definition = tagged(
            plain(
                "@Target(AnnotationTarget.FUNCTION)",
                "@Retention(AnnotationRetention.RUNTIME)",
                f"@{framework['name']}",
                f"annotation class {composed}",
            ),
            "d0.definition",
        )
        needed = {f"import {framework['package']}.{framework['name']}"}
        if spec.reference == "composed":
            imports |= needed
            sections.append(definition)
        else:
            other_files[f"{spec.layout}/{package}/{composed}.kt"] = kotlin_file(package, needed, [definition])
    if variant.legacy:
        imports |= {"import io.kotest.core.spec.style.FunSpec", "import io.kotest.matchers.shouldBe"}
        sections.append(funspec_class(legacy_class + "Spec", legacy_tests))
    if variant.unreadable:
        sections.append(unreadable_kotlin(spec.unreadable, probe))
    sections.append(class_lines)
    if spec.companion == "other-class":
        imports |= {"import io.kotest.core.spec.style.FunSpec", "import io.kotest.matchers.shouldBe"}
        sections.append(
            funspec_class(companion_class + "Spec", [(companion_title, companion_n)], companion_notes)
        )
    files = {path: kotlin_file(package, imports, sections)}
    files.update(other_files)
    return Unit(files, path, keys)


def java_method(spec: DeclSpec, framework: dict, annotation: str, name: str, title: str, n: int,
                variant: Variant, notes: dict | None, place: str) -> tuple:
    imports: set = set()
    shape = spec.shape
    annotations: list = []
    extra = None
    if shape == "stacked annotations":
        if spec.framework.startswith("JUnit 5"):
            extra = f'@DisplayName("{title}")'
            imports.add("import org.junit.jupiter.api.DisplayName;")
        else:
            extra = '@SuppressWarnings("unused")'
    arguments = framework.get("fixed", "")
    if shape == "annotation arguments":
        arguments = framework["arguments"][1]
    marker = annotation + arguments if annotation else ""
    parameters = ""
    if spec.framework == "JUnit 5 parameterized":
        annotations.append("@ValueSource(ints = {1, 2})")
        imports.add("import org.junit.jupiter.params.provider.ValueSource;")
        parameters = "int sample"
    if marker:
        annotations.append(marker)
    if extra:
        annotations = [extra] + annotations if spec.extra_first else annotations + [extra]
    visibility = "public " if framework.get("public") else ""
    value = n + (variant.revision if variant.revision < 2 else 10)
    if framework.get("actual_first"):
        call = f"assertEquals(Subject.value({value}), {expected_value(value)});"
    else:
        call = f"assertEquals({expected_value(value)}, Subject.value({value}));"
    single = f"Subject.value({value})" if variant.call_only else call[:-1]
    if variant.call_only:
        body = [f"Subject.value({value});"]
    else:
        if spec.reference == "wildcard":
            imports.add(f"import static {framework['check'].rsplit('.', 1)[0]}.*;")
        else:
            imports.add(f"import static {framework['check']};")
        body = (
            [f"int observed = Subject.value({value});", call.replace(f"Subject.value({value})", "observed")]
            if variant.revision >= 2
            else [call]
        )
    lines: list = []
    if notes and place == "above":
        lines += [notes["why"], notes["catches"]]
    if notes and place == "kdoc":
        lines += ["/**", " * " + notes["why"][3:], " * " + notes["catches"][3:], " */"]
    inside = [notes["why"], notes["catches"]] if notes and place == "body" else []
    if spec.framework == "JUnit 5 factory":
        imports |= {
            "import java.util.Collection;",
            "import java.util.List;",
            "import org.junit.jupiter.api.DynamicTest;",
            "import static org.junit.jupiter.api.DynamicTest.dynamicTest;",
        }
        lines += annotations
        lines += [
            f"Collection<DynamicTest> {name}() {{",
            f'    return List.of(dynamicTest("{title}", () -> {single}));',
            "}",
        ]
        return plain(*lines), imports
    declaration = f"{visibility}void {name}({parameters}) {{"
    if shape == "annotation on the fun line" and annotations:
        lines += annotations[:-1] + [f"{annotations[-1]} {declaration}"]
    else:
        lines += annotations + [declaration]
    lines += ["    " + text for text in inside + body] + ["}"]
    return plain(*lines), imports


def java_file(package: str, imports: set, sections: list) -> list:
    lines = plain(f"package {package.replace('/', '.')};", "")
    if imports:
        ordinary = sorted(text for text in imports if not text.startswith("import static"))
        static = sorted(text for text in imports if text.startswith("import static"))
        lines += plain(*(ordinary + static)) + plain("")
    for index, section in enumerate(section for section in sections if section):
        if index:
            lines += plain("")
        lines += section
    return lines


def java_side_class(name: str, tests: list, notes: dict | None, simple: bool) -> list:
    """A second top-level class holding ordinary JUnit 5 tests."""
    marker = "@Test" if simple else "@org.junit.jupiter.api.Test"
    check = "assertEquals" if simple else "org.junit.jupiter.api.Assertions.assertEquals"
    lines = plain(f"class {name} {{")
    for index, (method, n) in enumerate(tests):
        if index:
            lines += plain("")
        if notes:
            lines += shift(plain(notes["why"], notes["catches"]))
        lines += shift(
            plain(marker, f"void {method}() {{", f"    {check}({expected_value(n)}, Subject.value({n}));", "}")
        )
    return lines + plain("}")


def unreadable_java(name: str) -> list:
    return plain(f"class {name} {{", "    void broken( {", "    }", "}")


def render_annotated_java(spec: DeclSpec, variant: Variant) -> Unit:
    names = Names(f"{SEED}:{spec.salt}")
    framework = FRAMEWORKS[spec.framework]
    class_name = names.pascal() + names.pick(("Test", "Tests", "IT"))
    composed = "Slow" + names.suffix().capitalize()
    method_names = [names.camel(), names.camel()]
    titles = [names.phrase(), names.phrase()]
    numbers = [names.number(), names.number()]
    companion_name, companion_n = names.camel(), names.number()
    legacy_class, companion_class, probe = names.pascal(), names.pascal(), names.pascal() + "Probe"
    legacy_tests = [(names.camel(), names.number()), (names.camel(), names.number())]
    all_notes = [note_lines(names), note_lines(names)]
    companion_notes = note_lines(names)

    layout = spec.layout.replace("/kotlin", "/java")
    package = spec.package
    directory = f"{layout}/{package}" + ("/moved" if variant.moved else "")
    path = f"{directory}/{class_name}.java"
    # A second class in the file uses the short names only when the file imports them by name.
    side_simple = spec.reference == "import" and spec.framework in ("JUnit 4", "JUnit 5")
    side_imports = (
        {f"import {framework['package']}.Test;", f"import static {framework['check']};"} if side_simple else set()
    )
    if not variant.with_declaration:
        sections = [java_side_class(legacy_class + "Checks", legacy_tests, None, side_simple)]
        if variant.unreadable:
            sections.append(unreadable_java(probe))
        return Unit({path: java_file(package, side_imports, sections)}, path, [])

    annotation, imports = annotation_reference(spec, framework, "", composed)
    class_level = spec.reference == "class level"
    count = 2 if class_level else 1
    renamed = None
    if spec.reference in RENAMED_REFERENCES:
        renamed = renamed_annotation(spec, framework, composed, count)
        annotation, imports = renamed["annotation"], set(renamed["imports"])
    methods: list = []
    keys = []
    for index in range(count):
        notes = all_notes[index] if spec.noted else None
        lines, needed = java_method(
            spec, framework, annotation, method_names[index], titles[index], numbers[index],
            variant, notes, spec.note_place,
        )  # fmt: skip
        imports |= needed
        methods.append(tagged(lines, f"d{index}"))
        keys.append((f"d{index}", f"the test method {method_names[index]}", all_notes[index]["token"]))

    sibling: list = []
    if spec.companion == "sibling":
        sibling, needed = java_method(
            replace(spec, shape="plain"), framework, annotation, companion_name, "", companion_n,
            Variant(), companion_notes, "body" if class_level else "above",
        )  # fmt: skip
        imports |= needed
    members = ([sibling] if sibling and spec.companion_first else []) + methods
    members += [sibling] if sibling and not spec.companion_first else []
    if class_level:
        members.append(plain(f"private int {names.camel('offset')}() {{", "    return 3;", "}"))
    inner: list = []
    for index, member in enumerate(members):
        if index:
            inner += plain("")
        inner += member

    use_tags = [f"d{index}.use" for index in range(count)] if class_level else []
    header = tagged(plain("@Test"), *use_tags) if class_level else []
    visibility = "public " if framework.get("public") else ""
    keyword = "abstract class" if spec.shape == "abstract class" else "class"
    if spec.shape == "nested class":
        nested_head = "public static class Inner {"
        if spec.framework.startswith("JUnit 5"):
            nested_head = "@Nested\nclass Inner {"
            imports.add("import org.junit.jupiter.api.Nested;")
        inner = plain(nested_head) + shift(inner) + plain("}")
    class_lines = header + tagged(plain(f"{visibility}{keyword} {class_name} {{"), *use_tags)
    class_lines += shift(inner) + plain("}")

    sections: list = [class_lines]
    other_files: dict = {}
    if renamed:
        sections += renamed["sections"]
        other_files.update(renamed["files"])
    elif spec.reference.startswith("composed"):
        needed = {
            "import java.lang.annotation.ElementType;",
            "import java.lang.annotation.Retention;",
            "import java.lang.annotation.RetentionPolicy;",
            "import java.lang.annotation.Target;",
            f"import {framework['package']}.{framework['name']};",
        }
        own_file = spec.reference != "composed"
        definition = tagged(
            plain(
                "@Target(ElementType.METHOD)",
                "@Retention(RetentionPolicy.RUNTIME)",
                f"@{framework['name']}",
                f"{'public ' if own_file else ''}@interface {composed} {{",
                "}",
            ),
            "d0.definition",
        )
        if own_file:
            other_files[f"{layout}/{package}/{composed}.java"] = java_file(package, needed, [definition])
        else:
            imports |= needed
            sections.append(definition)
    if variant.legacy or spec.companion == "other-class":
        imports |= side_imports
    if variant.legacy:
        sections.append(java_side_class(legacy_class + "Checks", legacy_tests, None, side_simple))
    if variant.unreadable:
        sections.append(unreadable_java(probe))
    if spec.companion == "other-class":
        sections.append(
            java_side_class(companion_class + "Checks", [(companion_name, companion_n)], companion_notes, side_simple)
        )
    files = {path: java_file(package, imports, sections)}
    files.update(other_files)
    return Unit(files, path, keys)


def render_unit(spec: DeclSpec, variant: Variant) -> Unit:
    if spec.family == "kotest":
        return render_kotest(spec, variant)
    if spec.language == "java":
        return render_annotated_java(spec, variant)
    return render_annotated_kotlin(spec, variant)


def product_tree(spec: DeclSpec, revision: int = 0) -> dict:
    package = spec.package.replace("/", ".")
    root = PRODUCT_ROOT[spec.layout]
    if spec.language == "java":
        root = root.replace("/kotlin", "/java")
        text = (
            f"package {package};\n\npublic final class Subject {{\n"
            "    public static int value(int n) {\n        return n * 2 + 1;\n    }\n\n"
            f"    public static int revision() {{\n        return {revision};\n    }}\n}}\n"
        )
        return {f"{root}/{spec.package}/Subject.java": text}
    text = (
        f"package {package}\n\nobject Subject {{\n    const val TAG = \"v{revision}\"\n"
        "    val enabled = true\n\n    fun value(n: Int): Int = n * 2 + 1\n}\n"
    )
    return {f"{root}/{spec.package}/Subject.kt": text}


def build_declaration_case(spec: DeclSpec, name: str) -> Case:
    def unit(**changes) -> Unit:
        return render_unit(spec, Variant(**changes))

    def tree(unit_: Unit | None, revision: int = 0) -> dict:
        files = product_tree(spec, revision)
        if unit_:
            files.update(unit_.texts())
        return files

    history = spec.history
    required = NOTE_RULES
    if history == "add":
        head = unit()
        commits = [Commit("Add the subject", None, tree(None)), Commit("Add tests", "red", tree(head))]
    elif history == "add, then product edit":
        head = unit()
        commits = [
            Commit("Add the subject", None, tree(None)),
            Commit("Add tests", "red", tree(head)),
            Commit("Change the subject", "green", tree(head, 1)),
        ]
    elif history == "add, then test edit":
        head = unit(revision=1)
        commits = [
            Commit("Add the subject", None, tree(None)),
            Commit("Add tests", "red", tree(unit())),
            Commit("Adjust the test input", "green", tree(head)),
        ]
    elif history == "add, then move":
        head = unit(moved=True)
        commits = [
            Commit("Add the subject", None, tree(None)),
            Commit("Add tests", "red", tree(unit())),
            Commit("Move the test file", "green", tree(head)),
        ]
    elif history == "add unreadable, then fix":
        head = unit()
        commits = [
            Commit("Add the subject", None, tree(None)),
            Commit("Add tests", "red", tree(unit(unreadable=True))),
            Commit("Repair the helper", "green", tree(head)),
        ]
    elif history == "move from unreadable, add":
        head = unit(legacy=True, moved=True)
        commits = [
            Commit("Add the subject and old tests", None, tree(unit(with_declaration=False, unreadable=True))),
            Commit("Move the file, repair it, add a test", "red", tree(head)),
        ]
    elif history == "fix in place, add":
        head = unit(legacy=True)
        commits = [
            Commit("Add the subject and old tests", None, tree(unit(with_declaration=False, unreadable=True))),
            Commit("Repair the file, add a test", "red", tree(head)),
        ]
    elif history == "move and rewrite":
        head = unit(revision=2, moved=True)
        commits = [
            Commit("Add the subject and an old test", None, tree(unit())),
            Commit("Adjust the old test", None, tree(unit(revision=1))),
            Commit("Move the file and rewrite the test", "red", tree(head)),
        ]
    elif history == "rewrite":
        head = unit(call_only=True)
        required = frozenset({"no-assert"})
        commits = [
            Commit("Add the subject and an old test", None, tree(unit())),
            Commit("Rewrite the test", "red", tree(head)),
        ]
    else:
        raise ValueError(history)
    return Case(
        name,
        spec.describe(),
        commits,
        head.declarations(required, spec.noted),
        kind="inventory" if spec.noted else "report",
        spec=spec,
    )


# --------------------------------------------------------------------------
# Which declaration cases to generate
# --------------------------------------------------------------------------


def declaration_specs(rng: random.Random) -> list:
    specs: list = []

    def surroundings() -> dict:
        return {
            "layout": rng.choice(STANDARD_LAYOUTS),
            "package": "com/acme/" + rng.choice(WORDS),
            "imports": "wildcard" if rng.random() < 0.15 else "named",
            "container_inside": rng.random() < 0.5,
            "optional_container": rng.random() < 0.3,
            "capitalised": rng.random() < 0.5,
            "companion_first": rng.random() < 0.5,
            "extra_first": rng.random() < 0.5,
            "unreadable": rng.choice(("soft-keyword", "broken")),
        }

    def add(spec: DeclSpec) -> None:
        if spec.language == "java":
            spec = replace(spec, unreadable="broken")
        if valid(spec):
            specs.append(spec)

    styles = list(KOTEST)
    for style in styles:
        for construct in CONSTRUCTS:
            for companion in ("none", "sibling"):
                add(DeclSpec("kotest", style=style, construct=construct, companion=companion, **surroundings()))
    for style in styles:
        for wrapper in WRAPPERS:
            for companion in ("none", "sibling"):
                title = "template" if wrapper in BINDING_WRAPPERS and rng.random() < 0.6 else "literal"
                add(
                    DeclSpec(
                        "kotest", style=style, construct=rng.choice(("ctor", "init")), wrappers=(wrapper,),
                        title=title, companion=companion, **surroundings(),
                    )  # fmt: skip
                )
    for style in styles:
        for title in TITLES[1:]:
            for companion in ("none", "sibling"):
                add(DeclSpec("kotest", style=style, title=title, companion=companion, **surroundings()))
        for supply in SUPPLIES[1:]:
            for companion in ("none", "sibling"):
                add(DeclSpec("kotest", style=style, supply=supply, companion=companion, **surroundings()))
    for _ in range(60):
        depth = rng.choice((1, 2, 2))
        wrappers = tuple(rng.choice(WRAPPERS[:-1]) for _ in range(depth))
        if rng.random() < 0.2:
            wrappers = ("withData",) + wrappers[:1]
        add(
            DeclSpec(
                "kotest", style=rng.choice(styles), construct=rng.choice(CONSTRUCTS), wrappers=wrappers,
                title=rng.choice(TITLES), supply=rng.choice(SUPPLIES),
                companion=rng.choice(("none", "sibling", "other-class")), **surroundings(),
            )  # fmt: skip
        )

    for framework, config in FRAMEWORKS.items():
        for language in config["languages"]:
            for reference in config["references"]:
                for companion in ("none", rng.choice(("sibling", "other-class"))):
                    spec = DeclSpec(
                        "annotated", framework=framework, language=language, reference=reference,
                        companion=companion, **surroundings(),
                    )  # fmt: skip
                    if not valid(spec) and companion == "sibling":
                        spec = replace(spec, companion="other-class")
                    add(spec)
            for shape in SHAPES[1:]:
                reference = rng.choice([r for r in config["references"] if r in ("import", "wildcard", "qualified")])
                add(
                    DeclSpec(
                        "annotated", framework=framework, language=language, reference=reference, shape=shape,
                        companion=rng.choice(("none", "sibling", "other-class")), **surroundings(),
                    )  # fmt: skip
                )

    # The same forms with notes and a real check: they must show up in the inventory.
    for spec in list(specs):
        if rng.random() < 1 / 3:
            places = ["body", "above"] if spec.family == "kotest" else ["body", "above", "kdoc"]
            rng.shuffle(places)
            noted = [replace(spec, noted=True, note_place=place) for place in places]
            add(next((candidate for candidate in noted if valid(candidate)), noted[0]))

    representatives = [
        DeclSpec("annotated", framework="JUnit 4"),
        DeclSpec("annotated", framework="JUnit 5", language="java"),
        DeclSpec("annotated", framework="kotlin.test"),
        DeclSpec("annotated", framework="TestNG", language="java"),
        DeclSpec("kotest", style="FunSpec"),
        DeclSpec("kotest", style="StringSpec"),
        DeclSpec("kotest", style="DescribeSpec", wrappers=("forEach",), title="template"),
    ]
    unnoted = [spec for spec in specs if not spec.noted]
    for history in HISTORIES[1:]:
        for spec in representatives + rng.sample(unnoted, 8):
            add(
                replace(
                    spec, history=history, companion=rng.choice(("none", "sibling")),
                    unreadable=rng.choice(("soft-keyword", "broken")),
                    layout=rng.choice(STANDARD_LAYOUTS), package="com/acme/" + rng.choice(WORDS),
                )  # fmt: skip
            )

    turn = 0
    for layout, _ in LAYOUTS:
        for package in ("com/acme/ledger",) + OUTPUT_NAMED_PACKAGES + OTHER_ODD_PACKAGES:
            add(replace(representatives[turn % len(representatives)], layout=layout, package=package))
            turn += 1
    for layout in CUSTOM_LAYOUTS:
        for package in OUTPUT_NAMED_PACKAGES[:4]:
            for spec in representatives:
                add(replace(spec, layout=layout, package=package))

    return [replace(spec.canonical(), salt=index + 1) for index, spec in enumerate(specs)]


def with_notes_and_histories(specs: list, rng: random.Random, companions: tuple, per_history: int) -> list:
    """The same forms again with notes, and again under every other history."""
    out = list(specs)
    for spec in specs:
        if rng.random() < 0.4:
            places = ["body", "above"] if spec.family == "kotest" else ["body", "above", "kdoc"]
            rng.shuffle(places)
            noted = [replace(spec, noted=True, note_place=place) for place in places]
            out += [candidate for candidate in noted if valid(candidate)][:1]
    for history in HISTORIES[1:]:
        for spec in rng.sample(specs, min(per_history, len(specs))):
            changed = replace(
                spec, history=history, companion=rng.choice(companions),
                unreadable=rng.choice(("soft-keyword", "broken")),
            )  # fmt: skip
            if spec.language == "java":
                changed = replace(changed, unreadable="broken")
            if valid(changed):
                out.append(changed)
    return out


def computed_title_specs(rng: random.Random) -> list:
    """Kotest registrations whose title is a value, in the three styles that call a string."""
    specs: list = []

    def surroundings() -> dict:
        return {
            "layout": rng.choice(STANDARD_LAYOUTS),
            "package": "com/acme/" + rng.choice(WORDS),
            "imports": "wildcard" if rng.random() < 0.15 else "named",
            "container_inside": rng.random() < 0.5,
            "companion_first": rng.random() < 0.5,
        }

    def add(spec: DeclSpec) -> None:
        if valid(spec):
            specs.append(spec)

    companions = ("none", "sibling", "unnoted sibling")
    for style in COMPUTED_STYLES:
        for title in COMPUTED_TITLES:
            for config in ("", rng.choice(tuple(CONFIGS))):
                for companion in companions:
                    add(
                        DeclSpec(
                            "kotest", style=style, title=title, config=config, companion=companion,
                            construct=rng.choice(("ctor", "ctor", "init")), **surroundings(),
                        )  # fmt: skip
                    )
        if KOTEST[style]["containers"]:
            for title in COMPUTED_TITLES:
                for companion in companions:
                    add(
                        DeclSpec(
                            "kotest", style=style, title=title, computed_container=True, companion=companion,
                            config=rng.choice(("", "", *CONFIGS)), **surroundings(),
                        )  # fmt: skip
                    )
    for _ in range(110):
        add(
            DeclSpec(
                "kotest", style=rng.choice(COMPUTED_STYLES), title=rng.choice(COMPUTED_TITLES),
                config=rng.choice(("", "", "", *CONFIGS)), construct=rng.choice(CONSTRUCTS),
                supply=rng.choice(("inline", "inline", *SUPPLIES)),
                wrappers=rng.choice(((), (), ("run",), ("if",), ("with",), ("repeat",), ("local function",))),
                computed_container=rng.random() < 0.2,
                companion=rng.choice(companions + ("other-class",)), **surroundings(),
            )  # fmt: skip
        )
    specs = with_notes_and_histories(specs, rng, companions, 10)
    return [replace(spec.canonical(), salt=100000 + index) for index, spec in enumerate(specs)]


def renamed_annotation_specs(rng: random.Random) -> list:
    """Test methods whose annotation is reached through a typealias, a renamed import or composition."""
    specs: list = []

    def surroundings() -> dict:
        return {
            "layout": rng.choice(STANDARD_LAYOUTS),
            "package": "com/acme/" + rng.choice(WORDS),
            "companion_first": rng.random() < 0.5,
            "extra_first": rng.random() < 0.5,
        }

    def add(spec: DeclSpec) -> None:
        if not valid(spec) and spec.companion == "sibling":
            spec = replace(spec, companion="other-class")
        if valid(spec):
            specs.append(spec)

    for reference, rule in RENAMED_REFERENCES.items():
        for framework in rule["frameworks"]:
            for language in rule["languages"]:
                for companion in ("none", rng.choice(("sibling", "other-class"))):
                    add(
                        DeclSpec(
                            "annotated", framework=framework, language=language, reference=reference,
                            companion=companion, **surroundings(),
                        )  # fmt: skip
                    )
                for shape in rng.sample(SHAPES[1:], 3):
                    add(
                        DeclSpec(
                            "annotated", framework=framework, language=language, reference=reference, shape=shape,
                            companion=rng.choice(("none", "sibling", "other-class")), **surroundings(),
                        )  # fmt: skip
                    )
    specs = with_notes_and_histories(specs, rng, ("none", "sibling"), 8)
    return [replace(spec.canonical(), salt=200000 + index) for index, spec in enumerate(specs)]


def simplifications(spec: DeclSpec):
    """Simpler neighbours of a failing case, most welcome first."""
    if not isinstance(spec, DeclSpec):
        yield from spec.simpler()
        return
    yield replace(spec, salt=0)
    if spec.history != "add" and not spec.noted:
        yield replace(spec, history="add")
    # Each step moves towards one fixed default, so the search cannot go round in a circle.
    if spec.layout != DEFAULT_LAYOUT:
        yield replace(spec, layout=DEFAULT_LAYOUT)
        if spec.layout != "test":
            yield replace(spec, layout="test")
    if spec.package != DEFAULT_PACKAGE:
        yield replace(spec, package=DEFAULT_PACKAGE)
        if spec.package != "build":
            yield replace(spec, package="build")
    yield replace(spec, companion="none")
    yield replace(spec, unreadable="broken")
    yield replace(spec, note_place="body")
    for name, default in (
        ("imports", "named"), ("container_inside", False), ("optional_container", False),
        ("capitalised", False), ("companion_first", False), ("extra_first", True),
    ):  # fmt: skip
        yield replace(spec, **{name: default})
    if spec.family == "kotest":
        for index in range(len(spec.wrappers)):
            yield replace(spec, wrappers=spec.wrappers[:index] + spec.wrappers[index + 1 :])
        yield replace(spec, title="literal")
        if spec.title in COMPUTED_TITLES:
            yield replace(spec, config="")
            yield replace(spec, computed_container=False)
            if spec.title != "local val":
                yield replace(spec, title="local val")
            if spec.style != "StringSpec":
                yield replace(spec, style="StringSpec")
        yield replace(spec, supply="inline")
        yield replace(spec, construct="ctor")
        yield replace(spec, style="FunSpec")
    else:
        yield replace(spec, shape="plain")
        if spec.reference in RENAMED_REFERENCES and spec.reference != "typealias":
            yield replace(spec, reference="typealias")
        yield replace(spec, reference="import")
        yield replace(spec, language="kt")
        if spec.framework != "JUnit 4":
            yield replace(spec, framework="JUnit 4")
            if spec.framework != "JUnit 5":
                yield replace(spec, framework="JUnit 5")


# --------------------------------------------------------------------------
# Files that hold no test declaration
# --------------------------------------------------------------------------


def quiet_cases(rng: random.Random) -> list:
    cases = []

    def case(label: str, placement: str, filename: str, text: str, layout: str | None = None) -> None:
        layout = layout or rng.choice(STANDARD_LAYOUTS)
        package = "com/acme/" + rng.choice(WORDS)
        if placement == "tests":
            root = layout
        elif placement == "product":
            root = PRODUCT_ROOT[layout]
        else:
            root = ""
        if filename.endswith(".java"):
            root = root.replace("/kotlin", "/java")
        path = f"{root}/{package}/{filename}" if root else filename
        dotted = package.replace("/", ".")
        body = text.replace("PACKAGE", dotted)
        commits = [
            Commit("Start", None, {"README.md": "demo\n"}),
            Commit("Add a file without tests", "red", {"README.md": "demo\n", path: body}),
        ]
        cases.append(Case(f"Q{len(cases) + 1:03d}", f"{label} at {path}", commits, quiet=[path], kind="quiet"))

    def tag() -> str:
        return Names(f"{SEED}:quiet:{len(cases)}").suffix().capitalize()

    t = tag()
    case(
        "helper importing kotlin.test by name", "tests", f"Plan{t}Assertions.kt",
        "package PACKAGE\n\nimport kotlin.test.assertEquals\nimport kotlin.test.assertTrue\n\n"
        f"fun assertPlan{t}(actual: Int, expected: Int) {{\n    assertEquals(expected, actual)\n"
        "    assertTrue(actual >= 0)\n}\n\n"
        f"object Plan{t}Fixtures {{\n    val sample = listOf(3, 5)\n}}\n",
    )  # fmt: skip
    t = tag()
    case(
        "helper importing kotlin.test with a wildcard", "tests", f"Route{t}Support.kt",
        "package PACKAGE\n\nimport kotlin.test.*\n\n"
        f"fun expectRoute{t}(actual: String) {{\n    assertEquals(\"north\", actual)\n}}\n\n"
        f"fun route{t}(): String = \"north\"\n",
    )  # fmt: skip
    t = tag()
    case(
        "JUnit 4 assertion helper", "tests", f"Quota{t}Checks.kt",
        "package PACKAGE\n\nimport org.junit.Assert.assertEquals\n\n"
        f"object Quota{t}Checks {{\n    fun assertQuota(actual: Int) {{\n        assertEquals(7, actual)\n    }}\n}}\n",
    )  # fmt: skip
    t = tag()
    case(
        "JUnit 4 rule class", "tests", f"Log{t}Rule.kt",
        "package PACKAGE\n\nimport org.junit.rules.TestWatcher\nimport org.junit.runner.Description\n\n"
        f"class Log{t}Rule : TestWatcher() {{\n    val started = mutableListOf<String>()\n\n"
        "    override fun starting(description: Description) {\n        started += description.methodName\n    }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "abstract JUnit 4 base with only set-up", "tests", f"Base{t}Test.kt",
        "package PACKAGE\n\nimport org.junit.After\nimport org.junit.Before\n\n"
        f"abstract class Base{t}Test {{\n    protected var counter = 0\n\n    @Before\n    fun setUp() {{\n"
        "        counter = 1\n    }\n\n    @After\n    fun tearDown() {\n        counter = 0\n    }\n\n"
        "    protected fun doubled(n: Int): Int = n * 2\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "abstract JUnit 5 base with only lifecycle methods", "tests", f"Base{t}Checks.kt",
        "package PACKAGE\n\nimport org.junit.jupiter.api.AfterEach\nimport org.junit.jupiter.api.BeforeEach\n\n"
        f"abstract class Base{t}Checks {{\n    protected val seen = mutableListOf<Int>()\n\n    @BeforeEach\n"
        "    fun reset() {\n        seen.clear()\n    }\n\n    @AfterEach\n    fun close() {\n        seen.clear()\n    }\n}\n",
    )  # fmt: skip
    for style in ("FunSpec", "StringSpec", "BehaviorSpec", "DescribeSpec", "ShouldSpec"):
        t = tag()
        case(
            f"abstract {style} base taking the body", "tests", f"Base{t}Spec.kt",
            f"package PACKAGE\n\nimport io.kotest.core.spec.style.{style}\n\n"
            f"abstract class Base{t}Spec(body: {style}.() -> Unit) : {style}(body)\n",
        )  # fmt: skip
    t = tag()
    case(
        "abstract Kotest base with lifecycle callbacks only", "tests", f"Store{t}Spec.kt",
        "package PACKAGE\n\nimport io.kotest.core.spec.style.FunSpec\n\n"
        f"abstract class Store{t}Spec : FunSpec() {{\n    protected val seen = mutableListOf<Int>()\n\n    init {{\n"
        "        beforeTest { seen.clear() }\n        afterSpec { seen.clear() }\n    }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "Kotest extension function with lifecycle callbacks only", "tests", f"Clock{t}Support.kt",
        "package PACKAGE\n\nimport io.kotest.core.spec.style.FunSpec\n\n"
        f"fun FunSpec.install{t}Clock(ticks: MutableList<Int>) {{\n    beforeTest {{ ticks.clear() }}\n"
        "    afterTest { ticks.add(1) }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "Kotest project configuration", "tests", f"Project{t}Config.kt",
        "package PACKAGE\n\nimport io.kotest.core.config.AbstractProjectConfig\n\n"
        f"object Project{t}Config : AbstractProjectConfig() {{\n    override val parallelism = 2\n}}\n",
    )  # fmt: skip
    t = tag()
    case(
        "Kotest listener", "tests", f"Timer{t}Listener.kt",
        "package PACKAGE\n\nimport io.kotest.core.listeners.TestListener\nimport io.kotest.core.test.TestCase\n\n"
        f"class Timer{t}Listener : TestListener {{\n    val names = mutableListOf<String>()\n\n"
        "    override suspend fun beforeTest(testCase: TestCase) {\n        names += testCase.name.testName\n    }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "Compose assertion helper", "tests", f"Screen{t}Assertions.kt",
        "package PACKAGE\n\nimport androidx.compose.ui.test.SemanticsNodeInteraction\n"
        "import androidx.compose.ui.test.assertIsDisplayed\n\n"
        f"fun SemanticsNodeInteraction.assertShown{t}(): SemanticsNodeInteraction = assertIsDisplayed()\n",
        layout="app/src/androidTest/kotlin",
    )  # fmt: skip
    t = tag()
    case(
        "fake used by tests", "tests", f"Fake{t}Clock.kt",
        f"package PACKAGE\n\nclass Fake{t}Clock(private var now: Long = 0) {{\n    fun advance(by: Long) {{\n"
        "        now += by\n    }\n\n    fun read(): Long = now\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "Java assertion helper", "tests", f"Tally{t}Checks.java",
        "package PACKAGE;\n\nimport static org.junit.Assert.assertEquals;\n\n"
        f"final class Tally{t}Checks {{\n    private Tally{t}Checks() {{\n    }}\n\n"
        "    static void assertTally(int actual, int expected) {\n        assertEquals(expected, actual);\n    }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "abstract Java base with only set-up", "tests", f"Base{t}IT.java",
        "package PACKAGE;\n\nimport org.junit.jupiter.api.BeforeEach;\n\n"
        f"abstract class Base{t}IT {{\n    protected int counter;\n\n    @BeforeEach\n    void reset() {{\n"
        "        counter = 1;\n    }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "production class with members named like registrations", "product", f"Plan{t}Rules.kt",
        f"package PACKAGE\n\nopen class Rules{t} {{\n    fun expect(label: String, block: () -> Int): Int = block()\n\n"
        "    fun feature(label: String, block: () -> Int): Int = block()\n}\n\n"
        f"class Plan{t}Rules : Rules{t}() {{\n    val base = feature(\"base\") {{ 1 }}\n\n    fun total(): Int {{\n"
        "        return expect(\"total\") { base + 1 }\n    }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "production class with a method named test", "product", f"Probe{t}.kt",
        f"package PACKAGE\n\nclass Probe{t}(private val limit: Int) {{\n    fun test(value: Int): Boolean = value > limit\n\n"
        "    fun describe(value: Int): String = if (test(value)) \"over\" else \"under\"\n\n"
        "    fun count(values: List<Int>): Int = values.count { test(it) }\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "production builder with members named like a spec", "product", f"Menu{t}.kt",
        f"package PACKAGE\n\nclass Menu{t} {{\n    val entries = mutableListOf<String>()\n\n"
        "    fun context(name: String, block: Menu" + t + ".() -> Unit) {\n        entries += name\n        block()\n    }\n\n"
        "    fun it(name: String) {\n        entries += name\n    }\n\n"
        "    fun should(name: String, block: () -> Boolean) {\n        if (block()) entries += name\n    }\n}\n\n"
        f"fun build{t}Menu(): Menu{t} {{\n    val menu = Menu{t}()\n    menu.context(\"file\") {{\n        it(\"open\")\n"
        "        it(\"close\")\n    }\n    menu.should(\"confirm\") { true }\n    return menu\n}\n",
    )  # fmt: skip
    t = tag()
    case(
        "Java production class with a method named test", "product", f"Gate{t}.java",
        f"package PACKAGE;\n\npublic final class Gate{t} {{\n    private final int limit;\n\n"
        f"    public Gate{t}(int limit) {{\n        this.limit = limit;\n    }}\n\n"
        "    public boolean test(int value) {\n        return value > limit;\n    }\n}\n",
    )  # fmt: skip
    case(
        "Gradle build script", "root", "build.gradle.kts",
        "plugins {\n    kotlin(\"jvm\") version \"2.0.0\"\n}\n\ndependencies {\n"
        "    testImplementation(kotlin(\"test\"))\n    testImplementation(\"io.kotest:kotest-runner-junit5:5.9.1\")\n}\n\n"
        "tasks.test {\n    useJUnitPlatform()\n}\n\nkotlin {\n    jvmToolchain(17)\n}\n",
    )  # fmt: skip
    case(
        "Gradle settings script", "root", "settings.gradle.kts",
        "rootProject.name = \"demo\"\n\ninclude(\":app\")\ninclude(\":core\")\n",
    )  # fmt: skip
    return cases


# --------------------------------------------------------------------------
# Compose assertions
# --------------------------------------------------------------------------

COMPOSE_CHECKS = (
    ("text finder then assertIsDisplayed", True, "rule", (), ('RULE.onNodeWithText("Save").assertIsDisplayed()',)),
    ("tag finder then assertTextEquals", True, "rule", (), ('RULE.onNodeWithTag("title").assertTextEquals("Inbox")',)),
    ("collection then assertCountEquals", True, "rule", (), ('RULE.onAllNodesWithText("Item").assertCountEquals(3)',)),
    ("matcher finder then assertExists", True, "rule", (), ('RULE.onNode(hasText("Save")).assertExists()',)),
    ("assertion after an action", True, "rule", (),
     ('RULE.onNodeWithText("Save").performClick()', 'RULE.onNodeWithText("Saved").assertIsDisplayed()')),
    ("assertion chained after an action", True, "rule", (),
     ('RULE.onNodeWithText("Save").performClick().assertIsNotEnabled()',)),
    ("interaction held in a local", True, "rule", (),
     ('val node = RULE.onNodeWithTag("title")', "node.assertIsDisplayed()")),
    ("children of a node", True, "rule", (), ('RULE.onNodeWithTag("list").onChildren().assertCountEquals(2)',)),
    ("first of a collection", True, "rule", (), ('RULE.onAllNodesWithTag("row").onFirst().assertIsSelected()',)),
    ("implicit receiver inside runComposeUiTest", True, "scope", (), ('onNodeWithText("Save").assertIsDisplayed()',)),
    ("local built from a class in the file", False, "rule", (), ("val badge = Badge()", "badge.assertIsDisplayed()")),
    ("typed local built from a class in the file", False, "rule", (),
     ("val badge: Badge = Badge.create()", "badge.assertIsDisplayed()")),
    ("constructor call as the receiver", False, "rule", (), ("Badge().assertIsDisplayed()",)),
    ("property of the test class", False, "rule", ("private val badge = Badge()",), ("badge.assertExists()",)),
    ("action with no assertion", False, "rule", (), ('RULE.onNodeWithText("Save").performClick()',)),
    ("finder with no assertion", False, "rule", (), ('RULE.onNodeWithTag("title")',)),
)  # fmt: skip
COMPOSE_NAMES = (
    "assertCountEquals", "assertExists", "assertIsDisplayed", "assertIsNotEnabled", "assertIsSelected",
    "assertTextEquals", "hasText", "onAllNodesWithTag", "onAllNodesWithText", "onChildren", "onFirst",
    "onNode", "onNodeWithTag", "onNodeWithText", "performClick",
)  # fmt: skip


def compose_cases(rng: random.Random) -> list:
    cases = []
    for label, counts, receiver, properties, statements in COMPOSE_CHECKS:
        for import_style in ("named", "wildcard"):
            names = Names(f"{SEED}:compose:{len(cases)}")
            rule = names.pick(("rule", "composeTestRule", "compose"))
            class_name, method = names.pascal() + "ScreenTest", names.camel("shows")
            notes = note_lines(names)
            body = [text.replace("RULE", rule) for text in statements]
            imports = {"import org.junit.Test"}
            joined = " ".join(body + ["assertIsDisplayed", "assertExists"])
            if import_style == "wildcard":
                imports.add("import androidx.compose.ui.test.*")
            else:
                for name in COMPOSE_NAMES:
                    if name in joined:
                        imports.add(f"import androidx.compose.ui.test.{name}")
            if receiver == "scope":
                imports |= {
                    "import androidx.compose.ui.test.ExperimentalTestApi",
                    "import androidx.compose.ui.test.runComposeUiTest",
                }
                members: list = []
                head = ["@OptIn(ExperimentalTestApi::class)", "@Test", f"fun {method}() = runComposeUiTest {{"]
                body = ["setContent { PlanScreen() }"] + body
            else:
                imports |= {"import androidx.compose.ui.test.junit4.createComposeRule", "import org.junit.Rule"}
                members = plain("@get:Rule", f"val {rule} = createComposeRule()", "")
                members += plain(*properties, "") if properties else []
                head = ["@Test", f"fun {method}() {{"]
                body = [f"{rule}.setContent {{ PlanScreen() }}"] + body
            test = tagged(
                plain(notes["why"], notes["catches"], *head, *("    " + text for text in body), "}"), "d0"
            )
            sections = [plain(f"class {class_name} {{") + shift(members + test) + plain("}")]
            if not counts and "Badge" in joined + " ".join(properties):
                sections.append(
                    plain(
                        "class Badge {",
                        "    fun assertIsDisplayed() {",
                        "    }",
                        "",
                        "    fun assertExists() {",
                        "    }",
                        "",
                        "    companion object {",
                        "        fun create(): Badge = Badge()",
                        "    }",
                        "}",
                    )
                )
            layout = rng.choice(("app/src/androidTest/kotlin", "app/src/test/kotlin"))
            package = "com/acme/" + rng.choice(WORDS)
            path = f"{layout}/{package}/{class_name}.kt"
            lines = kotlin_file(package, imports, sections)
            screen = f"{PRODUCT_ROOT[layout]}/{package}/PlanScreen.kt"
            product = {
                screen: f"package {package.replace('/', '.')}\n\nimport androidx.compose.runtime.Composable\n\n"
                "@Composable\nfun PlanScreen() {\n}\n"
            }
            commits = [
                Commit("Add the screen", None, dict(product)),
                Commit("Add a screen test", "red", {**product, path: render(lines)}),
            ]
            declaration = Declaration(
                f"the test method {method}", regions(path, lines, "d0"), {path}, frozenset({"no-assert"})
            )
            cases.append(
                Case(
                    f"C{len(cases) + 1:03d}",
                    f"Compose: {label}; imports: {import_style}",
                    commits,
                    [declaration],
                    kind="check" if counts else "no-check",
                )
            )
    return cases


# --------------------------------------------------------------------------
# Python, Dart and Rust histories
# --------------------------------------------------------------------------


@dataclass
class PlainTest:
    name: str
    n: int
    why: bool = False
    catches: bool = False
    quality: str = "ok"
    revision: int = 0


QUALITIES = ("ok", "ok", "ok", "no-assert", "self-compare", "const-truth", "guarded", "allowed")


def plain_test_lines(language: str, test: PlainTest) -> list:
    n = test.n + test.revision
    e = expected_value(n)
    comment = "#" if language == "python" else "//"
    lines = []
    if test.why:
        lines.append(f"{comment} why: the {test.name} value must stay stable")
    if test.catches:
        lines.append(f"{comment} catches: {test.name} returns a stale value")
    if test.quality == "allowed":
        lines.append(f"{comment} tq: allow no-assert completing without an error is the contract")
    if language == "python":
        body = {
            "ok": [f"assert value({n}) == {e}"],
            "no-assert": [f"value({n})"],
            "allowed": [f"value({n})"],
            "self-compare": [f"result = value({n})", "assert result == result"],
            "const-truth": [f"value({n})", "assert True"],
            "guarded": [f"for item in items({n}):", "    assert item > 0"],
        }[test.quality]
        if test.revision >= 2:
            body = [f"observed = value({n})"] + body
        return lines + [f"def test_{test.name}():"] + ["    " + text for text in body]
    if language == "dart":
        body = {
            "ok": [f"expect(value({n}), {e});"],
            "no-assert": [f"value({n});"],
            "allowed": [f"value({n});"],
            "self-compare": [f"final result = value({n});", "expect(result, result);"],
            "const-truth": [f"value({n});", "expect(true, isTrue);"],
            "guarded": [f"for (final item in items({n})) {{", "  expect(item, greaterThan(0));", "}"],
        }[test.quality]
        if test.revision >= 2:
            body = [f"final observed = value({n});"] + body
        return lines + [f"test('{test.name}', () {{"] + ["  " + text for text in body] + ["});"]
    body = {
        "ok": [f"assert_eq!(value({n}), {e});"],
        "no-assert": [f"value({n});"],
        "allowed": [f"value({n});"],
        "self-compare": [f"let result = value({n});", "assert_eq!(result, result);"],
        "const-truth": [f"value({n});", "assert!(true);"],
        "guarded": [f"for item in items({n}) {{", "    assert!(item > 0);", "}"],
    }[test.quality]
    if test.revision >= 2:
        body = [f"let observed = value({n});"] + body
    return lines + ["#[test]", f"fn {test.name}() {{"] + ["    " + text for text in body] + ["}"]


def plain_file(language: str, tests: list) -> str:
    if language == "python":
        out = ["from prod import items, value", ""]
        for test in tests:
            out += ["", *plain_test_lines(language, test), ""]
        return "\n".join(out).rstrip("\n") + "\n"
    if language == "dart":
        out = ["import 'package:test/test.dart';", "import 'package:app/prod.dart';", "", "void main() {"]
        for index, test in enumerate(tests):
            if index:
                out.append("")
            out += ["  " + text for text in plain_test_lines(language, test)]
        return "\n".join(out + ["}"]) + "\n"
    out = ["use app::{items, value};"]
    for test in tests:
        out += ["", *plain_test_lines(language, test)]
    return "\n".join(out) + "\n"


PLAIN_PATHS = {
    "python": ("tests/test_{w}.py", "pkg/tests/test_{w}.py", "test_{w}.py", "build/test_{w}.py", "target/tests/test_{w}.py"),
    "dart": ("test/{w}_test.dart", "test/unit/{w}_test.dart", "packages/core/test/{w}_test.dart", "build/test/{w}_test.dart"),
    "rust": ("tests/{w}.rs", "crates/core/tests/{w}.rs", "tests/{w}_checks.rs", "target/tests/{w}.rs"),
}  # fmt: skip
PLAIN_PRODUCT = {
    "python": ("prod.py", "def value(n):\n    return n * 2 + 1\n\n\ndef items(n):\n    return [n, n + REV]\n"),
    "dart": ("lib/prod.dart", "int value(int n) => n * 2 + 1;\n\nList<int> items(int n) => [n, n + REV];\n"),
    "rust": ("src/lib.rs", "pub fn value(n: i64) -> i64 {\n    n * 2 + 1\n}\n\npub fn items(n: i64) -> Vec<i64> {\n    vec![n, n + REV]\n}\n"),
}  # fmt: skip
TRAILERS = ("red", "red", "red", "red", "green", "green", None, "hardening", "bug-fix", "white-box")


class PlainHistory:
    """A repository of Python, Dart or Rust tests changed one commit at a time."""

    def __init__(self, language: str, key: str):
        self.language = language
        self.rng = random.Random(key)
        self.names = Names(key + ":names")
        self.state: dict = {}
        self.product = 1
        self.extra: dict = {}
        self.commits: list = []
        self.label = language
        self.mixed = False
        self.since = 0
        self.commit("Add the product", None)

    def tree(self) -> dict:
        path, text = PLAIN_PRODUCT[self.language]
        files = {path: text.replace("REV", str(self.product))}
        for name, tests in self.state.items():
            files[name] = plain_file(self.language, tests)
        files.update(self.extra)
        return files

    def commit(self, subject: str, trailer: str | None) -> None:
        self.commits.append(Commit(subject, trailer, self.tree()))

    def new_test(self, **fields) -> PlainTest:
        name = f"{self.names.word()}_{self.names.suffix()}"
        return PlainTest(name, self.names.number(), **fields)

    def new_path(self, index: int | None = None) -> str:
        options = PLAIN_PATHS[self.language]
        template = options[index] if index is not None else self.rng.choice(options)
        return template.format(w=f"{self.names.word()}_{self.names.suffix()}")

    def random_test(self) -> PlainTest:
        rng = self.rng
        return self.new_test(
            why=rng.random() < 0.5, catches=rng.random() < 0.4, quality=rng.choice(QUALITIES)
        )

    def random_step(self) -> None:
        rng = self.rng
        trailer = rng.choice(TRAILERS)
        options = ["add file", "product"]
        if self.state:
            options += ["add test", "edit", "annotate", "move", "move and rewrite", "drop", "add file"]
        step = rng.choice(options)
        if step == "add file":
            self.state[self.new_path()] = [self.random_test() for _ in range(rng.randrange(1, 4))]
        elif step == "product":
            self.product += 1
        else:
            path = rng.choice(sorted(self.state))
            tests = self.state[path]
            if step == "add test":
                tests.append(self.random_test())
            elif step == "edit":
                target = rng.choice(tests)
                target.revision += 1
                if rng.random() < 0.4:
                    target.quality = rng.choice(QUALITIES)
            elif step == "annotate":
                target = rng.choice(tests)
                target.why, target.catches = True, rng.random() < 0.7
            elif step == "move":
                self.state[self.new_path()] = self.state.pop(path)
            elif step == "move and rewrite":
                rng.choice(tests).revision += 2
                self.state[self.new_path()] = self.state.pop(path)
            elif step == "drop":
                if len(tests) > 1:
                    tests.pop(rng.randrange(len(tests)))
                else:
                    del self.state[path]
        self.commit(f"Change: {step}", trailer)


def scripted_histories(language: str, key: str) -> list:
    histories = []

    def start(name: str) -> PlainHistory:
        history = PlainHistory(language, f"{key}:{name}")
        history.label = f"{language}: {name}"
        histories.append(history)
        return history

    h = start("old test edited, then moved and rewritten")
    old_path = h.new_path(0)
    h.state[old_path] = [h.new_test()]
    h.commit("Add an old test", None)
    h.since = len(h.commits) - 1
    h.state[old_path][0].revision = 1
    h.commit("Edit the old test", None)
    h.state[old_path][0].revision = 3
    h.state[h.new_path(0)] = h.state.pop(old_path)
    h.commit("Move the file and rewrite the test", "red")

    h = start("fourteen noted tests in one commit")
    h.state[h.new_path(0)] = [h.new_test(why=True, catches=True) for _ in range(14)]
    h.commit("Add many tests", "red")

    h = start("added, then moved unchanged")
    path = h.new_path(0)
    h.state[path] = [h.new_test(), h.new_test(why=True)]
    h.commit("Add tests", "red")
    h.state[h.new_path(1)] = h.state.pop(path)
    h.commit("Move the tests", "green")

    h = start("old test loses its check")
    path = h.new_path(0)
    h.state[path] = [h.new_test()]
    h.commit("Add an old test", None)
    h.since = len(h.commits) - 1
    h.state[path][0].quality = "no-assert"
    h.commit("Rewrite the test", "red")

    h = start("every weakness, then notes")
    path = h.new_path(0)
    h.state[path] = [h.new_test(quality=q) for q in ("ok", "no-assert", "self-compare", "const-truth", "guarded", "allowed")]
    h.commit("Add weak tests", "red")
    for test in h.state[path]:
        test.why = True
    h.commit("Explain the tests", "green")

    h = start("added in an output-named directory")
    h.state[h.new_path(len(PLAIN_PATHS[language]) - 1)] = [h.new_test(), h.new_test(quality="no-assert")]
    h.commit("Add tests", "red")
    return histories


def plain_histories(rng: random.Random) -> list:
    histories = []
    for language in ("python", "dart", "rust"):
        histories += scripted_histories(language, f"{SEED}:{language}")
        for index in range(10):
            history = PlainHistory(language, f"{SEED}:{language}:random:{index}")
            history.label = f"{language}: random history {index}"
            for _ in range(history.rng.randrange(4, 8)):
                history.random_step()
            histories.append(history)
    # The same Python histories with Kotlin or Java files added beside them.
    jvm_extras = {
        "a noted Kotlin test": (
            "src/test/kotlin/ex/NotedTest.kt",
            "package ex\n\nimport org.junit.Assert.assertEquals\nimport org.junit.Test\n\nclass NotedTest {\n"
            "    // why: totals must stay stable\n    // catches: total drops a term\n    @Test\n"
            "    fun total() {\n        assertEquals(7, Subject.value(3))\n    }\n}\n",
        ),
        "a Kotlin test without notes": (
            "src/test/kotlin/ex/BareTest.kt",
            "package ex\n\nimport org.junit.Assert.assertEquals\nimport org.junit.Test\n\nclass BareTest {\n"
            "    @Test\n    fun total() {\n        assertEquals(7, Subject.value(3))\n    }\n}\n",
        ),
        "an unreadable Kotlin production file": (
            "src/main/kotlin/ex/Product.kt",
            "package ex\n\nfun probe() {\n    val e = failure<Exception> { open() }\n}\n",
        ),
        "an unreadable Kotlin test file": (
            "src/test/kotlin/ex/BrokenTest.kt",
            "package ex\n\nimport org.junit.Test\n\nclass BrokenTest {\n    @Test\n    fun broken( {\n    }\n}\n",
        ),
        "a Java test without notes": (
            "src/test/java/ex/BareJavaTest.java",
            "package ex;\n\nimport org.junit.jupiter.api.Test;\nimport static org.junit.jupiter.api.Assertions.assertEquals;\n\n"
            "class BareJavaTest {\n    @Test\n    void total() {\n        assertEquals(7, Subject.value(3));\n    }\n}\n",
        ),
    }
    for label, (path, text) in jvm_extras.items():
        for index in range(2):
            history = PlainHistory("python", f"{SEED}:mixed:{label}:{index}")
            history.label = f"python beside {label}, history {index}"
            history.mixed = True
            history.state[history.new_path(0)] = [history.new_test(), history.new_test(quality="no-assert")]
            history.extra[path] = text
            history.commit("Add Python tests and a JVM file", "red")
            for _ in range(history.rng.randrange(2, 5)):
                history.random_step()
            histories.append(history)
    return histories


def is_jvm(path) -> bool:
    return str(path or "").endswith(JVM_SUFFIXES)


def lint_view(result: tuple, repo: Path, mixed: bool):
    code, out, _ = result
    try:
        data = json.loads(out)
    except ValueError:
        return ("unreadable", code, out.strip())
    rows = set()
    for name in ("findings", "suppressed"):
        for row in data.get(name, []):
            # The frozen baseline predates these advisories; gating and existing rules must still match.
            if row.get("level") == "advisory" and row.get("rule") in NEW_ADVISORIES:
                continue
            path = relative(row.get("path"), repo)
            if not (mixed and is_jvm(path)):
                rows.add((name, path, row.get("line"), row.get("rule"), row.get("level")))
    for row in data.get("skipped", []):
        path = relative(row.get("path"), repo)
        if not (mixed and is_jvm(path)):
            rows.add(("skipped", path, None, row.get("rule"), row.get("reason")))
    return (None if mixed else code, tuple(sorted(rows, key=repr)))


def ledger_view(code: int, ledger: Path, mixed: bool):
    events = []
    if ledger.exists():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            test = str(event.get("test", ""))
            if mixed and is_jvm(test.split("::")[0]):
                continue
            events.append(
                (
                    event.get("event"), test, event.get("phase"), event.get("claim"),
                    tuple(event.get("catches") or ()), event.get("reason"), event.get("loosened"),
                    event.get("checks_before"), event.get("checks_after"),
                )  # fmt: skip
            )
    return (None if mixed else code, tuple(sorted(events, key=repr)))


def catches_view(result: tuple, repo: Path, mixed: bool):
    code, out, _ = result
    try:
        data = json.loads(out)
    except ValueError:
        return ("unreadable", code, out.strip())
    rows = []
    for row in data if isinstance(data, list) else []:
        path = relative(row.get("path"), repo)
        if not (mixed and is_jvm(path)):
            rows.append((path, row.get("line"), row.get("test"), row.get("description"), row.get("status")))
    return (None if mixed else code, tuple(sorted(rows, key=repr)))


def name_reuse_histories(rng: random.Random) -> list:
    """An old test is renamed with its body unchanged; a red commit then adds a different test under the old name."""
    histories = []
    for language in ("python", "dart", "rust"):
        for index in range(14):
            history = PlainHistory(language, f"{SEED}:{language}:reuse:{index}")
            draw = history.rng
            reported = index == 0  # exactly the history review r4 reported
            path = history.new_path(0 if reported else None)
            old = history.new_test(why=not reported and draw.random() < 0.3)
            others = [] if reported else [history.random_test() for _ in range(draw.randrange(0, 3))]
            history.state[path] = [old] + others
            history.commit("Add an old test", None)
            history.since = len(history.commits) - 1
            together = not reported and draw.random() < 0.3
            trailer = None if reported else draw.choice((None, None, "green", "red"))
            old_name = old.name
            old.name = f"{history.names.word()}_{history.names.suffix()}"
            if not together:
                history.commit("Rename the old test, body unchanged", trailer)
            quality = "ok" if reported else draw.choice(("ok", "ok", "no-assert"))
            fresh = PlainTest(old_name, history.names.number(), quality=quality)
            target = path
            if not reported and draw.random() < 0.2:
                target = history.new_path()
                history.state[target] = []
            tests = history.state[target]
            tests.insert(len(tests) if reported else draw.randrange(len(tests) + 1), fresh)
            history.commit("Add a different test under the old name", "red")
            if not reported and draw.random() < 0.3:
                history.product += 1
                history.commit("Change the product", "green")
            shape = "the reported shape" if reported else ("renamed and added in one commit" if together else "varied")
            history.label = f"{language}: reused test name, history {index} ({shape})"
            histories.append(history)
    return histories


# --------------------------------------------------------------------------
# Cases built from a specification of their own
# --------------------------------------------------------------------------


def build_case(spec, name: str) -> Case:
    if isinstance(spec, DeclSpec):
        return build_declaration_case(spec, name)
    return spec.build(name)


def toward(spec, defaults: dict):
    """Simpler neighbours of a specification: the same case without its seed, then one field at a time."""
    yield replace(spec, salt=0)
    for name, default in defaults.items():
        if getattr(spec, name) != default:
            yield replace(spec, **{name: default})


def joined(blocks: list) -> list:
    """Blocks of lines with one empty line between them."""
    out: list = []
    for block in (block for block in blocks if block):
        out += (plain("") if out else []) + block
    return out


# --------------------------------------------------------------------------
# Empty test bodies, with and without a title about not throwing
# --------------------------------------------------------------------------

# docs/rules.md, `no-crash`: "completes without throwing, panicking, crashing, or hanging", and the
# example names `does_not_raise`, `does_not_panic` and "does not throw".
NO_THROW_VERBS = ("throw", "raise", "panic", "crash", "hang")
GERUNDS = {"throw": "throwing", "raise": "raising", "panic": "panicking", "crash": "crashing", "hang": "hanging"}
EMPTY_TITLES = ("does not", "completes without", "bare", "ordinary")
EMPTY_BODIES = ("braces with a space", "braces", "braces on two lines", "comment only", "unit expression")
EMPTY_FRAMEWORKS = (
    ("JUnit 4", "kt"), ("JUnit 4", "java"), ("JUnit 5", "kt"), ("JUnit 5", "java"),
    ("kotlin.test", "kt"), ("TestNG", "kt"), ("TestNG", "java"),
)  # fmt: skip
NAMINGS = ("camel", "snake", "backtick", "display name")
VERDICT_RULES = frozenset({"no-assert", "no-crash"})
TRACEBACK = "Traceback (most recent call last)"


def empty_block(head: str, body: str) -> list:
    """An empty block after `head`."""
    if body == "braces with a space":
        return [f"{head} {{ }}"]
    if body == "braces":
        return [f"{head} {{}}"]
    if body == "braces on two lines":
        return [f"{head} {{", "}"]
    if body == "comment only":
        return [f"{head} {{", "    // nothing to set up", "}"]
    return [f"{head} = Unit"]


def empty_registration(style: dict, title: str, body: str, supply: str) -> list:
    leaf = style["leaf"]
    if supply == "inline":
        return empty_block(f'"{title}"' if leaf is None else f'{leaf}("{title}")', body)
    opener = f'"{title}"(' if leaf is None else f'{leaf}("{title}", '
    block = empty_block("", body)
    return [opener + block[0].strip() + (")" if len(block) == 1 else "")] + block[1:-1] + (
        [block[-1] + ")"] if len(block) > 1 else []
    )


def camel_words(text: str) -> str:
    words = text.split()
    return words[0] + "".join(word.capitalize() for word in words[1:])


@dataclass(frozen=True)
class EmptySpec:
    family: str  # kotest | annotated
    style: str = "FunSpec"
    framework: str = "JUnit 4"
    language: str = "kt"
    title: str = "bare"
    verb: str = "throw"
    naming: str = "camel"
    body: str = "braces with a space"
    supply: str = "inline"
    noted: bool = False
    companion: bool = False
    layout: str = DEFAULT_LAYOUT
    salt: int = 0

    def canonical(self) -> "EmptySpec":
        changes: dict = {}
        if self.title == "ordinary":
            changes["verb"] = "throw"
        if self.family == "kotest":
            changes.update(framework="JUnit 4", language="kt", naming="camel")
        else:
            changes.update(style="FunSpec", supply="inline")
        return replace(self, **changes)

    def valid(self) -> bool:
        if self.family == "kotest":
            return self.body != "unit expression"
        if (self.framework, self.language) not in EMPTY_FRAMEWORKS:
            return False
        if self.language == "java" and (self.naming == "backtick" or self.body == "unit expression"):
            return False
        return self.naming != "display name" or self.framework == "JUnit 5"

    def title_text(self, names: Names) -> str:
        subject = f"parsing a {names.word()}"
        if self.title == "does not":
            return f"{subject} does not {self.verb}"
        if self.title == "completes without":
            return f"{subject} completes without {GERUNDS[self.verb]}"
        if self.title == "bare":
            return f"does not {self.verb}"
        return names.phrase()

    def describe(self) -> str:
        if self.family == "kotest":
            form = [f"Kotest {self.style}", f"callback: {self.supply}"]
        else:
            form = [f"{self.framework} ({self.language})", f"name: {self.naming}"]
        wording = {
            "does not": f"... does not {self.verb}", "completes without": f"... completes without {GERUNDS[self.verb]}",
            "bare": f"does not {self.verb}", "ordinary": "an ordinary title",
        }[self.title]  # fmt: skip
        form += [f"title: {wording}", f"empty body: {self.body}"]
        form.append("noted" if self.noted else "no notes")
        if self.companion:
            form.append("beside a noted test with a check")
        form.append(self.layout)
        return "; ".join(form)

    def simpler(self):
        yield from toward(
            self,
            {
                "companion": False, "noted": False, "layout": DEFAULT_LAYOUT, "body": "braces with a space",
                "supply": "inline", "naming": "camel", "title": "bare", "verb": "throw", "language": "kt",
                "style": "FunSpec", "framework": "JUnit 4",
            },
        )  # fmt: skip
        if self.style not in ("FunSpec", "StringSpec"):
            yield replace(self, style="StringSpec")

    def build(self, name: str) -> Case:
        names = Names(f"{SEED}:{self.salt}:empty")
        title = self.title_text(names)
        notes, companion_notes = note_lines(names), note_lines(names)
        n = names.number()
        above = plain(notes["why"], notes["catches"]) if self.noted else []
        package = DEFAULT_PACKAGE
        java = self.language == "java"
        layout = self.layout.replace("/kotlin", "/java") if java else self.layout
        if self.family == "kotest":
            style = kotest_style(DeclSpec("kotest", style=self.style), names)
            imports = {f"import io.kotest.core.spec.style.{style['class']}"}
            test = tagged(above + plain(*empty_registration(style, title, self.body, self.supply)), "d0")
            body = kotest_container(test, style["containers"], names)
            if self.companion:
                imports.add("import io.kotest.matchers.shouldBe")
                inner = plain(
                    companion_notes["why"], companion_notes["catches"],
                    f"Subject.value({n}) shouldBe {expected_value(n)}",
                )  # fmt: skip
                other = kotest_leaf(style, f'"{names.phrase()}"', True, "inline", inner, [], "")
                body = body + kotest_container(other, style["containers"], names)
            class_name = names.pascal() + "Spec"
            section = plain(f"class {class_name} : {style['class']}({{") + shift(body) + plain("})")
            lines = kotlin_file(package, imports, [section])
            label = f'the empty registration titled "{title}"'
        else:
            framework = FRAMEWORKS[self.framework]
            end = ";" if java else ""
            imports = {f"import {framework['package']}.Test{end}"}
            method = {
                "camel": camel_words(title), "snake": title.replace(" ", "_"), "backtick": f"`{title}`",
                "display name": names.camel("covers"),
            }[self.naming]  # fmt: skip
            annotations = []
            if self.naming == "display name":
                annotations.append(f'@DisplayName("{title}")')
                imports.add(f"import org.junit.jupiter.api.DisplayName{end}")
            annotations.append("@Test")
            public = "public " if framework.get("public") else ""
            head = f"{public}void {method}()" if java else f"fun {method}()"
            members = [tagged(above + plain(*annotations, *empty_block(head, self.body)), "d0")]
            if self.companion:
                imports.add(f"import static {framework['check']};" if java else f"import {framework['check']}")
                e = expected_value(n)
                call = f"assertEquals(Subject.value({n}), {e})" if framework.get("actual_first") else f"assertEquals({e}, Subject.value({n}))"
                opener = f"{public}void {names.camel()}() {{" if java else f"fun {names.camel()}() {{"
                members.append(
                    plain(companion_notes["why"], companion_notes["catches"], "@Test", opener, f"    {call}{end}", "}")
                )
            class_name = names.pascal() + "Test"
            section = plain(f"{public if java else ''}class {class_name} {{") + shift(joined(members)) + plain("}")
            lines = (java_file if java else kotlin_file)(package, imports, [section])
            label = f"the empty test method {method}"
        path = f"{layout}/{package}/{class_name}.{'java' if java else 'kt'}"
        product = product_tree(DeclSpec("annotated", layout=self.layout, language=self.language, package=package))
        commits = [
            Commit("Add the subject", None, dict(product)),
            Commit("Add an empty test", "red", {**product, path: render(lines)}),
        ]
        declaration = Declaration(
            label, regions(path, lines, "d0"), {path}, NOTE_RULES, notes["token"] if self.noted else None
        )
        return Case(
            name, self.describe(), commits, [declaration], kind="empty", spec=self,
            commands="tq lint --since <commit 0> --json; tq lint PATH --json; tq lint . --json;"
            " tq catches --json; tq log record --since <commit 0>",
            extra={"path": path, "ordinary": self.title == "ordinary", "noted": self.noted},
        )  # fmt: skip


def empty_specs(rng: random.Random) -> list:
    specs: list = []

    def add(spec: EmptySpec) -> None:
        if spec.language == "java" and spec.naming == "backtick":
            spec = replace(spec, naming="snake")
        if spec.naming == "display name" and spec.framework != "JUnit 5":
            spec = replace(spec, naming="camel")
        if spec.body == "unit expression" and (spec.family == "kotest" or spec.language == "java"):
            spec = replace(spec, body="braces")
        spec = spec.canonical()
        if spec.valid() and spec not in specs:
            specs.append(spec)

    def setting() -> dict:
        return {
            "noted": rng.random() < 0.3, "companion": rng.random() < 0.3, "layout": rng.choice(STANDARD_LAYOUTS),
        }  # fmt: skip

    titles = [(title, verb) for title in EMPTY_TITLES[:3] for verb in NO_THROW_VERBS] + [("ordinary", "throw")]
    for style in KOTEST:
        for title, verb in titles:
            add(
                EmptySpec(
                    "kotest", style=style, title=title, verb=verb, body=rng.choice(EMPTY_BODIES[:4]),
                    supply=rng.choice(("inline", "inline", "parenthesised lambda")), **setting(),
                )  # fmt: skip
            )
        for body in EMPTY_BODIES[:4]:
            for supply in ("inline", "parenthesised lambda"):
                title, verb = rng.choice(titles)
                add(EmptySpec("kotest", style=style, title=title, verb=verb, body=body, supply=supply, **setting()))
    for framework, language in EMPTY_FRAMEWORKS:
        for title, verb in titles:
            add(
                EmptySpec(
                    "annotated", framework=framework, language=language, title=title, verb=verb,
                    naming=rng.choice(NAMINGS), body=rng.choice(EMPTY_BODIES), **setting(),
                )  # fmt: skip
            )
        for body in EMPTY_BODIES:
            for naming in NAMINGS:
                title, verb = rng.choice(titles)
                add(
                    EmptySpec(
                        "annotated", framework=framework, language=language, title=title, verb=verb,
                        naming=naming, body=body, **setting(),
                    )  # fmt: skip
                )
    return [replace(spec, salt=300000 + index) for index, spec in enumerate(specs)]


# --------------------------------------------------------------------------
# Unreadable files by source set, path spelling and checkout location
# --------------------------------------------------------------------------

TEST_SETS = (
    "test", "androidTest", "testDomain", "integrationTest", "commonTest", "jvmTest",
    "androidUnitTest", "testSubdomain", "domainTest",
)  # fmt: skip
PRODUCTION_SETS = ("main", "jvmMain", "commonMain", "androidMain", "desktopMain")
# Module directories. Three of them sit under a directory called `src` and end in "main".
TEST_MODULES = ("", "app", "src/domain", "a/src/domain", "core/src/remain", "libs/src/subdomain")
PRODUCTION_MODULES = ("", "app", "shared", "a/src/domain")
CHECKOUTS = {
    "plain": "",
    "under src/main": "src/main/work",
    "under src/jvmMain": "src/jvmMain/kotlin/work",
    "under src/test": "src/test/work",
}
BREAKS = ("unclosed parameter list", "dangling operator", "unclosed call")
TEST_CONTENTS = ("qualified annotation", "imported annotation", "kotest spec", "helper only")
PRODUCTION_CONTENTS = ("plain", "in-source check")


def broken_function(language: str, form: str, name: str, fixed: bool) -> list:
    """A function that no Kotlin or Java parser accepts, or the same function repaired."""
    java = language == "java"
    opener = f"void {name}() {{" if java else f"fun {name}() {{"
    if form == "unclosed parameter list":
        return [opener if fixed else opener.replace("()", "("), "}"]
    if form == "dangling operator":
        statement = ("int total = 3 + 4;" if fixed else "int total = 3 +;") if java else (
            "val total = 3 + 4" if fixed else "val total = 3 +"
        )
    else:
        statement = ("int total = Math.max(3, 4);" if fixed else "int total = Math.max(3, 4;") if java else (
            "val total = listOf(3, 4)" if fixed else "val total = listOf(3, 4"
        )
    return [opener, "    " + statement, "}"]


@dataclass(frozen=True)
class PathSpec:
    role: str  # test set | production set
    module: str = ""
    source_set: str = "test"
    language: str = "kt"
    content: str = "qualified annotation"
    broken: str = "unclosed parameter list"
    note: bool = False
    checkout: str = "plain"
    history: str = "add"  # add | readable, then broken
    salt: int = 0

    def canonical(self) -> "PathSpec":
        return self

    def valid(self) -> bool:
        if self.role == "test set":
            if self.source_set not in TEST_SETS or self.content not in TEST_CONTENTS:
                return False
            if self.content == "kotest spec" and self.language != "kt":
                return False
            return not (self.note and self.content == "helper only")
        return self.source_set in PRODUCTION_SETS and self.content in PRODUCTION_CONTENTS

    def directory(self) -> str:
        prefix = f"{self.module}/" if self.module else ""
        return f"{prefix}src/{self.source_set}/{'java' if self.language == 'java' else 'kotlin'}/{DEFAULT_PACKAGE}"

    def describe(self) -> str:
        return "; ".join(
            [
                f"{self.role}: {self.directory()}/ ({self.language})",
                f"content: {self.content}",
                f"broken by: {self.broken}",
                "with a catches note" if self.note else "no note",
                f"checkout: {self.checkout}",
                f"history: {self.history}",
            ]
        )

    def simpler(self):
        first_set = "test" if self.role == "test set" else "main"
        first_content = "qualified annotation" if self.role == "test set" else "plain"
        yield from toward(
            self,
            {
                "checkout": "plain", "history": "add", "module": "", "source_set": first_set,
                "broken": BREAKS[0], "content": first_content, "language": "kt", "note": False,
            },
        )  # fmt: skip

    def text(self, names_key: str, fixed: bool) -> tuple:
        names = Names(names_key)
        java = self.language == "java"
        end = ";" if java else ""
        stem, method, word = names.pascal(), names.camel(), names.word()
        token = f"lost {names.word()} {names.suffix()}"
        note = [f"// why: the {word} must stay consistent for callers", f"// catches: {token}"] if self.note else []
        function = broken_function(self.language, self.broken, method, fixed)
        head = [f"package {DEFAULT_PACKAGE}{end}", ""]
        content = self.content
        if content in ("qualified annotation", "imported annotation", "in-source check"):
            qualified = "org.junit.jupiter.api.Test" if java else "org.junit.Test"
            marker = f"@{qualified}"
            if content == "imported annotation":
                head += [f"import {qualified}{end}", ""]
                marker = "@Test"
            class_name = stem + ("SelfCheck" if content == "in-source check" else "Test")
            lines = head + [f"class {class_name} {{"] + ["    " + line for line in note + [marker] + function] + ["}"]
        elif content == "kotest spec":
            class_name = stem + "Spec"
            head += ["import io.kotest.core.spec.style.FunSpec", "import io.kotest.matchers.shouldBe", ""]
            test = note + [f'test("keeps {word}") {{', "    (1 + 2) shouldBe 3", "}"]
            lines = head + [f"class {class_name} : FunSpec({{"] + ["    " + line for line in test] + ["})", ""]
            lines += ["private " + function[0]] + function[1:]
        elif content == "helper only":
            class_name = stem + "Support"
            opener = f"final class {class_name} {{" if java else f"object {class_name} {{"
            lines = head + [opener] + ["    " + line for line in function] + ["}"]
        else:
            class_name = stem + "Rules"
            lines = head + [f"class {class_name} {{"] + ["    " + line for line in note + function] + ["}"]
        path = f"{self.directory()}/{class_name}.{'java' if java else 'kt'}"
        return path, "\n".join(lines) + "\n", token

    def build(self, name: str) -> Case:
        key = f"{SEED}:{self.salt}:path"
        path, broken, token = self.text(key, False)
        readme = {"README.md": "demo\n"}
        if self.history == "add":
            commits = [
                Commit("Start", None, dict(readme)),
                Commit("Add a file that cannot be read", "red", {**readme, path: broken}),
            ]
        else:
            commits = [
                Commit("Start", None, {**readme, path: self.text(key, True)[1]}),
                Commit("Break the file", "red", {**readme, path: broken}),
            ]
        return Case(
            name, self.describe(), commits, kind="path", spec=self,
            commands="tq lint with the path spelled each way named below; tq lint --since <commit 0> --json;"
            " tq catches --json. The checkout is at <scratch>/" + (CHECKOUTS[self.checkout] or "<directory>"),
            extra={
                "path": path, "test_set": self.role == "test set", "note": self.note, "module": self.module,
                "checkout": CHECKOUTS[self.checkout], "set": self.source_set, "token": token,
            },
        )  # fmt: skip


def path_specs(rng: random.Random) -> list:
    specs: list = []

    def add(spec: PathSpec) -> None:
        if spec.content == "kotest spec" and spec.language != "kt":
            spec = replace(spec, content="imported annotation")
        if spec.content == "helper only":
            spec = replace(spec, note=False)
        if spec.valid() and spec not in specs:
            specs.append(spec)

    def setting() -> dict:
        return {
            "broken": rng.choice(BREAKS), "note": rng.random() < 0.5,
            "checkout": rng.choice(("plain", "plain", "plain", *CHECKOUTS)),
            "history": rng.choice(("add", "add", "readable, then broken")),
        }  # fmt: skip

    for role, modules, sets, contents in (
        ("test set", TEST_MODULES, TEST_SETS, TEST_CONTENTS),
        ("production set", PRODUCTION_MODULES, PRODUCTION_SETS, PRODUCTION_CONTENTS),
    ):
        for module in modules:
            for source_set in sets:
                for language in ("kt", "java"):
                    add(PathSpec(role, module, source_set, language, rng.choice(contents), **setting()))
        for content in contents:
            for broken in BREAKS:
                for language in ("kt", "java"):
                    for note in (False, True):
                        add(
                            PathSpec(
                                role, rng.choice(modules), rng.choice(sets), language, content, broken, note,
                                rng.choice(tuple(CHECKOUTS)), rng.choice(("add", "readable, then broken")),
                            )  # fmt: skip
                        )
        for checkout in CHECKOUTS:
            for source_set in sets:
                chosen = dict(setting(), checkout=checkout)
                add(PathSpec(role, rng.choice(modules), source_set, rng.choice(("kt", "java")), rng.choice(contents), **chosen))
    return [replace(spec, salt=400000 + index) for index, spec in enumerate(specs)]


# --------------------------------------------------------------------------
# Helper code around an ordinary JUnit or kotlin.test test
# --------------------------------------------------------------------------

# name: (expression, imports, declarations it needs). `§` becomes a tag unique to the file.
KOTLIN_NOISE = {
    "string let": ('"a".let { it }', (), ()),
    "string forEach": ('"ab".forEach { println(it) }', (), ()),
    "string also": ('"a".also { println(it) }', (), ()),
    "string run": ('"ab".run { length }', (), ()),
    "string apply": ('"ab".apply { println(length) }', (), ()),
    "string split and map": ('"a,b".split(",").map { it.trim() }', (), ()),
    "with a string": ('with("ab") { length }', (), ()),
    "list of strings forEach": ('listOf("a", "b").forEach { println(it) }', (), ()),
    "map of pairs": ('mapOf("a" to 1, "b" to 2).map { it.key }', (), ()),
    "buildList": ("buildList { add(1) }", (), ()),
    "repeat": ("repeat(2) { println(it) }", (), ()),
    "receiver and": (
        "query§.and { true }", (),
        ("private class Query§ {", "    fun and(block: () -> Boolean): Query§ = this", "}", "", "private val query§ = Query§()"),
    ),
    "receiver include": (
        'dir§.include("*.kt")', (),
        ("private class Tree§ {", "    fun include(pattern: String): Tree§ = this", "}", "", "private val dir§ = Tree§()"),
    ),
    "Turbine test": (
        "runBlocking { state§.test { awaitItem() } }",
        ("app.cash.turbine.test", "kotlinx.coroutines.flow.MutableStateFlow", "kotlinx.coroutines.runBlocking"),
        ("private val state§ = MutableStateFlow(1)",),
    ),
    "Mockito whenever then": (
        "whenever(repo§.load()).then { 3 }", ("org.mockito.kotlin.mock", "org.mockito.kotlin.whenever"),
        ("private interface Repo§ {", "    fun load(): Int", "}", "", "private val repo§: Repo§ = mock()"),
    ),
    "given block, declared in the file": (
        "given { stock§.size }", (),
        ("private fun <R> given(block: () -> R): R = block()", "", "private val stock§ = listOf(1, 2)"),
    ),
    "given block, imported": ("given { stock§.size }", ("com.acme.bdd.given",), ("private val stock§ = listOf(1, 2)",)),
}  # fmt: skip
# Calls that nobody could read as an assertion: safe inside a test body that has no check.
PLAIN_KOTLIN_NOISE = frozenset(list(KOTLIN_NOISE)[:13])
SPEC_MEMBER_NAMES = (
    "test", "should", "context", "describe", "it", "then", "given", "feature", "scenario",
    "xtest", "xdescribe", "include",
)  # fmt: skip
for _member in SPEC_MEMBER_NAMES:
    _probe = (
        "private class Probe§ {", f"    fun {_member}(block: () -> Int): Int = block()", "",
        f"    fun {_member}(label: String, block: () -> Int): Int = block()", "}", "", "private val probe§ = Probe§()",
    )  # fmt: skip
    KOTLIN_NOISE[f"receiver {_member} with a block"] = (f"probe§.{_member} {{ 1 }}", (), _probe)
    KOTLIN_NOISE[f"receiver {_member} with a label and a block"] = (f'probe§.{_member}("label") {{ 1 }}', (), _probe)
KOTLIN_PLACEMENTS = (
    "private method", "expression method", "top-level function", "property initialiser",
    "top-level property", "set-up method", "companion object", "inside the test body",
)  # fmt: skip

_JAVA_LOAD = ("private static int load§() {", "    return 3;", "}")
_JAVA_REPO = ("interface Repo§ {", "    int load();", "}", "", "private final Repo§ repo§ = mock(Repo§.class);")
# name: (expression, imports, members it needs, whether the expression has no value)
JAVA_NOISE = {
    "stream map": ('java.util.List.of("a", "b").stream().map(s -> s.trim()).count()', (), (), False),
    "list forEach": ('java.util.List.of("a", "b").forEach(v -> System.out.println(v))', (), (), True),
    "optional map": ('java.util.Optional.of("a").map(s -> s.length())', (), (), False),
    "executor submit": ("java.util.concurrent.ForkJoinPool.commonPool().submit(() -> load§())", (), _JAVA_LOAD, False),
    "thread": ("new Thread(() -> load§()).start()", (), _JAVA_LOAD, True),
    "future then": (
        "future§.then(() -> load§())", (),
        _JAVA_LOAD + (
            "", "static final class Promise§ {", "    Promise§ then(Runnable next) {", "        return this;", "    }", "}",
            "", "private final Promise§ future§ = new Promise§();",
        ),
        False,
    ),
    "receiver and": (
        "query§.and(() -> true)", (),
        (
            "static final class Query§ {", "    Query§ and(java.util.function.BooleanSupplier next) {",
            "        return this;", "    }", "}", "", "private final Query§ query§ = new Query§();",
        ),
        False,
    ),
    "receiver include": (
        'dir§.include("*.kt")', (),
        (
            "static final class Tree§ {", "    Tree§ include(String pattern) {", "        return this;", "    }", "}",
            "", "private final Tree§ dir§ = new Tree§();",
        ),
        False,
    ),
    "Mockito when then": (
        "when(repo§.load()).then(invocation -> 3)", ("static org.mockito.Mockito.mock", "static org.mockito.Mockito.when"),
        _JAVA_REPO, False,
    ),
    "BDD given": (
        "given(repo§.load()).willReturn(3)", ("static org.mockito.BDDMockito.given", "static org.mockito.Mockito.mock"),
        _JAVA_REPO, False,
    ),
}  # fmt: skip
PLAIN_JAVA_NOISE = frozenset(list(JAVA_NOISE)[:8])
for _member in SPEC_MEMBER_NAMES[:9]:
    _probe = (
        "static final class Probe§ {", f"    int {_member}(java.util.function.IntSupplier block) {{",
        "        return block.getAsInt();", "    }", "",
        f"    int {_member}(String label, java.util.function.IntSupplier block) {{",
        "        return block.getAsInt();", "    }", "}", "", "private final Probe§ probe§ = new Probe§();",
    )  # fmt: skip
    JAVA_NOISE[f"receiver {_member} with a block"] = (f"probe§.{_member}(() -> 1)", (), _probe, False)
    JAVA_NOISE[f"receiver {_member} with a label and a block"] = (f'probe§.{_member}("label", () -> 1)', (), _probe, False)
JAVA_PLACEMENTS = ("private method", "field initialiser", "set-up method", "inside the test body")
NOISE_FINDINGS = ("notes missing", "no check", "clean")
SET_UP = {
    "JUnit 4": ("org.junit.Before", "@Before"),
    "JUnit 5": ("org.junit.jupiter.api.BeforeEach", "@BeforeEach"),
    "kotlin.test": ("kotlin.test.BeforeTest", "@BeforeTest"),
    "TestNG": ("org.testng.annotations.BeforeMethod", "@BeforeMethod"),
}
# TestNG is left out: README does not list it as checked, and tq gates its tests as not inventoried.
NOISE_FRAMEWORKS = {"kt": ("JUnit 4", "JUnit 5", "kotlin.test"), "java": ("JUnit 4", "JUnit 5")}


@dataclass(frozen=True)
class NoiseSpec:
    framework: str = "JUnit 4"
    language: str = "kt"
    noise: str = "string let"
    placement: str = "private method"
    finding: str = "notes missing"
    assertion: str = "framework"  # framework | kotest matchers
    layout: str = DEFAULT_LAYOUT
    salt: int = 0

    def canonical(self) -> "NoiseSpec":
        if self.finding == "no check" or self.language == "java":
            return replace(self, assertion="framework")
        return self

    def valid(self) -> bool:
        java = self.language == "java"
        table = JAVA_NOISE if java else KOTLIN_NOISE
        if self.framework not in NOISE_FRAMEWORKS[self.language] or self.noise not in table:
            return False
        if self.placement not in (JAVA_PLACEMENTS if java else KOTLIN_PLACEMENTS):
            return False
        if java and table[self.noise][3] and self.placement == "field initialiser":
            return False
        harmless = PLAIN_JAVA_NOISE if java else PLAIN_KOTLIN_NOISE
        if self.finding == "no check" and self.placement == "inside the test body" and self.noise not in harmless:
            return False
        return True

    def describe(self) -> str:
        table = JAVA_NOISE if self.language == "java" else KOTLIN_NOISE
        finding = {
            "notes missing": "the test has a check and no notes",
            "no check": "the test has notes and no check",
            "clean": "the test has notes and a check",
        }[self.finding]
        form = [
            f"{self.framework} ({self.language})",
            f"helper code: {table[self.noise][0].replace('§', '')}",
            f"placed: {self.placement}",
            finding,
        ]
        if self.assertion != "framework":
            form.append("the check is a Kotest matcher")
        form.append(self.layout)
        return "; ".join(form)

    def simpler(self):
        yield from toward(
            self,
            {
                "layout": DEFAULT_LAYOUT, "assertion": "framework", "placement": "private method",
                "framework": "JUnit 4", "noise": "string let" if self.language == "kt" else "stream map",
            },
        )  # fmt: skip

    def build(self, name: str) -> Case:
        names = Names(f"{SEED}:{self.salt}:noise")
        tag = names.suffix().capitalize()
        java = self.language == "java"
        end = ";" if java else ""
        framework = FRAMEWORKS[self.framework]
        entry = (JAVA_NOISE if java else KOTLIN_NOISE)[self.noise]
        expression = entry[0].replace("§", tag)
        support = plain(*(line.replace("§", tag) for line in entry[2])) if entry[2] else []
        package = "com/acme/" + names.word()
        layout = self.layout.replace("/kotlin", "/java") if java else self.layout
        class_name, method = names.pascal() + "Test", names.camel()
        n = names.number()
        e = expected_value(n)
        notes = note_lines(names)
        imports = {f"import {framework['package']}.Test{end}"} | {f"import {item}{end}" for item in entry[1]}
        if self.finding == "no check":
            check = f"Subject.value({n})"
        elif self.assertion == "kotest matchers":
            imports.add("import io.kotest.matchers.shouldBe")
            check = f"Subject.value({n}) shouldBe {e}"
        else:
            imports.add(f"import static {framework['check']};" if java else f"import {framework['check']}")
            check = f"assertEquals(Subject.value({n}), {e})" if framework.get("actual_first") else f"assertEquals({e}, Subject.value({n}))"
        public = "public " if framework.get("public") and java else ""
        body = ([expression] if self.placement == "inside the test body" else []) + [check]
        head = [notes["why"], notes["catches"]] if self.finding != "notes missing" else []
        head += ["@Test", f"{public}void {method}() {{" if java else f"fun {method}() {{"]
        test = tagged(plain(*head, *(f"    {line}{end}" for line in body), "}"), "d0")
        helper, sample = f"helper{tag}", f"sample{tag}"
        set_up = SET_UP[self.framework]
        members: list = []
        before: list = []
        after: list = []
        if java:
            members.append(support)
            if self.placement == "private method":
                members.append(plain(f"private void {helper}() {{", f"    {expression};", "}"))
            elif self.placement == "field initialiser":
                members.append(plain(f"private final Object {sample} = {expression};"))
            elif self.placement == "set-up method":
                imports.add(f"import {set_up[0]};")
                members.append(plain(set_up[1], f"{public}void setUp() {{", f"    {expression};", "}"))
        else:
            before.append(support)
            if self.placement == "private method":
                members.append(plain(f"private fun {helper}() {{", f"    {expression}", "}"))
            elif self.placement == "expression method":
                members.append(plain(f"private fun {helper}() = {expression}"))
            elif self.placement == "property initialiser":
                members.append(plain(f"private val {sample} = {expression}"))
            elif self.placement == "set-up method":
                imports.add(f"import {set_up[0]}")
                members.append(plain(set_up[1], "fun setUp() {", f"    {expression}", "}"))
            elif self.placement == "companion object":
                members.append(plain("companion object {", f"    private fun {sample}() = {expression}", "}"))
            elif self.placement == "top-level function":
                after.append(plain(f"private fun {helper}() {{", f"    {expression}", "}"))
            elif self.placement == "top-level property":
                before.append(plain(f"private val {sample} = {expression}"))
        section = plain(f"{public}class {class_name} {{") + shift(joined(members + [test])) + plain("}")
        lines = (java_file if java else kotlin_file)(package, imports, before + [section] + after)
        path = f"{layout}/{package}/{class_name}.{'java' if java else 'kt'}"
        product = product_tree(DeclSpec("annotated", layout=self.layout, language=self.language, package=package))
        commits = [
            Commit("Add the subject", None, dict(product)),
            Commit("Add a test and its helper code", "red", {**product, path: render(lines)}),
        ]
        required = frozenset({"no-assert"}) if self.finding == "no check" else NOTE_RULES
        declaration = Declaration(f"the test method {method}", regions(path, lines, "d0"), {path}, required, notes["token"])
        return Case(
            name, self.describe(), commits, [declaration], kind="noise", spec=self,
            commands="tq lint --since <commit 0> --json; tq lint PATH --json"
            + ("; tq catches --json" if self.finding == "clean" else ""),
            extra={"path": path, "finding": self.finding, "framework": self.framework},
        )  # fmt: skip


def noise_specs(rng: random.Random) -> list:
    specs: list = []

    def add(spec: NoiseSpec) -> None:
        if not spec.valid() and spec.finding == "no check":
            spec = replace(spec, finding="notes missing")
        if not spec.valid() and spec.placement == "field initialiser":
            spec = replace(spec, placement="private method")
        spec = spec.canonical()
        if spec.valid() and spec not in specs:
            specs.append(spec)

    def matcher(language: str) -> str:
        return "kotest matchers" if language == "kt" and rng.random() < 0.15 else "framework"

    for language, table, placements in (("kt", KOTLIN_NOISE, KOTLIN_PLACEMENTS), ("java", JAVA_NOISE, JAVA_PLACEMENTS)):
        for framework in NOISE_FRAMEWORKS[language]:
            for noise in table:
                add(
                    NoiseSpec(
                        framework, language, noise, rng.choice(placements), rng.choice(NOISE_FINDINGS),
                        matcher(language), rng.choice(STANDARD_LAYOUTS),
                    )  # fmt: skip
                )
        for placement in placements:
            for finding in NOISE_FINDINGS:
                for _ in range(3):
                    add(
                        NoiseSpec(
                            rng.choice(NOISE_FRAMEWORKS[language]), language, rng.choice(tuple(table)), placement,
                            finding, matcher(language), rng.choice(STANDARD_LAYOUTS),
                        )  # fmt: skip
                    )
    return [replace(spec, salt=500000 + index) for index, spec in enumerate(specs)]


# --------------------------------------------------------------------------
# Assertions reached through helpers, chains and scope functions
# --------------------------------------------------------------------------

COMPOSE_LINKS = (
    "onChild()", "onChildAt(0)", "onParent()", "onSibling()", "onChildren().onFirst()",
    "onAncestors().onFirst()", "performClick()", "performScrollTo()",
    'performScrollToNode(hasText("Row 7"))', "performSemanticsAction(SemanticsActions.OnClick)",
    "performTouchInput { swipeUp() }",
)  # fmt: skip
COMPOSE_TERMINALS = (
    "assertIsDisplayed()", "assertExists()", "assertIsEnabled()", 'assertTextEquals("Saved")',
    "assertHasClickAction()", "assertIsNotEnabled()", 'assert(hasText("Saved"))', "assertIsSelected()",
)  # fmt: skip
COMPOSE_ORIGINS = (
    "finder", "root", "helper method", "typed helper method", "block helper method", "helper property",
    "rule extension helper", "top-level helper taking the rule", "helper in another file",
    "scope finder", "scope root",
)  # fmt: skip
CHAIN_SCOPES = ("chain", "let it", "let named", "also it", "run", "apply", "with", "local val")
COMPOSE_API = COMPOSE_NAMES + (
    "assert", "assertHasClickAction", "assertIsEnabled", "onAncestors", "onChild", "onChildAt", "onParent",
    "onRoot", "onSibling", "performScrollTo", "performScrollToNode", "performSemanticsAction",
    "performTouchInput", "swipeUp",
)  # fmt: skip
PLAIN_ORIGINS = ("constructor call", "local val", "typed local val", "class property", "object")
PLAIN_DEFINITIONS = ("empty method", "printing method", "method returning the receiver")
PLAIN_TERMINALS = tuple(text for text in COMPOSE_TERMINALS if text.endswith("()"))
HELPER_ORIGINS = (
    "function in the file", "untyped function in the file", "constructor call",
    "method of a class in the file", "imported function",
)  # fmt: skip
HELPER_DEFINITIONS = (
    "extension in the file", "expression extension", "extension with a parameter", "member",
    "member returning the receiver", "member, second class",
)  # fmt: skip
HELPER_SCOPES = ("chain", "let it", "local val", "with", "run")
HELPER_FRAMEWORKS = NOISE_FRAMEWORKS
UI_TEST = "import androidx.compose.ui.test."


def chain_statements(node: str, links: tuple, terminal: str, scope: str) -> list:
    chain = ".".join((node, *links))
    return {
        "chain": [f"{chain}.{terminal}"],
        "let it": [f"{chain}.let {{ it.{terminal} }}"],
        "let named": [f"{chain}.let {{ found -> found.{terminal} }}"],
        "also it": [f"{chain}.also {{ it.{terminal} }}"],
        "run": [f"{chain}.run {{ {terminal} }}"],
        "apply": [f"{chain}.apply {{ {terminal} }}"],
        "with": [f"with({chain}) {{ {terminal} }}"],
        "local val": [f"val found = {chain}", f"found.{terminal}"],
    }[scope]


def compose_imports(texts: list, style: str) -> set:
    text = " ".join(texts)
    if style == "wildcard":
        found = {UI_TEST + "*"}
    else:
        found = {UI_TEST + name for name in COMPOSE_API if re.search(rf"\b{name}\b", text)}
    if "SemanticsActions" in text:
        found.add("import androidx.compose.ui.semantics.SemanticsActions")
    return found


@dataclass(frozen=True)
class ChainSpec:
    family: str  # compose | plain receiver | helper
    origin: str = "finder"
    links: tuple = ()
    terminal: str = "assertIsDisplayed()"
    scope: str = "chain"
    imports: str = "named"
    definition: str = ""
    prefix: str = "assert"
    language: str = "kt"
    framework: str = "JUnit 4"
    companion: bool = False
    layout: str = "app/src/androidTest/kotlin"
    salt: int = 0

    def canonical(self) -> "ChainSpec":
        if self.family == "compose":
            return replace(self, definition="", prefix="assert", language="kt", framework="JUnit 4", companion=False)
        if self.family == "plain receiver":
            return replace(self, links=(), scope="chain", prefix="assert", language="kt", framework="JUnit 4")
        return replace(self, links=(), terminal="", imports="named", companion=False, layout=DEFAULT_LAYOUT)

    def valid(self) -> bool:
        if self.family == "compose":
            return (
                self.origin in COMPOSE_ORIGINS and self.scope in CHAIN_SCOPES
                and self.terminal in COMPOSE_TERMINALS and all(link in COMPOSE_LINKS for link in self.links)
            )  # fmt: skip
        if self.family == "plain receiver":
            return (
                self.origin in PLAIN_ORIGINS and self.definition in PLAIN_DEFINITIONS
                and self.terminal in PLAIN_TERMINALS
            )  # fmt: skip
        if self.framework not in HELPER_FRAMEWORKS[self.language] or self.prefix not in ("assert", "check", "expect"):
            return False
        if self.language == "java":
            return (
                self.origin in ("function in the file", "constructor call")
                and self.definition in ("member", "member, second class") and self.scope in ("chain", "local val")
            )  # fmt: skip
        if self.origin not in HELPER_ORIGINS or self.scope not in HELPER_SCOPES:
            return False
        if self.definition not in HELPER_DEFINITIONS[:5]:
            return False
        return self.origin != "imported function" or "extension" in self.definition

    def describe(self) -> str:
        if self.family == "compose":
            chain = " then ".join(self.links) if self.links else "no step between"
            form = [
                "Compose", f"node from: {self.origin}", f"steps: {chain}", f"assertion: {self.terminal}",
                f"written as: {self.scope}", f"imports: {self.imports}",
            ]  # fmt: skip
        elif self.family == "plain receiver":
            form = [
                "a class of the test file that is not a Compose node", f"receiver: {self.origin}",
                f"its {self.terminal[:-2]} is: {self.definition}", f"imports: {self.imports}",
            ]  # fmt: skip
            if self.companion:
                form.append("beside a test with a real Compose assertion")
        else:
            form = [
                f"{self.framework} ({self.language})", f"receiver: {self.origin}",
                f"{self.prefix}* method that calls assertEquals: {self.definition}", f"written as: {self.scope}",
            ]  # fmt: skip
        return "; ".join(form + [self.layout])

    def simpler(self):
        yield replace(self, salt=0)
        for index in range(len(self.links)):
            yield replace(self, links=self.links[:index] + self.links[index + 1 :])
        defaults = {"scope": "chain", "imports": "named", "companion": False, "prefix": "assert"}
        if self.family == "compose":
            defaults.update(origin="finder", terminal="assertIsDisplayed()", layout="app/src/androidTest/kotlin")
        elif self.family == "plain receiver":
            defaults.update(origin="constructor call", definition="empty method", terminal="assertIsDisplayed()")
        else:
            defaults.update(framework="JUnit 4", origin="constructor call", definition="member")
        for name, default in defaults.items():
            if getattr(self, name) != default:
                yield replace(self, **{name: default})

    def build(self, name: str) -> Case:
        names = Names(f"{SEED}:{self.salt}:chain")
        tag = names.suffix().capitalize()
        notes = note_lines(names)
        package = "com/acme/" + names.word()
        if self.family == "helper":
            return self.build_helper(name, names, tag, notes, package)
        rule = names.pick(("rule", "composeTestRule", "compose"))
        class_name, method = names.pascal() + "ScreenTest", names.camel("shows")
        helper = names.pick(("saveButton", "titleNode", "firstRow")) + tag
        finder = names.pick(('onNodeWithText("Save")', 'onNodeWithTag("save")'))
        receiver = names.pick(("Badge", "Chip", "Marker")) + tag
        node_type = UI_TEST + "SemanticsNodeInteraction"
        rule_type = UI_TEST + "junit4.ComposeContentTestRule"
        imports = {"import org.junit.Test"}
        members: list = []
        top: list = []
        files: dict = {}
        origin = self.origin
        scoped = origin.startswith("scope")
        if self.family == "compose":
            used = [finder]
            if origin == "finder":
                node = f"{rule}.{finder}"
            elif origin == "root":
                node = f"{rule}.onRoot()"
            elif origin == "helper method":
                members.append(plain(f"private fun {helper}() = {rule}.{finder}"))
                node = f"{helper}()"
            elif origin == "typed helper method":
                members.append(plain(f"private fun {helper}(): SemanticsNodeInteraction = {rule}.{finder}"))
                imports.add(node_type)
                node = f"{helper}()"
            elif origin == "block helper method":
                members.append(
                    plain(f"private fun {helper}(): SemanticsNodeInteraction {{", f"    return {rule}.{finder}", "}")
                )
                imports.add(node_type)
                node = f"{helper}()"
            elif origin == "helper property":
                members.append(plain(f"private val {helper} get() = {rule}.{finder}"))
                node = helper
            elif origin == "rule extension helper":
                top.append(plain(f"private fun ComposeContentTestRule.{helper}() = {finder}"))
                imports.add(rule_type)
                node = f"{rule}.{helper}()"
            elif origin == "top-level helper taking the rule":
                top.append(
                    plain(f"private fun {helper}(rule: ComposeContentTestRule): SemanticsNodeInteraction = rule.{finder}")
                )
                imports |= {rule_type, node_type}
                node = f"{helper}({rule})"
            elif origin == "helper in another file":
                files[f"{self.layout}/{package}/ScreenNodes{tag}.kt"] = render(
                    kotlin_file(
                        package, {rule_type, node_type} | compose_imports([finder], "named"),
                        [plain(f"fun ComposeContentTestRule.{helper}(): SemanticsNodeInteraction = {finder}")],
                    )  # fmt: skip
                )
                used = []
                node = f"{rule}.{helper}()"
            else:
                node = finder if origin == "scope finder" else "onRoot()"
            statements = chain_statements(node, self.links, self.terminal, self.scope)
            used += statements
        else:
            method_name = self.terminal[:-2]
            definition = {
                "empty method": [f"    fun {method_name}() {{", "    }"],
                "printing method": [f"    fun {method_name}() {{", f'        println("{method_name}")', "    }"],
                "method returning the receiver": [f"    fun {method_name}(): {receiver} = this"],
            }[self.definition]
            keyword, made = ("object", receiver) if origin == "object" else ("class", f"{receiver}()")
            if origin in ("constructor call", "object"):
                statements = [f"{made}.{self.terminal}"]
            elif origin == "local val":
                statements = [f"val badge = {made}", f"badge.{self.terminal}"]
            elif origin == "typed local val":
                statements = [f"val badge: {receiver} = {made}", f"badge.{self.terminal}"]
            else:
                members.append(plain(f"private val badge = {made}"))
                statements = [f"badge.{self.terminal}"]
            top.append(plain(f"{keyword} {receiver} {{", *definition, "}"))
            used = [self.terminal]
        if scoped:
            imports |= {UI_TEST + "ExperimentalTestApi", UI_TEST + "runComposeUiTest"}
            head = ["@OptIn(ExperimentalTestApi::class)", "@Test", f"fun {method}() = runComposeUiTest {{"]
            body = ["setContent { PlanScreen() }"] + statements
        else:
            imports |= {UI_TEST + "junit4.createComposeRule", "import org.junit.Rule"}
            members.insert(0, plain("@get:Rule", f"val {rule} = createComposeRule()"))
            head = ["@Test", f"fun {method}() {{"]
            body = [f"{rule}.setContent {{ PlanScreen() }}"] + statements
        test = tagged(plain(notes["why"], notes["catches"], *head, *("    " + text for text in body), "}"), "d0")
        members.append(test)
        if self.companion:
            other = note_lines(names)
            real = f'{rule}.onNodeWithText("Save").assertIsDisplayed()'
            used.append(real)
            members.append(
                plain(
                    other["why"], other["catches"], "@Test", f"fun {names.camel('shows')}() {{",
                    f"    {rule}.setContent {{ PlanScreen() }}", f"    {real}", "}",
                )  # fmt: skip
            )
        imports |= compose_imports(used, self.imports)
        section = plain(f"class {class_name} {{") + shift(joined(members)) + plain("}")
        lines = kotlin_file(package, imports, [section] + top)
        path = f"{self.layout}/{package}/{class_name}.kt"
        screen = f"{PRODUCT_ROOT[self.layout]}/{package}/PlanScreen.kt"
        product = {
            screen: f"package {package.replace('/', '.')}\n\nimport androidx.compose.runtime.Composable\n\n"
            "@Composable\nfun PlanScreen() {\n}\n"
        }
        commits = [
            Commit("Add the screen", None, dict(product)),
            Commit("Add a screen test", "red", {**product, **files, path: render(lines)}),
        ]
        declaration = Declaration(
            f"the test method {method}", regions(path, lines, "d0"), {path}, frozenset({"no-assert"})
        )
        counts = self.family == "compose"
        return Case(
            name, self.describe(), commits, [declaration], kind="check" if counts else "no-check", spec=self,
            extra={"check": "the Compose assertion"},
        )  # fmt: skip

    def build_helper(self, name: str, names: Names, tag: str, notes: dict, package: str) -> Case:
        java = self.language == "java"
        framework = FRAMEWORKS[self.framework]
        layout = self.layout.replace("/kotlin", "/java") if java else self.layout
        class_name, method = names.pascal() + "Test", names.camel("answers")
        reply, run, client = f"Reply{tag}", f"exec{tag}", f"client{tag}"
        parameter = self.definition == "extension with a parameter"
        checker = self.prefix + ("Status" if parameter else "Ok")
        call = f"{checker}(200)" if parameter else f"{checker}()"
        wanted = "expected" if parameter else "200"
        equal = f"assertEquals(code, {wanted})" if framework.get("actual_first") else f"assertEquals({wanted}, code)"
        public = "public " if framework.get("public") and java else ""
        head = [notes["why"], notes["catches"], "@Test"]
        if java:
            imports = {f"import {framework['package']}.Test;", f"import static {framework['check']};"}
            made = f'{run}("/")' if self.origin == "function in the file" else f"new {reply}(200)"
            statements = [f"{made}.{call};"] if self.scope == "chain" else [f"{reply} reply = {made};", f"reply.{call};"]
            nested = self.definition == "member"
            holder = plain(
                f"{'static ' if nested else ''}final class {reply} {{", "    final int code;", "",
                f"    {reply}(int code) {{", "        this.code = code;", "    }", "",
                f"    void {checker}() {{", f"        {equal};", "    }", "}",
            )  # fmt: skip
            test = tagged(plain(*head, f"{public}void {method}() {{", *("    " + text for text in statements), "}"), "d0")
            members = [test]
            if self.origin == "function in the file":
                members.append(plain(f"private static {reply} {run}(String path) {{", f"    return new {reply}(200);", "}"))
            if nested:
                members.append(holder)
            section = plain(f"{public}class {class_name} {{") + shift(joined(members)) + plain("}")
            lines = java_file(package, imports, [section] + ([] if nested else [holder]))
        else:
            imports = {f"import {framework['package']}.Test", f"import {framework['check']}"}
            members = []
            top: list = []
            origin = self.origin
            made = f'{run}("/")'
            if origin == "function in the file":
                top.append(plain(f"private fun {run}(path: String): {reply} = {reply}(200)"))
            elif origin == "untyped function in the file":
                top.append(plain(f"private fun {run}(path: String) = {reply}(200)"))
            elif origin == "constructor call":
                made = f"{reply}(200)"
            elif origin == "method of a class in the file":
                top.append(plain(f"private class Client{tag} {{", f"    fun get(path: String): {reply} = {reply}(200)", "}"))
                members.append(plain(f"private val {client} = Client{tag}()"))
                made = f'{client}.get("/")'
            else:
                imports |= {f"import com.acme.http.{reply}", f"import com.acme.http.{run}"}
            holder = [f"private class {reply}(val code: Int)"]
            if self.definition == "member":
                holder = [holder[0] + " {", f"    fun {checker}() {{", f"        {equal}", "    }", "}"]
            elif self.definition == "member returning the receiver":
                holder = [
                    holder[0] + " {", f"    fun {checker}(): {reply} {{", f"        {equal}", "        return this",
                    "    }", "}",
                ]  # fmt: skip
            if origin != "imported function":
                top.insert(0, plain(*holder))
            if self.definition == "extension in the file":
                top.append(plain(f"private fun {reply}.{checker}() {{", f"    {equal}", "}"))
            elif self.definition == "expression extension":
                top.append(plain(f"private fun {reply}.{checker}() = {equal}"))
            elif parameter:
                top.append(plain(f"private fun {reply}.{checker}(expected: Int) {{", f"    {equal}", "}"))
            statements = {
                "chain": [f"{made}.{call}"],
                "let it": [f"{made}.let {{ it.{call} }}"],
                "local val": [f"val reply = {made}", f"reply.{call}"],
                "with": [f"with({made}) {{ {call} }}"],
                "run": [f"{made}.run {{ {call} }}"],
            }[self.scope]
            test = tagged(plain(*head, f"fun {method}() {{", *("    " + text for text in statements), "}"), "d0")
            section = plain(f"class {class_name} {{") + shift(joined(members + [test])) + plain("}")
            lines = kotlin_file(package, imports, [section] + top)
        path = f"{layout}/{package}/{class_name}.{'java' if java else 'kt'}"
        readme = {"README.md": "demo\n"}
        commits = [
            Commit("Start", None, dict(readme)),
            Commit("Add a test that checks through a helper", "red", {**readme, path: render(lines)}),
        ]
        declaration = Declaration(
            f"the test method {method}", regions(path, lines, "d0"), {path}, frozenset({"no-assert"})
        )
        return Case(
            name, self.describe(), commits, [declaration], kind="check", spec=self,
            extra={"check": f"{checker}, a method of this file that calls assertEquals,"},
        )  # fmt: skip


def chain_specs(rng: random.Random) -> list:
    specs: list = []

    def add(spec: ChainSpec) -> None:
        spec = spec.canonical()
        if spec.valid() and spec not in specs:
            specs.append(spec)

    def compose(origin: str, scope: str, links: tuple) -> None:
        add(
            ChainSpec(
                "compose", origin, links, rng.choice(COMPOSE_TERMINALS), scope,
                rng.choice(("named", "named", "wildcard")),
                layout=rng.choice(("app/src/androidTest/kotlin", "app/src/test/kotlin")),
            )  # fmt: skip
        )

    for origin in COMPOSE_ORIGINS:
        for scope in CHAIN_SCOPES:
            compose(origin, scope, tuple(rng.sample(COMPOSE_LINKS, rng.choice((0, 0, 1, 2)))))
    for link in COMPOSE_LINKS:
        for origin in rng.sample(COMPOSE_ORIGINS, 3):
            compose(origin, "chain", (link,))
    for _ in range(50):
        compose(rng.choice(COMPOSE_ORIGINS), rng.choice(CHAIN_SCOPES), tuple(rng.sample(COMPOSE_LINKS, rng.choice((1, 2, 3)))))
    for origin in PLAIN_ORIGINS:
        for definition in PLAIN_DEFINITIONS:
            for terminal in rng.sample(PLAIN_TERMINALS, 2):
                add(
                    ChainSpec(
                        "plain receiver", origin, terminal=terminal, definition=definition,
                        imports=rng.choice(("named", "wildcard")), companion=rng.random() < 0.4,
                        layout=rng.choice(("app/src/androidTest/kotlin", "app/src/test/kotlin")),
                    )  # fmt: skip
                )
    for origin in HELPER_ORIGINS:
        for definition in HELPER_DEFINITIONS[:5]:
            for _ in range(2):
                add(
                    ChainSpec(
                        "helper", origin, definition=definition, scope=rng.choice(HELPER_SCOPES),
                        prefix=rng.choice(("assert", "assert", "check", "expect")),
                        framework=rng.choice(HELPER_FRAMEWORKS["kt"]),
                    )  # fmt: skip
                )
    for scope in HELPER_SCOPES:
        for prefix in ("assert", "check", "expect"):
            add(
                ChainSpec(
                    "helper", rng.choice(HELPER_ORIGINS[:4]), definition=rng.choice(HELPER_DEFINITIONS[:5]),
                    scope=scope, prefix=prefix, framework=rng.choice(HELPER_FRAMEWORKS["kt"]),
                )  # fmt: skip
            )
    for framework in HELPER_FRAMEWORKS["java"]:
        for origin in ("function in the file", "constructor call"):
            for definition in ("member", "member, second class"):
                for scope in ("chain", "local val"):
                    add(
                        ChainSpec(
                            "helper", origin, definition=definition, scope=scope, language="java",
                            framework=framework, prefix=rng.choice(("assert", "assert", "check", "expect")),
                        )  # fmt: skip
                    )
    return [replace(spec, salt=600000 + index) for index, spec in enumerate(specs)]


# --------------------------------------------------------------------------
# Printing a history
# --------------------------------------------------------------------------


def print_history(commits: list, show: set | None = None) -> list:
    out = []
    previous: dict = {}
    for index, commit in enumerate(commits):
        trailer = f"  [Test-Phase: {commit.trailer}]" if commit.trailer else ""
        out.append(f"    commit {index}: {commit.subject}{trailer}")
        for path in sorted(previous.keys() - commit.tree.keys()):
            out.append(f"      delete {path}")
        for path in sorted(commit.tree):
            text = commit.tree[path]
            if previous.get(path) == text:
                continue
            verb = "change" if path in previous else "add"
            if show is not None and path not in show:
                out.append(f"      {verb} {path} ({len(text.splitlines())} lines, not a test file)")
                continue
            out.append(f"      {verb} {path}")
            for number, line in enumerate(text.splitlines(), start=1):
                out.append(f"        {number:3d} | {line}")
        previous = commit.tree
    return out


def case_paths(case: Case) -> set:
    paths = set(case.quiet)
    for declaration in case.declarations:
        paths |= declaration.gate_paths
    for commit in case.commits:
        for path in commit.tree:
            if "Subject." not in path and "PlanScreen." not in path and path != "README.md":
                paths.add(path)
    return paths


# --------------------------------------------------------------------------
# The oracle
# --------------------------------------------------------------------------


class JvmInventoryOracle(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.scratch = Path(tempfile.mkdtemp(prefix="tq-oracle-"))
        cls.env = child_environment(cls.scratch / "home")
        (cls.scratch / "home" / "config").mkdir(parents=True)
        cls.counter = 0
        cls.lock = threading.Lock()
        cls.cache: dict = {}
        cls.base_script = None
        cls.base_reason = None
        cls.report_lines: list = []
        sys.stderr.write(f"\njvm inventory oracle: seed {SEED}, {JOBS} jobs, tq {TQ}\n")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)
        target = os.environ.get("TQ_ORACLE_REPORT")
        if target and cls.report_lines:
            questions = ["== Questions the documents leave open =="] + [f"- {text}" for text in AMBIGUITIES]
            Path(target).write_text("\n".join(cls.report_lines + questions) + "\n", encoding="utf-8")

    # ----- plumbing -----

    @classmethod
    def fresh_directory(cls) -> Path:
        with cls.lock:
            cls.counter += 1
            return cls.scratch / f"r{cls.counter:05d}"

    def in_parallel(self, function, items: list) -> list:
        if JOBS <= 1:
            return [function(item) for item in items]
        with concurrent.futures.ThreadPoolExecutor(max_workers=JOBS) as pool:
            return list(pool.map(function, items))

    def publish(self, title: str, lines: list) -> str:
        text = [f"== {title} (seed {SEED}) =="] + lines
        type(self).report_lines += text + [""]
        return "\n".join(text)

    @classmethod
    def base_tq(cls):
        """The tq script of the comparison revision, or None with a reason."""
        with cls.lock:
            if cls.base_script or cls.base_reason:
                return cls.base_script
            given = os.environ.get("TQ_ORACLE_BASE")
            command = shlex.split(os.environ.get("TQ_ORACLE_BASE_COMMAND", ""))
            if given:
                script = Path(given) / "tq"
                if script.is_file():
                    cls.base_script = script
                    if command:
                        LAUNCHERS[str(script)] = command
                else:
                    cls.base_reason = f"TQ_ORACLE_BASE={given} holds no tq script"
                return cls.base_script
            target = cls.scratch / "base"
            try:
                git(cls.scratch, cls.env, "clone", "-q", "--shared", "--no-checkout", str(CHECKOUT), str(target))
                git(target, cls.env, "checkout", "-q", "--detach", COMPARISON_REVISION)
                cls.base_script = target / "tq"
                if command:
                    LAUNCHERS[str(cls.base_script)] = command
            except (RuntimeError, OSError) as error:
                cls.base_reason = (
                    f"revision {COMPARISON_REVISION} is not available from {CHECKOUT} ({error});"
                    " set TQ_ORACLE_BASE to a checkout of it"
                )
            return cls.base_script

    # ----- property 1 and 4: judging one generated repository -----

    def examine(self, case: Case) -> list:
        """Build the repository, run tq and return what the model objects to."""
        special = {"empty": self.examine_empty, "path": self.examine_path, "noise": self.examine_noise}
        if case.kind in special:
            return special[case.kind](case)
        root = self.fresh_directory()
        try:
            revisions = materialise(root, case.commits, self.env)
            lint = observe_lint(TQ, root, self.env, "--since", revisions[0])
            listed = None
            explicit = None
            if case.kind == "inventory":
                code, out, err = run_tq(TQ, root, self.env, "catches", "--json")
                try:
                    listed = [row for row in json.loads(out) if isinstance(row, dict)]
                except ValueError:
                    listed = []
            if case.kind == "quiet":
                explicit = {path: observe_lint(TQ, root, self.env, path) for path in case.quiet}
        finally:
            shutil.rmtree(root, ignore_errors=True)
        return self.judge(case, lint, listed, explicit)

    @staticmethod
    def gating_inconclusive(lint: Observation, paths: set) -> list:
        hits = []
        for row in lint.findings:
            if row.get("path") not in paths or row.get("level", "error") != "error":
                continue
            if row.get("rule") == "parse-error" or "inconclusive" in str(row.get("message", "")).lower():
                hits.append(row)
        if lint.code != 0:
            for row in lint.skipped:
                if row.get("path") in paths and row.get("reason") != "unsupported language":
                    hits.append(row)
        return hits

    @staticmethod
    def rules_in(lint: Observation, spans: list, any_level: bool = False) -> set:
        rules = set()
        for row in lint.findings:
            if not isinstance(row.get("line"), int):
                continue
            if not any_level and row.get("level", "error") != "error":
                continue
            for path, first, last in spans:
                if row.get("path") == path and first <= row["line"] <= last:
                    rules.add(row.get("rule"))
        return rules

    def judge(self, case: Case, lint: Observation, listed, explicit) -> list:
        failures = []
        if not lint.readable or lint.code not in (0, 1, 3):
            return [
                Failure(
                    "tq-error", case, "tq lint --since",
                    "exit 0, 1 or 3 with the documented JSON", lint.summary(),
                )  # fmt: skip
            ]
        for declaration in case.declarations:
            where = ", ".join(f"{path}:{first}-{last}" for path, first, last in declaration.spans)
            gates = self.gating_inconclusive(lint, declaration.gate_paths)
            found = self.rules_in(lint, declaration.spans)
            if case.kind == "check":
                bad = sorted(found | {row.get("rule") for row in gates})
                if bad or lint.code != 0:
                    failures.append(
                        Failure(
                            "check-not-counted", case, declaration.label,
                            f"{case.extra.get('check', 'the Compose assertion')} counts as a check:"
                            f" no gating finding at {where} and exit 0",
                            lint.summary(),
                        )  # fmt: skip
                    )
                continue
            if gates:
                case.outcome = case.outcome or "gated"
                continue
            if case.kind == "inventory":
                if found:
                    case.outcome = case.outcome or "reported"
                    continue
                tokens = [str(row.get("description", "")) for row in listed or []]
                case.outcome = case.outcome or "listed"
                if not any(declaration.token in text for text in tokens):
                    failures.append(
                        Failure(
                            "not-in-inventory", case, declaration.label,
                            f"tq lint says nothing about {where}, so `tq catches --json` lists its note"
                            f" {declaration.token!r}; or a gating inconclusive names the file",
                            f"tq lint: {lint.summary()}; tq catches --json descriptions: {tokens or 'none'}",
                        )  # fmt: skip
                    )
                continue
            missing = declaration.required - found
            case.outcome = case.outcome or "reported"
            if not missing:
                continue
            wanted = " and ".join(sorted(declaration.required))
            if case.kind == "no-check":
                kind = "counted-as-check"
            elif missing == declaration.required:
                kind = "silent-pass" if lint.code == 0 else "not-reported"
            else:
                kind = "rule-dropped"
            failures.append(
                Failure(
                    kind, case, declaration.label,
                    f"{wanted} at {where}, or a gating inconclusive for"
                    f" {' or '.join(sorted(declaration.gate_paths))}",
                    lint.summary() + (f"; rules at the declaration: {sorted(found)}" if found else ""),
                )  # fmt: skip
            )
        for path in case.quiet:
            objections = [
                row for row in lint.findings if row.get("path") == path and row.get("level", "error") == "error"
            ]
            if objections or self.gating_inconclusive(lint, {path}) or lint.code != 0:
                failures.append(
                    Failure(
                        "gated-without-tests", case, f"tq lint --since on {path}",
                        "exit 0 and no gating finding for the file", lint.summary(),
                    )  # fmt: skip
                )
            direct = explicit[path]
            gating = [row for row in direct.findings if row.get("level", "error") == "error"]
            if not direct.readable or direct.code != 0 or gating:
                failures.append(
                    Failure(
                        "gated-without-tests", case, f"tq lint {path}",
                        "exit 0 and no gating finding", direct.summary(),
                    )  # fmt: skip
                )
        return failures

    # ----- judging the cases that need more than one command -----

    @staticmethod
    def span_text(declaration: Declaration) -> str:
        return ", ".join(f"{path}:{first}-{last}" for path, first, last in declaration.spans)

    @staticmethod
    def broken_runs(case: Case, runs: list) -> list:
        """A failure for every run that crashed or left the documented exit codes."""
        return [
            Failure("tq-error", case, label, "exit 0, 1 or 3 with the documented JSON and no traceback", lint.summary())
            for label, lint in runs
            if lint.crashed() or lint.code not in (0, 1, 3)
        ]

    def examine_empty(self, case: Case) -> list:
        root = self.fresh_directory()
        path = case.extra["path"]
        try:
            revisions = materialise(root, case.commits, self.env)
            runs = [
                ("tq lint --since <commit 0>", observe_lint(TQ, root, self.env, "--since", revisions[0])),
                (f"tq lint {path}", observe_lint(TQ, root, self.env, path)),
                ("tq lint .", observe_lint(TQ, root, self.env, ".")),
            ]
            catches = tq_json(TQ, root, self.env, "catches", "--json")
            ledger = root.parent / f"{root.name}.jsonl"
            record = run_tq(
                TQ, root, self.env, "log", "record", "--since", revisions[0],
                "--ledger", str(ledger), "--global-ledger", "none",
            )  # fmt: skip
            ledger.unlink(missing_ok=True)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        failures = self.broken_runs(case, runs)
        code, data, err = catches
        if not isinstance(data, list) or TRACEBACK in err:
            failures.append(
                Failure("tq-error", case, "tq catches --json", "a JSON list and no traceback", f"exit {code}: {err.strip()[-400:]!r}")
            )
        if TRACEBACK in record[2]:
            failures.append(
                Failure(
                    "tq-error", case, "tq log record --since <commit 0>", "no traceback",
                    f"exit {record[0]}: {record[2].strip()[-400:]!r}",
                )  # fmt: skip
            )
        if failures:
            return failures
        declaration = case.declarations[0]
        where = self.span_text(declaration)
        for index, (label, lint) in enumerate(runs):
            if self.gating_inconclusive(lint, declaration.gate_paths):
                case.outcome = case.outcome or "gated"
                continue
            gating = self.rules_in(lint, declaration.spans)
            if index == 0 and not case.extra["noted"]:
                case.outcome = case.outcome or "reported"
                missing = NOTE_RULES - gating
                if missing:
                    kind = "silent-pass" if lint.code == 0 and missing == NOTE_RULES else "not-reported"
                    failures.append(
                        Failure(
                            kind, case, f"{declaration.label}, {label}",
                            f"missing-why and missing-catches at {where}, or a gating inconclusive for {path}",
                            lint.summary(),
                        )  # fmt: skip
                    )
                continue
            if case.extra["ordinary"]:
                settled = "no-assert" in gating
                expected = f"no-assert at {where}, because the body is empty; or a gating inconclusive for {path}"
            else:
                settled = bool(self.rules_in(lint, declaration.spans, any_level=True) & VERDICT_RULES)
                expected = (
                    f"a verdict on the empty body at {where}: no-assert or no-crash; or a gating inconclusive for {path}"
                )
            case.outcome = case.outcome or "reported"
            if not settled:
                failures.append(Failure("no-verdict", case, f"{declaration.label}, {label}", expected, lint.summary()))
        return failures

    def examine_path(self, case: Case) -> list:
        extra = case.extra
        path, module = extra["path"], extra["module"]
        root = self.fresh_directory()
        repo = root / extra["checkout"] if extra["checkout"] else root
        try:
            revisions = materialise(repo, case.commits, self.env)

            def lint(cwd: Path, *arguments: str) -> Observation:
                return observe_from(TQ, cwd, repo, self.env, *arguments)

            runs = [
                (f"tq lint {path}", lint(repo, path)),
                (f"tq lint <absolute path of the checkout>/{path}", lint(repo, str(repo / path))),
                (f"tq lint ./{path}", lint(repo, "./" + path)),
                (f"tq lint {os.path.dirname(path)}", lint(repo, os.path.dirname(path))),
                ("tq lint .", lint(repo, ".")),
            ]
            if module:
                inner = path[len(module) + 1 :]
                runs.append((f"cd {module} && tq lint {inner}", lint(repo / module, inner)))
            runs.append(("tq lint --since <commit 0>", lint(repo, "--since", revisions[0])))
            catches = tq_json(TQ, repo, self.env, "catches", "--json")
        finally:
            shutil.rmtree(root, ignore_errors=True)
        failures = self.broken_runs(case, runs)
        broken = {label for failure in failures for label in [failure.subject]}
        for label, lint_ in runs:
            if label in broken:
                continue
            gates = self.gating_inconclusive(lint_, {path})
            mine = [row for row in lint_.findings if row.get("path") == path]
            if extra["test_set"]:
                if not gates or lint_.code == 0:
                    failures.append(
                        Failure(
                            "unreadable-test-file-passes", case, label,
                            f"a gating parse-error (or inconclusive) that names {path} and a non-zero exit:"
                            f" the file is in the test source set src/{extra['set']} and cannot be read",
                            lint_.summary(),
                        )  # fmt: skip
                    )
            elif gates or lint_.code != 0 or any(row.get("level", "error") == "error" for row in mine):
                failures.append(
                    Failure(
                        "production-file-gates", case, label,
                        f"exit 0 and no gating finding: {path} is in the production source set src/{extra['set']}",
                        lint_.summary(),
                    )  # fmt: skip
                )
            elif "--since" not in label and not any(row.get("level") == "advisory" for row in mine):
                failures.append(
                    Failure(
                        "advisory-missing", case, label,
                        f"an advisory finding that names {path} (README: unreadable production files"
                        " under a main source set produce an advisory finding)",
                        lint_.summary(),
                    )  # fmt: skip
                )
        code, data, err = catches
        shown = f"exit {code}, rows {json.dumps(data)[:400] if data is not None else err.strip()[-400:]!r}"
        if not isinstance(data, list) or TRACEBACK in err:
            failures.append(Failure("tq-error", case, "tq catches --json", "a JSON list and no traceback", shown))
            return failures
        named = [row for row in data if path in json.dumps(row)]
        if extra["note"]:
            if code == 0 or not any("inconclusive" in json.dumps(row).lower() for row in named):
                failures.append(
                    Failure(
                        "catches-drops-unreadable-file", case, "tq catches --json",
                        f"a non-zero exit and an inconclusive row that names {path}: its `catches:` note"
                        f" ({extra['token']!r}) cannot be read",
                        shown,
                    )  # fmt: skip
                )
        elif not extra["test_set"] and (named or code != 0):
            failures.append(
                Failure(
                    "catches-names-production-file", case, "tq catches --json",
                    f"exit 0 and no row for {path}: it has no note and belongs to no replay", shown,
                )  # fmt: skip
            )
        return failures

    def examine_noise(self, case: Case) -> list:
        root = self.fresh_directory()
        path, finding = case.extra["path"], case.extra["finding"]
        listed = None
        try:
            revisions = materialise(root, case.commits, self.env)
            runs = [
                ("tq lint --since <commit 0>", observe_lint(TQ, root, self.env, "--since", revisions[0])),
                (f"tq lint {path}", observe_lint(TQ, root, self.env, path)),
            ]
            if finding == "clean":
                listed = tq_json(TQ, root, self.env, "catches", "--json")
        finally:
            shutil.rmtree(root, ignore_errors=True)
        failures = self.broken_runs(case, runs)
        if failures:
            return failures
        declaration = case.declarations[0]
        where = self.span_text(declaration)
        for index, (label, lint) in enumerate(runs):
            if self.gating_inconclusive(lint, {path}):
                failures.append(
                    Failure(
                        "helper-code-gates", case, label,
                        f"no gating inconclusive for {path}: it holds one ordinary {case.extra['framework']} test"
                        " and helper code that registers nothing",
                        lint.summary(),
                    )  # fmt: skip
                )
                continue
            found = self.rules_in(lint, declaration.spans)
            gating = [row for row in lint.findings if row.get("path") == path and row.get("level", "error") == "error"]
            if finding == "no check" or (finding == "notes missing" and index == 0):
                missing = declaration.required - found
                if missing:
                    failures.append(
                        Failure(
                            "finding-hidden", case, f"{declaration.label}, {label}",
                            f"{' and '.join(sorted(declaration.required))} at {where}", lint.summary(),
                        )  # fmt: skip
                    )
            elif gating or lint.code != 0:
                failures.append(
                    Failure(
                        "unexpected-finding", case, label,
                        f"exit 0 and no gating finding for {path}: the test has a check"
                        + (" and its notes" if finding == "clean" else ", and notes are not asked for without --since"),
                        lint.summary(),
                    )  # fmt: skip
                )
        if listed is not None and not failures:
            code, data, err = listed
            tokens = [str(row.get("description", "")) for row in data if isinstance(row, dict)] if isinstance(data, list) else []
            if not any(declaration.token in text for text in tokens):
                failures.append(
                    Failure(
                        "not-in-inventory", case, declaration.label,
                        f"`tq catches --json` lists its note {declaration.token!r}",
                        f"exit {code}, descriptions {tokens or 'none'}",
                    )  # fmt: skip
                )
        return failures

    def examine_spec(self, spec: DeclSpec, name: str = "shrunk") -> tuple:
        with self.lock:
            cached = self.cache.get(spec)
        if cached is None:
            case = build_case(spec, name)
            cached = (case, self.examine(case))
            with self.lock:
                self.cache[spec] = cached
        return cached

    def shrink(self, spec: DeclSpec) -> DeclSpec:
        current = spec
        rejected = set()
        for _ in range(24):
            for candidate in simplifications(current):
                candidate = candidate.canonical()
                if candidate == current or candidate in rejected or not valid(candidate):
                    continue
                if self.examine_spec(candidate)[1]:
                    current = candidate
                    break
                rejected.add(candidate)
            else:
                return current
        return current

    def declaration_failures(self, noted: bool) -> tuple:
        specs = [spec for spec in declaration_specs(random.Random(SEED)) if spec.noted == noted]
        return self.spec_failures(specs, "N" if noted else "D")

    def spec_failures(self, specs: list, prefix: str) -> tuple:
        """Examine every specification, shrink the failing ones and group them by smallest history."""
        named = [(spec, f"{prefix}{index + 1:04d}") for index, spec in enumerate(specs)]
        results = self.in_parallel(lambda item: self.examine_spec(*item), named)
        failing = [(spec, name) for (spec, name), (_, failures) in zip(named, results) if failures]
        shrunk = self.in_parallel(lambda item: self.shrink(item[0]), failing)
        groups: dict = {}
        for (spec, name), smallest in zip(failing, shrunk):
            groups.setdefault(smallest, []).append((name, spec))
        return len(named), len(failing), groups

    @staticmethod
    def variation(smallest, members: list) -> str:
        """Field values among the failing cases that the smallest history does not show."""
        parts = []
        for name in smallest.__dataclass_fields__:
            values: list = []
            for spec in members:
                value = getattr(spec, name)
                if name != "salt" and value != getattr(smallest, name) and value not in values:
                    values.append(value)
            if values:
                shown = ", ".join(str(value) or "none" for value in values[:12])
                parts.append(f"{name} ({shown}{', ...' if len(values) > 12 else ''})")
        return "; ".join(parts)

    def render_groups(self, total: int, failing: int, groups: dict) -> list:
        lines = [f"{total} generated repositories, {failing} fail, {len(groups)} distinct smallest histories."]
        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0].describe()))
        for index, (smallest, members) in enumerate(ordered, start=1):
            case, failures = self.examine_spec(smallest)
            lines.append("")
            lines.append(f"[{index}] {failures[0].kind}: {smallest.describe()}")
            names = ", ".join(name for name, _ in members[:8]) + (" ..." if len(members) > 8 else "")
            lines.append(f"  seed {SEED}; reduced from {len(members)} generated case(s): {names}")
            if len(members) > 1 or members[0][1] != smallest:
                lines.append(f"  first of them: {members[0][1].describe()}")
            varied = self.variation(smallest, [spec for _, spec in members])
            if varied:
                lines.append(f"  the failing cases also vary in: {varied}")
            lines.append(f"  history (command: {case.commands}):")
            lines += print_history(case.commits, case_paths(case))
            for failure in failures:
                lines.append(f"  expected for {failure.subject}: {failure.expected}")
                lines.append(f"  actual: {failure.actual}")
        return lines

    def check_specs(self, title: str, what: str, specs: list, prefix: str) -> None:
        """One generated class: examine it, publish the report and fail on any smallest history."""
        total, failing, groups = self.spec_failures(specs, prefix)
        settled: dict = {}
        for spec in specs:
            outcome = self.cache[spec][0].outcome
            if outcome:
                settled[outcome] = settled.get(outcome, 0) + 1
        how = ", ".join(f"{count} {outcome}" for outcome, count in sorted(settled.items()))
        lines = self.render_groups(total, failing, groups)
        if how:
            lines.insert(1, f"How tq settled the declaration: {how}.")
        report = self.publish(title, lines)
        sys.stderr.write(f"jvm inventory oracle: {total} {what}, {failing} fail" + (f" ({how})" if how else "") + "\n")
        self.assertFalse(groups, "\n" + report)

    def render_failures(self, total: int, failures_by_case: list) -> list:
        failing = [(case, failures) for case, failures in failures_by_case if failures]
        lines = [f"{total} generated repositories, {len(failing)} fail."]
        for index, (case, failures) in enumerate(failing, start=1):
            lines.append("")
            lines.append(f"[{index}] {failures[0].kind}: {case.name} {case.description}")
            lines.append(f"  seed {SEED}; history (command: tq lint --since <commit 0> --json):")
            lines += print_history(case.commits, case_paths(case))
            for failure in failures:
                lines.append(f"  expected for {failure.subject}: {failure.expected}")
                lines.append(f"  actual: {failure.actual}")
        return lines

    # ----- the properties -----

    def test_every_added_or_rewritten_declaration_is_reported_or_gates(self):
        total, failing, groups = self.declaration_failures(noted=False)
        report = self.publish(
            "Declarations in a commit marked red that tq neither reports nor gates",
            self.render_groups(total, failing, groups),
        )
        sys.stderr.write(f"jvm inventory oracle: {total} declaration histories, {failing} fail\n")
        self.assertFalse(groups, "\n" + report)

    def test_noted_declaration_is_listed_or_gates(self):
        total, failing, groups = self.declaration_failures(noted=True)
        report = self.publish(
            "Noted declarations that tq lint passes and tq catches does not list",
            self.render_groups(total, failing, groups),
        )
        sys.stderr.write(f"jvm inventory oracle: {total} noted declaration histories, {failing} fail\n")
        self.assertFalse(groups, "\n" + report)

    def test_file_without_declarations_never_gates(self):
        cases = quiet_cases(random.Random(f"{SEED}:quiet"))
        unsupported = {f"Q{index:03d}" for index in range(7, 14)}
        quiet = [case for case in cases if case.name not in unsupported]
        judged = dict(zip((case.name for case in quiet), self.in_parallel(self.examine, quiet)))
        for case in cases:
            if case.name not in unsupported:
                continue
            root = self.fresh_directory()
            failures = []
            try:
                revisions = materialise(root, case.commits, self.env)
                path = case.quiet[0]
                for arguments in (("--since", revisions[0]), (path,)):
                    observed = observe_lint(TQ, root, self.env, *arguments)
                    rows = observed.findings
                    if not (observed.readable and observed.code == 1 and len(rows) == 1
                            and rows[0].get("path") == path and rows[0].get("line") == 1
                            and rows[0].get("rule") == "parse-error"
                            and "Kotest specification styles are not supported yet" in rows[0].get("message", "")):
                        failures.append(Failure(
                            "unsupported-file-row", case, f"tq lint {' '.join(arguments)}",
                            "exit 1 and exactly one named Kotest unsupported row at line 1", observed.summary(),
                        ))
            finally:
                shutil.rmtree(root, ignore_errors=True)
            judged[case.name] = failures
        results = [judged[case.name] for case in cases]
        report = self.publish(
            "Files without a test declaration that gate", self.render_failures(len(cases), list(zip(cases, results)))
        )
        sys.stderr.write(f"jvm inventory oracle: {len(cases)} files without tests\n")
        self.assertFalse([failures for failures in results if failures], "\n" + report)

    def test_compose_assertion_counts_only_on_a_node_interaction(self):
        cases = compose_cases(random.Random(f"{SEED}:compose"))
        results = self.in_parallel(self.examine, cases)
        report = self.publish(
            "Compose assertions judged against the receiver", self.render_failures(len(cases), list(zip(cases, results)))
        )
        sys.stderr.write(f"jvm inventory oracle: {len(cases)} Compose histories\n")
        self.assertFalse([failures for failures in results if failures], "\n" + report)

    def test_computed_kotest_title_is_inventoried_or_gates(self):
        self.check_specs(
            "Kotest registrations with a computed title that tq neither inventories nor gates",
            "computed-title histories",
            computed_title_specs(random.Random(f"{SEED}:computed")),
            "T",
        )

    def test_renamed_test_annotation_is_reported_or_gates(self):
        self.check_specs(
            "Tests under a typealiased, renamed or composed annotation that tq neither reports nor gates",
            "renamed-annotation histories",
            renamed_annotation_specs(random.Random(f"{SEED}:renamed")),
            "A",
        )

    def test_empty_test_body_gets_a_verdict_and_never_crashes(self):
        self.check_specs(
            "Empty test bodies: a crash, or no verdict",
            "empty-body histories",
            empty_specs(random.Random(f"{SEED}:empty")),
            "E",
        )

    def test_unreadable_file_gates_in_a_test_set_and_is_advisory_in_production(self):
        self.check_specs(
            "Unreadable files judged by source set, path spelling and checkout location",
            "unreadable-file histories",
            path_specs(random.Random(f"{SEED}:paths")),
            "P",
        )

    def test_helper_code_never_hides_a_junit_test(self):
        self.check_specs(
            "Helper code that makes a JUnit or kotlin.test file inconclusive or hides its finding",
            "helper-code histories",
            noise_specs(random.Random(f"{SEED}:noise")),
            "H",
        )

    def test_assertion_through_a_helper_or_chain_counts(self):
        self.check_specs(
            "Assertions reached through a helper, a chain or a scope function",
            "helper-and-chain histories",
            chain_specs(random.Random(f"{SEED}:chains")),
            "X",
        )

    def language_available(self, script: Path, language: str) -> str | None:
        """None when tq at the comparison revision can judge this language here, else why not."""
        probe = PlainHistory(language, f"{SEED}:probe:{language}")
        path = probe.new_path(0)
        probe.state[path] = [probe.new_test(why=True, catches=True, quality="no-assert")]
        probe.commit("Add a test without a check", "red")
        root = self.fresh_directory()
        try:
            materialise(root, probe.commits, self.env)
            code, out, err = run_tq(script, root, self.env, "lint", path, "--json")
        finally:
            shutil.rmtree(root, ignore_errors=True)
        try:
            rules = {row.get("rule") for row in json.loads(out).get("findings", [])}
        except (ValueError, AttributeError):
            rules = set()
        if "no-assert" in rules:
            return None
        detail = (err.strip().splitlines() or out.strip().splitlines() or ["no output"])[0]
        return f"tq at {COMPARISON_REVISION} cannot judge a {language} test here (exit {code}: {detail[:160]})"

    def compare_history(self, base: Path, history: PlainHistory) -> list:
        mixed = history.mixed
        root = self.fresh_directory()
        differences = []
        rows = 0
        try:
            revisions = materialise(root, history.commits, self.env)
            starts = {0, history.since, len(revisions) // 2}
            commands = [("lint --since commit %d" % start, ("lint", "--since", revisions[start], "--json"), "lint")
                        for start in sorted(starts)]  # fmt: skip
            commands.append(("lint .", ("lint", ".", "--json"), "lint"))
            commands.append(("catches --json", ("catches", "--json"), "catches"))
            for label, arguments, kind in commands:
                views = []
                for script in (base, TQ):
                    result = run_tq(script, root, self.env, *arguments)
                    view = lint_view(result, root, mixed) if kind == "lint" else catches_view(result, root, mixed)
                    views.append(view)
                rows += len(views[0][-1]) if isinstance(views[0][-1], tuple) else 0
                if views[0] != views[1]:
                    differences.append((label, views[0], views[1]))
            for start in sorted(starts):
                views = []
                for index, script in enumerate((base, TQ)):
                    ledger = root.parent / f"{root.name}-{start}-{index}.jsonl"
                    code, _, _ = run_tq(
                        script, root, self.env, "log", "record", "--since", revisions[start],
                        "--ledger", str(ledger), "--global-ledger", "none",
                    )  # fmt: skip
                    views.append(ledger_view(code, ledger, mixed))
                    ledger.unlink(missing_ok=True)
                rows += len(views[0][-1])
                if views[0] != views[1]:
                    differences.append((f"log record --since commit {start}", views[0], views[1]))
        finally:
            shutil.rmtree(root, ignore_errors=True)
        return [rows, differences]

    def test_comparison_preserves_gating_and_existing_advisories(self):
        # why: only the intentional new advisory rows may differ from the frozen baseline.
        # catches: hiding a gating row, an older advisory, or a changed CLI exit code.
        def view(rows, code=0):
            return lint_view((code, json.dumps({"findings": rows}), ""), self.scratch, False)
        empty = view([])
        advisory = {"path": "tests/test_case.py", "line": 1, "level": "advisory"}
        added = [{**advisory, "rule": rule} for rule in ("type-only-assert", "real-time", "skip-no-reason")]
        self.assertEqual(view(added), empty)
        self.assertNotEqual(view([{**row, "level": "error"} for row in added]), empty)
        self.assertNotEqual(view([{**advisory, "rule": "self-derived-expected"}]), empty)
        self.assertNotEqual(view(added, code=1), empty)

    def test_python_dart_rust_results_match_the_comparison_revision(self):
        self.compare_with_base(
            plain_histories(random.Random(f"{SEED}:plain")),
            "Python, Dart and Rust results that differ from the comparison revision",
            "Python, Dart and Rust histories",
        )

    def test_reused_test_name_matches_the_comparison_revision(self):
        self.compare_with_base(
            name_reuse_histories(random.Random(f"{SEED}:reuse")),
            "Reused Python, Dart and Rust test names whose result differs from the comparison revision",
            "reused-name histories",
        )

    def compare_with_base(self, histories: list, title: str, what: str) -> None:
        base = self.base_tq()
        if base is None:
            sys.stderr.write(f"jvm inventory oracle: comparison skipped: {self.base_reason}\n")
            self.skipTest(self.base_reason)
        skipped = {}
        for language in ("python", "dart", "rust"):
            reason = self.language_available(base, language)
            if reason:
                skipped[language] = reason
                sys.stderr.write(f"jvm inventory oracle: {language} histories skipped: {reason}\n")
        self.assertNotIn("python", skipped, "the comparison revision must judge Python here")
        histories = [history for history in histories if history.language not in skipped]
        results = self.in_parallel(lambda history: self.compare_history(base, history), histories)
        lines = [f"{len(histories)} histories compared with {COMPARISON_REVISION}."]
        lines += [f"skipped {language}: {reason}" for language, reason in skipped.items()]
        differing = 0
        seen = {}
        for history, (rows, differences) in zip(histories, results):
            seen[history.language] = seen.get(history.language, 0) + rows
            if not differences:
                continue
            differing += 1
            lines.append("")
            lines.append(f"[{differing}] {history.label}")
            lines.append(f"  seed {SEED}; history:")
            lines += print_history(history.commits)
            for label, before, after in differences:
                lines.append(f"  tq {label}")
                if isinstance(before[-1], tuple) and isinstance(after[-1], tuple):
                    lines.append(f"    exit at {COMPARISON_REVISION}: {before[0]}; exit now: {after[0]}")
                    for row in sorted(set(before[-1]) - set(after[-1]), key=repr):
                        lines.append(f"    only at {COMPARISON_REVISION}: {row}")
                    for row in sorted(set(after[-1]) - set(before[-1]), key=repr):
                        lines.append(f"    only now: {row}")
                else:
                    lines.append(f"    expected ({COMPARISON_REVISION}): {before}")
                    lines.append(f"    actual: {after}")
        report = self.publish(title, lines)
        sys.stderr.write(f"jvm inventory oracle: {len(histories)} {what}, {differing} differ\n")
        for language, rows in seen.items():
            self.assertGreater(rows, 0, f"the {language} histories produced no rows at all, so they compare nothing")
        self.assertEqual(differing, 0, "\n" + report)

    def test_history_model_matches_the_comparison_revision_on_python(self):
        """The model's reading of add, edit, move and rewrite, checked where the answer is known."""
        base = self.base_tq()
        if base is None:
            self.skipTest(self.base_reason)
        expectations = []

        def history(name: str) -> PlainHistory:
            made = PlainHistory("python", f"{SEED}:model:{name}")
            made.label = name
            return made

        h = history("add")
        path = h.new_path(0)
        h.state[path] = [h.new_test()]
        h.commit("Add a test", "red")
        expectations.append((h, NOTE_RULES))

        h = history("add, then product edit")
        h.state[h.new_path(0)] = [h.new_test()]
        h.commit("Add a test", "red")
        h.product += 1
        h.commit("Change the product", "green")
        expectations.append((h, NOTE_RULES))

        h = history("add, then test edit")
        path = h.new_path(0)
        h.state[path] = [h.new_test()]
        h.commit("Add a test", "red")
        h.state[path][0].revision = 1
        h.commit("Adjust the test input", "green")
        expectations.append((h, NOTE_RULES))

        h = history("add, then move")
        path = h.new_path(0)
        h.state[path] = [h.new_test()]
        h.commit("Add a test", "red")
        h.state[h.new_path(0)] = h.state.pop(path)
        h.commit("Move the test file", "green")
        expectations.append((h, NOTE_RULES))

        h = history("move and rewrite")
        path = h.new_path(0)
        h.state[path] = [h.new_test()]
        h.commit("Add an old test", None)
        h.since = 1
        h.state[path][0].revision = 1
        h.commit("Adjust the old test", None)
        h.state[path][0].revision = 3
        h.state[h.new_path(0)] = h.state.pop(path)
        h.commit("Move the file and rewrite the test", "red")
        expectations.append((h, NOTE_RULES))

        h = history("rewrite")
        path = h.new_path(0)
        h.state[path] = [h.new_test()]
        h.commit("Add an old test", None)
        h.since = 1
        h.state[path][0].quality = "no-assert"
        h.commit("Rewrite the test", "red")
        expectations.append((h, frozenset({"no-assert"})))

        problems = []
        for h, required in expectations:
            root = self.fresh_directory()
            try:
                revisions = materialise(root, h.commits, self.env)
                lint = observe_lint(base, root, self.env, "--since", revisions[h.since])
            finally:
                shutil.rmtree(root, ignore_errors=True)
            (path, tests), = h.state.items()
            found = {row.get("rule") for row in lint.findings if row.get("path") == path}
            if not required <= found:
                problems.append(f"{h.label}: model expects {sorted(required)} on {path}; {lint.summary()}")
        # tq: allow absence-no-control each missing required finding adds a mismatch; an empty scan fails
        self.assertFalse(problems, f"seed {SEED}\n" + "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
