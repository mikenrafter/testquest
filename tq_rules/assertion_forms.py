"""Three advisory rules read from the literal form of assertions, clocks and skips.

The language readers find the tests. This module reads the code inside them:
Python through `ast`, every other language through balanced call tokens. An
unknown helper counts as a real check, so a form missing here loses a finding
instead of inventing one.
"""

import ast
from dataclasses import dataclass, replace
from functools import cached_property

from .ast_grep_languages import ECMASCRIPT_LANGUAGES, JVM_LANGUAGES
from .code_tokens import blank, calls, closing, code, enclosing, joined, number, split, tokens
from .history import read_source


CHECK_PREFIXES = ("assert", "check", "expect", "verify", "debug_assert", "prop_assert")
CHECK_NAMES = {"raises", "warns", "fail", "REQUIRE", "should_panic"}
# These take a condition; the other assertion calls compare or match.
CONDITION_CHECKS = {"assert", "debug_assert", "prop_assert", "assertTrue", "ASSERT_TRUE", "EXPECT_TRUE",
                    "REQUIRE", "CHECK", "check"}
NULLS = {"NULL", "nullptr", "null", "undefined"}
PRESENCE_CALLS = {"is_some", "is_ok", "isNotEmpty", "isPresent"}
EMPTY_CALLS = {"is_empty", "isEmpty"}
WEAK_MATCHERS = {"isNotNull", "isNotEmpty", "greaterThan(0)", "greaterThanOrEqualTo(1)",
                 "isNot(null)", "isNot(isNull)", "isNot(isEmpty)"}
WEAK_TAILS = {".toBeDefined()", ".toBeTruthy()", ".not.toBeNull()", ".not.toBeUndefined()",
              ".toBeGreaterThan(0)", ".toBeGreaterThanOrEqual(1)", ".isNotNull()", ".isNotEmpty()"}
TRUE_TAILS = {".toBe(true)", ".toEqual(true)", ".toStrictEqual(true)", ".isTrue()"}

CLOCKS = {"DateTime.now", "time.time", "time.monotonic", "time.perf_counter", "datetime.now", "datetime.utcnow",
          "Date.now", "performance.now", "System.currentTimeMillis", "System.nanoTime", "Instant.now",
          "LocalDateTime.now", "SystemTime::now", "Instant::now"}
SLEEPS = {"time.sleep", "asyncio.sleep", "Future.delayed", "Thread.sleep", "thread::sleep", "time::sleep"}
# An imported or C function. A method of the same name may belong to a fake, as in `clock.sleep(5)`.
BARE_SLEEPS = {"sleep", "usleep"}
# A fake timer makes a sleep free; a fake clock makes a reading fixed. Few libraries do both.
TIMER_FAKES = {"fakeAsync", "FakeAsync", "useFakeTimers"}
ASYNC_TIMER_FAKES = {"runTest", "runBlockingTest", "time::pause"}
CLOCK_FAKES = {"freeze_time", "time_machine.travel", "useFakeTimers"}
FAKE_KINDS = (("timer", TIMER_FAKES), ("async-timer", ASYNC_TIMER_FAKES), ("clock", CLOCK_FAKES))

SUITES = {"describe", "suite", "context", "group"}
TESTS = {"test", "it", "testWidgets", "specify"}
DISABLED_TESTS = {"xit", "xtest", "xdescribe", "xcontext", "xspecify"}
FAKE_HOOKS = {"beforeEach", "beforeAll", "before", "setUp", "setUpAll"}
PYTHON_HOOKS = {"setUp", "setUpClass", "setup_method", "setup_class", "setup_module", "setUpModule"}


@dataclass(frozen=True)
class Check:
    items: list
    weak: bool


def named(name, table):
    """Match a dotted name or its tail, so an import prefix does not hide it."""
    return any(name == entry or name.endswith(("." + entry, "::" + entry)) for entry in table)


def ends_with(items, *texts):
    return len(items) > len(texts) and [code(token) for token in items[-len(texts):]] == list(texts)


