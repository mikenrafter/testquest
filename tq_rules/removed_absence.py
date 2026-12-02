"""Find tests whose every check says that something the change removed is gone.

A path is "removed" when the base revision has it and the working tree no longer does.
Text is "removed" when it occurs outside tests at base and no longer does. Python tests
are read with `ast`. TypeScript, JavaScript and Rust tests are read from their source text
with strings and comments masked. Other languages are not inspected.
"""

import ast
import os
from pathlib import Path
import re
import subprocess

from . import repo


EMPTY_JS = {"false", "null", "undefined", "[]", "{}", "''", '""'}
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
JS_STATEMENT = re.compile(r"(?<![\w$.])(?:(expect)|assert(?:\.(\w+))?)\s*\(")
JS_NAME = re.compile(r"\s*\.\s*([A-Za-z_$][\w$]*)")
RUST_MACRO = re.compile(r"\b(?:debug_)?assert(_eq|_ne)?!\s*\(")
RUST_POSITIVE = (".is_empty()", ".is_none()", ".is_err()")
MIN_LITERAL = 4
# Changelog-style documents. Known miss, accepted: a doc named newsletter.md also matches.
CHANGELOG_FILENAME = re.compile(r"(?:changelog|news|history|release)[^.]*(?:\.(?:md|rst|txt|adoc))?", re.IGNORECASE)
TEST_FILENAME = re.compile(r"test_.*\.py|.*_tests?\.[^.]+|.*\.(?:test|spec)\.[cm]?[jt]sx?|conftest\.py|tests\.py")
FIXTURE_DIRECTORIES = {"fixtures", "testdata", "__fixtures__"}
TEST_DIRECTORIES = FIXTURE_DIRECTORIES | {"__tests__"}


