"""Rationale and fault annotations owned by Python and Dart test declarations."""

import ast
import re
import textwrap


def annotations(lines, test, comments, suffix):
    owned = [comment.text for comment in comments
             if test.owns_inventory_comment(comment)]
    start = min(test.start - 1, len(lines))
    while start > 0 and lines[start - 1].lstrip().startswith(('#', '//', '@')):
        start -= 1
        owned.append(lines[start].lstrip('#/ '))
    if suffix == '.py':
        try:
            tree = ast.parse(textwrap.dedent('\n'.join(lines[test.start - 1:test.end])))
            function = next(node for node in ast.walk(tree)
                            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
            if doc := ast.get_docstring(function):
                owned.append(doc)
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
                owned.append(lines[previous].lstrip('/ '))
                previous -= 1
    def values(label):
        return tuple(match[1].strip() for note in owned
                     if (match := re.search(rf'\b{label}:\s*([^\n]*)', note, re.I)))
    return values('why'), values('catches')
