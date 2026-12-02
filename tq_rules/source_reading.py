"""Find tests that read a product source file and assert on what they find.

A test reads product source when it loads the text of a code or markup file (or parses it into an
AST) and an assertion uses that value. Such a test passes when the spelling is present, whether or
not the code runs. Reads of files the test cannot resolve statically, of non-code data, and of
files under fixtures/, testdata/ or __fixtures__/ are not product reads. Python is read with `ast`;
TypeScript, JavaScript and Rust tests are read from their source text with strings and comments masked.
"""

import ast
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path, PurePosixPath
import re
import subprocess

from . import repo
from .removed_absence import (FIXTURE_DIRECTORIES, JS_STATEMENT, RUST_MACRO, FileReader, call_name, closing,
                              is_test_path, mask, own_nodes, python_test, split_top, without_rust_tests)


PRODUCT_SUFFIXES = {
    ".py", ".pyi", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".go", ".java",
    ".kt", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp", ".rb", ".php", ".swift", ".dart", ".sh", ".bash",
    ".sql", ".html", ".htm", ".css", ".scss", ".vue", ".svelte",
}
WRITE_MODES = set("wax+")
OPENING_MODULES = {"tokenize", "io", "codecs", "builtins"}
SOURCE_INSPECTORS = {"getsource", "getsourcelines", "getsourcefile"}


def same_path(value):
    """One spelling for a path, so `./gen.py` and `gen.py` compare equal."""
    return str(PurePosixPath(value.replace("\\", "/")))


def product_path(value):
    """True when a path names product source: code or markup outside fixture directories."""
    path = PurePosixPath(value.replace("\\", "/"))
    return (path.suffix.lower() in PRODUCT_SUFFIXES and not FIXTURE_DIRECTORIES.intersection(path.parts[:-1])
            and not is_test_path(Path(*path.parts)))


