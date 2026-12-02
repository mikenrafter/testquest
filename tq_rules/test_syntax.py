"""Structural test regions and assertion calls shared by the source rules."""

from pathlib import Path

from .ast_grep_languages import ECMASCRIPT_LANGUAGES


LANGUAGES = {".rs": "rust", **ECMASCRIPT_LANGUAGES}
RUST_ASSERTIONS = {prefix + suffix for prefix in ("assert", "debug_assert")
                   for suffix in ("", "_eq", "_ne")}
RUST_TEST_ATTRIBUTES = {"test", "rstest", "test_case", "bench"}
STRING_KINDS = {"string", "template_string", "string_literal", "raw_string_literal"}


class SyntaxUnavailable(ImportError):
    pass


def parse(text, language):
    try:
        from .ast_grep import Syntax
    except ImportError as error:
        raise SyntaxUnavailable("requires the ast-grep-py package") from error
    return Syntax.parse(text, language)


def language_of(path):
    return LANGUAGES.get(Path(path).suffix)


def walk(node):
    """Yield named syntax nodes in source order, ignoring comments."""
    from .ast_grep import children

    pending = [node]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(reversed(children(current)))


def string_text(node):
    if node is None or node.kind() not in STRING_KINDS:
        return None
    raw = node.text()
    if node.kind() in {"string_literal", "raw_string_literal"}:
        _, _, payload = raw.partition('"')
        return payload.rpartition('"')[0]
    if node.kind() == "template_string" and any(child.kind() == "template_substitution"
                                                for child in node.children()):
        return None
    return raw[1:-1]


def literals(nodes):
    for node in nodes:
        for part in walk(node):
            if (value := string_text(part)) is not None:
                yield value


def cfg_has_test(tree):
    """Recognize the test flag outside negated clauses in a cfg token tree."""
    from .ast_grep import children

    previous = None
    for token in children(tree):
        if token.kind() == "identifier" and token.text() == "test":
            return True
        if token.kind() == "token_tree" and previous != "not" and cfg_has_test(token):
            return True
        previous = token.text()
    return False


def rust_test_attribute(node):
    from .ast_grep import attribute_name, children

    name = attribute_name(node)
    if name == ("cfg",):
        tree = next((child for child in children(children(node)[0])
                     if child.kind() == "token_tree"), None)
        return tree is not None and cfg_has_test(tree)
    return node.kind() == "attribute_item" and bool(name and name[-1] in RUST_TEST_ATTRIBUTES)


def rust_test_regions(node):
    """Yield test-only Rust items and scopes without examining comments or literals as code."""
    from .ast_grep import attributes, children

    for item in walk(node):
        if item.kind() in {"attribute_item", "inner_attribute_item"}:
            continue
        span = item.range()
        first = next((attr for attr in attributes(item) if rust_test_attribute(attr)), None)
        if first is not None:
            yield first.range().start.index, span.end.index
        elif any(child.kind() == "inner_attribute_item" and rust_test_attribute(child)
                 for child in children(item)):
            yield span.start.index, span.end.index


def rust_functions(syntax):
    """Yield Rust functions with the syntax tree owning their bodies, including proptest items."""
    from .ast_grep import macro_name, query

    for function in query(syntax.root, "function_item"):
        yield syntax, function
    for macro in query(syntax.root, "macro_invocation"):
        name = macro_name(macro)
        if name and name[-1] == "proptest":
            for nested, function, _ in syntax.property_items(macro):
                yield nested, function


def is_rust_test(function):
    from .ast_grep import attribute_name, attributes

    markers = {name[-1] for attr in attributes(function) if (name := attribute_name(attr))}
    return bool(markers & {"test", "rstest", "test_case"}) and "template" not in markers


def rust_test_site(syntax, function, source):
    marker = next((child for child in function.children() if child.kind() == "fn"), function)
    if syntax.origin == syntax.prefix == 0:
        local = marker.range().start
        return local.line + 1, local.column
    index = syntax.absolute(marker)
    return source.count("\n", 0, index) + 1, index - source.rfind("\n", 0, index) - 1


def rust_calls(syntax, node):
    """Yield calls in Rust expressions, including those in reparsed macro arguments."""
    for part in walk(node):
        if part.kind() == "call_expression":
            yield part, syntax.call(part)
        elif part.kind() == "macro_invocation":
            call = syntax.call(part)
            yield part, call
            expanded = getattr(call.arguments, "syntax", syntax)
            for argument in call.arguments:
                yield from rust_calls(expanded, argument)


def js_call(node):
    """Return a JS callee's final name, receiver and syntax arguments."""
    from .ast_grep import children, unwrap

    callee = unwrap(node.field("function"))
    arguments = node.field("arguments")
    if callee is None or arguments is None:
        return "", None, []
    if callee.kind() == "member_expression":
        prop = callee.field("property")
        return prop.text() if prop else "", callee.field("object"), children(arguments)
    return callee.text() if callee.kind() == "identifier" else "", None, children(arguments)


def js_assertion_root(node):
    name, receiver, _ = js_call(node)
    if receiver is None and name in {"assert", "expect"}:
        return name
    if receiver is not None and receiver.kind() == "identifier" and receiver.text() == "assert":
        return "assert"
    if name == "should" and receiver is not None:
        return "should"
    return ""


def js_expect_chain(node):
    """Read members and invocations on an expect call, in chain order."""
    names, arguments = [], []
    current = node
    while (parent := current.parent()) is not None and parent.kind() == "member_expression":
        receiver, prop = parent.field("object"), parent.field("property")
        if receiver is None or receiver.range() != current.range() or prop is None:
            break
        names.append(prop.text())
        current = parent
        invocation = current.parent()
        if invocation is not None and invocation.kind() == "call_expression":
            callee = invocation.field("function")
            if callee is not None and callee.range() == current.range():
                _, _, arguments = js_call(invocation)
                current = invocation
    return names, arguments, current