def presence(items):
    """Whether a condition holds for every non-empty or non-null value."""
    while items and code(items[0]) == "(" and closing(items, 0) == len(items) - 1:
        items = items[1:-1]
    conjuncts = split(items, {"&&"})
    if len(conjuncts) > 1:
        return all(map(presence, conjuncts))
    if not items or len(split(items, {"||"})) > 1 or code(items[0]) == "let":
        return False
    for operator in ("===", "!==", "==", "!=", ">=", "<=", ">", "<", "instanceof", "is"):
        sides = split(items, {operator})
        if len(sides) != 2 or not all(sides):
            continue
        left, right = sides
        if operator in {"===", "=="}:
            return code(left[0]) == "typeof"
        if operator in {"!==", "!="}:
            return joined(left) in NULLS or joined(right) in NULLS
        if operator == "<":
            return number(left) == 0
        return (operator in {"instanceof", "is"} or operator == ">" and number(right) == 0
                or operator == ">=" and number(right) == 1)
    if code(items[0]) == "!":
        return any(ends_with(items, ".", name, "(", ")") or ends_with(items, ".", name) for name in EMPTY_CALLS)
    return any(ends_with(items, ".", name, "(", ")") or ends_with(items, ".", name) for name in PRESENCE_CALLS)


def weak_call(call, tail):
    method, args = call.method, call.args
    if method in {"assertNotNull", "assertInstanceOf"}:
        return True
    if method in CONDITION_CHECKS and args:
        # JUnit 4 puts the failure message before the condition.
        condition = next((arg for arg in args if [token.kind for token in arg] != ["string"]), args[0])
        return presence(condition)
    if method in {"ASSERT_NE", "EXPECT_NE"} and len(args) == 2:
        return joined(args[1]) in NULLS or number(args[1]) == 0
    if method in {"expect", "expectLater"} and len(args) >= 2:
        matcher = joined(args[1])
        return (matcher in WEAK_MATCHERS or matcher.startswith("isA<") and matcher.endswith(">()")
                or matcher in {"isTrue", "true"} and presence(args[0]))
    if method in {"expect", "assertThat"} and len(args) == 1:
        matcher = joined(tail)
        single = len(split(tail, {"."})) == 2
        return (matcher in WEAK_TAILS or matcher in TRUE_TAILS and presence(args[0])
                or single and matcher.startswith((".toBeInstanceOf(", ".isInstanceOf("))
                or single and matcher.startswith(".toBe(") and code(args[0][0]) == "typeof")
    return False


def is_check(name):
    """Whether a name reads as a check: `expectPort` and `_assert_open` do, `ExpectedPort` and `checkout` do not."""
    if name in CHECK_NAMES:
        return True
    name = name.lstrip("_")
    return any(name.startswith(form) and not name[len(form):len(form) + 1].islower()
               for prefix in CHECK_PREFIXES for form in (prefix, prefix.upper()))


def token_checks(items, suffix):
    found, covered = [], -1
    entries = {call.position: call for call in calls(items)}
    for position, token in enumerate(items):
        if position <= covered or token.kind != "word":
            continue
        call = entries.get(position)
        if call is None:
            lambda_check = suffix in {".kt", ".kts"} and token.text.startswith(("assert", "should"))
            if lambda_check or token.text == "should_panic":
                found.append(Check([token], False))
            continue
        if not is_check(call.method) and not call.name.startswith("assert."):
            continue
        end = call.end
        while end + 2 < len(items) and code(items[end + 1]) == "." and items[end + 2].kind == "word":
            end += 2
            if end + 1 < len(items) and code(items[end + 1]) == "(":
                end = closing(items, end + 1) or end
        found.append(Check(items[call.first:end + 1], weak_call(call, items[call.end + 1:end + 1])))
        covered = end
    return found


def called(node):
    return dotted_name(node.func) if isinstance(node, ast.Call) else ""
