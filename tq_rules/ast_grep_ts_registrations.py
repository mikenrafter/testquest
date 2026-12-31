"""Find every call in a file that may register a test, and refuse a replay that could run the wrong one.

The inventory lists the tests tq can read. A runner also runs tests registered from loops, helpers, aliases
and variables, so this module lists those too and leaves out only what cannot run.
"""

from .ast_grep import Syntax, line, offset, query, split_operands
from .ast_grep_languages import ECMASCRIPT_LANGUAGES
from .ast_grep_ts import (
    FACTORIES, FUNCTIONS, ITERATORS, SUITES, TESTS, TRANSPARENT, File, arguments, expression, name,
)
from .ecmascript_titles import full_title, literal_pieces, may_select


TABLES = {"each", "for"}
# Calling one of these returns a function that registers tests.
RETURNS_REGISTRAR = FACTORIES | TABLES | {"extend", "layer"}
ALIASED = {"identifier", "member_expression", "call_expression", "ternary_expression", "binary_expression"}
NEVER_RUNS = {"skip", "todo", "fixme"}
NOT_REGISTRARS = {"beforeEach", "afterEach", "beforeAll", "afterAll", "before", "after", "aroundEach", "aroundAll",
                  "use", "step", "configure", "setTimeout", "info", "slow", "expect", "override"}


def origin(file, node, seen=frozenset()):
    """Follow a callee to the imported name and members behind it. Also tell whether a call returned it, and
    whether the source names it directly rather than through a variable or a choice."""
    members, returned = [], None
    node = expression(node)
    while node is not None:
        kind = node.kind()
        if kind == "member_expression":
            returned = bool(returned)
            members.insert(0, name(node.field("property")))
            node = expression(node.field("object"))
            continue
        if kind == "call_expression":
            returned = returned is not False
            node = expression(node.field("function"))
            continue
        branches = []
        if kind == "ternary_expression":
            branches = [node.field("consequence"), node.field("alternative")]
        elif kind == "binary_expression":
            branches = split_operands(node)[1:]
        elif (binding := file.binding(node)) is not None and binding.kind() == "variable_declarator":
            value = expression(binding.field("value"))
            if offset(binding) not in seen and value is not None and value.kind() in ALIASED:
                seen = seen | {offset(binding)}
                branches = [value]
        if not branches:
            break
        followed = [origin(file, branch, seen) for branch in branches]
        names, called, _ = next((item for item in followed if item[0][0] in TESTS | SUITES), followed[0])
        return (*names, *members), called if returned is None else returned, False
    key = name(node)
    _, imported = file.imports.get(key) or file.source_imports.get(key) or ("", (key,))
    if imported in {(), ("default",)}:
        imported = () if members and members[0] in TESTS | SUITES else (key,)
    return (*imported, *members), bool(returned), True


def registrar(file, call):
    """Return whether a call registers a "suite", a "test" or neither, whether a table fills in its title, and
    whether it can run. The kind is None for an unknown function."""
    names, returned, direct = origin(file, call.field("function"))
    if names[:2] == ("test", "describe"):
        names = names[1:]
    kind, *members = names
    skipped = direct and (kind in {"xit", "xtest", "xdescribe"} or bool(NEVER_RUNS.intersection(members)))
    if kind in {"fit", "xit", "xtest", "fdescribe", "xdescribe"}:
        kind = kind[1:]
    if kind not in TESTS | SUITES:
        return None, True, True
    if members and (members[-1] in NOT_REGISTRARS or members[-1] in RETURNS_REGISTRAR and not returned):
        return "neither", False, False
    return "suite" if kind in SUITES else "test", bool(TABLES.intersection(members)), not skipped


def title_pieces(node):
    node = expression(node)
    if node is not None and node.kind() in {"string", "template_string"}:
        return literal_pieces(node)
    operator, left, right = split_operands(node) if node is not None else ("", None, None)
    if operator == "+":
        return *title_pieces(left), *title_pieces(right)
    return (None,)


