"""Make one local branch per edit, leaving surrounding JVM declarations intact."""
from collections import defaultdict
import hashlib
import json

from .ast_grep import children, offset, query
from .ast_grep_jvm import body_of, parse_syntax


def _inline(node):
    for fn in node.ancestors():
        if fn.kind() == "function_declaration":
            for child in children(fn):
                if child.kind() == "modifiers" and any(
                        mod.text() == "inline" for mod in children(child)):
                    return True
    return False


def _uses_after(body, test, subject):
    for ref in query(body, subject.kind()):
        if offset(ref) < test.range().end.index or ref.text() != subject.text():
            continue
        parent = ref.parent()
        if children(parent)[0] == ref:
            if parent.kind() == "navigation_expression" and children(parent)[1].text().startswith("?."):
                continue
            if parent.kind() == "value_argument" and any(c.kind() == "=" for c in parent.children()):
                continue  # Named argument label.
        return True
    return False


def _reason(node, body, candidate):
    """Reject changes that can compile differently in a conditional expression."""
    after = candidate["after"]
    if after == "null" and candidate.get("type_basis") != "declared":
        return "null could widen the result. Declare a nullable return type or use a typed value"
    if after == "Unit":
        # The last call in a mapping lambda or value-producing if is a result,
        # even though the grammar also calls it a statement.
        for parent in node.ancestors():
            if parent.kind() == "statements" and children(parent)[-1] != node:
                break
            if parent.kind() == "if_expression":
                if parent.parent().kind() != "statements":
                    return "Unit replaces a branch value. Supply a value of the original type"
                break
            if parent.kind() == "lambda_literal":
                call = next((p for p in parent.ancestors() if p.kind() == "call_expression"), None)
                if call and children(call)[0].text().endswith((".let", ".map", ".zipWithNext")):
                    return "Unit replaces a lambda result. Supply a value of the original type"
                break
    # A conditional branch around a proof can invalidate a later smart cast,
    # including arguments to another call and the right side of a conjunction.
    if body.kind() == "function_body":
        if node.kind() == "call_expression":
            callee = children(node)[0].text().split(".")[-1]
            if callee in {"check", "require", "requireNotNull", "checkNotNull", "assert"}:
                return "contract may establish a smart cast. Edit the guarded operation instead"
            return None  # A call's nested lambdas retain their own proofs.
        for test in [node, *query(node, "equality_expression", "check_expression")]:
            if test.kind() == "check_expression" and any(c.kind() == "is" for c in test.children()):
                return "type check may establish a smart cast. Edit the guarded operation instead"
            if test.kind() != "equality_expression":
                continue
            operands = children(test)
            if len(operands) == 2 and any(c.kind() == "null_literal" for c in operands):
                subject = next((c for c in operands if c.kind() != "null_literal"), None)
                if subject and _uses_after(body, test, subject):
                    return "null check may establish a smart cast. Edit the guarded operation instead"
    return None


def _static_type(node):
    """Only accept types established by the expression itself, without context."""
    kind = node.kind()
    if kind in {"boolean_literal", "true", "false", "comparison_expression", "equality_expression"}:
        return "boolean"
    if kind == "binary_expression" and any(
            c.kind() in {"<", "<=", ">", ">=", "==", "!="} for c in node.children()):
        return "boolean"
    if kind in {"long_literal", "string_literal", "character_literal"}:
        return kind
    if kind in {"integer_literal", "decimal_integer_literal"}:
        digits = node.text().replace("_", "")
        if digits.endswith(("L", "l")):
            return "long_literal"
        if digits.isdecimal() and len(digits) <= 10 and int(digits) <= 2147483647:
            return "int"
    return None