def dotted_name(node):
    """Resolve a literal name without recursing through arbitrary expressions."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([node.id, *reversed(parts)])


def python_presence(node):
    if isinstance(node, ast.BoolOp):
        return isinstance(node.op, ast.And) and all(map(python_presence, node.values))
    if isinstance(node, ast.Call):
        # A bare call may return the boolean under test; only these say nothing about the value.
        return called(node) in {"isinstance", "hasattr", "callable", "len"}
    if not isinstance(node, ast.Compare) or len(node.ops) != 1:
        return False
    left, operator, right = node.left, node.ops[0], node.comparators[0]
    if isinstance(operator, ast.Lt):
        left, operator, right = right, ast.Gt(), left
    if isinstance(operator, (ast.Is, ast.Eq)) and called(left) == "type":
        return len(left.args) == 1
    bound = right.value if isinstance(right, ast.Constant) else ...
    return (isinstance(operator, (ast.IsNot, ast.NotEq)) and bound is None
            or isinstance(operator, ast.Gt) and type(bound) in {int, float} and bound == 0
            or isinstance(operator, ast.GtE) and type(bound) in {int, float} and bound == 1)


def python_weak_call(node):
    method, args = called(node).rsplit(".", 1)[-1], node.args
    if method in {"assertIsNotNone", "assertIsInstance"}:
        return True
    if method == "assertTrue" and args:
        return python_presence(args[0])
    operator = {"assertGreater": ast.Gt, "assertGreaterEqual": ast.GtE,
                "assertNotEqual": ast.NotEq, "assertIsNot": ast.IsNot}.get(method)
    return (operator is not None and len(args) >= 2
            and python_presence(ast.Compare(args[0], [operator()], [args[1]])))


def python_checks(function, source):
    pending = [function]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Assert):
            yield Check(tokens(ast.get_source_segment(source, node.test), ".py"), python_presence(node.test))
        elif isinstance(node, ast.Call) and is_check(called(node).rsplit(".", 1)[-1]):
            yield Check(tokens(ast.get_source_segment(source, node), ".py"), python_weak_call(node))
        else:
            pending.extend(ast.iter_child_nodes(node))


def reads_clock(call, suffix):
    return (named(call.name, CLOCKS) or suffix in {".c", ".h"} and call.name == "time"
            or suffix in ECMASCRIPT_LANGUAGES and call.name == "Date" and not call.args
            or suffix == ".dart" and call.name == "Stopwatch")


def sleeps(call, suffix):
    if call.name == "setTimeout":
        return len(call.args) >= 2 and (number(call.args[1]) or 0) > 0
    if not named(call.name, SLEEPS) and call.name not in BARE_SLEEPS and not (suffix in {".kt", ".kts"} and call.name == "delay"):
        return False
    return any((number([token]) or 0) > 0 and not (index and code(call.args[0][index - 1]) == "-")
               for index, token in enumerate(call.args[0] if call.args else ()))


def clock_variable(items, call):
    """The name a clock reading is assigned to, past `new` and a type annotation."""
    index = call.first - 1
    if index >= 0 and code(items[index]) == "new":
        index -= 1
    if index < 1 or code(items[index]) != "=" or items[index - 1].kind != "word":
        return None
    if index >= 3 and code(items[index - 2]) == ":" and items[index - 3].kind == "word":
        index -= 2
    return items[index - 1].text


def input_results(items):
    """Associate supplied arguments with the named result of that particular call."""
    results = {}
    for call in calls(items):
        result = clock_variable(items, call)
        if result is None:
            continue
        for arg in call.args:
            if len(arg) == 3 and code(arg[1]) in {":", "="}:
                arg = arg[2:]
            if len(arg) == 1 and arg[0].kind == "word":
                results.setdefault(arg[0].text, set()).add(result)
    return results
def exact_input_check(items, variable, results):
    """Exempt only exact comparisons between a supplied reading and that call's result."""
    if any(code(token) in {"<", ">", "<=", ">=", "and", "or", "&&", "||"} for token in items):
        return False
    comparisons = [parts for operator in ("==", "===", "is")
                   if len(parts := split(items, {operator})) == 2]
    entries = list(calls(items))
    for call in entries:
        if call.method in {"expect", "assertEqual", "assertEquals", "assert_eq", "EXPECT_EQ", "ASSERT_EQ"}:
            if len(call.args) == 2:
                comparisons.append(call.args)
            elif call.method == "expect" and len(call.args) == 1:
                comparisons.extend([call.args[0], matcher.args[0]] for matcher in entries
                                   if matcher.method in {"toBe", "toEqual", "toStrictEqual"}
                                   and matcher.first > call.end and len(matcher.args) == 1)
    for left, right in comparisons:
        for supplied, actual in ((left, right), (right, left)):
            if (len(supplied) == 1 and code(supplied[0]) == variable and actual
                    and actual[0].kind == "word" and actual[0].text in results
                    and all(token.kind == "word" if index % 2 == 0 else code(token) == "."
                            for index, token in enumerate(actual))):
                return True
    return False