def is_test_path(path):
    """Test files by name (including Django's tests.py), or in a test data, Jest or Cargo tests directory."""
    return (bool(TEST_FILENAME.fullmatch(path.name)) or not TEST_DIRECTORIES.isdisjoint(path.parts[:-1])
            or (path.suffix == ".rs" and "tests" in path.parts[:-1]))  # Cargo integration tests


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
        # A Rust file can hold product code and its tests; has_evidence blanks the test items.
        return ((path not in self.inspected or path.suffix == ".rs") and not is_test_path(path)
                and not CHANGELOG_FILENAME.fullmatch(path.name))

    def outside_rust_tests(self, path, text, prefix):
        if prefix:
            source = repo.git(self.repository, "show", prefix + path.as_posix()).decode("utf-8", "replace")
        else:
            try:
                source = (self.repository / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return False
        return text in without_rust_tests(source)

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


def call_name(call):
    func = call.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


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


def own_nodes(function):
    pending = list(function.body)
    while pending:
        node = pending.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                pending.append(child)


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


def python_test(source_tree, test):
    exact = [node for node in ast.walk(source_tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno == test.line]
    return exact[0] if exact else None


RUST_ATTRIBUTE = re.compile(r"#\s*(!?)\s*\[\s*((?:\w+\s*::\s*)*\w+)")
RUST_TEST_ATTRIBUTES = {"test", "rstest", "test_case", "bench"}
RUST_NOT = re.compile(r"\bnot\s*\(")
RUST_TEST_NAME = re.compile(r"\btest\b")


def rust_test_predicate(predicate):
    """True when a cfg predicate holds for test builds: `test` appears outside any `not(...)`."""
    while match := RUST_NOT.search(predicate):
        predicate = predicate[:match.start()] + predicate[closing(predicate, match.end() - 1) + 1:]
    return bool(RUST_TEST_NAME.search(predicate))


def rust_item_end(masked, start):
    depth = 0
    for index in range(start, len(masked)):
        char = masked[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0 and char == "}":
                return index + 1
        elif char == ";" and depth == 0:
            return index + 1
    return len(masked)


def without_rust_tests(text):
    """Blank test code: items under a test-build `cfg` or a test attribute, nested modules, or the file."""
    masked, _ = mask(text, rust=True)
    blanked = list(text)

    def blank(start, stop):
        for index in range(start, stop):
            if blanked[index] != "\n":
                blanked[index] = " "

    for match in RUST_ATTRIBUTE.finditer(masked):
        name = re.sub(r"\s+", "", match[2]).rsplit("::", 1)[-1]
        bracket = masked.find("]", match.end())
        if name == "cfg":
            opener = masked.find("(", match.end())
            if opener < 0 or not rust_test_predicate(masked[opener + 1:closing(masked, opener)]):
                continue
        elif name not in RUST_TEST_ATTRIBUTES or match[1]:
            continue
        bracket = closing(masked, masked.find("[", match.start()))
        if match[1]:
            depth = masked.count("{", 0, match.start()) - masked.count("}", 0, match.start())
            if depth <= 0:
                return ""
            stop, level = len(masked), 0
            for index in range(bracket, len(masked)):
                if masked[index] == "{":
                    level += 1
                elif masked[index] == "}":
                    level -= 1
                    if level < 0:
                        stop = index
                        break
            blank(match.start(), stop)
        else:
            blank(match.start(), rust_item_end(masked, bracket + 1))
    return "".join(blanked)


def mask(text, rust):
    """Blank comments and string contents, keeping offsets. Return the mask and string ranges."""
    out, strings = list(text), []
    i, n = 0, len(text)

    def blank(start, end, fill):
        for index in range(start, end):
            if out[index] != "\n":
                out[index] = fill

    while i < n:
        char, after = text[i], text[i + 1:i + 2]
        if char == "/" and after == "/":
            end = text.find("\n", i)
            end = n if end < 0 else end
            blank(i, end, " ")
            i = end
        elif char == "/" and after == "*":
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            blank(i, end, " ")
            i = end
        elif rust and char == "r" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")) and (
                match := re.compile(r'r(#*)"').match(text, i)):
            closing = '"' + match[1]
            end = text.find(closing, match.end())
            end = n if end < 0 else end
            strings.append((match.end(), end))
            blank(match.end(), end, "_")
            i = end + len(closing)
        elif char in "\"`" or (char == "'" and not rust):
            j = i + 1
            while j < n and text[j] != char:
                j += 2 if text[j] == "\\" else 1
            strings.append((i + 1, min(j, n)))
            blank(i + 1, min(j, n), "_")
            i = j + 1
        elif rust and char == "'":
            # A char literal is blanked so a brace or quote inside it cannot move a boundary.
            if after == "\\":
                end = text.find("'", i + 3)
                end = n if end < 0 else end
                blank(i + 1, end, "_")
                i = end + 1
            elif text[i + 2:i + 3] == "'":
                blank(i + 1, i + 2, "_")
                i += 3
            else:
                i += 1
        else:
            i += 1
    return "".join(out), strings


def closing(masked, opener):
    depth = 0
    for index in range(opener, len(masked)):
        char = masked[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return index
    return len(masked) - 1


def split_top(masked, start, end):
    parts, depth, last = [], 0, start
    for index in range(start, end):
        char = masked[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(masked[last:index].strip())
            last = index + 1
    tail = masked[last:end].strip()
    if tail:
        parts.append(tail)
    return parts


def literals_between(text, strings, start, end):
    return [text[a:b] for a, b in strings if start <= a and b <= end]


def js_matcher_absent(names, subject, argument):
    matcher = next((name for name in reversed(names) if name not in JS_FILLER and name != "not"), "")
    if not matcher or any(word in matcher for word in JS_THROWS):
        return False
    inner_absent = matcher in JS_ABSENT
    if matcher in JS_LENGTH:
        inner_absent = argument == "0" or (matcher in {"length", "size"} and argument == "")
    elif matcher in JS_EQUAL:
        inner_absent = argument in EMPTY_JS or (
            argument == "0" and bool(re.search(r"\.(?:length|size)\b|count", subject))
        )
    return not inner_absent if "not" in names else inner_absent


def js_assertions(text):
    masked, strings = mask(text, rust=False)
    found = []
    for match in JS_STATEMENT.finditer(masked):
        opener = match.end() - 1
        end = closing(masked, opener)
        if match[1]:
            subject = masked[opener + 1:end]
            names, position = [], end + 1
            while name := JS_NAME.match(masked, position):
                args = None
                position = name.end()
                if paren := re.compile(r"\s*\(").match(masked, position):
                    stop = closing(masked, paren.end() - 1)
                    args = masked[paren.end():stop].strip()
                    position = stop + 1
                names.append((name[1], args))
            argument = next((args for _, args in reversed(names) if args is not None), "") or ""
            span = (opener, position)
            absent = js_matcher_absent([name for name, _ in names], subject, argument)
        else:
            name, span = match[2] or "ok", (opener, end)
            args = split_top(masked, opener + 1, end)
            if name == "ok":
                absent = bool(args) and args[0].startswith("!") and not args[0].startswith(("!=", "!!"))
            elif name in ASSERT_EQUAL and len(args) >= 2:
                absent = args[1] in EMPTY_JS or (args[1] == "0" and bool(re.search(r"length|size|count", args[0])))
            else:
                absent = name in ASSERT_ABSENT
        found.append((absent, literals_between(text, strings, *span)))
    for match in re.finditer(r"\.should\(\s*(['\"`])", masked):
        start = match.end()
        verb = text[start:text.find(match[1], start)]
        begin = max(masked.rfind(";", 0, match.start()), masked.rfind("\n", 0, match.start()))
        opener = masked.index("(", match.start())
        end = closing(masked, opener)
        args = split_top(masked, opener + 1, end)
        argument = args[1] if len(args) > 1 else ""
        absent = verb.startswith("not.") and js_matcher_absent(
            verb.split("."), masked[begin + 1:match.start()], argument,
        )
        found.append((absent, literals_between(text, strings, begin, end)))
    return found


def rust_side_absent(side, other):
    side = side.replace(" ", "")
    if side in {"None", "false", "vec![]", "Vec::new()", "[]"}:
        return True
    return side == "0" and bool(re.search(r"\.len\(\)|\.count\(\)", other))


def rust_assertions(text):
    masked, strings = mask(text, rust=True)
    found = []
    for match in RUST_MACRO.finditer(masked):
        opener = match.end() - 1
        end = closing(masked, opener)
        args = split_top(masked, opener + 1, end)
        kind = match[1]
        if kind == "_eq" and len(args) >= 2:
            absent = rust_side_absent(args[0], args[1]) or rust_side_absent(args[1], args[0])
        elif kind is None and args:
            expression = args[0].strip()
            compact = expression.replace(" ", "")
            bangs = len(compact) - len(compact.lstrip("!"))
            if bangs % 2 and not expression.startswith("!="):
                absent = not compact.endswith(RUST_POSITIVE) and "matches!" not in compact
            else:
                compact = compact[bangs:]
                absent = compact.endswith(RUST_POSITIVE[:2]) or bool(re.search(r"\.len\(\)==0$", compact))
        else:
            absent = False
        found.append((absent, literals_between(text, strings, opener, end)))
    return found


class FileReader:
    def __init__(self, path):
        self.path = path
        self.text = Path(path).read_text(encoding="utf-8")
        self.tree = None

    def lines(self, test):
        span = self.text.splitlines()[test.start - 1:test.end]
        if test.span_columns is not None and span:
            first, last = test.span_columns
            span[-1] = span[-1][:last]
            span[0] = span[0][first:]
        return "\n".join(span)


def assertions(reader, test):
    suffix = Path(reader.path).suffix
    if suffix == ".py":
        if reader.tree is None:
            reader.tree = ast.parse(reader.text)
        function = python_test(reader.tree, test)
        return python_assertions(function) if function is not None else []
    if suffix == ".rs":
        return rust_assertions(reader.lines(test))
    if suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
        return js_assertions(reader.lines(test))
    return []


def hits(removed, path, tests):
    """Yield (test, removed literal) for each test that only asserts a removal."""
    try:
        reader = FileReader(path)
    except (OSError, UnicodeDecodeError):
        return
    for test in tests:
        try:
            checks = assertions(reader, test)
        except SyntaxError:
            return
        if not checks or not all(absent for absent, _ in checks):
            continue
        gone = next((literal for _, literals in checks for literal in literals if removed(literal)), None)
        if gone is not None:
            yield test, gone
