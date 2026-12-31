from contextvars import ContextVar
from collections import defaultdict
from dataclasses import dataclass, field
import importlib.util
import os
from pathlib import Path
import subprocess
import tokenize

from .ast_grep_languages import ECMASCRIPT_LANGUAGES, ECMASCRIPT_OUTPUT, EXTENDED_LANGUAGES
from .source_types import Comment


JVM_SCAN_CONTEXT = ContextVar("jvm_scan_context", default=None)


@dataclass
class Test:
    name: str
    identifier: str
    line: int
    start: int
    end: int
    column: int = 0
    issues: list = field(default_factory=list)
    guarded: bool = False
    conditional: bool = False
    measured: bool = False
    qualified: str = ""
    body_hash: str = ""
    checks: int = 0
    span_columns: tuple[int, int] | None = None
    issue_messages: dict[tuple[int, str], str] | None = None
    disabled: bool = False
    ancestor_group_lines: tuple[int, ...] = ()
    # Dart declaration, then its enclosing groups. A named callback can live elsewhere.
    registration_sites: tuple[tuple[int, int], ...] = ()
    # Full ECMAScript title, evaluated as `ecmascript_titles` describes, and the offsets of the call it is in.
    title_parts: tuple[tuple[tuple[str | None, ...], bool], ...] = ()
    registration_span: tuple[int, int] = (0, 0)

    def owns(self, comment):
        return self.start <= comment.line <= self.end and comment.column >= self.column

    def owns_inventory_comment(self, comment):
        if self.span_columns is None:
            return self.owns(comment)
        first, last = self.span_columns
        return (self.start, first) <= (comment.line, comment.column) < (self.end, last)


def note_owners(path, tests, comment, *, inventory=False):
    extended = path.suffix in EXTENDED_LANGUAGES
    if inventory or extended:
        owners = [test for test in tests if test.owns_inventory_comment(comment)]
    else:
        owners = [test for test in tests if test.owns(comment)]
    if extended and owners:
        return [max(owners, key=lambda test: (test.start, test.column, -test.end))]
    return owners


class CollectionControls:
    """Resolve exact copies of a detector among files in the same lint scan."""

    def __init__(self):
        self.witnesses = defaultdict(set)
        self.pending = []
        self.deferred = []
        self.context = {}

    def record(self, path, scan_root, fingerprint, test=None, line=None):
        markers = ({"Cargo.toml", ".git"} if path.suffix == ".rs"
                   else {"pyproject.toml", "setup.py", "setup.cfg", ".git"})
        path = path.resolve()
        key = project_root(path, scan_root, markers), path.suffix, fingerprint
        if test is None:
            self.witnesses[key].add(path)
        else:
            self.pending.append((key, path, test, line))

    def merge(self, other):
        for key, paths in other.witnesses.items():
            self.witnesses[key].update(paths)
        self.pending.extend(other.pending)
        self.deferred.extend(other.deferred)
        self.context.update(other.context)

    def finish(self):
        for resolve in self.deferred:
            resolve(self.context)
        for key, path, test, line in self.pending:
            if not self.witnesses.get(key, set()) - {path}:
                test.issues.append((line, "absence-no-control"))


IGNORED = {".git", "__pycache__", ".venv", "node_modules", "target"}
RUST_PARSER_UNAVAILABLE = "Rust analysis, including source-reading and removed-absence, requires ast-grep-py."