def enclosing_titles(file, call):
    """Return the titles of the groups around a call, and whether a test's callback holds it."""
    titles, in_test = [], False
    for ancestor in call.ancestors():
        if ancestor.kind() not in FUNCTIONS:
            continue
        holder = ancestor.parent()
        while holder is not None and holder.kind() in TRANSPARENT:
            holder = holder.parent()
        owner = holder.parent() if holder is not None and holder.kind() == "arguments" else None
        if owner is None or owner.kind() != "call_expression":
            return [None, *titles], in_test
        kind, each, _ = registrar(file, owner)
        if kind in {"suite", "test"}:
            titles.insert(0, (title_pieces(arguments(owner)[0]), each))
            in_test |= kind == "test"
        elif name(expression(owner.field("function")).field("property")) not in ITERATORS:
            return [None, *titles], in_test
    return titles, in_test


def registrations(file):
    """Yield each call that may register a test which runs, with every title it may get."""
    for call in query(file.syntax.root, "call_expression"):
        args = arguments(call)
        if not args or len(args) == 1 and args[0].kind() == "object":
            continue
        kind, each, runs = registrar(file, call)
        if kind in {"suite", "neither"} or not runs:
            continue
        pieces = title_pieces(args[0])
        if kind is None and (not any(pieces) or expression(args[-1]).kind() not in FUNCTIONS):
            continue
        titles, in_test = enclosing_titles(file, call)
        # Of the calls inside a test, only a node:test context registers another one.
        if kind is None and in_test and name(expression(call.field("function")).field("property")) != "test":
            continue
        yield call, (*titles, (pieces, each))


def refusal(directory, path, test, paths, *, scoped, default):
    """Return a reason to refuse replay, or None. Default Vitest verifies selection in its run report."""
    if not test.title_parts or full_title(test.title_parts) is None:
        return "This test's title is known only at run time, or no command line can carry it. Replay needs a literal title."
    if default:
        # Vitest 5 can report a tagged table at its transformed position, even inside another test.
        # Other files still have a distinct path in the report.
        paths = (path,)

    # With {file}, a substring filter can also match longer paths. Without it, check the whole snapshot.
    hint = "" if scoped else " Add {file} to --cmd to limit the search."
    first, last = test.registration_span
    for other in paths:
        if other.suffix not in ECMASCRIPT_LANGUAGES or (scoped and str(path) not in str(other)):
            continue
        source = directory / other
        if other != path and source.is_symlink() and not source.resolve().is_relative_to(directory.resolve()):
            return f"Test link leaves the replay copy: {other}." + hint
        try:
            text = source.read_text(encoding="utf-8")
            if default and "`" not in text:
                return None
            syntax = Syntax.parse(text, ECMASCRIPT_LANGUAGES[other.suffix])
        except (OSError, UnicodeError) as error:
            return f"Cannot read {other}: {error}." + (hint if other != path else "")
        # The noted registration came from this same recovered tree. Valid TypeScript can have error nodes.
        if other != path and syntax.errors():
            return f"Cannot verify test titles in {other}." + hint
        for call, titles in registrations(File(syntax, other, None)):
            if default:
                callee = expression(call.field("function"))
                table = callee.field("arguments") if callee.kind() == "call_expression" else None
                if (table is not None and table.kind() == "template_string"
                        and (offset(call) == first or may_select(test.title_parts, titles))):
                    return (f"Vitest can misreport the location of the tagged table at {path}:{line(call)}. "
                            "Use --cmd with {file} and {test} to select a unique title.")
                continue
            if other == path and first <= offset(call) < last:
                continue
            if may_select(test.title_parts, titles):
                return (f"This test's title may also select the test registered at {other}:{line(call)}, "
                        "whose failure would count as this test's. Give them titles that cannot match each other."
                        + (hint if other != path else ""))
    return None
