"""Deterministic source candidates using the existing JVM syntax and inventory."""

OPERATOR_SET = "kotlin-source-v1"
DEFAULT_BUDGET = 4


import hashlib
import json
from pathlib import Path

from .ast_grep import children, line, offset, query
from .ast_grep_jvm import (CLASSES, File, _pick_helper, bind_arguments, body_of,
                           call_of, declaration_name, node_key, owner_of, parse_syntax)

OPERATOR_ORDER = {name: index for index, name in enumerate((
    "default-return", "comparison-boundary", "boolean-swap", "negate-condition", "drop-call"))}


def source_file(directory, path, module):
    source = path.read_bytes().decode("utf-8")
    syntax = parse_syntax(source, "kotlin")
    if syntax.errors():
        raise ValueError(f"Unsupported Kotlin syntax: {path.relative_to(directory)}")
    return File(syntax, path, module)


def function_name(file, function):
    owners = [declaration_name(node) for node in reversed(list(function.ancestors()))
              if node.kind() in CLASSES]
    return ".".join(part for part in (file.package, *owners, declaration_name(function)) if part)


def resolve_call(file, node, files):
    call = call_of(node)
    if call is None:
        return None, False
    local = file.helper(node, call)
    if local is not None:
        return local, False
    candidates = []
    if call.receiver is not None:
        constructed = file.constructed_type(call.receiver)
        target = (constructed[0].type_named(constructed[1]) if constructed else
                  file.type_named(call.receiver.text()))
        if target is not None:
            origin, owner = target
            candidates = [(origin, fn) for scope, fn in origin.functions.get(call.method, ())
                          if node_key(scope) == node_key(owner) and bind_arguments(fn, call) is not None]
    else:
        imported = file.imports.get(call.method)
        for origin in files:
            for scope, fn in origin.functions.get(call.method, ()):
                if scope.kind() != "source_file" or bind_arguments(fn, call) is None:
                    continue
                qualified = function_name(origin, fn)
                visible = (qualified == imported if imported else
                           origin.package == file.package or origin.package in file.wildcard_imports)
                if visible:
                    candidates.append((origin, fn))
    return _pick_helper(candidates, call), len(candidates) > 1


def function_candidates(directory, file, function, depth):
    source = file.syntax.source
    blob = source.encode("utf-8")
    blob_hash = hashlib.sha256(blob).hexdigest()
    body = body_of(function)
    declared = next((entry.text() for entry in children(function)
                     if entry.kind() in {"user_type", "nullable_type", "function_type"}), "")
    defaults = {"Boolean": "false", "Int": "0", "Long": "0L", "Float": "0f",
                "Double": "0.0", "String": '\"\"', "Unit": "Unit"}
    default = "null" if declared.endswith("?") else defaults.get(declared, "null")
    basis = "declared" if declared in defaults or declared.endswith("?") else "compile-check"
    result = {}

    def add(node, after, operator):
        start = len(source[:offset(node)].encode("utf-8"))
        end = len(source[:node.range().end.index].encode("utf-8"))
        before = blob[start:end].decode("utf-8")
        if before == after:
            return
        path = str(file.path.relative_to(directory))
        identity = [OPERATOR_SET, blob_hash, path, start, end, after]
        mutant_id = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        result[mutant_id] = dict(id=mutant_id, path=path, source_hash=blob_hash,
                                 function=declaration_name(function), target=function_name(file, function),
                                 start=start, end=end, line=line(node), before=before, after=after,
                                 operator=operator, depth=depth, type_basis=basis)

    # Nested declarations belong to their own function, never to this target's return type.
    def walk(node):
        yield node
        for entry in children(node):
            if entry.kind() != "function_declaration":
                yield from walk(entry)

    if body.text().lstrip().startswith("=") and children(body):
        add(children(body)[0], default, "default-return")
    swaps = {">": ">=", ">=": ">", "<": "<=", "<=": "<", "==": "!=", "!=": "=="}
    for node in walk(body):
        if node.kind() == "boolean_literal":
            add(node, "false" if node.text() == "true" else "true", "boolean-swap")
        elif node.kind() == "if_expression":
            condition = node.field("condition") or next(iter(children(node)), None)
            if condition is not None:
                add(condition, "!(" + condition.text() + ")", "negate-condition")
        elif node.kind() == "jump_expression" and node.text().startswith("return") and children(node):
            add(children(node)[-1], default, "default-return")
        elif node.kind() == "call_expression" and node.parent().kind() in {"statements", "control_structure_body"}:
            add(node, "Unit", "drop-call")
        for token in node.children():
            if (node.kind() in {"comparison_expression", "equality_expression", "binary_expression"}
                    and not token.is_named() and token.kind() in swaps):
                add(token, swaps[token.kind()], "comparison-boundary")
    return list(result.values())


