"""Syntax and source locations for the optional ast-grep lint engine."""

from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
import os

from ast_grep_py import SgRoot, register_dynamic_language

from .source_types import Comment


COMMENTS = {"comment", "line_comment", "block_comment"}
FUNCTIONS = {"function_definition", "function_item"}
SCOPES = FUNCTIONS | {"lambda", "class_definition", "closure_expression", "macro_definition"}
CALLS = {"call", "call_expression", "macro_invocation"}
MEMBERS = {"attribute", "field_expression"}
NAMES = {"identifier", "self"}
RUST_ASSERTIONS = {
    prefix + suffix
    for prefix in ("assert", "debug_assert", "prop_assert")
    for suffix in ("", "_eq", "_ne", "_matches")
}
# Their second operand is a pattern, which a call-argument reparse cannot read.
RUST_PATTERN_ASSERTIONS = {name for name in RUST_ASSERTIONS if name.endswith("_matches")}
LITERALS = {"integer_literal", "float_literal", "string_literal", "raw_string_literal",
            "boolean_literal", "char_literal"}
RUST_GRAMMAR = "rust_tq"


def query(node, *kinds):
    rules = [{"kind": kind} for kind in kinds]
    return node.find_all(**(rules[0] if len(rules) == 1 else {"any": rules}))


def children(node):
    return [child for child in node.children() if child.is_named() and child.kind() not in COMMENTS]


def offset(node):
    return node.range().start.index


def line(node):
    return node.range().start.line + 1


def location(node):
    start = node.range().start
    return start.line + 1, start.column


def text(node):
    return node.text()


def unwrap(node):
    while node is not None and node.kind() in {"parenthesized_expression", "generic_function"}:
        node = next(iter(children(node)), None)
    return node


def parts(node):
    """A binding path or a qualified callee, as AST components."""
    node = unwrap(node)
    if node is None:
        return ()
    kind = node.kind()
    if kind in NAMES | {"field_identifier", "type_identifier", "crate", "super"}:
        return (node.text().removeprefix("r#"),)
    if kind in MEMBERS | {"scoped_identifier", "scoped_type_identifier", "generic_type"}:
        elements = children(node)
        if kind == "generic_type":
            return parts(elements[0])
        if len(elements) == 2:
            base, name = map(parts, elements)
            if base and name:
                return (*base, *name)
    return ()


def rust_imports(node, prefix=()):
    """Yield each imported path and its local name, or None for a glob."""
    if node is None:
        return
    kind = node.kind()
    if kind == "scoped_use_list":
        yield from rust_imports(node.field("list"), (*prefix, *parts(node.field("path"))))
    elif kind == "use_list":
        for child in children(node):
            yield from rust_imports(child, prefix)
    elif kind == "use_wildcard":
        yield (*prefix, *parts(next(iter(children(node)), None))), None
    elif kind == "use_as_clause":
        path = (*prefix, *parts(node.field("path")))
        alias = node.field("alias")
        if path and alias is not None:
            yield path, alias.text()
    elif path := parts(node):
        if path == ("self",) and prefix:
            yield prefix, prefix[-1]
        else:
            yield (*prefix, *path), path[-1]


def macro_tree(node):
    return next((child for child in children(node) if child.kind() == "token_tree"), None)


def macro_name(node):
    return parts(node.field("macro"))


def syntax_errors(root, *, missing=False):
    errors = {line(node) for node in query(root, "ERROR")}
    pending = [root]
    while pending:
        for child in pending.pop().children():
            if missing and child.is_leaf() and not child.text() and child.kind() != "block":
                errors.add(line(child))
            elif not child.is_leaf():
                pending.append(child)
    return sorted(errors)


# The grammar requires one type in each of these, so valid Rust with none gets a zero-width type: `f<>()`,
# `Vec::<>`, `where T:` and the unit type in `where (): Trait`.
EMPTY_TYPE_LISTS = {"type_parameters": ["<", ">"], "type_arguments": ["<", ">"], "tuple_type": ["(", ")"],
                    "trait_bounds": [":"]}


def holds_only_zero_width(node):
    """Whether a type list holds its delimiters and one zero-width type, and nothing else."""
    tokens = [child for child in node.children() if child.kind() not in COMMENTS]
    delimiters = EMPTY_TYPE_LISTS.get(node.kind())
    return (delimiters is not None and len(tokens) == len(delimiters) + 1
            and [token.kind() for token in tokens if token.text()] == delimiters)