def fakes(items):
    """Which of a test's time sources a fake replaces: timers, clocks, or both."""
    entries = [call.name for call in calls(items)]
    # Kotlin calls a function with only a trailing lambda without parentheses.
    entries.extend(token.text for token, after in zip(items, items[1:]) if token.kind == "word" and code(after) == "{")
    found = {kind for kind, table in FAKE_KINDS
             if any(named(name, table) for name in entries)}
    # Flutter runs a widget test in fake time unless the test asks for the real event loop.
    if any(named(name, {"testWidgets"}) for name in entries) and not any(named(name, {"runAsync"}) for name in entries):
        found.add("timer")
    if any(call.name == "tokio::test" and any(joined(arg) == "start_paused=true" for arg in call.args)
           for call in calls(items)):
        found.add("async-timer")
    return found


def real_time(items, checks, suffix, faked):
    entries = list(calls(items))
    for call in entries:
        async_timer = (suffix == ".rs" and named(call.name, {"time::sleep"})
                       or suffix in {".kt", ".kts"} and call.name == "delay")
        if sleeps(call, suffix) and not ("timer" in faked or async_timer and "async-timer" in faked):
            return True
    if "clock" in faked:
        return False
    variables = {clock_variable(items, call) for call in entries if reads_clock(call, suffix)} - {None}
    inputs = input_results(items)
    for check in checks:
        if any(reads_clock(call, suffix) for call in calls(check.items)):
            return True
        for index, token in enumerate(check.items):
            member = index and code(check.items[index - 1]) == "."
            label = index + 1 < len(check.items) and code(check.items[index + 1]) == ":"
            if (token.kind == "word" and token.text in variables and not member and not label
                    and not exact_input_check(check.items, token.text, inputs.get(token.text, set()))):
                return True
    return False


def python_blank(node):
    return node is None or isinstance(node, ast.Constant) and (
        node.value is None or isinstance(node.value, str) and not node.value.strip())


def python_skips(tree):
    """Yield the line of each skip or expected failure that gives no reason."""
    # Position of the reason in each form; None means it is accepted by keyword only.
    marks = {"pytest.mark.skip": 0, "pytest.mark.skipif": None, "pytest.mark.xfail": None,
             "unittest.skip": 0, "unittest.skipIf": 1, "unittest.skipUnless": 1}
    decorators = marks | {"skip": 0, "skipIf": 1, "skipUnless": 1}
    immediate = {"pytest.skip": 0, "pytest.xfail": 0, "self.skipTest": 0, "unittest.SkipTest": 0, "SkipTest": 0}
    functions = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    decorating = {id(target) for node in ast.walk(tree) for decorator in getattr(node, "decorator_list", ())
                  for target in (decorator, getattr(decorator, "func", decorator))}
    applied = {id(value) for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
               and any(isinstance(target, ast.Name) and target.id == "pytestmark"
                       for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))
               for value in ast.walk(node.value)}
    raised = {id(node.exc) for node in ast.walk(tree) if isinstance(node, ast.Raise)}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Name, ast.Attribute, ast.Call)) or id(node) in functions:
            continue
        call = node if isinstance(node, ast.Call) else None
        target = call.func if call else node
        forms = decorators if id(target) in decorating else marks if id(node) in applied else (
            immediate if call or id(node) in raised else {})
        if not forms:
            continue
        name = dotted_name(target)
        if name not in forms:
            continue
        slot = forms[name]
        reason = None
        if call:
            reason = next((keyword.value for keyword in call.keywords if keyword.arg in {"reason", "msg"}), None)
            if reason is None and slot is not None and len(call.args) > slot:
                reason = call.args[slot]
        if python_blank(reason):
            yield node.lineno


def is_callback(arg):
    return code(arg[0]) in {"function", "async"} or len(split(arg, {"=>"})) > 1


def registers(call):
    """Whether a call declares a test, as opposed to an iterator's or a runner's own `skip`."""
    args = call.args
    if call.method == "each":
        return True
    if len(args) < 2 or args[1][0].kind == "string":
        return False
    return args[0][0].kind == "string" or is_callback(args[1]) or is_callback(args[-1])


