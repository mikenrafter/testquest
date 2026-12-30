from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tokenize

from . import repo
from .ast_grep_languages import EXTENDED_LANGUAGES, JVM_LANGUAGES
from .quality_notes import annotations, notes_by_test
from .removed_absence import RemovedNames
from .source import scan_paths


PHASES = {"red", "green", "white-box", "re-derivation", "hardening", "review-fix", "bug-fix"}
HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
FILE_DIFF = re.compile(rb"^(?=diff --git )", re.MULTILINE)
NEW_PATH = re.compile(rb"^(?:\+\+\+ b/|rename to |copy to )(.+?)\t?$", re.MULTILINE)
CLAIM = re.compile(r"\bCLAIM\(([^)]+)\)")


JVM_MODULE_MARKERS = {"pom.xml", "build.gradle", "build.gradle.kts",
                      "settings.gradle", "settings.gradle.kts", "module.yaml"}


def source_path(path):
    return path.suffix in {".py", ".rs", ".dart", ".kt", ".kts", ".java"}


def digest(text):
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def read_source(path):
    if path.suffix == ".py":
        with tokenize.open(path) as stream:
            return stream.read()
    return path.read_text(encoding="utf-8")


def read_blobs(repository, blobs):
    if not blobs:
        return {}
    stream = subprocess.run(
        ["git", "-C", str(repository), "cat-file", "--batch"],
        input="".join(f"{blob}\n" for blob in sorted(set(blobs))).encode(),
        capture_output=True, check=True, env=repo.git_environment(),
    ).stdout
    result = {}
    offset = 0
    while offset < len(stream):
        end = stream.index(b"\n", offset)
        blob, kind, size = stream[offset:end].decode().split()
        if kind != "blob":
            raise ValueError(f"Expected a Git blob, got {kind} for {blob}")
        offset = end + 1
        end = offset + int(size)
        result[blob] = stream[offset:end]
        offset = end + 1
    return result


