"""Find tests that read a product source file and assert on what they find.

A test reads product source when it loads the text of a code or markup file (or parses it into an
AST) and an assertion uses that value. Such a test passes when the spelling is present, whether or
not the code runs. Reads of files the test cannot resolve statically, of non-code data, and of
files under fixtures/, testdata/ or __fixtures__/ are not product reads. Python is read with `ast`.
"""

import ast
from pathlib import Path, PurePosixPath

from .removed_absence import FIXTURE_DIRECTORIES, FileReader, call_name, is_test_path, own_nodes, python_test


PRODUCT_SUFFIXES = {
    ".py", ".pyi", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".go", ".java",
    ".kt", ".cs", ".c", ".cc", ".cpp", ".h", ".hpp", ".rb", ".php", ".swift", ".dart", ".sh", ".bash",
    ".sql", ".html", ".htm", ".css", ".scss", ".vue", ".svelte",
}
WRITE_MODES = set("wax+")
SOURCE_INSPECTORS = {"getsource", "getsourcelines", "getsourcefile"}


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
        self.written = {path for node in nodes if isinstance(node, ast.Call) and (path := self.write_target(node))}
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
            return self.resolve(call.args[0])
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
        elif isinstance(func, ast.Attribute) and func.attr in {"read_text", "read_bytes", "open"}:
            path, written = self.resolve(func.value), func.attr == "open" and self.write_mode(node, 0)
        else:
            return False
        return path is not None and not written and path not in self.written and product_path(path)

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


def hits(path, tests):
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
