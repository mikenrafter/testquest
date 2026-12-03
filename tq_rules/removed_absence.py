"""Find tests whose every check says that something the change removed is gone.

A path is "removed" when the base revision has it and the working tree no longer does.
Text is "removed" when it occurs outside tests at base and no longer does. Python tests
are read with `ast`. TypeScript, JavaScript and Rust tests are read with ast-grep. Other languages are not inspected.
"""

import ast
import os
from pathlib import Path
import subprocess

from . import repo
from .test_source import FileReader, call_name, is_test_path, own_nodes, python_test
from .test_syntax import (RUST_ASSERTIONS, js_assertion_root, js_call, js_expect_chain, language_of, literals,
                          parse, rust_calls, rust_functions, rust_test_regions, rust_test_site, string_text, walk)


JS_ABSENT = {"toBeNull", "toBeUndefined", "toBeFalsy", "toBeHidden", "toBeEmptyDOMElement",
             "toBeEmpty", "false", "null", "undefined", "empty", "falsy", "notExist"}
JS_LENGTH = {"toHaveLength", "toHaveCount", "lengthOf", "length", "size"}
JS_EQUAL = {"toBe", "toEqual", "toStrictEqual", "equal", "equals", "eql", "deep", "strictEqual"}
JS_THROWS = ("toThrow", "throw", "rejects")
JS_FILLER = {"to", "be", "been", "is", "that", "which", "and", "has", "have", "with", "at", "of",
             "same", "deep", "resolves"}
ASSERT_ABSENT = {"doesNotMatch", "notInclude", "notIncludeMembers", "notProperty", "isFalse", "isNull",
                 "isUndefined", "isNotOk", "notOk", "isEmpty", "notExists"}
ASSERT_EQUAL = {"equal", "strictEqual", "deepEqual", "deepStrictEqual"}
PY_ABSENT_METHODS = {"assertNotIn", "assertNotRegex", "assertNotRegexpMatches", "assertNotContains",
                     "assertIsNone"}
PY_EQUAL_METHODS = {"assertEqual", "assertEquals", "assertListEqual", "assertTupleEqual",
                    "assertSequenceEqual", "assertDictEqual", "assertSetEqual", "assertIs",
                    "assertCountEqual"}
MISSING_ERRORS = {"AttributeError", "ImportError", "ModuleNotFoundError", "FileNotFoundError",
                  "NameError"}
COUNTS = ("len", "count", "size")
MIN_LITERAL = 4


def is_changelog(path):
    name = path.name.lower()
    stem, dot, extension = name.partition(".")
    return stem.startswith(("changelog", "news", "history", "release")) and (
        not dot or extension in {"md", "rst", "txt", "adoc"})