def _same_type(node, replacement, java):
    # Even inside a block with an explicit return type, a local initializer or
    # argument can change the overload selected by the rest of the method.
    original = _static_type(node)
    if original is None:
        return False
    text = replacement.decode().strip()
    if java:
        probe = parse_syntax("class V { Object f() { return " + text + "; } }", "java")
        bodies = query(probe.root, "return_statement")
    else:
        probe = parse_syntax("fun tq() = " + text, "kotlin")
        bodies = query(probe.root, "function_body")
    if probe.errors() or len(bodies) != 1:
        return False
    values = children(bodies[0])
    return (len(values) == 1 and values[0].text() == text
            and _static_type(values[0]) == original)


# A comparison branch can repeat operands. Only copy simple expression trees,
# so a new grammar construct cannot silently introduce a second generated class.
COPYABLE = {
    "comparison_expression", "equality_expression", "binary_expression", "infix_expression",
    "simple_identifier", "identifier", "type_identifier", "this", "this_expression",
    "navigation_expression", "navigation_suffix", "field_access", "parenthesized_expression",
    "method_invocation", "argument_list", "call_expression", "call_suffix", "value_arguments",
    "value_argument", "integer_literal", "decimal_integer_literal", "long_literal", "real_literal",
    "null_literal", "boolean_literal", "true", "false", "character_literal", "string_literal",
    "string_fragment", "string_content", "escape_sequence",
}


def _copyable(node):
    if node.kind() not in COPYABLE or any(c.kind() == "::" for c in node.children()):
        return False
    return all(_copyable(c) for c in children(node))


def _replacement_creates_class(blob, edit, java):
    """Generated class names remain observable even when the new arm is off."""
    start, end = edit["start"], edit["end"]
    replacement = edit["after"].encode()
    if not any(token in replacement for token in (b"{", b"->", b"::", b"fun ")):
        return False
    changed = (blob[:start] + replacement + blob[end:]).decode()
    syntax = parse_syntax(changed, "java" if java else "kotlin")
    kinds = (("lambda_expression", "class_body", "method_reference", "switch_block") if java else
             ("lambda_literal", "class_body", "anonymous_function", "object_literal", "callable_reference"))
    return any(start <= len(changed[:offset(n)].encode()) < start + len(replacement)
               for n in query(syntax.root, *kinds))


def _site(body, source, edit):
    start, end = edit["start"], edit["end"]
    node = body
    while True:
        match = next((child for child in children(node)
                      if len(source[:offset(child)].encode()) <= start
                      and end <= len(source[:child.range().end.index].encode())), None)
        if match is None:
            return node
        node = match


def _helper(name, keys, flags, java):
    path = json.dumps(str(flags.resolve()), ensure_ascii=False)
    if java:
        fields = "\n".join(f'    static final boolean f{k} = ids.contains("all") || ids.contains("{k}");'
                           for k in keys)
        return f"""
final class {name} {{
    private static java.util.List<String> read() {{
        try {{
            return java.util.Arrays.asList(new String(java.nio.file.Files.readAllBytes(
                new java.io.File({path}).toPath()), java.nio.charset.StandardCharsets.UTF_8).split(","));
        }} catch (java.io.IOException e) {{ throw new java.io.UncheckedIOException(e); }}
    }}
    private static final java.util.List<String> ids = read();
{fields}
}}
"""
    path = path.replace("$", r"\$")
    fields = "\n".join(f'    val f{k}: Boolean = "all" in ids || "{k}" in ids' for k in keys)
    return f"""
private object {name} {{
    private val ids = java.io.File({path}).readText().split(',').toSet()
{fields}
}}
"""


def helper_name(path):
    return "TqFlags" + hashlib.sha256(path.encode()).hexdigest()[:16]