def valid_zero_width(leaf, end):
    """Valid Rust has few zero-width leaves: raw string content (`r""`), the type in an empty type list
    (`EMPTY_TYPE_LISTS`), and a line doc comment that ends the file. Error recovery inserts every other one,
    such as the type in `&,` or `<,>`, or the semicolon in `let _ = 1 }`."""
    parent = leaf.parent()
    kind = leaf.kind()
    if kind == "string_content":
        return parent.kind() == "raw_string_literal"
    if kind == "doc_comment":
        return parent.kind() == "line_comment" and leaf.range().end.index == end
    if kind != "type_identifier":
        return False
    if parent.kind() == "type_parameter":
        parent = parent.parent() if not parent.text() else None
        return parent is not None and parent.kind() == "type_parameters" and holds_only_zero_width(parent)
    return parent.kind() != "type_parameters" and holds_only_zero_width(parent)


def rust_syntax_errors(root):
    errors = {line(node) for node in query(root, "ERROR")
              if not any(parent.kind() in {"string_literal", "raw_string_literal"} for parent in node.ancestors())}
    end = root.range().end.index
    pending = [root]
    while pending:
        for node in pending.pop().children():
            if not node.is_leaf():
                pending.append(node)
            elif not node.text() and not valid_zero_width(node, end):
                errors.add(line(node))
    return sorted(errors)


# tq reads closures by node kind and field, so the grammar must build this tree, not only parse cleanly. The
# stock grammar parses the call below with no error as one closure whose parameters are an or-pattern.
SMOKE_CALL = "foo(|a,| a, |b,| assert_eq!(b, b), |c| c)"
SMOKE_CLOSURES = [("closure_expression", "closure_parameters", body) for body in ("a", "assert_eq!(b, b)", "c")]


def closure_shape(node):
    parameters, body = node.field("parameters"), node.field("body")
    return node.kind(), parameters and parameters.kind(), body and body.text()


@cache
def rust_grammar():
    """Register tq's tree-sitter-rust, which accepts a trailing comma in closure parameters.

    ast-grep keeps its bundled grammar under the name "rust", so tq loads its own copy
    under another name. Syntax.language stays "rust"."""
    library = os.environ.get("TQ_RUST_GRAMMAR")
    if not library:
        raise ValueError("Rust requires TQ_RUST_GRAMMAR to point to tq's tree-sitter-rust parser")
    if not Path(library).is_file():
        raise ValueError(f"Rust grammar library does not exist: {library}")
    try:
        register_dynamic_language({RUST_GRAMMAR: {
            "library_path": str(Path(library).resolve()),
            "language_symbol": "tree_sitter_rust",
            "extensions": [],
        }})
    except Exception as error:
        raise ValueError(f"Cannot register the Rust grammar at {library}: {error}") from error
    root = SgRoot(f"fn f() {{ {SMOKE_CALL}; }}", RUST_GRAMMAR).root()
    arguments = root.find(kind="arguments")
    shape = [closure_shape(node) for node in children(arguments)] if arguments is not None else []
    if rust_syntax_errors(root) or shape != SMOKE_CLOSURES:
        raise ValueError(f"The wrong Rust grammar is loaded: {library} does not read `{SMOKE_CALL}` "
                         "as three closures. TQ_RUST_GRAMMAR must point to tq's tree-sitter-rust parser")
    return RUST_GRAMMAR


def statements(parsed):
    block = parsed.root.find(kind="block")
    return children(block) if block is not None else []


def complete_let(condition):
    """Whether text is one complete assert2 let condition: `let PATTERN = EXPR`, optionally chained with `&&`.

    An `if` holds the text because the grammar rejects there what only a statement accepts (`let Some(x)`, a type
    ascription, let-else). A lone `let` whose initializer holds a struct literal fails in an `if` as it does in
    rustc, so it is also tried as a statement that has an initializer, a pattern and no type or else."""
    parsed = Syntax.parse("fn tq() { if " + condition + " {} }", "rust")
    body = statements(parsed)
    branch = next(iter(children(body[0])), None) if len(body) == 1 else None
    if (not parsed.errors() and len(children(parsed.root)) == 1 and branch is not None
            and branch.kind() == "if_expression" and branch.field("alternative") is None
            and branch.field("consequence").text() == "{}"):
        return True
    parsed = Syntax.parse("fn tq() { " + condition + "; }", "rust")
    body = statements(parsed)
    declaration = body[0] if len(body) == 1 else None
    return (not parsed.errors() and declaration is not None and declaration.kind() == "let_declaration"
            and declaration.field("value") is not None and declaration.field("type") is None
            and declaration.field("alternative") is None and "&&" not in condition)


