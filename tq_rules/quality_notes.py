"""Rationale and fault annotations owned by Python and Dart test declarations."""

import ast
import re
import textwrap


FAULT = re.compile(r"catches:[ \t]*(.+?)(?:[ \t]+\[patch:[ \t]*([^\]]+)\])?$")


def owned_notes(lines, test, comments, suffix):
    owned = [(comment.line, comment.text) for comment in comments
             if test.owns_inventory_comment(comment)]
    start = min(test.start - 1, len(lines))
    while start > 0 and lines[start - 1].lstrip().startswith(('#', '//', '@')):
        start -= 1
        owned.append((start + 1, lines[start].lstrip('#/ ')))
    if suffix == '.py':
        try:
            tree = ast.parse(textwrap.dedent('\n'.join(lines[test.start - 1:test.end])))
            function = next(node for node in ast.walk(tree)
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
            if ast.get_docstring(function) is not None:
                node = function.body[0].value
                owned.extend((test.start + node.lineno - 1 + offset, line.strip())
                             for offset, line in enumerate(node.value.splitlines()))
        except (SyntaxError, StopIteration):
            pass
    elif suffix == '.dart':
        # Enclosing group declarations share annotations with their descendant tests.
        for index in range(test.start - 1):
            if not re.search(r'\bgroup\s*\(', lines[index]):
                continue
            prefix = '\n'.join(lines[index:test.start - 1])
            if prefix.count('{') <= prefix.count('}'):
                continue
            previous = index - 1
            while previous >= 0 and lines[previous].lstrip().startswith('//'):
                owned.append((previous + 1, lines[previous].lstrip('/ ')))
                previous -= 1
    return owned


def catches_notes(lines, test, comments, suffix):
    return [(line, *match.groups())
            for line, note in owned_notes(lines, test, comments, suffix)
            if (match := FAULT.fullmatch(note.strip()))]


def annotations(lines, test, comments, suffix):
    owned = owned_notes(lines, test, comments, suffix)
    why = tuple(match[1].strip() for _, note in owned
                if (match := re.search(r'\bwhy:\s*([^\n]*)', note, re.I)))
    catches = tuple(description + (f" [patch: {patch}]" if patch else "")
                    for _, description, patch in catches_notes(lines, test, comments, suffix))
    return why, catches