@lru_cache(maxsize=128)
def jvm_annotation_files(repository, revision):
    # Keywords only choose context to copy; parsed declarations determine annotation meaning.
    try:
        matches = repo.git(repository, "grep", "-l", "-z", "-e", "typealias", "-e", "annotation",
                           "-e", "interface", revision, "--", "*.kt", "*.kts", "*.java")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        matches = b""
    names = {Path(os.fsdecode(entry.split(b":", 1)[1]))
             for entry in matches.split(b"\0") if entry}
    files = {}
    for entry in repo.git(repository, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        mode, _, blob = header.decode().split()
        path = Path(os.fsdecode(name))
        if (path in names or path.name in JVM_MODULE_MARKERS) and (blob := repo.regular_blob(mode, blob)):
            files[path] = blob
    return files


def ancestor_module_files(repository, revision, path):
    files = jvm_annotation_files(repository, revision)
    return {candidate: files[candidate] for parent in path.parents for marker in JVM_MODULE_MARKERS
            if (candidate := parent / marker) in files}


@lru_cache(maxsize=None)
def jvm_specification_files(repository, revision):
    # Avoid reading or materializing JVM blobs in revisions without a specification-import seed.
    try:
        repo.git(repository, "grep", "-q", "-E", "-e", "kotest.*core.*spec", revision, "--", "*.kt", "*.kts", "*.java")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        return frozenset()
    files = {}
    for entry in repo.git(repository, "ls-tree", "-r", "-z", revision).split(b"\0"):
        if entry:
            header, name = entry.split(b"\t", 1)
            mode, _, blob = header.decode().split()
            path = Path(os.fsdecode(name))
            if path.suffix in JVM_LANGUAGES and (blob := repo.regular_blob(mode, blob)):
                files[path] = blob
    from .ast_grep_jvm import kotest_files
    blobs = read_blobs(repository, files.values())
    return kotest_files(tuple(sorted((path, blobs[blob]) for path, blob in files.items())))


def scan_blobs(repository, files, *, require_parse=True, parser=None, parse_errors=None, jvm_context=None, kotest_context=None):
    """Read Git blobs into isolated language scopes and return tests with their source."""
    selected_jvm = {path: blob for path, blob in files.items() if path.suffix in JVM_LANGUAGES}
    ancestors = {parent for path in selected_jvm for parent in path.parents}
    context = {path: blob for path, blob in (jvm_context or {}).items()
               if path.name not in JVM_MODULE_MARKERS
               or path.parent in ancestors} if selected_jvm else {}
    blobs = read_blobs(repository, [*files.values(), *context.values()])
    with tempfile.TemporaryDirectory(prefix="tq-history-") as directory:
        base = Path(directory)
        with tempfile.TemporaryDirectory(prefix="tq-jvm-history-") as jvm_directory:
            jvm_base = Path(jvm_directory).resolve()
            if selected_jvm:
                # Bound JVM sibling lookup to this materialized revision.
                repo.git(jvm_base, "init", "-q")
            for path, blob in context.items():
                output = jvm_base / path
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(blobs[blob])
            roots = {}
            for path, blob in files.items():
                root = jvm_base if path.suffix in JVM_LANGUAGES else base
                output = root / path
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(blobs[blob])
                roots[output] = root
            errors = []
            for path, tests, comments in scan_paths(list(roots), errors, inventory=True, parser=parser,
                                                    include_ecmascript=True, jvm_root=jvm_base,
                                                    jvm_specifications=kotest_context):
                if tests:
                    yield path.relative_to(roots[path]), tests, comments, read_source(path).splitlines()
            for row in errors:
                path = Path(row["path"])
                row["path"] = str(path.relative_to(roots[path]))
            if parse_errors is not None:
                parse_errors.extend(errors)
            fatal = [row for row in errors if row.get("level", "error") == "error"
                     and (parse_errors is None or Path(row["path"]).suffix not in JVM_LANGUAGES)]
            if fatal and require_parse:
                row = fatal[0]
                relative = Path(row["path"])
                raise ValueError(f'Unable to inventory {relative}:{row["line"]}: {row["message"]}')


def destination(section):
    """The new path of one file's section of a Git patch, so hunks never pool across files."""
    found = NEW_PATH.search(section)
    return Path(os.fsdecode(found[1])) if found else None


def overlaps(test, start, count):
    return count > 0 and min(test.line, test.start) < start + count and start <= test.end


class ChangedTests:
    """Select current tests intersected by Git hunks, including removals in the old span."""

    def __init__(self, repository, ref, *, parser=None, include_extended=False):
        self.repository = repository
        self.parser = parser
        self.ref = repo.resolve(repository, ref)
        self.unreadable = set()
        self.supported_replacements = set()
        self.untracked = repo.untracked(repository)
        self.changed = {
            new: (old, blob) for old, new, blob, _ in
            repo.differences(repository, self.ref, renames=True, break_rewrites=True) if source_path(new) or ((parser is not None or include_extended) and new.suffix in EXTENDED_LANGUAGES)
        }

    def includes_path(self, path):
        relative = Path(os.path.relpath(path, self.repository))
        return relative in self.changed or relative in self.untracked

    def removed_names(self, selected_tests):
        return RemovedNames(self.repository, self.ref, selected_tests)

    def __call__(self, path, tests):
        relative = Path(os.path.relpath(path, self.repository))
        if relative in self.untracked:
            return tests
        if not tests or relative not in self.changed:
            return []
        if relative in self.unreadable or relative in self.supported_replacements:
            return tests
        old, blob = self.changed[relative]
        paths = [relative] if old == relative else [old, relative]
        # Pin the prefixes and quoting: user settings such as diff.noprefix change the headers parsed below.
        patch = repo.git(self.repository, "-c", "core.quotePath=false", "--literal-pathspecs", "diff",
                         "--src-prefix=a/", "--dst-prefix=b/", "--find-renames", "--break-rewrites", "--no-color",
                         "--no-ext-diff", "--no-textconv", "--no-indent-heuristic", "-U0",
                         self.ref, "--", *map(str, paths))
        hunks = [tuple(int(value or b"1") for value in groups)
                 for section in FILE_DIFF.split(patch) if destination(section) == relative
                 for groups in HUNK.findall(section)]
        selected = [test for test in tests if any(overlaps(test, start, count)
                                                 for _, _, start, count in hunks)]
        old_hunks = [(start, count) for start, count, _, _ in hunks if count]
        if old_hunks and blob and len(selected) < len(tests):
            errors = []
            previous_files = scan_blobs(self.repository, {old: blob}, require_parse=False,
                                       parser=self.parser, parse_errors=errors,
                                       jvm_context=ancestor_module_files(self.repository, self.ref, old) if old.suffix in JVM_LANGUAGES else None,
                                        kotest_context=jvm_specification_files(self.repository, self.ref) if old.suffix in JVM_LANGUAGES else None)
            previous = {test.qualified for _, old_tests, _, _ in previous_files for test in old_tests
                        if any(overlaps(test, start, count) for start, count in old_hunks)}
            if errors and all("Kotest specification styles are not supported yet" in row.get("message", "")
                              for row in errors):
                self.supported_replacements.add(relative)
                return tests
            if any(Path(row['path']).suffix in {'.kt', '.kts', '.java'} for row in errors):
                self.unreadable.add(relative)
                return tests
            selected.extend(test for test in tests if test not in selected and test.qualified in previous)
        return selected


@dataclass(frozen=True)
class TestVersion:
    path: Path
    qualified: str
    hash: str
    source: str
    checks: int
    catches: tuple
    claim: str | None
    text: str = ""
    line: int = 1
    why: tuple = ()
    disabled: bool = False

    @property
    def test(self):
        return f"{self.path}::{self.qualified}"

    def ref(self):
        return {"test": self.test, "hash": self.hash}


def inventory(repository, files, *, require_parse=True, parse_errors=None, jvm_context=None, kotest_context=None):
    versions = {}
    for path, tests, comments, lines in scan_blobs(repository, files, require_parse=require_parse,
                                                 parse_errors=parse_errors, jvm_context=jvm_context, kotest_context=kotest_context):
        for test, notes in notes_by_test(path, lines, tests, comments):
            name = f"{path}::{test.qualified}"
            why, catches = annotations(notes)
            claim = next((match.group(1) for comment in comments if test.owns_inventory_comment(comment)
                          and (match := CLAIM.search(comment.text))), None)
            span = lines[test.start - 1:test.end]
            if test.span_columns is not None and span:
                first, last = test.span_columns
                span[-1] = span[-1][:last]
                span[0] = span[0][first:]
            source = "\n".join(span)
            versions[name] = TestVersion(path, test.qualified, test.body_hash, digest(source), test.checks, catches, claim, source, test.line, why, test.disabled)
    return versions


def compare(before, after, moves):
    """Match generated titles by body, then names and uniquely moved bodies."""
    dynamic_before, dynamic_after = defaultdict(list), defaultdict(list)
    for versions, grouped, renamed in ((before, dynamic_before, True), (after, dynamic_after, False)):
        for version in versions.values():
            if version.path.suffix in {".kt", ".kts", ".java"} and "<dynamic:" in version.qualified:
                parts = []
                for part in version.qualified.split("::"):
                    expression, separator, ordinal = part.rpartition("#")
                    parts.append(expression + "#>" if separator and ordinal.endswith(">")
                                 and ordinal[:-1].isdigit() else part)
                title = "::".join(parts)
                path = moves.get(version.path, version.path) if renamed else version.path
                grouped[path, title, version.hash].append(version)
    for key in sorted(dynamic_before.keys() & dynamic_after.keys()):
        old_versions = sorted(dynamic_before[key], key=lambda version: version.line)
        new_versions = sorted(dynamic_after[key], key=lambda version: version.line)
        for old, new in zip(old_versions, new_versions):
            yield before.pop(old.test), after.pop(new.test)
    for name in sorted(before.keys() & after.keys()):
        yield before.pop(name), after.pop(name)
    for name in sorted(before):
        old = before[name]
        if old.path not in moves:
            continue
        moved = f"{moves[old.path]}::{old.qualified}"
        if moved in after and old.hash == after[moved].hash:
            yield before.pop(name), after.pop(moved)
    old_bodies, new_bodies = defaultdict(list), defaultdict(list)
    for version in before.values():
        old_bodies[version.hash].append(version)
    for version in after.values():
        new_bodies[version.hash].append(version)
    for body in sorted(old_bodies.keys() & new_bodies.keys()):
        if len(old_bodies[body]) == len(new_bodies[body]) == 1:
            old, = old_bodies[body]
            new, = new_bodies[body]
            yield before.pop(old.test), after.pop(new.test)
    for old in before.values():
        yield old, None
    for new in after.values():
        yield None, new


def commits(repository, base, head, *, first_parent=False):
    records = repo.git(
        repository, "log", "--reverse", "--topo-order", "-z",
        "--format=%H%x00%aI%x00%an%x00%(trailers:key=Test-Phase,valueonly,separator=%x1f)"
        "%x00%(trailers:key=Co-Authored-By,valueonly,separator=%x1f)"
        "%x00%(trailers:key=Build-Loop-Ledger,valueonly,separator=%x1f)",
        *(["--first-parent", "--no-merges"] if first_parent else []),
        f"{base}..{head}", "--",
    ).decode(errors="replace").split("\0")
    for index in range(0, len(records) - 1, 6):
        commit, date, author, phases, authors, build_loop = records[index:index + 6]
        phase = phases.split("\x1f")[-1].strip()
        yield (commit, date, author, phase if phase in PHASES else "unknown",
               [name.split("<", 1)[0].strip() for name in authors.split("\x1f") if name.strip()],
               build_loop.strip() or None)


def versions_in_commit(repository, commit, parents, *, suffixes=None, require_parse=True, parse_errors=None, supported_replacements=None):
    def included(path):
        return path.suffix in suffixes if suffixes is not None else source_path(path)

    if not parents:
        files = {}
        for entry in repo.git(repository, "ls-tree", "-r", "-z", commit).split(b"\0"):
            if entry:
                header, name = entry.split(b"\t", 1)
                mode, _, blob = header.decode().split()
                path = Path(os.fsdecode(name))
                if included(path) and (blob := repo.regular_blob(mode, blob)):
                    files[path] = blob
        context = jvm_annotation_files(repository, commit) if any(path.suffix in JVM_LANGUAGES for path in files) else None
        return {}, inventory(repository, files, require_parse=require_parse, parse_errors=parse_errors,
                             jvm_context=context, kotest_context=jvm_specification_files(repository, commit) if context is not None else None), {}
    before, after, moves = {}, {}, {}
    for old, new, old_blob, new_blob in repo.differences(repository, parents[0], commit, renames=True):
        if old_blob and included(old):
            before[old] = old_blob
        if new_blob and included(new):
            after[new] = new_blob
        if old != new:
            moves[old] = new
    before_context = (jvm_annotation_files(repository, parents[0])
                      if any(path.suffix in JVM_LANGUAGES for path in before) else None)
    after_context = (jvm_annotation_files(repository, commit)
                     if any(path.suffix in JVM_LANGUAGES for path in after) else None)
    before_errors, after_errors = [], []
    previous = inventory(repository, before, require_parse=require_parse, parse_errors=before_errors,
                         jvm_context=before_context, kotest_context=jvm_specification_files(repository, parents[0]) if before_context is not None else None)
    current = inventory(repository, after, require_parse=require_parse, parse_errors=after_errors,
                        jvm_context=after_context, kotest_context=jvm_specification_files(repository, commit) if after_context is not None else None)
    unreadable = {Path(row["path"]) for row in after_errors}
    replaced = {moves.get(Path(row["path"]), Path(row["path"])) for row in before_errors
                if "Kotest specification styles are not supported yet" in row.get("message", "")
                and moves.get(Path(row["path"]), Path(row["path"])) in after
                and moves.get(Path(row["path"]), Path(row["path"])) not in unreadable}
    if supported_replacements is not None:
        supported_replacements.update(replaced)
    errors = [row for row in before_errors
              if moves.get(Path(row["path"]), Path(row["path"])) not in replaced] + after_errors
    if parse_errors is not None:
        parse_errors.extend(errors)
    elif require_parse:
        fatal = next((row for row in errors if row.get("level", "error") == "error"), None)
        if fatal is not None:
            raise ValueError(f"Unable to inventory {fatal['path']}:{fatal['line']}: {fatal['message']}")
    return previous, current, moves


def commit_generations(repository, base, head):
    """Topological depth orders lifecycle transitions even when an earlier range is backfilled."""
    depths = {}
    graph = repo.git(repository, "rev-list", "--parents", "--reverse", "--topo-order", base, head, "--")
    for line in graph.decode().splitlines():
        commit, *parents = line.split()
        depth = 1 + max((depths[parent] for parent in parents), default=0)
        depths[commit] = depth
        yield commit, parents, depth