def scan_paths(inputs, errors, *, refine_guards=False, collection_controls=None, inventory=False, parser=None,
               include_dart=None, include_ecmascript=False, jvm_root=None, kotest_root=None, jvm_specifications=None):
    """Yield parsed files and append a diagnostic for each skipped file."""
    if parser is None:
        from . import python

    paths = {}
    cwd = Path.cwd()
    legacy_suffixes = {".py", ".rs"}
    suffixes = (legacy_suffixes | EXTENDED_LANGUAGES.keys() if parser
                else legacy_suffixes | {".dart", ".kt", ".kts", ".java"})
    if include_ecmascript:
        suffixes |= ECMASCRIPT_LANGUAGES.keys()
    for item in inputs:
        path = Path(item)
        if not path.exists():
            raise FileNotFoundError(path)
        if path.is_dir():
            directory_root = path.resolve() if refine_guards else None
            scripts = []
            # Tracked JVM files are source evidence even with custom Gradle roots.
            try:
                tracked = subprocess.run(
                    ["git", "-C", str(path), "ls-files", "-z", "--", "*.kt", "*.kts", "*.java"],
                    capture_output=True)
            except FileNotFoundError:
                tracked = None
            if tracked is not None and tracked.returncode == 0:
                for entry in tracked.stdout.split(b"\0"):
                    if entry:
                        candidate = path / os.fsdecode(entry)
                        if candidate.is_file() and not candidate.is_symlink():
                            paths[candidate] = directory_root
            for directory, children, files in os.walk(path):
                children[:] = [child for child in children if child not in IGNORED
                               or (child == "target" and "src" in Path(directory).relative_to(path).parts)]
                for name in files:
                    candidate = Path(directory, name)
                    if (candidate.suffix not in {".kt", ".kts", ".java"}
                            and "target" in candidate.relative_to(path).parts[:-1]):
                        continue
                    if candidate.suffix in legacy_suffixes and not candidate.is_symlink():
                        paths[candidate] = directory_root
                    elif (candidate.suffix in suffixes and not candidate.is_symlink()
                          and (not ECMASCRIPT_OUTPUT.intersection(candidate.relative_to(path).parts[:-1])
                               or (candidate.suffix in {".kt", ".kts", ".java"}
                                   and "src" in candidate.relative_to(path).parts[:-1]))):
                        scripts.append(candidate)
            paths.update(dict.fromkeys(unignored_scripts(path, scripts), directory_root))
        elif path.suffix in suffixes and not path.is_symlink():
            paths.setdefault(path, cwd if refine_guards else None)
    index_root = kotest_root or jvm_root
    scan_token = JVM_SCAN_CONTEXT.set({index_root: jvm_specifications} if jvm_specifications is not None else {})
    try:
        for path in sorted(paths, key=str):
            if path.suffix == ".dart" and include_dart is not None and not include_dart(path):
                continue
            if not path.is_file():
                continue
            controls = CollectionControls() if collection_controls is not None else None
            try:
                if path.suffix == ".py":
                    with tokenize.open(path) as stream:
                        source = stream.read()
                    parse = parser or python.parse
                else:
                    parse = parser
                    if parse is None:
                        try:
                            from .ast_grep_lint import parse
                        except ModuleNotFoundError as error:
                            if error.name != "ast_grep_py":
                                raise
                            errors.append(finding(
                                path, 1, "parse-error",
                                ("Dart analysis requires ast-grep-py and TQ_DART_GRAMMAR."
                                 if path.suffix == ".dart" else
                                 "JVM analysis requires ast-grep-py." if path.suffix in {".kt", ".kts", ".java"}
                                 else "TypeScript and JavaScript analysis requires ast-grep-py."
                                 if path.suffix in ECMASCRIPT_LANGUAGES else RUST_PARSER_UNAVAILABLE),
                            ))
                            continue
                    source = path.read_text(encoding="utf-8")
                root = jvm_root if jvm_root is not None and path.suffix in {".kt", ".kts", ".java"} else paths[path]
                if index_root is not None and path.suffix in {".kt", ".kts", ".java"}:
                    JVM_SCAN_CONTEXT.get()["boundary"] = index_root
                parsed = parse(source, path, scan_root=root,
                               collection_controls=controls, inventory=inventory)
                if (parser is not None and path.suffix == ".py" and any("0" + digit in source for digit in "0123456789_")
                        and importlib.util.find_spec("ast_grep_py") is not None):
                    # Tree-sitter accepts decimal leading zeroes which Python rejects.
                    from .ast_grep import Syntax, line, query

                    tree = Syntax.parse(source, "python")
                    for node in query(tree.root, "integer"):
                        digits = node.text().replace("_", "")
                        if (len(digits) > 1 and digits.startswith("0") and digits.isascii()
                                and digits.isdecimal() and any(digit != "0" for digit in digits)):
                            errors.append(finding(path, line(node), "parse-error",
                                                  "Cannot parse: leading zeros in decimal integer literals"))
                            break
            except (RecursionError, MemoryError):
                errors.append(finding(path, 1, "too-deep",
                                      "advisory: Scan skipped after exceeding parser limits.", "advisory"))
                continue
            except (SyntaxError, ValueError, UnicodeDecodeError, OSError) as error:
                advisory = getattr(error, "advisory", False)
                message = ("advisory: " if advisory else "") + f"Cannot parse: {error}"
                errors.append(finding(path, getattr(error, "lineno", None) or 1, "parse-error",
                                      message, "advisory" if advisory else "error"))
                continue
            if controls is not None:
                collection_controls.merge(controls)
            yield path, *parsed
    finally:
        JVM_SCAN_CONTEXT.reset(scan_token)
        if parser is None:
            python.parse_imported_module.cache_clear()


def unignored_scripts(root, paths):
    """Apply the repository's Git ignore rules to discovered sources."""
    if not paths:
        return []
    relatives = {os.fsencode(path.relative_to(root)): path for path in paths}
    try:
        result = subprocess.run(["git", "-C", str(root), "check-ignore", "-z", "--stdin"],
                                input=b"\0".join(relatives) + b"\0", capture_output=True)
    except FileNotFoundError:
        return paths
    ignored = set(result.stdout.split(b"\0")) if result.returncode == 0 else set()
    return [path for relative, path in relatives.items() if relative not in ignored]


def finding(path, line, rule, message, level="error"):
    return dict(path=str(path), line=line, rule=rule, message=message, level=level)


def project_ancestors(directory):
    ceilings = {Path(value).resolve() for value in
                os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if value}
    directory = directory.resolve()
    for ancestor in (directory, *directory.parents):
        if ancestor in ceilings:
            break
        yield ancestor


def has_project_marker(directory, markers):
    for marker in markers:
        entry = directory / marker
        try:
            if marker != ".git":
                if entry.exists():
                    return True
            elif entry.is_dir():
                if (entry / "HEAD").is_file():
                    return True
            elif entry.is_file():
                first = entry.read_text(encoding="utf-8").splitlines()[0]
                if first.startswith("gitdir: ") and (directory / first[8:] / "HEAD").is_file():
                    return True
        except (OSError, UnicodeError, IndexError):
            continue
    return False


def nearest_project_marker(directory, markers, boundary=None):
    """Share ancestor answers for the duration of a source scan."""
    context = JVM_SCAN_CONTEXT.get()
    cache = context.setdefault("markers", {}) if context is not None else {}
    marker_set = frozenset(markers)
    visited = []
    result = None
    for parent in project_ancestors(directory):
        key = parent, marker_set, boundary
        if key in cache:
            result = cache[key]
            break
        visited.append(key)
        if has_project_marker(parent, markers) or parent == boundary:
            result = parent
            break
    for key in visited:
        cache[key] = result
    return result


def project_root(path, scan_root, markers):
    """Bound sibling resolution to a marked project, scan directory or replay ceiling."""
    path = path.resolve()
    return nearest_project_marker(path.parent, markers, scan_root) or path.parent
