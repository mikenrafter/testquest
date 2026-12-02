"""Find tests that read a product source file and assert on what they find.

A test reads product source when it loads the text of a code or markup file (or parses it into an
AST) and an assertion uses that value. Such a test passes when the spelling is present, whether or
not the code runs. Reads of files the test cannot resolve statically, of non-code data, and of
files under fixtures/, testdata/ or __fixtures__/ are not product reads. Python is read with `ast`;
TypeScript, JavaScript and Rust tests are read with ast-grep.
"""

import ast
from pathlib import Path, PurePosixPath

from .test_source import FIXTURE_DIRECTORIES, FileReader, call_name, in_test_path, is_test_path, own_nodes, python_test
from .test_syntax import (RUST_ASSERTIONS, is_rust_test, js_assertion_root, js_call, language_of,
                          literals, parse, rust_calls, rust_functions, rust_test_regions, rust_test_site,
                          string_text, walk)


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
            yield test.line


RUST_FS_PREFIXES = (("fs",), ("std", "fs"), ("tokio", "fs"), ("async_std", "fs"))
RUST_READS = {("read_to_string",)} | {
    (*prefix, name) for prefix in RUST_FS_PREFIXES for name in ("read", "read_to_string")
}
RUST_WRITES = {("File", "create")} | {
    (*prefix, *name) for prefix in RUST_FS_PREFIXES for name in (("write",), ("File", "create"))
}
RUST_INCLUDES = {("include_str",), ("include_bytes",)}
JS_READS = {"readFileSync", "readFile"}
JS_WRITES = {"writeFileSync", "writeFile", "appendFileSync", "appendFile"}


class SyntaxReads:
    """Follow file contents through the bindings and assertions of one test body."""

    def __init__(self, syntax, body, helpers=frozenset()):
        self.syntax = syntax
        self.body = body
        self.helpers = helpers
        self.rust = syntax.language == "rust"
        self.bindings = {}
        for node in walk(body):
            kind = node.kind()
            if kind in {"let_declaration", "variable_declarator", "assignment_expression"}:
                fields = {"let_declaration": ("pattern", "value"), "variable_declarator": ("name", "value"),
                          "assignment_expression": ("left", "right")}[kind]
                name, value = (node.field(field) for field in fields)
                if name is not None and name.kind() == "identifier":
                    self.bindings.setdefault(name.text(), []).append(value)
        self.constants = {name: string_text(values[0]) for name, values in self.bindings.items()
                          if len(values) == 1}
        self.calls = list(self.call_sites(body))
        self.written = {same_path(path) for _, name, args, macro in self.calls
                        if not macro and name in (RUST_WRITES if self.rust else JS_WRITES)
                        and args and (path := self.path(args[0])) is not None}
        self.tainted = set()

    def call_sites(self, node):
        if self.rust:
            for part, call in rust_calls(self.syntax, node):
                yield part, call.name, call.arguments, call.macro
        else:
            for part in walk(node):
                if part.kind() == "call_expression":
                    name, _, arguments = js_call(part)
                    yield part, name, arguments, False

    def path(self, node):
        from .ast_grep import unwrap

        node = unwrap(node)
        if node is None:
            return None
        if (value := string_text(node)) is not None:
            return value
        if node.kind() == "identifier":
            return self.constants.get(node.text())
        if self.rust and node.kind() == "reference_expression":
            return self.path(node.field("value"))
        if self.rust and node.kind() == "call_expression":
            call = self.syntax.call(node)
            if len(call.arguments) != 1 or (argument := self.path(call.arguments[0])) is None:
                return None
            if call.name in {("Path", "new"), ("PathBuf", "from")}:
                return argument
            if call.method == "join" and call.receiver is not None:
                if (root := self.path(call.receiver)) is not None:
                    return str(PurePosixPath(root, argument))
        return None

    def product_read(self, name, arguments, macro):
        if self.rust:
            if not macro and name in self.helpers:
                return True
            reads = name in (RUST_INCLUDES if macro else RUST_READS)
        else:
            if name == "createProgram":
                arrays = (part for arg in arguments for part in walk(arg) if part.kind() == "array")
                return any(product_path(path) for path in literals(arrays))
            if name == "findInFiles":
                return any(product_path(path) and same_path(path) not in self.written
                           for path in literals(arguments))
            reads = name in JS_READS
        return bool(reads and arguments and (path := self.path(arguments[0])) is not None
                    and same_path(path) not in self.written and product_path(path))

    def carries(self, node):
        return (any(part.kind() == "identifier" and part.text() in self.tainted for part in walk(node))
                or any(self.product_read(name, args, macro)
                       for _, name, args, macro in self.call_sites(node)))

    def asserts_on_source(self):
        if not any(self.product_read(name, args, macro) for _, name, args, macro in self.calls):
            return False
        while True:
            added = {name for name, values in self.bindings.items() if name not in self.tainted
                     and any(value is not None and self.carries(value) for value in values)}
            if not added:
                break
            self.tainted.update(added)
        for node, name, args, macro in self.calls:
            if self.rust:
                if macro and name and name[-1] in RUST_ASSERTIONS and any(self.carries(arg) for arg in args):
                    return True
            elif js_assertion_root(node) in {"assert", "expect"} and any(self.carries(arg) for arg in args):
                return True
        return False


def rust_hits(text, whole_file_is_test):
    syntax = parse(text, "rust")
    regions = list(rust_test_regions(syntax.root))
    functions = [(owner, function, body) for owner, function in rust_functions(syntax)
                 if (body := function.field("body")) is not None]
    helpers = set()
    for owner, function, body in functions:
        start = owner.absolute(function)
        if whole_file_is_test or any(begin <= start < end for begin, end in regions):
            reads = SyntaxReads(owner, body)
            if any(reads.product_read(name, args, macro) for _, name, args, macro in reads.calls):
                if (name := function.field("name")) is not None:
                    helpers.add((name.text(),))
    for owner, function, body in functions:
        if is_rust_test(function) and SyntaxReads(owner, body, helpers).asserts_on_source():
            yield rust_test_site(owner, function, text)[0]


def hits(path, tests):
    """Yield the lines of tests that assert on product source."""
    language = language_of(path)
    if language is None:
        yield from python_hits(path, tests)
        return
    try:
        reader = FileReader(path)
    except (OSError, UnicodeDecodeError):
        return
    if language == "rust":
        yield from rust_hits(reader.text, in_test_path(path))
    else:
        for test in tests:
            syntax = parse(reader.lines(test), language)
            if SyntaxReads(syntax, syntax.root).asserts_on_source():
                yield test.line