def opens_statement(items, index):
    previous = items[index - 1] if index else None
    return (previous is None or code(previous) in {";", "{", "}", ")", "=>"}
            or previous.line < items[index].line and code(previous) not in {"=", ".", ",", "("})


def blank_option(entries):
    """The `skip` token of a named option that is true or an empty string."""
    for entry in entries:
        if len(entry) == 3 and entry[0].text == "skip" and code(entry[1]) == ":" and (
                code(entry[2]) == "true" or blank(entry[2])):
            return entry[0]
    return None


def ecmascript_skips(items):
    for call in calls(items):
        root, *members = call.name.split(".")
        if not opens_statement(items, call.first) or not registers(call):
            continue
        if root in TESTS | SUITES and "skip" in members or root in DISABLED_TESTS and set(members) <= {"each"}:
            yield items[call.position].line
        elif root in TESTS | SUITES:
            for arg in call.args[1:]:
                if code(arg[0]) == "{" and (option := blank_option(split(arg[1:-1], {","}))):
                    yield option.line


def dart_skips(items, registrations=None):
    for call in calls(items):
        if (call.method in TESTS | SUITES and registers(call)
                and (registrations is None or (call.first, call.end) in registrations)
                and (option := blank_option(call.args))):
            yield option.line
        if call.name == "Skip" and call.first and code(items[call.first - 1]) == "@" and (
                not call.args or blank(call.args[0][0])):
            yield items[call.first].line


def rust_ignore(attribute):
    """Whether one attribute's contents ignore a test without saying why, `cfg_attr` included."""
    if code(attribute[0]) == "cfg_attr" and len(attribute) > 2:
        return any(rust_ignore(part) for part in split(attribute[2:-1], {","})[1:] if part)
    return code(attribute[0]) == "ignore" and (
        len(attribute) == 1 or len(attribute) == 3 and code(attribute[1]) == "=" and blank(attribute[2]))


def rust_skips(items):
    for index in range(len(items) - 1):
        if code(items[index]) == "#" and code(items[index + 1]) == "[":
            attribute = items[index + 2:closing(items, index + 1) or index]
            if attribute and rust_ignore(attribute):
                yield next(token.line for token in attribute if code(token) == "ignore")


def jvm_skips(items):
    for index, token in enumerate(items):
        if code(token) != "@":
            continue
        name = index + 1
        while name + 2 < len(items) and code(items[name + 1]) == "." and items[name + 2].kind == "word":
            name += 2
        if name >= len(items) or code(items[name]) not in {"Disabled", "Ignore"}:
            continue
        end = closing(items, name + 1) if name + 1 < len(items) and code(items[name + 1]) == "(" else None
        reason = items[name + 2:end] if end else []
        if not reason or blank(reason[-1]) and len(reason) in {1, 3}:
            yield items[name].line


def skips(items, suffix):
    """Yield the line of each skip without a reason. C has no skip form that this reads."""
    reader = (ecmascript_skips if suffix in ECMASCRIPT_LANGUAGES else jvm_skips if suffix in JVM_LANGUAGES
              else {".dart": dart_skips, ".rs": rust_skips}.get(suffix))
    return reader(items) if reader else ()