def guard(source, candidates, flags):
    """Use original byte coordinates throughout, nesting overlapping choices.

    If two edits replace the same expression, the outer replacement wins.
    A negation composes with a changed comparison without copying its operands.
    """
    java = candidates[0]["path"].endswith(".java")
    syntax = parse_syntax(source, "java" if java else "kotlin")
    blob = source.encode()
    digest = hashlib.sha256(blob).hexdigest()
    name = helper_name(candidates[0]["path"])
    sites, refused = defaultdict(list), {}
    bodies = [body for fn in query(syntax.root, "method_declaration" if java else "function_declaration")
              if (body := body_of(fn)) is not None]

    def span(node):
        a = len(source[:offset(node)].encode())
        return a, a + len(node.text().encode())

    for edit in candidates:
        key, start, end = edit["id"], edit["start"], edit["end"]
        if edit["source_hash"] != digest or blob[start:end] != edit["before"].encode():
            refused[key] = "source mismatch. Regenerate the edit against this revision"
            continue
        body = min((b for b in bodies if span(b)[0] < start <= end <= span(b)[1]),
                   key=lambda b: len(b.text()), default=None)
        if body is None or syntax.errors():
            refused[key] = "outside a parsed method body. Move the edit into a method expression"
            continue
        node = _site(body, source, edit)
        if not java and _inline(node):
            refused[key] = "inline function body. Edit the caller or a non-inline function instead"
            continue
        if reason := _reason(node, body, edit):
            refused[key] = reason
            continue
        left, right = span(node)
        replacement = blob[left:start] + edit["after"].encode() + blob[end:right]
        if node.kind() in {"function_body", "block", "statements", "variable_declaration",
                           "local_variable_declaration", "property_declaration"} or not replacement.strip():
            refused[key] = "edit spans declarations or removes a value. Replace a single expression"
            continue
        duplicates = (start, end) != (left, right) and not _copyable(node)
        if edit.get("operator") != "negate-condition" and (duplicates or _replacement_creates_class(blob, edit, java)):
            refused[key] = "branch may change generated class names. Edit a smaller expression inside the method"
            continue
        # Derived boolean, statement and typed return operators are constructed
        # for those contexts. Arbitrary patch and pin expressions have no such proof.
        operator = edit.get("operator")
        known = operator in {"comparison-boundary", "boolean-swap", "negate-condition", "drop-call"}
        declared = operator == "default-return" and edit.get("type_basis") == "declared"
        boolean_body = (not java and node.parent() == body and body.text().startswith("=")
                        and any(c.kind() == ":" for c in body.parent().children())
                        and children(body.parent())[-2].text() == "Boolean" and replacement in {b"false", b"true"})
        if not (known or declared or boolean_body or _same_type(node, replacement, java)):
            refused[key] = "cannot prove equal expression types. Use same-type literals to preserve overloads"
            continue
        sites[left, right].append((key, replacement, edit.get("operator"), node.kind()))

    if not sites:
        return source, refused
    # Syntax nodes are disjoint or nested. Assemble inner branches before parents.
    nested = defaultdict(list)
    stack = []
    for site in sorted(sites, key=lambda p: (p[0], -p[1])):
        while stack and stack[-1][1] <= site[0]:
            stack.pop()
        nested[stack[-1] if stack else None].append(site)
        stack.append(site)

    def render(site):
        left, right = site or (0, len(blob))
        parts = []
        for child in nested[site]:
            parts.extend((blob[left:child[0]], render(child)))
            left = child[1]
        text = b"".join([*parts, blob[left:right]])
        if site:
            for key, replacement, operator, kind in sorted(sites[site], key=lambda s: s[2] == "negate-condition"):
                check = f"{name}.f{key}".encode()
                if operator == "negate-condition":
                    text = b"((" + text + b") != " + check + b")"
                elif java and kind.endswith("_statement"):
                    text = b"if (" + check + b") { " + replacement + b" } else { " + text + b" }"
                elif java:
                    text = b"(" + check + b" ? (" + replacement + b") : (" + text + b"))"
                else:
                    text = b"(if (" + check + b") (" + replacement + b") else (" + text + b"))"
        return text

    keys = [edit["id"] for edit in candidates if edit["id"] not in refused]
    return render(None).decode() + _helper(name, keys, flags, java), refused