class RemovedNames:
    """Answer from Git whether a literal names a path or text the change removed."""

    def __init__(self, repository, ref, selected_tests):
        self.repository = Path(repository)
        self.ref = ref
        self.inspected = {Path(os.path.relpath(path, repository))
                          for path, tests in selected_tests.items() if tests}
        self.base = None
        self.renamed_to = None
        self.cache = {}

    def load(self):
        if self.base is None:
            listing = repo.git(self.repository, "ls-tree", "-r", "--name-only", "-z", self.ref)
            self.base = [os.fsdecode(name) for name in listing.split(b"\0") if name]
            self.renamed_to = {old: new for old, new, *_ in repo.differences(
                self.repository, self.ref, renames=True, break_rewrites=True) if old != new}

    def __call__(self, literal):
        if literal not in self.cache:
            self.cache[literal] = self.decide(literal)
        return self.cache[literal]

    def decide(self, literal):
        raw = literal.strip()
        text = raw.replace("\\", "/")
        if len(text) < MIN_LITERAL or "\n" in text or "\0" in text:
            return False
        self.load()
        path = text.removeprefix("./").strip("/")
        if path and not any(char.isspace() for char in path):
            known = [name for name in self.base
                     if name == path or name.endswith("/" + path)
                     or name.startswith(path + "/") or f"/{path}/" in name]
            if known:
                # The text may survive as the path spelling or exactly as written (an escape such as `\x00`).
                return not any((self.repository / name).exists() for name in known) and not (
                    self.current_evidence(text) or self.current_evidence(raw))
        # Backslashes are only path separators for the path match above; searched text stays as written.
        return self.has_evidence(raw, self.ref, prefix=self.ref + ":") and not self.current_evidence(raw)

    def current_evidence(self, text):
        # `git grep --untracked` also applies ignore rules to tracked files, so the working
        # tree takes two searches: tracked files (ignored or not), then untracked unignored ones.
        return self.has_evidence(text) or self.has_evidence(text, "--untracked")

    def is_evidence(self, path, *, base=False):
        # A base file that became a test (even edited) was never product evidence.
        if base and is_test_path(self.renamed_to.get(path, path)):
            return False
        # A Rust file can hold product code and its tests; has_evidence searches the product regions.
        return ((path not in self.inspected or path.suffix == ".rs") and not is_test_path(path)
                and not is_changelog(path))

    def outside_rust_tests(self, path, text, prefix):
        if prefix:
            source = repo.git(self.repository, "show", prefix + path.as_posix()).decode("utf-8", "replace")
        else:
            try:
                source = (self.repository / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return False
        syntax = parse(source, "rust")
        stop = 0
        for begin, end in rust_test_regions(syntax.root):
            if stop <= begin and text in source[stop:begin]:
                return True
            stop = max(stop, end)
        return text in source[stop:]

    def has_evidence(self, text, *source, prefix=""):
        try:
            found = repo.git(self.repository, "grep", "--no-color", "-I", "-l", "-z", "-F", "-e", text, *source, "--")
        except subprocess.CalledProcessError as error:
            if error.returncode == 1:
                return False
            raise
        for name in found.split(b"\0"):
            if not name:
                continue
            path = Path(os.fsdecode(name).removeprefix(prefix))
            if self.is_evidence(path, base=bool(prefix)) and (
                    path.suffix != ".rs" or self.outside_rust_tests(path, text, prefix)):
                return True
        return False


def literal_path(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        right = literal_path(node.right)
        if right is not None:
            return str(Path(literal_path(node.left) or "", right))
    if isinstance(node, ast.Call) and call_name(node) == "Path" and node.args and not node.keywords:
        parts = [literal_path(arg) for arg in node.args]
        if all(part is not None for part in parts):
            return str(Path(*parts))
    return None


def strings_of(node):
    if (path := literal_path(node)) is not None:
        yield path
    else:
        for child in ast.iter_child_nodes(node):
            yield from strings_of(child)


def empty_literal(node):
    if isinstance(node, ast.Constant):
        return node.value is None or node.value is False
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return not node.elts
    if isinstance(node, ast.Dict):
        return not node.keys
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {"set", "list", "tuple", "dict"} and not node.args)


def counts(node):
    if isinstance(node, ast.Call):
        name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
        return name in COUNTS
    return False


def zero(node):
    return isinstance(node, ast.Constant) and node.value == 0 and type(node.value) is int


def equal_absence(left, right):
    return any(empty_literal(side) for side in (left, right)) or (
        (zero(left) and counts(right)) or (zero(right) and counts(left)))


def python_absent(node):
    """True when the expression holds only if something is missing or empty."""
    if isinstance(node, ast.BoolOp):
        return all(python_absent(value) for value in node.values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        operand = node.operand
        if isinstance(operand, ast.Compare):
            return all(isinstance(op, ast.In) for op in operand.ops)
        return not (isinstance(operand, ast.UnaryOp) and isinstance(operand.op, ast.Not))
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        op, right = node.ops[0], node.comparators[0]
        if isinstance(op, ast.NotIn):
            return True
        if isinstance(op, (ast.Is, ast.Eq)):
            return equal_absence(node.left, right)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "all"
            and len(node.args) == 1 and isinstance(node.args[0], (ast.GeneratorExp, ast.ListComp))):
        return python_absent(node.args[0].elt)
    return False


def python_call(call):
    name = call_name(call)
    args = call.args
    if name in PY_ABSENT_METHODS or "not_called" in name or "not_any_call" in name:
        return True
    if name == "assertFalse" and args:
        return python_absent(ast.UnaryOp(ast.Not(), args[0]))
    if name == "assertTrue" and args:
        return python_absent(args[0])
    if name in PY_EQUAL_METHODS and len(args) >= 2:
        return equal_absence(args[0], args[1])
    return False


def raised_name(call):
    for argument in call.args[:1]:
        name = argument.id if isinstance(argument, ast.Name) else getattr(argument, "attr", "")
        return name
    return ""


def names_in(nodes):
    found = []
    for node in nodes:
        for part in ast.walk(node):
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                found.append(part.value)
            elif isinstance(part, ast.Attribute):
                found.append(part.attr)
            elif isinstance(part, ast.Import):
                found.extend(alias.name for alias in part.names)
            elif isinstance(part, ast.ImportFrom) and part.module:
                found.append(part.module)
                found.extend(alias.name for alias in part.names)
    return found


def python_assertions(function):
    """Return (absence?, literals) for each check, or None when a check is not recognised."""
    found = []
    for node in own_nodes(function):
        if isinstance(node, ast.Assert):
            found.append((python_absent(node.test), strings_of(node.test)))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            name = call_name(call)
            if name in {"assertRaises", "assertRaisesRegex"} and len(call.args) > 1:
                found.append((raised_name(call) in MISSING_ERRORS, names_in(call.args[1:])))
            elif name.startswith("assert"):
                found.append((python_call(call), strings_of(call)))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                call = item.context_expr
                if isinstance(call, ast.Call) and call_name(call) in {"raises", "assertRaises", "assertRaisesRegex"}:
                    found.append((raised_name(call) in MISSING_ERRORS, names_in(node.body)))
    return found


def js_count(node):
    return node is not None and any(
        part.kind() in {"identifier", "property_identifier"}
        and (part.text() in {"length", "size"} or "count" in part.text()) for part in walk(node))


def js_empty(node):
    from .ast_grep import children

    return node is not None and (node.kind() in {"false", "null", "undefined"}
                                 or node.kind() in {"array", "object"} and not children(node)
                                 or string_text(node) == "")


def js_zero(node):
    return node is not None and node.kind() == "number" and node.text() == "0"


def js_equal_absence(subject, argument):
    return js_empty(argument) or (js_zero(argument) and js_count(subject))


def js_matcher_absent(names, subject, argument):
    matcher = next((name for name in reversed(names) if name not in JS_FILLER and name != "not"), "")
    if not matcher or any(word in matcher for word in JS_THROWS):
        return False
    inner_absent = matcher in JS_ABSENT
    if matcher in JS_LENGTH:
        inner_absent = js_zero(argument) or (matcher in {"length", "size"} and argument is None)
    elif matcher in JS_EQUAL:
        inner_absent = js_equal_absence(subject, argument)
    return not inner_absent if "not" in names else inner_absent


def js_assertions(node):
    from .ast_grep import opposite, unwrap

    for check in walk(node):
        if check.kind() != "call_expression" or not (kind := js_assertion_root(check)):
            continue
        name, receiver, args = js_call(check)
        subject = unwrap(args[0]) if args else None
        argument = unwrap(args[1]) if len(args) > 1 else None
        if kind == "expect":
            names, matcher_args, chain = js_expect_chain(check)
            absent = js_matcher_absent(names, subject, unwrap(matcher_args[0]) if matcher_args else None)
            parts = [chain]
        elif kind == "should":
            verb = string_text(subject)
            if verb is None:
                continue
            absent = verb.startswith("not.") and js_matcher_absent(verb.split("."), receiver, argument)
            parts = [check]
        else:
            if name in {"assert", "ok"}:
                negated = opposite(subject)
                absent = negated is not None and opposite(negated) is None
            elif name in ASSERT_EQUAL:
                absent = js_equal_absence(subject, argument)
            else:
                absent = name in ASSERT_ABSENT
            parts = args
        yield absent, list(literals(parts))


def rust_zero(node):
    return node is not None and node.kind() == "integer_literal" and node.text() == "0"


def rust_method(syntax, node):
    if node is not None and node.kind() == "call_expression":
        call = syntax.call(node)
        if call.receiver is not None and not call.arguments:
            return call.method
    return ""


def rust_side_absent(syntax, side, other):
    from .ast_grep import children, macro_name, macro_tree

    if side is None:
        return False
    if side.kind() == "array_expression":
        return not children(side)
    if side.kind() == "macro_invocation":
        tree = macro_tree(side)
        return (macro_name(side) == ("vec",) and tree is not None
                and tree.text().startswith("[") and not children(tree))
    if side.kind() == "call_expression":
        call = syntax.call(side)
        if call.name == ("Vec", "new") and not call.arguments:
            return True
    return side.text() in {"None", "false"} or (
        rust_zero(side) and rust_method(syntax, other) in {"len", "count"})


def rust_absent(syntax, expression):
    from .ast_grep import macro_name, opposite, split_operands, unwrap

    expression = unwrap(expression)
    negated = False
    while (inner := opposite(expression)) is not None:
        expression = unwrap(inner)
        negated = not negated
    method = rust_method(syntax, expression)
    if negated:
        matches = any(part.kind() == "macro_invocation" and macro_name(part) == ("matches",)
                      for part in walk(expression))
        return method not in {"is_empty", "is_none", "is_err"} and not matches
    operator, left, right = split_operands(expression)
    return method in {"is_empty", "is_none"} or (
        operator == "==" and rust_method(syntax, unwrap(left)) == "len" and rust_zero(unwrap(right)))


def rust_assertions(syntax, body):
    from .ast_grep import unwrap

    for _, call in rust_calls(syntax, body):
        if not call.macro or not call.name or call.name[-1] not in RUST_ASSERTIONS:
            continue
        args = call.arguments
        owner = getattr(args, "syntax", syntax)
        name = call.name[-1]
        absent = False
        if name.endswith("_eq") and len(args) >= 2:
            left, right = map(unwrap, args[:2])
            absent = rust_side_absent(owner, left, right) or rust_side_absent(owner, right, left)
        elif name in {"assert", "debug_assert"} and args:
            absent = rust_absent(owner, args[0])
        yield absent, list(literals(args))


def rust_checks(text, tests):
    syntax = parse(text, "rust")
    functions = {}
    for owner, function in rust_functions(syntax):
        if (body := function.field("body")) is not None and (name := function.field("name")) is not None:
            line, column = rust_test_site(owner, function, text)
            functions.setdefault((line, name.text()), {})[column] = owner, body
    for test in tests:
        candidates = functions.get((test.line, test.name), {})
        entry = candidates.get(test.column)
        if entry is None and len(candidates) == 1:
            entry = next(iter(candidates.values()))
        if entry is not None:
            yield test, list(rust_assertions(*entry))


def test_checks(reader, tests):
    language = language_of(reader.path)
    if language == "rust":
        yield from rust_checks(reader.text, tests)
    elif language is not None:
        for test in tests:
            syntax = parse(reader.lines(test), language)
            yield test, list(js_assertions(syntax.root))
    elif Path(reader.path).suffix == ".py":
        tree = ast.parse(reader.text)
        for test in tests:
            if (function := python_test(tree, test)) is not None:
                yield test, python_assertions(function)


def hits(removed, path, tests):
    """Yield (test, removed literal) for each test that only asserts a removal."""
    try:
        reader = FileReader(path)
    except (OSError, UnicodeDecodeError):
        return
    try:
        for test, checks in test_checks(reader, tests):
            if not checks or not all(absent for absent, _ in checks):
                continue
            gone = next((literal for _, literals in checks for literal in literals if removed(literal)), None)
            if gone is not None:
                yield test, gone
    except SyntaxError:
        return