class AssertionForms:
    """The three rules over one test file. Files are read once and tokenized once."""

    def __init__(self, path):
        self.suffix = path.suffix
        self.path = path

    @cached_property
    def text(self):
        return read_source(self.path)

    @cached_property
    def tree(self):
        return ast.parse(self.text)

    @cached_property
    def functions(self):
        return {node.lineno: node for node in ast.walk(self.tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}

    @cached_property
    def items(self):
        return tokens(self.text, self.suffix)

    @cached_property
    def registrations(self):
        """Token ranges of Dart and JavaScript calls that declare a test, callee to closing parenthesis."""
        if self.suffix != ".dart" and self.suffix not in ECMASCRIPT_LANGUAGES:
            return []
        names = TESTS | DISABLED_TESTS
        return [(call.first, call.end) for call in calls(self.items)
                if (call.method in names or call.name.split(".")[0] in names)
                and (self.suffix != ".dart" or registers(call))]

    def span(self, test):
        """Inclusive token range of a test: its registration when it has one, else its own source."""
        first, last = test.span_columns or (0, float("inf"))
        inside = [index for index, token in enumerate(self.items)
                  if (test.start, first) <= (token.line, token.column) <= (test.end, last)]
        if not inside:
            return 0, -1
        owners = [(end - start, start, end) for start, end in self.registrations
                  if start <= inside[0] and inside[-1] <= end + 1]
        return min(owners)[1:] if owners else (inside[0], inside[-1])

    @cached_property
    def shared_fakes(self):
        """Fakes a suite installs for its tests, as `(kinds, first, last)` over lines or token indices."""
        return list(self.python_shared_fakes() if self.suffix == ".py" else self.token_shared_fakes())

    def python_shared_fakes(self):
        for owner in ast.walk(self.tree):
            if not isinstance(owner, (ast.Module, ast.ClassDef)):
                continue
            sources = list(getattr(owner, "decorator_list", ()))
            for node in owner.body:
                # Constructing a freezer alone does not activate it for subsequent tests.
                if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "start"
                        and isinstance(node.value.func.value, ast.Call)
                        and named(called(node.value.func.value), {"freeze_time", "time_machine.travel"})):
                    sources.append(node)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                        node.name in PYTHON_HOOKS or any(
                            isinstance(decorator, ast.Call) and any(
                                keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant)
                                and keyword.value.value is True for keyword in decorator.keywords)
                            for decorator in node.decorator_list)):
                    sources.append(node)
            found = set().union(*(fakes(self.python_items(node)) for node in sources))
            if found:
                yield found, getattr(owner, "lineno", 1), getattr(owner, "end_lineno", float("inf"))

    def token_shared_fakes(self):
        items = self.items
        for call in calls(items):
            found = {kind for kind, table in FAKE_KINDS
                     if named(call.name, table)}
            if not found:
                continue
            opened = enclosing(items, call.first)
            callers = [code(items[index - 1]) if index and code(items[index]) == "(" else "" for index in opened]
            hook = next((depth for depth, name in enumerate(callers) if name in FAKE_HOOKS), None)
            if hook is not None:
                opened = opened[hook + 1:]
            elif (not opens_statement(items, call.first) or call.first and code(items[call.first - 1]) == "=>"
                  or opened and next(filter(None, callers), "") not in SUITES):
                continue
            block = next((index for index in opened if code(items[index]) == "{"), None)
            yield found, block or 0, len(items) if block is None else closing(items, block) or len(items)

    def python_items(self, node):
        first = min([node.lineno, *(entry.lineno for entry in getattr(node, "decorator_list", ()))])
        return [token for token in self.items if first <= token.line <= node.end_lineno]
    def hits(self, tests):
        """Yield `(line, rule)` for each finding in the file."""
        for test in tests:
            if self.suffix == ".py":
                function = self.functions.get(test.line)
                if function is None:
                    continue
                items = self.python_items(function)
                checks = list(python_checks(function, self.text))
                start = test.line
            else:
                start, end = self.span(test)
                items = self.items[start:end + 1]
                checks = token_checks(items, self.suffix)
            if checks and all(check.weak for check in checks):
                yield test.line, "type-only-assert"
            faked = fakes(items).union(*(kinds for kinds, first, last in self.shared_fakes if first <= start <= last))
            if real_time(items, checks, self.suffix, faked):
                yield test.line, "real-time"
        if tests:
            if self.suffix == ".dart":
                registrations = {self.span(test) for test in tests}
                lines = {line for test in tests for line in test.ancestor_group_lines}
                # Groups own registrations too, but never a similarly named method in a test body.
                registrations.update((call.first, call.end) for call in calls(self.items)
                                     if call.method in SUITES and registers(call)
                                     and self.items[call.first].line in lines
                                     and any(call.first <= start <= end <= call.end
                                             for start, end in registrations))
                skipped = dart_skips(self.items, registrations)
            else:
                skipped = python_skips(self.tree) if self.suffix == ".py" else skips(self.items, self.suffix)
            for line in skipped:
                yield line, "skip-no-reason"

    def with_registrations(self, tests):
        """Widen each test to its whole registration, where `skip:` can follow the callback."""
        widened = []
        for test in tests:
            start, end = self.span(test) if self.registrations else (0, -1)
            widened.append(test if end < start else replace(
                test, start=min(test.start, self.items[start].line), end=max(test.end, self.items[end].line)))
        return widened
