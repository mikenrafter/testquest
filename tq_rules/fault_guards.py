"""Make one local branch per edit, leaving surrounding JVM declarations intact."""
from collections import defaultdict
import hashlib
import json

from .ast_grep import children, offset, query
from .ast_grep_jvm import body_of, parse_syntax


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
    if candidate.get("operator") in {"comparison-boundary", "negate-condition"}:
        # Null checks may establish a smart cast in the rest of the function.
        # Wrapping one in a boolean choice loses that proof even when off.
        for test in [node, *query(node, "equality_expression")]:
            operands = children(test)
            if len(operands) == 2 and operands[1].text() == "null":
                name = operands[0].text()
                tail = body.text()[node.range().end.index - offset(body):]
                if name + "." in tail or "(" + name + "," in tail:
                    return "null check may establish a smart cast. Edit the guarded operation instead"
    return None


def _inferred_safe(body, node, replacement):
    """A conditional must not turn an inferred Int into Long or Any."""
    if not body.text().startswith("=") or any(c.kind() == ":" for c in body.parent().children()):
        return True
    # A literal whose type is stable needs no annotation on the outer function.
    probe = parse_syntax("fun tq() = " + replacement.decode(), "kotlin")
    if probe.errors():
        return False
    functions = query(probe.root, "function_declaration")
    if len(functions) != 1 or not (probe_body := body_of(functions[0])):
        return False
    values = children(probe_body)
    if not values or values[0].kind() != node.kind():
        return False
    if node.kind() == "integer_literal":
        return all(int(value.replace("_", "")) <= 2147483647 for value in (node.text(), values[0].text()))
    return node.kind() in {"long_literal", "string_literal", "character_literal", "boolean_literal",
                           "comparison_expression", "equality_expression"}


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


def guard(source, candidates, flags):
    """Use original byte coordinates throughout, nesting overlapping choices.

    If two edits replace the same expression, the outer replacement wins.
    A negation composes with a changed comparison without copying its operands.
    """
    java = candidates[0]["path"].endswith(".java")
    syntax = parse_syntax(source, "java" if java else "kotlin")
    blob = source.encode()
    digest = hashlib.sha256(blob).hexdigest()
    name = "TqFlags" + hashlib.sha256(candidates[0]["path"].encode()).hexdigest()[:16]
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
        if reason := _reason(node, body, edit):
            refused[key] = reason
            continue
        left, right = span(node)
        replacement = blob[left:start] + edit["after"].encode() + blob[end:right]
        type_preserving = {"comparison-boundary", "boolean-swap", "negate-condition", "drop-call"}
        if (not java and edit.get("operator") not in type_preserving
                and not _inferred_safe(body, node, replacement)):
            refused[key] = "inferred result could change type. Declare the type or edit a same-type literal"
            continue
        if node.kind() in {"function_body", "block", "statements", "variable_declaration",
                           "local_variable_declaration", "property_declaration"} or not replacement.strip():
            refused[key] = "edit spans declarations or removes a value. Replace a single expression"
            continue
        kinds = ("class_body", "lambda_expression") if java else ("class_body", "lambda_literal")
        duplicates = (start, end) != (left, right) and query(node, *kinds)
        if duplicates or (edit.get("operator") != "negate-condition" and _replacement_creates_class(blob, edit, java)):
            refused[key] = "branch would duplicate generated classes. Edit inside the lambda or class"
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