def ordered_candidates(candidates):
    ordered = sorted(candidates, key=lambda row: (row["depth"], OPERATOR_ORDER[row["operator"]],
                                                row["path"], row["start"], row["id"]))
    result = []
    for depth in sorted({row["depth"] for row in ordered}):
        group = [row for row in ordered if row["depth"] == depth]
        seen, remainder = set(), []
        for row in group:
            if row["operator"] in seen:
                remainder.append(row)
            else:
                seen.add(row["operator"])
                result.append(row)
        result.extend(remainder)
    return result

def plan(directory, path, selector, *, budget=DEFAULT_BUDGET):
    if budget < 1:
        raise ValueError("Kotlin candidate budget must be positive")
    directory, path = Path(directory).resolve(), Path(path)
    result = dict(operator_set=OPERATOR_SET, candidate_count=0, mutants=[], targets=[], gaps=[])
    if path.suffix != ".kt" or path.is_absolute() or ".." in path.parts or "src" not in path.parts:
        result["gaps"].append("Unsupported Kotlin unit-test source layout")
        return result
    module = directory.joinpath(*path.parts[:path.parts.index("src")])
    try:
        test_file = source_file(directory, directory / path, module)
        tests = [(test, body) for test, body, ignored, _ in test_file.inventory()
                 if test.identifier == selector and not ignored]
        if len(tests) != 1:
            result["gaps"].append("Selected Kotlin test is absent, ignored or ambiguous")
            return result
        files = []
        for source_path in sorted((module / "src" / "main").rglob("*.kt")):
            if source_path.is_symlink() or not source_path.resolve().is_relative_to(directory):
                result["gaps"].append(f"Unsupported source symlink: {source_path.relative_to(directory)}")
                continue
            try:
                files.append(source_file(directory, source_path, module))
            except (OSError, ValueError) as error:
                result["gaps"].append(str(error))
        from .ast_grep_jvm_controls import analyze
        body = tests[0][1]
        flow, _ = analyze(test_file, body)
        asserted = {node_key(node) for check in flow.checks.values()
                    for node in query(check.node, "call_expression")}
        reached = {}
        roots = []
        for call_node in query(body, "call_expression"):
            target, ambiguous = resolve_call(test_file, call_node, files)
            if ambiguous and target is None:
                result["gaps"].append(f"Ambiguous call: {call_node.text()}")
            if target is not None:
                roots.append((*target, 0 if node_key(call_node) in asserted else 1))
        # Bound traversal to the selected calls and one helper edge; syntax is not coverage.
        for origin, function, depth in roots:
            if origin.path.is_relative_to(module / "src" / "main"):
                key = str(origin.path), node_key(function)
                if key not in reached or depth < reached[key][2]:
                    reached[key] = origin, function, depth
            for call_node in query(body_of(function), "call_expression"):
                target, ambiguous = resolve_call(origin, call_node, files)
                if ambiguous and target is None:
                    result["gaps"].append(f"Ambiguous helper call: {call_node.text()}")
                if target is not None and target[0].path.is_relative_to(module / "src" / "main"):
                    key = str(target[0].path), node_key(target[1])
                    reached.setdefault(key, (*target, 2))
        candidates = {}
        for origin, function, depth in reached.values():
            for mutant in function_candidates(directory, origin, function, depth):
                previous = candidates.get(mutant["id"])
                if previous is None or depth < previous["depth"]:
                    candidates[mutant["id"]] = mutant
        ordered = ordered_candidates(candidates.values())
        result.update(candidate_count=len(ordered), mutants=ordered[:budget],
                      targets=sorted({function_name(origin, fn) for origin, fn, _ in reached.values()}))
        if not ordered:
            result["gaps"].append("No supported production source candidates for the selected calls")
    except (OSError, ValueError) as error:
        result["gaps"].append(str(error))
    result["gaps"] = sorted(set(result["gaps"]))
    return result