class PythonReads:
    """Follow product source through the locals of one test function."""

    def __init__(self, function):
        self.function = function
        nodes = list(ast.walk(function))
        counts = {}
        for node in nodes:
            for target in self.targets(node):
                counts[target] = counts.get(target, 0) + 1
        self.constants = {}
        for node in nodes:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if counts.get(name) == 1 and (path := self.resolve(node.value)) is not None:
                    self.constants[name] = path
        self.written = {same_path(path) for node in nodes if isinstance(node, ast.Call) and (path := self.write_target(node))}
        self.tainted = set()
        changed = True
        while changed:
            changed = False
            for node in nodes:
                for target, value in self.bindings(node):
                    if target not in self.tainted and self.carries(value):
                        self.tainted.add(target)
                        changed = True

    @staticmethod
    def targets(node):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr, ast.For, ast.AsyncFor)):
            parts = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
            for part in parts:
                for name in ast.walk(part) if part is not None else ():
                    if isinstance(name, ast.Name):
                        yield name.id
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                for name in ast.walk(item.optional_vars) if item.optional_vars is not None else ():
                    if isinstance(name, ast.Name):
                        yield name.id

    def bindings(self, node):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        yield name.id, node.value
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            for name in ast.walk(node.target):
                if isinstance(name, ast.Name):
                    yield name.id, node.value
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            for name in ast.walk(node.target):
                if isinstance(name, ast.Name):
                    yield name.id, node.iter
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                for name in ast.walk(item.optional_vars) if item.optional_vars is not None else ():
                    if isinstance(name, ast.Name):
                        yield name.id, item.context_expr

    def resolve(self, node):
        """The path a node names when every part is a literal or a constant of this function."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return self.constants.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            left, right = self.resolve(node.left), self.resolve(node.right)
            return None if left is None or right is None else str(PurePosixPath(left, right))
        if isinstance(node, ast.Call) and call_name(node) == "Path" and node.args and not node.keywords:
            parts = [self.resolve(argument) for argument in node.args]
            return None if None in parts else str(PurePosixPath(*parts))
        return None

    def write_target(self, call):
        func = call.func
        if isinstance(func, ast.Attribute) and func.attr in {"write_text", "write_bytes"}:
            return self.resolve(func.value)
        if call_name(call) == "open" and call.args and self.write_mode(call, 1):
            return self.resolve(call.args[0])  # also io.open and codecs.open
        if isinstance(func, ast.Attribute) and func.attr == "open" and self.write_mode(call, 0):
            return self.resolve(func.value)
        return None

    @staticmethod
    def write_mode(call, position):
        mode = call.args[position] if len(call.args) > position else next(
            (keyword.value for keyword in call.keywords if keyword.arg == "mode"), None)
        return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and bool(WRITE_MODES & set(mode.value))

    def reads_product(self, node):
        """True for a call that loads, or opens, a product source file or asks Python for source."""
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if call_name(node) in SOURCE_INSPECTORS:
            return True
        if call_name(node) == "open" and isinstance(func, ast.Name) and node.args:
            path, written = self.resolve(node.args[0]), self.write_mode(node, 1)
        elif (isinstance(func, ast.Attribute) and func.attr == "open" and isinstance(func.value, ast.Name)
              and func.value.id in OPENING_MODULES and node.args):
            path, written = self.resolve(node.args[0]), self.write_mode(node, 1)  # tokenize.open, io.open, ...
        elif isinstance(func, ast.Attribute) and func.attr in {"read_text", "read_bytes", "open"}:
            path, written = self.resolve(func.value), func.attr == "open" and self.write_mode(node, 0)
        else:
            return False
        return path is not None and not written and same_path(path) not in self.written and product_path(path)

    def carries(self, node):
        return any(self.reads_product(part) or (isinstance(part, ast.Name) and part.id in self.tainted)
                   for part in ast.walk(node))

    def asserts_on_source(self):
        for node in own_nodes(self.function):
            if isinstance(node, ast.Assert) and self.carries(node.test):
                return True
            if isinstance(node, ast.Call) and call_name(node).startswith("assert") and any(
                    self.carries(argument) for argument in [*node.args, *(keyword.value for keyword in node.keywords)]):
                return True
        return False


JS_READ = re.compile(r"(?<![\w$])(?:[\w$]+\s*\.\s*)*(?:readFileSync|readFile)\s*\(")
JS_PROGRAM = re.compile(r"(?<![\w$])(?:[\w$]+\s*\.\s*)*createProgram\s*\(")
JS_DECLARATION = re.compile(r"(?<![\w$.])(?:(?:const|let|var)\s+)?([A-Za-z_$][\w$]*)\s*(?::[^=;\n]+)?=(?![=>])")
JS_FIND_IN_FILES = re.compile(r"(?<![\w$])(?:[\w$]+\s*\.\s*)*findInFiles\s*\(")
JS_WRITE = re.compile(r"(?<![\w$])(?:[\w$]+\s*\.\s*)*(?:writeFileSync|writeFile|appendFileSync|appendFile)\s*\(")


@dataclass(frozen=True)
class FilesystemCall:
    """A Rust call that reads or writes a file, with the module prefixes it is accepted under."""
    direction: str
    name: str
    prefixes: tuple[str, ...]


ASYNC_FS = ("fs::", "std::fs::", "tokio::fs::", "async_std::fs::")
FILESYSTEM_CALLS = (
    FilesystemCall("read", "include_str!", ("",)),
    FilesystemCall("read", "include_bytes!", ("",)),
    FilesystemCall("read", "read_to_string", ("", *ASYNC_FS)),
    FilesystemCall("read", "read", ASYNC_FS),
    FilesystemCall("write", "write", ASYNC_FS),
    FilesystemCall("write", "File::create", ("", *ASYNC_FS)),
)


def call_pattern(direction):
    """One pattern for every call of a direction, built from FILESYSTEM_CALLS."""
    alternatives = []
    for call in FILESYSTEM_CALLS:
        if call.direction != direction:
            continue
        prefixes = "|".join(re.escape(prefix) for prefix in sorted(call.prefixes, key=len, reverse=True) if prefix)
        optional = "?" if "" in call.prefixes else ""
        alternatives.append(f"(?:{prefixes}){optional}{re.escape(call.name)}" if prefixes else re.escape(call.name))
    return re.compile(rf"(?<![\w.:])(?:{'|'.join(alternatives)})\s*\(")


RUST_READ = call_pattern("read")
RUST_WRITE = call_pattern("write")
RUST_PATH_ROOT = re.compile(r"(?:Path::new|PathBuf::from)\s*\(")
RUST_FUNCTION = re.compile(r"\bfn\s+([A-Za-z_]\w*)")
RUST_LET = re.compile(r"\blet\s+(?:mut\s+)?([A-Za-z_]\w*)\s*(?::[^=;]+)?=")


class TextReads:
    """Follow product source through one TypeScript or Rust test, read as masked text."""

    def __init__(self, text, rust, helpers=frozenset()):
        self.helpers = helpers
        self.text = text
        self.masked, self.strings = mask(text, rust)
        self.rust = rust
        self.bindings = {}
        self.constants = {}
        pattern = RUST_LET if rust else JS_DECLARATION
        for match in pattern.finditer(self.masked):
            end = self.statement_end(match.end())
            self.bindings.setdefault(match[1], []).append((match.end(), end))
            literal = self.literal(match.end(), end)
            if literal is not None:
                self.constants.setdefault(match[1], []).append(literal)
        self.written = {same_path(path) for start, end in self.calls(RUST_WRITE if rust else JS_WRITE)
                        if (path := self.path_of(*self.first_argument(start, end))) is not None}
        self.reads = list(self.product_reads())
        self.tainted = set()
        changed = True
        while changed:
            changed = False
            for name, spans in self.bindings.items():
                if name not in self.tainted and any(self.carries(*span) for span in spans):
                    self.tainted.add(name)
                    changed = True

    def statement_end(self, start):
        """End of a binding: `;`, or a newline that does not continue the expression."""
        depth = 0
        for index in range(start, len(self.masked)):
            char = self.masked[index]
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
                if depth < 0:
                    return index
            elif depth == 0 and char == ";":
                return index
            elif depth == 0 and char == "\n" and not self.rust and not self.continues(start, index):
                return index
        return len(self.masked)

    def continues(self, start, newline):
        """True when a formatter wrapped the expression: nothing yet after `=`, a trailing operator, or a next line that starts with one."""
        so_far = self.masked[start:newline].rstrip()
        following = self.masked[newline:].lstrip()
        leading = following[:1] in {".", "?", ":", "&", "|", "+", "*", "%", "<", ">", "="} and following[:2] != "=>"
        return not so_far or so_far[-1] in "+-*/%&|?:=,.<>(" or leading

    def literal(self, start, end):
        """The string literal that makes up a whole range, if any."""
        inside = [(a, b) for a, b in self.strings if start <= a and b <= end]
        if len(inside) == 1:
            a, b = inside[0]
            if self.masked[start:end].strip().lstrip("&").strip() == self.masked[a - 1:b + 1]:
                return self.text[a:b]
        return None

    def path_of(self, start, end):
        """The path an argument names, or None unless every part is a literal or a constant bound once."""
        if self.rust:
            return self.rust_path(self.masked[start:end].strip().lstrip("&").strip(), start)
        if (literal := self.literal(start, end)) is not None:
            return literal
        return self.constant(self.masked[start:end].strip())

    def constant(self, name):
        found = self.constants.get(name, [])
        return found[0] if len(found) == 1 and len(self.bindings.get(name, [])) == 1 else None

    def rust_path(self, expression, offset):
        """Resolve `"a"`, a constant, `Path::new(..)`/`PathBuf::from(..)`, and `.join(..)` chains of those."""
        start = offset + self.masked[offset:].index(expression) if expression else offset
        if (literal := self.literal(start, start + len(expression))) is not None:
            return literal
        if (root := RUST_PATH_ROOT.match(expression)) is None:
            return self.constant(expression)
        opener = root.end() - 1
        parts = [self.path_of(start + opener + 1, start + closing(expression, opener))]
        position = closing(expression, opener) + 1
        while join := re.compile(r"\s*\.\s*join\s*\(").match(expression, position):
            end = closing(expression, join.end() - 1)
            parts.append(self.path_of(start + join.end(), start + end))
            position = end + 1
        if position != len(expression) or None in parts:
            return None
        return str(PurePosixPath(*parts))

    def calls(self, pattern):
        for match in pattern.finditer(self.masked):
            yield match.end() - 1, closing(self.masked, match.end() - 1) + 1

    def first_argument(self, opener, end):
        arguments = split_top(self.masked, opener + 1, end - 1)
        if not arguments:
            return opener + 1, opener + 1
        begin = opener + 1 + self.masked[opener + 1:end - 1].find(arguments[0])
        return begin, begin + len(arguments[0])

    def product_reads(self):
        for match in (RUST_READ if self.rust else JS_READ).finditer(self.masked):
            opener = match.end() - 1
            end = closing(self.masked, opener)
            path = self.path_of(*self.first_argument(opener, end + 1))
            if path is not None and same_path(path) not in self.written and product_path(path):
                yield match.start(), end + 1
        if self.rust:
            for name in self.helpers:
                for match in re.finditer(rf"(?<![\w.:]){re.escape(name)}\s*\(", self.masked):
                    yield match.start(), closing(self.masked, match.end() - 1) + 1
            return
        for match in JS_PROGRAM.finditer(self.masked):
            opener = match.end() - 1
            end = closing(self.masked, opener)
            if any(product_path(self.text[a:b]) for a, b in self.strings
                   if opener < a and b < end and "[" in self.masked[opener:a] and "]" in self.masked[b:end + 1]):
                yield match.start(), end + 1
        for match in JS_FIND_IN_FILES.finditer(self.masked):
            end = closing(self.masked, match.end() - 1)
            if any(product_path(self.text[a:b]) and same_path(self.text[a:b]) not in self.written
                   for a, b in self.strings if match.end() < a and b < end):
                yield match.start(), end + 1

    def carries(self, start, end):
        if any(start <= a and b <= end for a, b in self.reads):
            return True
        region = self.masked[start:end]
        return any(re.search(rf"(?<![\w$.]){re.escape(name)}(?![\w$])", region) for name in self.tainted)

    def asserts_on_source(self):
        pattern = RUST_MACRO if self.rust else JS_STATEMENT
        for match in pattern.finditer(self.masked):
            opener = match.end() - 1
            if self.carries(opener, closing(self.masked, opener) + 1):
                return True
        return False


def rust_source_helpers(text, whole_file_is_test):
    """Names of test-code functions in this file whose body reads product source.

    A product function that embeds a template is behaviour, so only functions in test code count: items under a
    test cfg or test attribute, or every function when the file itself is a test file.
    """
    masked, _ = mask(text, rust=True)
    tests_only = without_rust_tests(text)
    helpers = set()
    for match in RUST_FUNCTION.finditer(masked):
        if not whole_file_is_test and tests_only[match.start()] == text[match.start()]:
            continue
        brace, semicolon = masked.find("{", match.end()), masked.find(";", match.end())
        if brace < 0 or 0 <= semicolon < brace:
            continue
        if TextReads(text[brace:closing(masked, brace) + 1], rust=True).reads:
            helpers.add(match[1])
    return frozenset(helpers)


@lru_cache(maxsize=None)
def repository_root(directory):
    try:
        return repo.root(directory)
    except (subprocess.CalledProcessError, OSError):
        return None


def in_test_path(path):
    """Whether a file is a test file by its path from the repository root, wherever tq runs from."""
    resolved = Path(path).resolve()
    root = repository_root(resolved.parent)
    return is_test_path(resolved.relative_to(root) if root else Path(os.path.relpath(resolved)))


TEXT_SUFFIXES = {".rs": True, ".ts": False, ".tsx": False, ".js": False, ".jsx": False, ".mjs": False, ".cjs": False}


def hits(path, tests):
    """Yield each test that asserts on the text or syntax of a product source file."""
    suffix = Path(path).suffix
    if suffix in TEXT_SUFFIXES:
        try:
            reader = FileReader(path)
        except (OSError, UnicodeDecodeError):
            return
        helpers = rust_source_helpers(reader.text, in_test_path(path)) if TEXT_SUFFIXES[suffix] else frozenset()
        for test in tests:
            if TextReads(reader.lines(test), TEXT_SUFFIXES[suffix], helpers).asserts_on_source():
                yield test
        return
    yield from python_hits(path, tests)


def python_hits(path, tests):
    """Yield each Python test that asserts on the text or AST of a product source file."""
    if Path(path).suffix != ".py":
        return
    try:
        reader = FileReader(path)
        tree = ast.parse(reader.text)
    except (OSError, UnicodeDecodeError, SyntaxError):
        return
    for test in tests:
        function = python_test(tree, test)
        if function is not None and PythonReads(function).asserts_on_source():
            yield test