def starts_with_let(tree):
    tokens = [child for child in tree.children() if child.kind() not in COMMENTS][1:-1]
    return bool(tokens) and tokens[0].text() == "let"


def let_assertion(name, tree):
    """assert2's `assert!(let Pat = expr)`, optionally followed by a message, which call arguments cannot hold.

    It holds only for one complete let condition (`complete_let`) and, after a top-level comma, call arguments.
    std and core assertions take an expression, so their `let` stays unreadable."""
    if name[-1] not in {"assert", "debug_assert"} or name[0] in {"std", "core"}:
        return False
    tokens = [child for child in tree.children() if child.kind() not in COMMENTS][1:-1]
    inner = tree.text()[1:-1]
    cuts = [(len(inner), None)] + [(offset(token) - offset(tree) - 1, following)
                                   for token, following in zip(tokens, tokens[1:] + [None]) if token.kind() == ","]
    for cut, following in cuts:
        # The grammar reads `tq(,)` as no error, so a second comma needs its own check.
        if (following is not None and following.kind() == ",") or not complete_let(inner[:cut]):
            continue
        message = inner[cut + 1:]
        if not message.strip() or not Syntax.parse("fn tq() { tq(" + message + "); }", "rust").errors():
            return True
    return False


def plain_operands(tree):
    """The two operands of `(left, right)` when each is a single name or literal token."""
    tokens = [child for child in tree.children() if child.kind() not in COMMENTS][1:-1]
    if len(tokens) == 3 and tokens[1].kind() == "," and all(
            token.kind() in NAMES | LITERALS for token in (tokens[0], tokens[2])):
        return [tokens[0], tokens[2]]
    return None


class Expansion(list):
    """Macro arguments together with the syntax tree that owns their nodes."""

    def __init__(self, nodes=(), syntax=None):
        super().__init__(nodes)
        self.syntax = syntax


@dataclass
class Call:
    name: tuple
    arguments: list
    receiver: object = None
    macro: bool = False

    @property
    def method(self):
        return self.name[-1] if self.name else ""


