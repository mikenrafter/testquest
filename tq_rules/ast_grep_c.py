"""Discover C test functions and attach AST-derived assertion evidence."""

import hashlib
import os
import re

from .ast_grep import Syntax, children, line, offset, query, shape, syntax_errors
from .ast_grep_c_checks import observations, truth
from .ast_grep_catches import catches_assertion
from .ast_grep_c_flow import CHECKED, Flow
from .source import Comment, Test


def comments(syntax):
    for node in query(syntax.root, "comment"):
        start = node.range().start
        raw = node.text()
        content = raw[2:-2] if raw.startswith("/*") else raw[2:]
        beginning = syntax.source.rfind("\n", 0, start.index) + 1
        standalone = not syntax.source[beginning:start.index].strip()
        yield Comment(start.line + 1, start.column, content.strip(), standalone)


def function_name(node):
    declarator = node.field("declarator")
    while declarator is not None:
        if declarator.kind() == "identifier":
            return declarator.text()
        declarator = declarator.field("declarator")
    return ""


def parse(source, path, language, *, inventory=False, observe=None):
    syntax = Syntax.parse(source, language)
    errors = syntax_errors(syntax.root, missing=True)
    if errors:
        if observe is not None:
            observe(path, [], errors, [])
        raise SyntaxError("invalid C syntax", (str(path), errors[0], 0, ""))

    notes = list(comments(syntax))
    standalone = {(note.line, note.column) for note in notes if note.standalone}
    names = frozenset(filter(None, re.split(r"[\s,]+", os.environ.get("TQ_C_ASSERT_MACROS", ""))))
    tests = []
    for function in query(syntax.root, "function_definition"):
        name = function_name(function)
        if name != "main" and not name.startswith("test_"):
            continue
        body = function.field("body")
        if body is None:
            continue
        span = function.range()
        start = span.start.line + 1
        while (start - 1, span.start.column) in standalone:
            start -= 1
        test = Test(name, name, line(function), start, span.end.line + 1,
                    column=span.start.column, qualified=name,
                    span_columns=(span.start.column, span.end.column))
        tests.append(test)
        if inventory:
            test.body_hash = hashlib.sha256(repr(shape(body)).encode()).hexdigest()

        calls = [call for call in query(body, "call_expression")
                 if catches_assertion(call, language, assertion_macros=names)
                 and next((owner for owner in call.ancestors()
                           if owner.kind() == "function_definition"), None) == function]
        checks = {offset(call): next(iter(children(call.field("arguments"))), None) for call in calls}
        test.checks = len(checks)
        if not checks:
            test.issues.append((test.line, "no-assert"))
            continue

        guaranteed = Flow(checks).guaranteed(body)
        test.guarded = CHECKED not in guaranteed
        for call in calls:
            predicate = checks[offset(call)]
            if truth(predicate) is True:
                test.issues.append((line(call), "const-truth"))
            if any(not present and key not in guaranteed for key, present in observations(predicate)):
                test.issues.append((line(call), "absence-no-control"))

    if observe is not None:
        observe(path, tests, [], [])
    return tests, notes