@dataclass
class Syntax:
    root: object
    source: str
    language: str
    origin: int = 0
    prefix: int = 0
    expansions: dict = field(default_factory=dict)
    macro_errors: list = field(default_factory=list)

    @classmethod
    def parse(cls, source, language, *, origin=0, prefix=0):
        root = SgRoot(source, rust_grammar() if language == "rust" else language).root()
        return cls(root, source, language, origin, prefix)

    def errors(self):
        """Lines with a syntax error, including tokens that error recovery inserted."""
        return rust_syntax_errors(self.root) if self.language == "rust" else syntax_errors(self.root, missing=True)

    def absolute(self, node):
        return self.origin + offset(node) - self.prefix

    def comments(self):
        kinds = ("comment",) if self.language == "python" else ("line_comment", "block_comment")
        for node in query(self.root, *kinds):
            loc = node.range().start
            raw = node.text()
            content = raw[2:-2] if raw.startswith("/*") else raw[1:] if raw.startswith("#") else raw[2:]
            start = self.source.rfind("\n", 0, loc.index) + 1
            yield Comment(loc.line + 1, loc.column, content.strip(), not self.source[start:loc.index].strip())

    def call(self, node):
        if node.kind() == "macro_invocation":
            name = macro_name(node)
            return Call(name, self.macro_arguments(node), macro=True)
        callee = unwrap(node.field("function"))
        args = node.field("arguments")
        if args is None or callee is None:
            return Call((), [])
        receiver = children(callee)[0] if callee.kind() in MEMBERS else None
        name = parts(callee)
        if receiver is not None and not name:
            name = parts(children(callee)[-1])
        return Call(name, [args] if args.kind() == "generator_expression" else children(args), receiver)

    def macro_arguments(self, node):
        key = offset(node), node.text()
        if key not in self.expansions:
            self.expansions[key] = self.parse_arguments(node)
        return self.expansions[key]

    def parse_arguments(self, node):
        tree = macro_tree(node)
        if tree is None or not children(tree):
            return []
        name = macro_name(node)
        if name and name[-1] in RUST_ASSERTIONS and name[-1].endswith(("_eq", "_ne")):
            if operands := plain_operands(tree):
                return Expansion(operands, self)
        checked = name and name[-1] in RUST_ASSERTIONS - RUST_PATTERN_ASSERTIONS
        if checked and starts_with_let(tree):
            # The grammar reads `let` as a name in call arguments, so the reparse below would accept `let = 1`.
            if not let_assertion(name, tree):
                self.macro_errors.append(self.absolute(node))
            return []
        prefix = "fn tq() { tq("
        parsed = Syntax.parse(prefix + tree.text()[1:-1] + "); }", "rust",
                              origin=self.absolute(tree) + 1, prefix=len(prefix))
        arguments = parsed.root.find(kind="arguments")
        if arguments is not None and not parsed.errors():
            return Expansion(children(arguments), parsed)
        if checked:
            self.macro_errors.append(self.absolute(node))
        return []

    def property_items(self, node):
        tree = macro_tree(node)
        if tree is None or not tree.text().startswith("{"):
            return
        prefix = "mod tq {"
        source = tree.text()[1:]
        # The Rust parser recovers proptest's `name in strategy` parameter
        # syntax. Reparse the bindings and strategies as call arguments.
        template = Syntax.parse(prefix + source, "rust")
        strategies_at = {}
        edits = []
        for item in query(template.root, "function_item"):
            parameters = item.field("parameters")
            if parameters is None or item.field("body") is None:
                continue
            start = offset(parameters) + 1
            end = parameters.range().end.index - 1
            span = list((prefix + source)[start:end])
            for marker in query(parameters, "identifier"):
                if marker.text() == "in":
                    span[offset(marker) - start:offset(marker) - start + 2] = ", "
            call = Syntax.parse("fn tq() { tq(" + "".join(span) + "); }", "rust")
            args = call.root.find(kind="arguments")
            entries = children(args) if args is not None else []
            strategies = {}
            if len(entries) % 2 == 0 and not call.errors():
                if all(name.kind() == "identifier" for name in entries[::2]):
                    strategies = {name.text(): value for name, value in zip(entries[::2], entries[1::2])}
            if any(parent.kind() == "function_item" for parent in item.ancestors()):
                continue
            edits.append((start, end))
            strategies_at[offset(item)] = strategies
        if not edits:
            return
        text = prefix + source
        for start, end in reversed(edits):
            padding = "".join("\n" if char == "\n" else " " for char in text[start:end])
            text = text[:start] + padding + text[end:]
        parsed = Syntax.parse(text, "rust", origin=self.absolute(tree) + 1, prefix=len(prefix))
        for function in query(parsed.root, "function_item"):
            if offset(function) in strategies_at:
                yield parsed, function, strategies_at[offset(function)]



def shape(node):
    """Compare syntax without layout, comments or grouping parentheses."""
    while node is not None and node.kind() == "parenthesized_expression":
        node = next(iter(children(node)), None)
    if node is None:
        return None
    components = [child for child in node.children() if child.kind() not in COMMENTS]
    if not components:
        return node.kind(), node.text()
    return node.kind(), tuple(shape(child) for child in components)


def split_operands(node):
    node = unwrap(node)
    if node is not None and node.kind() in {"binary_expression", "binary_operator", "comparison_operator", "boolean_operator"}:
        elements = [child for child in node.children() if child.kind() not in COMMENTS]
        if len(elements) == 3:
            return elements[1].text(), elements[0], elements[2]
    return "", None, None


def opposite(node):
    node = unwrap(node)
    if node is not None and node.kind() in {"unary_expression", "not_operator", "unary_operator"}:
        elements = [child for child in node.children() if child.kind() not in COMMENTS]
        if len(elements) == 2 and elements[0].text() in {"!", "not"}:
            return elements[1]
    return None


def attributes(node):
    collected = []
    sibling = node.prev()
    while sibling is not None and sibling.kind() in {"attribute_item", *COMMENTS}:
        if sibling.kind() == "attribute_item":
            collected.append(sibling)
        sibling = sibling.prev()
    return list(reversed(collected))


def attribute_name(node):
    attribute = next(iter(children(node)), None)
    return parts(next(iter(children(attribute)), None)) if attribute is not None else ()


def namespace(node):
    owners = []
    for parent in node.ancestors():
        if parent.kind() in {"class_definition", "mod_item"}:
            owners.append(parent.field("name").text())
        elif parent.kind() == "impl_item":
            owners.append(parent.field("type").text())
        elif parent.kind() in FUNCTIONS:
            owners.append(parent.field("name").text())
    return tuple(reversed(owners))
